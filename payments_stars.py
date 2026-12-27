import hashlib
import hmac
import json
import os
import time
from contextlib import contextmanager
from typing import Iterator
from urllib.parse import parse_qsl

import psycopg
from psycopg.rows import dict_row
from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import LabeledPrice, Message, PreCheckoutQuery
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Header, HTTPException
from pydantic import BaseModel

load_dotenv(override=False)
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL не задан: укажи строку подключения Neon в Render Environment")
INIT_DATA_MAX_AGE_SECONDS = int(os.environ.get("INIT_DATA_MAX_AGE_SECONDS", "86400"))


def parse_admin_ids(raw: str) -> set[int]:
    result = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip().strip('"').strip("'")
        if part.isdigit():
            result.add(int(part))
    return result


def get_admin_ids() -> set[int]:
    for key in ("ADMIN_IDS", "ADMIN_ID", "ADMINS", "ADMIN"):
        ids = parse_admin_ids(os.environ.get(key, ""))
        if ids:
            return ids
    return set()


ADMIN_IDS = get_admin_ids()


def is_admin_user(user_id: int) -> bool:
    return int(user_id) in get_admin_ids()


def get_db():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)


@contextmanager
def open_db() -> Iterator:
    conn = get_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def calc_draw_stars(players_count: int) -> int:
    return 100 if players_count <= 10 else 100 + (players_count - 10) * 5


def has_test_bypass(conn, user_id: int, draw_id: int) -> bool:
    if not is_admin_user(user_id):
        return False
    row = conn.execute(
        "SELECT 1 FROM draw_test_bypass WHERE draw_id = %s AND user_id = %s",
        (draw_id, user_id),
    ).fetchone()
    return row is not None


def set_test_bypass(user_id: int, draw_id: int, enabled: bool) -> None:
    with open_db() as conn:
        if enabled:
            conn.execute(
                """INSERT INTO draw_test_bypass (draw_id, user_id) VALUES (%s, %s)
                   ON CONFLICT (draw_id, user_id) DO NOTHING""", (draw_id, user_id)
            )
        else:
            conn.execute(
                "DELETE FROM draw_test_bypass WHERE draw_id = %s AND user_id = %s", (draw_id, user_id)
            )
        conn.commit()


def has_unused_draw_payment(conn, user_id: int, draw_id: int, required_stars: int) -> bool:
    row = conn.execute(
        """SELECT id FROM star_payments WHERE draw_id = %s AND user_id = %s
           AND status = 'paid' AND used_at IS NULL AND stars_amount >= %s
           ORDER BY id DESC LIMIT 1""", (draw_id, user_id, required_stars)
    ).fetchone()
    return row is not None


def consume_draw_payment_in_tx(conn, user_id: int, draw_id: int, required_stars: int) -> bool:
    # The configured app administrator can run draws without purchasing Stars.
    if is_admin_user(user_id) or has_test_bypass(conn, user_id, draw_id):
        return True
    row = conn.execute(
        """SELECT id FROM star_payments WHERE draw_id = %s AND user_id = %s
           AND status = 'paid' AND used_at IS NULL AND stars_amount >= %s
           ORDER BY id ASC LIMIT 1 FOR UPDATE""", (draw_id, user_id, required_stars)
    ).fetchone()
    if not row:
        return False
    cur = conn.execute(
        "UPDATE star_payments SET status = 'used', used_at = now() WHERE id = %s AND used_at IS NULL",
        (row["id"],),
    )
    return cur.rowcount == 1


def verify_and_get_user_id(init_data: str) -> int:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing Telegram initData")
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing hash in initData")
    auth_date_raw = parsed.get("auth_date")
    if not auth_date_raw or not auth_date_raw.isdigit():
        raise HTTPException(status_code=401, detail="Missing or invalid auth_date in initData")
    auth_ts = int(auth_date_raw)
    now_ts = int(time.time())
    if auth_ts > now_ts + 60 or (INIT_DATA_MAX_AGE_SECONDS > 0 and now_ts - auth_ts > INIT_DATA_MAX_AGE_SECONDS):
        raise HTTPException(status_code=401, detail="Telegram initData expired or invalid")
    check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData signature")
    try:
        uid = json.loads(parsed.get("user") or "{}").get("id")
    except json.JSONDecodeError:
        uid = None
    if not isinstance(uid, int):
        raise HTTPException(status_code=401, detail="Invalid user id")
    return uid


def _payload(raw: str | None):
    try:
        data = json.loads(raw or "")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _draw_and_count(conn, draw_id: int):
    draw = conn.execute("SELECT * FROM draws WHERE id = %s", (draw_id,)).fetchone()
    if not draw:
        return None, 0
    count = conn.execute(
        "SELECT COUNT(*) AS cnt FROM draw_participants WHERE draw_id = %s", (draw_id,)
    ).fetchone()["cnt"]
    return draw, int(count)


def _validate(payer_id: int, currency: str, amount: int, data: dict | None, conn):
    if currency != "XTR" or not isinstance(amount, int) or amount <= 0 or not data:
        return False, "Некорректные данные платежа", None
    draw_id = data.get("draw_id")
    stars = data.get("stars")
    count_claimed = data.get("players_count")
    if isinstance(draw_id, bool) or not isinstance(draw_id, int):
        return False, "Некорректный розыгрыш в счёте", None
    draw, count = _draw_and_count(conn, draw_id)
    if not draw or int(draw["organizer_user_id"]) != payer_id:
        return False, "Платёж не соответствует организатору розыгрыша", None
    if draw["status"] != "open" or count < 2:
        return False, "Розыгрыш закрыт или недостаточно участников", None
    expected = calc_draw_stars(count)
    if count_claimed != count or stars != expected or amount != expected:
        return False, f"Число участников изменилось. Актуальная стоимость: {expected} ★", None
    return True, "OK", {"draw_id": draw_id, "stars": expected, "players_count": count}


router = Router(name="stars_payments")
api_router = APIRouter()
_shared_bot: Bot | None = None


@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery):
    payer = query.from_user.id if query.from_user else 0
    with open_db() as conn:
        ok, reason, _ = _validate(payer, query.currency, int(query.total_amount), _payload(query.invoice_payload), conn)
    await query.answer(ok=ok, error_message=None if ok else reason[:200])


@router.message(F.successful_payment)
async def on_successful_payment(message: Message):
    sp = message.successful_payment
    if not sp or not message.from_user:
        return
    with open_db() as conn:
        # повторная доставка уже записанного платежа: ничего не делаем
        if conn.execute(
            "SELECT 1 FROM star_payments WHERE telegram_payment_charge_id = %s",
            (sp.telegram_payment_charge_id,),
        ).fetchone():
            return
        ok, reason, data = _validate(
            message.from_user.id, sp.currency, int(sp.total_amount), _payload(sp.invoice_payload), conn
        )
        if ok and data:
            conn.execute(
                """INSERT INTO star_payments
                   (draw_id, user_id, stars_amount, telegram_payment_charge_id, status)
                   VALUES (%s, %s, %s, %s, 'paid')
                   ON CONFLICT (telegram_payment_charge_id) DO NOTHING""",
                (data["draw_id"], message.from_user.id, int(sp.total_amount), sp.telegram_payment_charge_id),
            )
            conn.commit()
            return
    # платёж использовать нельзя: возвращаем Stars
    try:
        await message.bot.refund_star_payment(
            user_id=message.from_user.id, telegram_payment_charge_id=sp.telegram_payment_charge_id
        )
        await message.answer(f"Stars возвращены. {reason}")
    except Exception as exc:
        print(f"Не удалось вернуть Stars, charge {sp.telegram_payment_charge_id}: {exc}")
        await message.answer("Оплата не прошла проверку. Напиши организатору бота для возврата Stars.")


class InvoiceRequest(BaseModel):
    init_data: str | None = None


class ToggleRequest(BaseModel):
    init_data: str | None = None
    enabled: bool = True


def _get_current_draw(conn, code: str | None = None, user_id: int | None = None):
    if code:
        return conn.execute(
            "SELECT * FROM draws WHERE invite_code = %s AND status <> 'cancelled'", (code,)
        ).fetchone()
    # без кода приглашения отдаём только свои игры пользователя
    if not user_id:
        return None
    return conn.execute(
        """SELECT d.* FROM draws d WHERE d.status <> 'cancelled'
           AND (d.organizer_user_id = %s OR EXISTS (
               SELECT 1 FROM draw_participants p WHERE p.draw_id = d.id AND p.user_id = %s))
           ORDER BY d.created_at DESC, d.id DESC LIMIT 1""", (user_id, user_id)
    ).fetchone()


def _parse_draw_code(raw: str, explicit_start_param: str | None = None) -> str | None:
    value = (explicit_start_param or "").strip()
    if not value:
        try:
            value = dict(parse_qsl(raw, keep_blank_values=True)).get("start_param", "")
        except Exception:
            value = ""
    return value[5:] if value.startswith("join_") and len(value) <= 64 else None


@api_router.post("/api/draw/invoice")
async def create_draw_invoice(
    body: InvoiceRequest,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = _parse_draw_code(raw, x_telegram_start_param)
    with open_db() as conn:
        draw = _get_current_draw(conn, code, user_id)
        if not draw or int(draw["organizer_user_id"]) != user_id:
            raise HTTPException(status_code=403, detail="Оплатить запуск может только организатор")
        if draw["status"] != "open":
            raise HTTPException(status_code=400, detail="Жеребьёвка уже закрыта")
        count = int(conn.execute(
            "SELECT COUNT(*) AS cnt FROM draw_participants WHERE draw_id = %s", (draw["id"],)
        ).fetchone()["cnt"])
        if count < 2:
            raise HTTPException(status_code=400, detail="Нужно минимум 2 участника")
        stars = calc_draw_stars(count)
        # Admin access is always free; test bypass remains available for other admins/testers.
        bypass = is_admin_user(user_id) or has_test_bypass(conn, user_id, int(draw["id"]))
        if bypass or has_unused_draw_payment(conn, user_id, int(draw["id"]), stars):
            return {"already_paid": True, "test_bypass_active": bypass, "stars": stars, "players_count": count, "invoice_link": None}
    if _shared_bot is None:
        raise HTTPException(status_code=500, detail="Telegram Bot не инициализирован")
    link = await _shared_bot.create_invoice_link(
        title="Запуск жеребьёвки Secret Santa",
        description=f"Распределение пар для {count} участников ({stars} ★)",
        payload=json.dumps({"draw_id": int(draw["id"]), "players_count": count, "stars": stars}),
        provider_token="", currency="XTR",
        prices=[LabeledPrice(label=f"Жеребьёвка ({count} игроков)", amount=stars)],
    )
    return {"already_paid": False, "test_bypass_active": False, "stars": stars, "players_count": count, "invoice_link": link}


@api_router.post("/api/admin/toggle-test-pay")
async def toggle_test_pay(
    body: ToggleRequest,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = _parse_draw_code(raw, x_telegram_start_param)
    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    with open_db() as conn:
        draw = _get_current_draw(conn, code, user_id)
        if not draw:
            raise HTTPException(status_code=404, detail="Розыгрыш не найден")
        if int(draw["organizer_user_id"]) != user_id:
            raise HTTPException(status_code=403, detail="Только организатор может менять тестовый режим")
        set_test_bypass(user_id, int(draw["id"]), bool(body.enabled))
    return {"ok": True, "test_bypass_active": bool(body.enabled)}


@api_router.post("/api/admin/reset-test-user")
async def reset_test_user(
    body: InvoiceRequest,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = _parse_draw_code(raw, x_telegram_start_param)
    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    with open_db() as conn:
        draw = _get_current_draw(conn, code, user_id)
        if draw:
            if int(draw["organizer_user_id"]) != user_id:
                raise HTTPException(status_code=403, detail="Только организатор может сбросить тестовый режим")
            set_test_bypass(user_id, int(draw["id"]), False)
    return {"ok": True, "test_bypass_active": False}


def mount_stars_payments(app: FastAPI, dp: Dispatcher, bot: Bot | None = None) -> None:
    global _shared_bot
    _shared_bot = bot
    dp.include_router(router)
    app.include_router(api_router)
