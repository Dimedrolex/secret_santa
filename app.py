import asyncio
import base64
import binascii
import json
import os
import random
import secrets
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from payments_stars import (
    ADMIN_IDS, BOT_TOKEN, calc_draw_stars, consume_draw_payment_in_tx,
    get_db, open_db, has_test_bypass, has_unused_draw_payment, is_admin_user,
    mount_stars_payments, verify_and_get_user_id,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://secret-santa-l12v.onrender.com/").strip()
BOT_USERNAME = os.environ.get("BOT_USERNAME", "Your_Secret_Santa_Bot_bot").strip().lstrip("@")
APP_SHORT_NAME = os.environ.get("APP_SHORT_NAME", "").strip()
_RESOLVED_BOT_USERNAME = BOT_USERNAME


def invite_url(code: str) -> str:
    uname = (_RESOLVED_BOT_USERNAME or os.environ.get("BOT_USERNAME", "")).strip().lstrip("@")
    short = (os.environ.get("APP_SHORT_NAME", "") or APP_SHORT_NAME).strip()
    payload = f"join_{code}"
    if uname and short:
        return f"https://t.me/{uname}/{short}?startapp={payload}"
    if uname:
        return f"https://t.me/{uname}?startapp={payload}"
    return ""  # Never send a Render/web-server URL as an invitation link.


def parse_draw_code(raw: str, explicit_start_param: str | None = None) -> str | None:
    # Telegram may expose start_param in initDataUnsafe even when a client
    # omits it from the raw initData string. Prefer the explicit WebApp value.
    value = (explicit_start_param or "").strip()
    if not value:
        try:
            params = dict(parse_qsl(raw, keep_blank_values=True))
            value = params.get("start_param", "")
        except Exception:
            value = ""
    if value.startswith("join_") and len(value) <= 64:
        return value[5:]
    return None


_notify_tasks: set[asyncio.Task] = set()


async def _send_notifications(user_ids: list[int], text: str, code: str) -> None:
    sep = "&" if "?" in WEBAPP_URL else "?"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Открыть игру", web_app=WebAppInfo(url=f"{WEBAPP_URL}{sep}startapp=join_{code}"))]])
    for uid in user_ids:
        try:
            await bot.send_message(uid, text, reply_markup=kb)
        except Exception as exc:  # бот не запущен или заблокирован пользователем
            print(f"Уведомление пользователю {uid} не отправлено: {exc}")
        await asyncio.sleep(0.05)  # не упираемся в лимиты Telegram


def notify(user_ids: list[int], text: str, code: str) -> None:
    """Отправляет уведомления в фоне, не задерживая ответ приложению."""
    task = asyncio.create_task(_send_notifications(user_ids, text, code))
    _notify_tasks.add(task)
    task.add_done_callback(_notify_tasks.discard)


def get_draw(conn, code: str | None = None, user_id: int | None = None):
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


def init_game_db() -> None:
    # The schema is provisioned on the dedicated Neon development branch.
    # QR handoff is draw-scoped and stored in Postgres, not in the legacy SQLite schema.
    with open_db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS draw_secret_messages (\n            id BIGSERIAL PRIMARY KEY,\n            draw_id BIGINT NOT NULL REFERENCES draws(id) ON DELETE CASCADE,\n            sender_id BIGINT NOT NULL,\n            receiver_id BIGINT NOT NULL,\n            mime_type TEXT NOT NULL,\n            file_name TEXT,\n            image_blob BYTEA NOT NULL,\n            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),\n            UNIQUE (draw_id, sender_id)\n        )""")
        conn.execute("ALTER TABLE public.draw_secret_messages ADD COLUMN IF NOT EXISTS seen_at TIMESTAMPTZ")
        conn.execute("""CREATE TABLE IF NOT EXISTS draw_result_reveals (
            draw_id BIGINT NOT NULL REFERENCES draws(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            revealed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (draw_id, user_id)
        )""")
        row = conn.execute(
            "SELECT id FROM draws WHERE status <> 'cancelled' ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if row:
            return
        if not ADMIN_IDS:
            raise RuntimeError("ADMIN_IDS не настроен: невозможно определить организатора первого розыгрыша")
        conn.execute(
            """INSERT INTO draws (organizer_user_id, title, invite_code, status, organizer_participates)
               VALUES (%s, %s, %s, 'open', TRUE)""",
            (min(ADMIN_IDS), "Тайный Санта", secrets.token_urlsafe(8)),
        )
        conn.commit()


class ActionPayload(BaseModel):
    init_data: str | None = None


class DrawSettingsPayload(ActionPayload):
    title: str = ""
    budget: str = ""
    rules: str = ""
    wishes_enabled: bool = True


class WishPayload(ActionPayload):
    wish_text: str = ""


class SecretMessagePayload(ActionPayload):
    image_base64: str
    mime_type: str
    file_name: str | None = None


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
bot_router = Router(name="bot_commands")
polling_task: asyncio.Task | None = None


@bot_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть Secret Santa", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])
    await message.answer("Заходи в Тайного Санту: занимай слот в лобби и дождись распределения пар.", reply_markup=kb)


@bot_router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    uid = message.from_user.id if message.from_user else None
    text = f"Твой Telegram ID: {uid}"
    if uid in ADMIN_IDS:
        text += f"\nADMIN_IDS на сервере: {sorted(ADMIN_IDS)}"
    await message.answer(text)


@bot_router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    with open_db() as conn:
        draw = get_draw(conn, user_id=message.from_user.id if message.from_user else None)
        if not draw:
            await message.answer("Розыгрыш пока не создан")
            return
        count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM draw_participants WHERE draw_id = %s", (draw["id"],)
        ).fetchone()["cnt"]
    state = "жеребьёвка проведена" if draw["status"] == "drawn" else "идёт сбор участников"
    await message.answer(f"Розыгрыш: {draw['title']}\nУчастников: {count}\nСтатус: {state}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global polling_task, _RESOLVED_BOT_USERNAME
    init_game_db()
    if not _RESOLVED_BOT_USERNAME and BOT_TOKEN:
        try:
            me = await bot.get_me()
            if me and me.username:
                _RESOLVED_BOT_USERNAME = me.username.strip()
        except Exception:
            pass
    polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    try:
        yield
    finally:
        if polling_task:
            polling_task.cancel()
            try:
                await polling_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()


app = FastAPI(lifespan=lifespan)
dp.include_router(bot_router)
mount_stars_payments(app, dp, bot)
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index():
    if not INDEX_FILE.is_file():
        raise HTTPException(status_code=500, detail="static/index.html не найден")

    html = INDEX_FILE.read_text(encoding="utf-8")
    metrika_id = os.environ.get("YANDEX_METRIKA_ID", "").strip()
    metrika_script = ""
    if metrika_id.isdigit():
        metrika_script = f"""
  <!-- Yandex.Metrika counter -->
  <script type="text/javascript">
      (function(m,e,t,r,i,k,a){{
          m[i]=m[i]||function(){{(m[i].a=m[i].a||[]).push(arguments)}};
          m[i].l=1*new Date();
          for (var j = 0; j < document.scripts.length; j++) {{
              if (document.scripts[j].src === r) {{ return; }}
          }}
          k=e.createElement(t),a=e.getElementsByTagName(t)[0],k.async=1,
          k.src=r,a.parentNode.insertBefore(k,a)
      }})(window, document,'script','https://mc.yandex.ru/metrika/tag.js?id={metrika_id}', 'ym');

      ym({metrika_id}, 'init', {{
          ssr:true, webvisor:true, clickmap:true, ecommerce:"dataLayer",
          referrer: document.referrer, url: location.href,
          accurateTrackBounce:true, trackLinks:true
      }});
  </script>
  <noscript><div><img src="https://mc.yandex.ru/watch/{metrika_id}"
      style="position:absolute; left:-9999px;" alt="" /></div></noscript>
  <!-- /Yandex.Metrika counter -->"""
    html = html.replace("<!-- YANDEX_METRIKA -->", metrika_script)
    return HTMLResponse(content=html)


@app.post("/api/draws")
async def api_create_draw(
    body: DrawSettingsPayload,
    x_telegram_init_data: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    parsed = dict(parse_qsl(raw, keep_blank_values=True))
    try:
        tg_user = json.loads(parsed.get("user") or "{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Некорректные данные Telegram")
    first = str(tg_user.get("first_name") or "").strip()
    last = str(tg_user.get("last_name") or "").strip()
    username_raw = tg_user.get("username")
    username = username_raw.strip() if isinstance(username_raw, str) and username_raw.strip() else None
    full_name = (f"{first} {last}".strip() or username or f"User {user_id}")[:64]
    title = body.title.strip() or "Тайный Санта"
    budget = body.budget.strip()
    rules = body.rules.strip()
    if len(title) > 80 or len(budget) > 120 or len(rules) > 1200:
        raise HTTPException(status_code=400, detail="Проверьте название и условия розыгрыша")
    invite_code = secrets.token_urlsafe(8)

    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            created = conn.execute(
                """INSERT INTO draws
                   (organizer_user_id, title, invite_code, status, organizer_participates, budget, rules, wishes_enabled)
                   VALUES (%s, %s, %s, 'open', TRUE, %s, %s, %s)
                   RETURNING id, invite_code""",
                (user_id, title, invite_code, budget, rules, body.wishes_enabled),
            ).fetchone()
            conn.execute(
                """INSERT INTO draw_participants (draw_id, user_id, full_name, username)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (draw_id, user_id) DO NOTHING""",
                (created["id"], user_id, full_name, username),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {
        "ok": True,
        "round_id": str(created["id"]),
        "start_param": f"join_{created['invite_code']}",
        "invite_url": invite_url(created["invite_code"]),
    }


@app.get("/api/my-draws")
async def api_my_draws(x_telegram_init_data: str | None = Header(default=None)):
    user_id = verify_and_get_user_id(x_telegram_init_data or "")
    with open_db() as conn:
        rows = conn.execute(
            """SELECT d.id, d.title, d.invite_code, d.status, d.created_at, d.organizer_user_id,
                      COUNT(p.user_id) AS participants_count
               FROM draws d
               LEFT JOIN draw_participants p ON p.draw_id = d.id
               WHERE d.status <> 'cancelled'
                 AND (d.organizer_user_id = %s OR EXISTS (
                     SELECT 1 FROM draw_participants m WHERE m.draw_id = d.id AND m.user_id = %s))
               GROUP BY d.id
               ORDER BY d.created_at DESC, d.id DESC""",
            (user_id, user_id),
        ).fetchall()
    return {
        "draws": [
            {
                "round_id": str(row["id"]),
                "title": row["title"] or "Тайный Санта",
                "start_param": f"join_{row['invite_code']}",
                "status": row["status"],
                "is_organizer": int(row["organizer_user_id"]) == user_id,
                "can_delete": int(row["organizer_user_id"]) == user_id or is_admin_user(user_id),
                "participants_count": int(row["participants_count"] or 0),
            }
            for row in rows
        ]
    }


@app.get("/api/state")
async def api_state(
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with open_db() as conn:
        draw = get_draw(conn, code, user_id)
        if not draw:
            raise HTTPException(status_code=404, detail="Розыгрыш не найден")
        users = conn.execute(
            """SELECT user_id, full_name, username, wish_text FROM draw_participants
               WHERE draw_id = %s ORDER BY joined_at ASC, user_id ASC""", (draw["id"],)
        ).fetchall()
        me_row = next((u for u in users if int(u["user_id"]) == user_id), None)
        receiver_obj = None
        if draw["status"] == "drawn" and me_row:
            rec = conn.execute(
                """SELECT p.user_id, p.full_name, p.username
                   FROM draw_pairs x JOIN draw_participants p
                     ON p.draw_id = x.draw_id AND p.user_id = x.receiver_id
                   WHERE x.draw_id = %s AND x.giver_id = %s""",
                (draw["id"], user_id),
            ).fetchone()
            if rec:
                wish = conn.execute(
                    "SELECT wish_text FROM draw_participants WHERE draw_id = %s AND user_id = %s",
                    (draw["id"], rec["user_id"]),
                ).fetchone()
                receiver_obj = {
                    "id": rec["user_id"], "full_name": rec["full_name"],
                    "username": rec["username"], "wish_text": wish["wish_text"] if wish else None,
                }
        receiver_revealed = False
        if receiver_obj:
            reveal_row = conn.execute(
                "SELECT 1 FROM draw_result_reveals WHERE draw_id = %s AND user_id = %s",
                (draw["id"], user_id),
            ).fetchone()
            receiver_revealed = reveal_row is not None
        count = len(users)
        stars = calc_draw_stars(count)
        admin_flag = is_admin_user(user_id)
        organizer_flag = int(draw["organizer_user_id"]) == user_id
        paid = has_unused_draw_payment(conn, user_id, int(draw["id"]), stars) if organizer_flag else False
        bypass = has_test_bypass(conn, user_id, int(draw["id"])) if admin_flag else False
        participants = [{"user_id": int(u["user_id"]), "full_name": u["full_name"], "is_me": int(u["user_id"]) == user_id} for u in users]
    return {
        "round_id": str(draw["id"]), "draw_id": int(draw["id"]),
        "draw_done": draw["status"] == "drawn", "participants_count": count,
        "target_count": None, "participants": participants,
        "participants_names": [u["full_name"] for u in users],
        # The configured administrator is exempt from the Stars fee.
        "draw_stars": None if admin_flag else stars, "invite_url": invite_url(draw["invite_code"]),
        "receiver": receiver_obj,
        "receiver_revealed": receiver_revealed,
        "me": {
            "id": user_id, "full_name": me_row["full_name"] if me_row else f"Игрок {user_id}",
            "username": me_row["username"] if me_row else None,
            "is_joined": me_row is not None, "is_admin": admin_flag,
            "is_organizer": organizer_flag, "has_unused_draw_payment": paid,
            "test_bypass_active": bypass,
        },
        "draw": {
            "id": int(draw["id"]), "title": draw["title"], "status": draw["status"],
            "budget": draw.get("budget") or "", "rules": draw.get("rules") or "",
            "wishes_enabled": bool(draw.get("wishes_enabled", True)),
            "my_wish": me_row.get("wish_text") if me_row else "",
        },
    }


@app.post("/api/join")
async def api_join(
    body: ActionPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    parsed = dict(parse_qsl(raw, keep_blank_values=True))
    try:
        tg_user = json.loads(parsed.get("user") or "{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Некорректные данные Telegram")
    first = str(tg_user.get("first_name") or "").strip()
    last = str(tg_user.get("last_name") or "").strip()
    username_raw = tg_user.get("username")
    username = username_raw.strip() if isinstance(username_raw, str) and username_raw.strip() else None
    full_name = (f"{first} {last}".strip() or username or f"User {user_id}")[:64]
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            draw = get_draw(conn, code, user_id)
            if draw:  # блокируем игру, чтобы вход и жеребьёвка не шли одновременно
                draw = conn.execute("SELECT * FROM draws WHERE id = %s FOR UPDATE", (draw["id"],)).fetchone()
            if not draw:
                raise HTTPException(status_code=404, detail="Розыгрыш не найден")
            if draw["status"] != "open":
                existing = conn.execute(
                    "SELECT 1 FROM draw_participants WHERE draw_id = %s AND user_id = %s",
                    (draw["id"], user_id),
                ).fetchone()
                if not existing:
                    raise HTTPException(status_code=400, detail="Регистрация в этом розыгрыше закрыта")
            conn.execute(
                """INSERT INTO draw_participants (draw_id, user_id, full_name, username)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (draw_id, user_id) DO UPDATE SET
                     full_name = EXCLUDED.full_name, username = EXCLUDED.username""",
                (draw["id"], user_id, full_name, username),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True}


@app.post("/api/draw/delete")
async def api_delete_draw(
    body: ActionPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            draw = get_draw(conn, code, user_id)
            if not draw or (int(draw["organizer_user_id"]) != user_id and not is_admin_user(user_id)):
                raise HTTPException(status_code=403, detail="Удалить розыгрыш может только организатор или админ")
            conn.execute(
                "UPDATE draws SET status = 'cancelled', cancelled_at = now() WHERE id = %s",
                (draw["id"],),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True}


@app.post("/api/draw/settings")
async def api_update_draw_settings(
    body: DrawSettingsPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    user_id = verify_and_get_user_id(body.init_data or x_telegram_init_data or "")
    code = parse_draw_code(body.init_data or x_telegram_init_data or "", x_telegram_start_param)
    title = body.title.strip()
    budget = body.budget.strip()
    rules = body.rules.strip()
    if not title or len(title) > 80:
        raise HTTPException(status_code=400, detail="Название: от 1 до 80 символов")
    if len(budget) > 120 or len(rules) > 1200:
        raise HTTPException(status_code=400, detail="Слишком длинные условия розыгрыша")
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            draw = get_draw(conn, code, user_id)
            if not draw or int(draw["organizer_user_id"]) != user_id:
                raise HTTPException(status_code=403, detail="Изменять условия может только организатор")
            if draw["status"] != "open":
                raise HTTPException(status_code=409, detail="После жеребьёвки условия нельзя менять")
            conn.execute(
                """UPDATE draws SET title = %s, budget = %s, rules = %s, wishes_enabled = %s
                   WHERE id = %s""",
                (title, budget, rules, body.wishes_enabled, draw["id"]),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True}


@app.post("/api/wish")
async def api_save_wish(
    body: WishPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    user_id = verify_and_get_user_id(body.init_data or x_telegram_init_data or "")
    code = parse_draw_code(body.init_data or x_telegram_init_data or "", x_telegram_start_param)
    wish_text = body.wish_text.strip()
    if len(wish_text) > 500:
        raise HTTPException(status_code=400, detail="Пожелание не должно превышать 500 символов")
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            draw = get_draw(conn, code, user_id)
            if not draw:
                raise HTTPException(status_code=404, detail="Розыгрыш не найден")
            if draw["status"] != "open":
                raise HTTPException(status_code=409, detail="После жеребьёвки пожелание нельзя менять")
            if not draw.get("wishes_enabled", True):
                raise HTTPException(status_code=403, detail="Организатор отключил пожелания")
            cur = conn.execute(
                """UPDATE draw_participants SET wish_text = %s
                   WHERE draw_id = %s AND user_id = %s""",
                (wish_text or None, draw["id"], user_id),
            )
            if cur.rowcount != 1:
                raise HTTPException(status_code=403, detail="Сначала войди в розыгрыш")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True, "wish_text": wish_text}


@app.post("/api/admin/reset-round")
async def api_reset_round(
    body: ActionPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Доступ запрещён")
    code = parse_draw_code(raw, x_telegram_start_param)
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            old = get_draw(conn, code, user_id)
            if not old or int(old["organizer_user_id"]) != user_id:
                raise HTTPException(status_code=403, detail="Только организатор может пересоздать розыгрыш")
            cur = conn.execute(
                """INSERT INTO draws
                   (organizer_user_id, title, invite_code, status, organizer_participates, budget, rules, wishes_enabled)
                   VALUES (%s, %s, %s, 'open', %s, %s, %s, %s) RETURNING id, invite_code""",
                (
                    user_id, old["title"], secrets.token_urlsafe(8), old["organizer_participates"],
                    old.get("budget") or "", old.get("rules") or "", bool(old.get("wishes_enabled", True)),
                ),
            )
            created = cur.fetchone()
            new_id = created["id"]
            new_start_param = f"join_{created['invite_code']}"
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True, "round_id": str(new_id), "start_param": new_start_param}


@app.post("/api/draw")
async def api_draw(
    body: ActionPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            draw = get_draw(conn, code, user_id)
            if draw:  # блокируем игру, чтобы вход и жеребьёвка не шли одновременно
                draw = conn.execute("SELECT * FROM draws WHERE id = %s FOR UPDATE", (draw["id"],)).fetchone()
            if not draw or int(draw["organizer_user_id"]) != user_id:
                raise HTTPException(status_code=403, detail="Запускать жеребьёвку может только организатор")
            if draw["status"] != "open":
                raise HTTPException(status_code=409, detail="Жеребьёвка уже закрыта или выполнена")
            users = conn.execute(
                "SELECT user_id FROM draw_participants WHERE draw_id = %s ORDER BY joined_at, user_id",
                (draw["id"],),
            ).fetchall()
            ids = [int(u["user_id"]) for u in users]
            if len(ids) < 2:
                raise HTTPException(status_code=400, detail="Нужно минимум 2 участника")
            required = calc_draw_stars(len(ids))
            if not consume_draw_payment_in_tx(conn, user_id, int(draw["id"]), required):
                raise HTTPException(status_code=402, detail=f"Не оплачен запуск жеребьёвки ({required} ★)")
            random.shuffle(ids)
            pairs = [(int(draw["id"]), ids[i], ids[(i + 1) % len(ids)]) for i in range(len(ids))]
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO draw_pairs (draw_id, giver_id, receiver_id) VALUES (%s, %s, %s)", pairs
                )
            conn.execute(
                "UPDATE draws SET status = 'drawn', drawn_at = now() WHERE id = %s AND status = 'open'",
                (draw["id"],),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    notify(ids, f"🎄 В игре «{draw['title']}» прошла жеребьёвка! Открой приложение и узнай, кому даришь подарок.", draw["invite_code"])
    return {"ok": True, "stars_charged": required}


@app.post("/api/draw/reveal")
async def api_reveal_draw_result(
    body: ActionPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with closing(get_db()) as conn:
        draw = get_draw(conn, code, user_id)
        if not draw or draw["status"] != "drawn":
            raise HTTPException(status_code=400, detail="Жеребьёвка ещё не проведена")
        pair = conn.execute(
            "SELECT 1 FROM draw_pairs WHERE draw_id = %s AND giver_id = %s",
            (draw["id"], user_id),
        ).fetchone()
        if not pair:
            raise HTTPException(status_code=403, detail="У тебя нет получателя в этом розыгрыше")
        conn.execute(
            """INSERT INTO draw_result_reveals (draw_id, user_id)
               VALUES (%s, %s) ON CONFLICT (draw_id, user_id) DO NOTHING""",
            (draw["id"], user_id),
        )
        conn.commit()
    return {"ok": True}


@app.post("/api/secret-message")
async def api_send_secret_message(
    body: SecretMessagePayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)

    allowed_types = {"image/jpeg", "image/png", "image/webp"}
    if body.mime_type not in allowed_types:
        raise HTTPException(status_code=415, detail="Поддерживаются JPG, PNG и WEBP")
    if len(body.image_base64) > 7_000_000:
        raise HTTPException(status_code=413, detail="Файл слишком большой (максимум 5 МБ)")
    try:
        image_bytes = base64.b64decode(body.image_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="Не удалось прочитать изображение")
    if not image_bytes or len(image_bytes) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Файл слишком большой или пустой (максимум 5 МБ)")

    file_name = Path(body.file_name or "qr-code").name[:120]
    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN")
            draw = get_draw(conn, code, user_id)
            if not draw or draw["status"] != "drawn":
                raise HTTPException(status_code=400, detail="Передача QR-кода доступна после жеребьёвки")
            participant = conn.execute(
                "SELECT 1 FROM draw_participants WHERE draw_id = %s AND user_id = %s",
                (draw["id"], user_id),
            ).fetchone()
            if not participant:
                raise HTTPException(status_code=403, detail="Ты не участвуешь в этом розыгрыше")
            pair = conn.execute(
                "SELECT receiver_id FROM draw_pairs WHERE draw_id = %s AND giver_id = %s",
                (draw["id"], user_id),
            ).fetchone()
            if not pair:
                raise HTTPException(status_code=403, detail="У тебя нет активной пары в этом розыгрыше")
            receiver_id = int(pair["receiver_id"])
            receiver_exists = conn.execute(
                "SELECT 1 FROM draw_participants WHERE draw_id = %s AND user_id = %s",
                (draw["id"], receiver_id),
            ).fetchone()
            if not receiver_exists:
                raise HTTPException(status_code=404, detail="Получатель не найден")
            conn.execute(
                """INSERT INTO draw_secret_messages
                   (draw_id, sender_id, receiver_id, mime_type, file_name, image_blob)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (draw_id, sender_id) DO UPDATE SET
                     receiver_id = EXCLUDED.receiver_id,
                     mime_type = EXCLUDED.mime_type,
                     file_name = EXCLUDED.file_name,
                     image_blob = EXCLUDED.image_blob,
                     created_at = now(),
                     seen_at = NULL""",
                (draw["id"], user_id, receiver_id, body.mime_type, file_name, image_bytes),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    notify([receiver_id], f"🎁 Тайный Санта передал тебе QR-код в игре «{draw['title']}». Открой приложение, чтобы посмотреть.", draw["invite_code"])
    return {"ok": True}


@app.get("/api/secret-message/state")
async def api_secret_message_state(
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with open_db() as conn:
        draw = get_draw(conn, code, user_id)
        if not draw or draw["status"] != "drawn":
            raise HTTPException(status_code=400, detail="Жеребьёвка ещё не проведена")
        participant = conn.execute(
            "SELECT 1 FROM draw_participants WHERE draw_id = %s AND user_id = %s",
            (draw["id"], user_id),
        ).fetchone()
        if not participant:
            raise HTTPException(status_code=403, detail="Ты не участвуешь в этом розыгрыше")
        sent = conn.execute(
            "SELECT created_at FROM draw_secret_messages WHERE draw_id = %s AND sender_id = %s",
            (draw["id"], user_id),
        ).fetchone()
        received = conn.execute(
            "SELECT created_at, seen_at FROM draw_secret_messages WHERE draw_id = %s AND receiver_id = %s",
            (draw["id"], user_id),
        ).fetchone()
    return {
        "sent": sent is not None,
        "received": received is not None,
        "unread": bool(received and received["seen_at"] is None),
        "received_at": received["created_at"].isoformat() if received and received["created_at"] else None,
    }


@app.post("/api/secret-message/seen")
async def api_mark_secret_message_seen(
    body: ActionPayload,
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with closing(get_db()) as conn:
        draw = get_draw(conn, code, user_id)
        if not draw or draw["status"] != "drawn":
            raise HTTPException(status_code=400, detail="Жеребьёвка ещё не проведена")
        conn.execute(
            """UPDATE draw_secret_messages SET seen_at = COALESCE(seen_at, now())
               WHERE draw_id = %s AND receiver_id = %s""",
            (draw["id"], user_id),
        )
        conn.commit()
    return {"ok": True}


@app.get("/api/secret-message/image")
async def api_secret_message_image(
    x_telegram_init_data: str | None = Header(default=None),
    x_telegram_start_param: str | None = Header(default=None),
):
    raw = x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)
    code = parse_draw_code(raw, x_telegram_start_param)
    with open_db() as conn:
        draw = get_draw(conn, code, user_id)
        if not draw or draw["status"] != "drawn":
            raise HTTPException(status_code=400, detail="Жеребьёвка ещё не проведена")
        row = conn.execute(
            """SELECT mime_type, image_blob
               FROM draw_secret_messages
               WHERE draw_id = %s AND receiver_id = %s""",
            (draw["id"], user_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="QR-код пока не получен")
    return Response(
        content=bytes(row["image_blob"]),
        media_type=row["mime_type"],
        headers={"Cache-Control": "private, no-store", "Content-Disposition": "inline"},
    )


@app.get("/health")
async def health():
    with open_db() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}
