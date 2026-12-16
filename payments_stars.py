import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import LabeledPrice, Message, PreCheckoutQuery
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, Header, HTTPException
from pydantic import BaseModel

_ENV_PATH = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=_ENV_PATH, override=True)

_ADMIN_KEY_CANDIDATES = ("ADMIN_IDS", "ADMIN_ID", "ADMINS", "ADMIN")


def parse_admin_ids(raw: str) -> set[int]:
    result: set[int] = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip().strip('"').strip("'")
        if part.isdigit():
            result.add(int(part))
    return result


def get_admin_ids() -> set[int]:
    load_dotenv(dotenv_path=_ENV_PATH, override=False)
    for key in _ADMIN_KEY_CANDIDATES:
        val = os.environ.get(key, "")
        parsed = parse_admin_ids(val)
        if parsed:
            return parsed
    return set()


def _refresh_env() -> None:
    load_dotenv(dotenv_path=_ENV_PATH, override=False)


_refresh_env()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
DB_PATH = os.environ.get("DB_PATH", "secret_santa.db")
ADMIN_IDS: set[int] = get_admin_ids()
INIT_DATA_MAX_AGE_SECONDS = int(os.environ.get("INIT_DATA_MAX_AGE_SECONDS", "86400"))

print(
    f"[DEBUG ADMIN_IDS] keys={ {k: os.environ.get(k, '') for k in _ADMIN_KEY_CANDIDATES} } active={sorted(ADMIN_IDS)!r}",
    flush=True,
)


def is_admin_user(user_id: int) -> bool:
    active_ids = get_admin_ids()
    ADMIN_IDS.clear()
    ADMIN_IDS.update(active_ids)
    return int(user_id) in active_ids


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    return conn


@contextmanager
def open_db() -> Iterator[sqlite3.Connection]:
    conn = get_db()
    try:
        yield conn
    finally:
        conn.close()


def init_payments_db() -> None:
    with open_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS star_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                round_id TEXT NOT NULL,
                stars_amount INTEGER NOT NULL,
                telegram_payment_charge_id TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL DEFAULT 'paid',
                created_at TEXT NOT NULL,
                used_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS test_bypass (
                user_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def calc_draw_stars(players_count: int) -> int:
    if players_count <= 10:
        return 100
    return 100 + (players_count - 10) * 5


def has_test_bypass(user_id: int) -> bool:
    if not is_admin_user(user_id):
        return False
    with open_db() as conn:
        row = conn.execute(
            "SELECT enabled FROM test_bypass WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return bool(row and row["enabled"] == 1)


def set_test_bypass(user_id: int, enabled: bool) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with open_db() as conn:
        conn.execute(
            """
            INSERT INTO test_bypass (user_id, enabled, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (user_id, 1 if enabled else 0, now),
        )
        conn.commit()


def reset_test_state_for_user(user_id: int) -> None:
    with open_db() as conn:
        conn.execute(
            "DELETE FROM test_bypass WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()


def _get_current_round_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM game_meta WHERE key = 'round_id'").fetchone()
    return row["value"] if row and row["value"] else "round_1"


def _round_exists(conn: sqlite3.Connection, round_id: str) -> bool:
    if not round_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM game_meta WHERE key = 'round_id' AND value = ?",
        (round_id,),
    ).fetchone()
    return row is not None


def _get_current_players_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM participants").fetchone()
    return int(row["cnt"]) if row else 0


def _is_draw_done_in_conn(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM game_meta WHERE key = 'draw_done'").fetchone()
    return bool(row and row["value"] == "1")


def _parse_invoice_payload(raw_payload: str | None) -> dict | None:
    if not raw_payload:
        return None
    try:
        data = json.loads(raw_payload)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _validate_invoice_base(
    conn: sqlite3.Connection,
    payer_id: int,
    currency: str,
    amount: int,
    payload: dict | None,
) -> tuple[bool, str, dict | None]:
    if currency != "XTR":
        return False, "Неверная валюта платежа", None
    if not isinstance(amount, int) or amount <= 0:
        return False, "Некорректная сумма платежа", None
    if not payload:
        return False, "Некорректные данные счёта", None

    payload_user_id = payload.get("user_id")
    payload_round_id = payload.get("round_id")
    payload_players_count = payload.get("players_count")
    payload_stars = payload.get("stars")

    if not isinstance(payload_user_id, int) or payload_user_id != payer_id:
        return False, "Платёж не соответствует пользователю счёта", None
    if not is_admin_user(payer_id):
        return False, "Запускать жеребьёвку может только организатор", None
    if not isinstance(payload_round_id, str) or not _round_exists(conn, payload_round_id):
        return False, "Указанный раунд не найден", None
    if (
        isinstance(payload_players_count, bool)
        or not isinstance(payload_players_count, int)
        or payload_players_count < 2
    ):
        return False, "Некорректное число участников в счёте", None

    expected_stars = calc_draw_stars(payload_players_count)
    if (
        isinstance(payload_stars, bool)
        or not isinstance(payload_stars, int)
        or payload_stars != expected_stars
    ):
        return False, "Несогласованная стоимость в данных счёта", None
    if amount != expected_stars:
        return False, f"Сумма оплаты должна составлять {expected_stars} ★", None

    return True, "OK", {
        "user_id": payload_user_id,
        "round_id": payload_round_id,
        "players_count": payload_players_count,
        "stars": expected_stars,
    }


def _validate_pre_checkout(
    conn: sqlite3.Connection,
    payer_id: int,
    currency: str,
    amount: int,
    payload: dict | None,
) -> tuple[bool, str]:
    ok, reason, normalized = _validate_invoice_base(
        conn=conn,
        payer_id=payer_id,
        currency=currency,
        amount=amount,
        payload=payload,
    )
    if not ok or not normalized:
        return False, reason

    if _is_draw_done_in_conn(conn):
        return False, "Жеребьёвка уже выполнена"

    current_count = _get_current_players_count(conn)
    if current_count < 2:
        return False, "Нужно минимум 2 участника"

    if normalized["players_count"] != current_count:
        actual_stars = calc_draw_stars(current_count)
        return False, f"Число участников изменилось (актуально {actual_stars} ★)"

    return True, "OK"


def _validate_successful_payment(
    conn: sqlite3.Connection,
    payer_id: int,
    currency: str,
    amount: int,
    charge_id: str | None,
    payload: dict | None,
) -> tuple[bool, str, dict | None]:
    if not charge_id or not isinstance(charge_id, str) or not charge_id.strip():
        return False, "Отсутствует идентификатор транзакции", None

    ok, reason, normalized = _validate_invoice_base(
        conn=conn,
        payer_id=payer_id,
        currency=currency,
        amount=amount,
        payload=payload,
    )
    if not ok or not normalized:
        return False, reason, None

    return True, "OK", normalized


def has_unused_draw_payment(
    conn: sqlite3.Connection, user_id: int, round_id: str, required_stars: int
) -> bool:
    row = conn.execute(
        """
        SELECT id FROM star_payments
        WHERE user_id = ?
          AND round_id = ?
          AND status = 'paid'
          AND used_at IS NULL
          AND stars_amount >= ?
        ORDER BY id DESC LIMIT 1
        """,
        (user_id, round_id, required_stars),
    ).fetchone()
    return row is not None


def consume_draw_payment_in_tx(
    conn: sqlite3.Connection, user_id: int, round_id: str, required_stars: int
) -> bool:
    if has_test_bypass(user_id):
        return True

    row = conn.execute(
        """
        SELECT id FROM star_payments
        WHERE user_id = ?
          AND round_id = ?
          AND status = 'paid'
          AND used_at IS NULL
          AND stars_amount >= ?
        ORDER BY id ASC LIMIT 1
        """,
        (user_id, round_id, required_stars),
    ).fetchone()
    if not row:
        return False

    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """
        UPDATE star_payments
        SET used_at = ?
        WHERE id = ? AND used_at IS NULL
        """,
        (now, row["id"]),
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
    if auth_ts > now_ts + 60:
        raise HTTPException(status_code=401, detail="Invalid auth_date in future")
    if INIT_DATA_MAX_AGE_SECONDS > 0 and (now_ts - auth_ts) > INIT_DATA_MAX_AGE_SECONDS:
        raise HTTPException(status_code=401, detail="Telegram initData expired")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData signature")

    user_raw = parsed.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Missing user in initData")

    user_obj = json.loads(user_raw)
    uid = user_obj.get("id")
    if not isinstance(uid, int):
        raise HTTPException(status_code=401, detail="Invalid user id")
    return uid


class DrawInvoiceRequest(BaseModel):
    init_data: str | None = None


class ToggleTestPayRequest(BaseModel):
    init_data: str | None = None
    enabled: bool = True


class ResetTestRequest(BaseModel):
    init_data: str | None = None


router = Router(name="stars_payments")
api_router = APIRouter()
_shared_bot: Bot | None = None


@router.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery) -> None:
    payer_id = pre_checkout_query.from_user.id if pre_checkout_query.from_user else 0
    payload = _parse_invoice_payload(pre_checkout_query.invoice_payload)

    with open_db() as conn:
        ok, reason = _validate_pre_checkout(
            conn=conn,
            payer_id=payer_id,
            currency=pre_checkout_query.currency,
            amount=int(pre_checkout_query.total_amount),
            payload=payload,
        )

    await pre_checkout_query.answer(ok=ok, error_message=None if ok else reason[:200])


@router.message(F.successful_payment)
async def on_successful_payment(message: Message) -> None:
    sp = message.successful_payment
    if not sp or not message.from_user:
        return

    payer_id = message.from_user.id
    stars_amount = int(sp.total_amount)
    charge_id = sp.telegram_payment_charge_id
    payload = _parse_invoice_payload(sp.invoice_payload)

    with open_db() as conn:
        ok, _, normalized = _validate_successful_payment(
            conn=conn,
            payer_id=payer_id,
            currency=sp.currency,
            amount=stars_amount,
            charge_id=charge_id,
            payload=payload,
        )
        if not ok or not normalized:
            return

        round_id = normalized["round_id"]
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO star_payments (
                user_id, round_id, stars_amount, telegram_payment_charge_id, status, created_at, used_at
            ) VALUES (?, ?, ?, ?, 'paid', ?, NULL)
            """,
            (payer_id, round_id, stars_amount, charge_id, now),
        )
        conn.commit()


@api_router.post("/api/draw/invoice")
async def create_draw_invoice(
    body: DrawInvoiceRequest, x_telegram_init_data: str | None = Header(default=None)
):
    raw_init = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw_init)

    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Запуск жеребьёвки доступен только организатору")

    with open_db() as conn:
        if _is_draw_done_in_conn(conn):
            raise HTTPException(status_code=400, detail="Жеребьёвка уже выполнена")

        actual_count = _get_current_players_count(conn)
        if actual_count < 2:
            raise HTTPException(status_code=400, detail="Нужно минимум 2 участника")

        round_id = _get_current_round_id(conn)
        stars_amount = calc_draw_stars(actual_count)
        bypass_active = has_test_bypass(user_id)

        if bypass_active or has_unused_draw_payment(conn, user_id, round_id, stars_amount):
            return {
                "already_paid": True,
                "test_bypass_active": bypass_active,
                "stars": stars_amount,
                "players_count": actual_count,
                "round_id": round_id,
                "invoice_link": None,
            }

    if _shared_bot is None:
        raise HTTPException(status_code=500, detail="Telegram Bot не инициализирован")

    link = await _shared_bot.create_invoice_link(
        title="Запуск жеребьёвки Secret Santa",
        description=f"Раунд {round_id}: распределение пар для {actual_count} игроков ({stars_amount} ★)",
        payload=json.dumps(
            {
                "user_id": user_id,
                "round_id": round_id,
                "players_count": actual_count,
                "stars": stars_amount,
            }
        ),
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"Жеребьёвка ({actual_count} игр.)", amount=stars_amount)],
    )

    return {
        "already_paid": False,
        "test_bypass_active": False,
        "stars": stars_amount,
        "players_count": actual_count,
        "round_id": round_id,
        "invoice_link": link,
    }


@api_router.post("/api/admin/toggle-test-pay")
async def admin_toggle_test_pay(
    body: ToggleTestPayRequest, x_telegram_init_data: str | None = Header(default=None)
):
    raw_init = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw_init)
    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    set_test_bypass(user_id, bool(body.enabled))
    return {"ok": True, "test_bypass_active": bool(body.enabled)}


@api_router.post("/api/admin/reset-test-user")
async def admin_reset_test_user(
    body: ResetTestRequest, x_telegram_init_data: str | None = Header(default=None)
):
    raw_init = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw_init)
    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Доступ запрещён")

    reset_test_state_for_user(user_id)
    return {"ok": True, "test_bypass_active": False}


def mount_stars_payments(app: FastAPI, dp: Dispatcher, bot: Bot | None = None) -> None:
    global _shared_bot
    if bot is not None:
        _shared_bot = bot
    init_payments_db()
    dp.include_router(router)
    app.include_router(api_router)
