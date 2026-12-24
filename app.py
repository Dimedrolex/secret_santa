import asyncio
import base64
import binascii
import json
import os
import random
import sqlite3
from datetime import datetime, timezone
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from payments_stars import (
    ADMIN_IDS,
    BOT_TOKEN,
    calc_draw_stars,
    consume_draw_payment_in_tx,
    get_db,
    has_test_bypass,
    has_unused_draw_payment,
    is_admin_user,
    mount_stars_payments,
    open_db,
    verify_and_get_user_id,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
INDEX_FILE = STATIC_DIR / "index.html"

WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://secret-santa-l12v.onrender.com/").strip()
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").strip().lstrip("@")
APP_SHORT_NAME = os.environ.get("APP_SHORT_NAME", "").strip()


_RESOLVED_BOT_USERNAME: str = BOT_USERNAME


def build_invite_url() -> str:
    uname = (_RESOLVED_BOT_USERNAME or os.environ.get("BOT_USERNAME", "") or BOT_USERNAME).strip().lstrip("@")
    short_name = (os.environ.get("APP_SHORT_NAME", "") or APP_SHORT_NAME).strip()
    if uname and short_name:
        return f"https://t.me/{uname}/{short_name}?startapp=join"
    if uname:
        return f"https://t.me/{uname}?startapp=join"
    return WEBAPP_URL


def init_game_db() -> None:
    with open_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS participants (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL,
                username TEXT,
                joined_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pairs (
                giver_id INTEGER PRIMARY KEY,
                receiver_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS game_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute("INSERT OR IGNORE INTO game_meta (key, value) VALUES ('draw_done', '0')")
        conn.execute("INSERT OR IGNORE INTO game_meta (key, value) VALUES ('round_id', 'round_1')")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS secret_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                round_id TEXT NOT NULL,
                sender_id INTEGER NOT NULL,
                receiver_id INTEGER NOT NULL,
                mime_type TEXT NOT NULL,
                file_name TEXT,
                image_blob BLOB NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(round_id, sender_id)
            )
            """
        )
        conn.commit()


def is_draw_done(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM game_meta WHERE key = 'draw_done'").fetchone()
    return bool(row and row["value"] == "1")


def get_round_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM game_meta WHERE key = 'round_id'").fetchone()
    return row["value"] if row and row["value"] else "round_1"


class ActionPayload(BaseModel):
    init_data: str | None = None


class SecretMessagePayload(BaseModel):
    init_data: str | None = None
    image_base64: str
    mime_type: str
    file_name: str | None = None


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
bot_router = Router(name="bot_commands")
polling_task: asyncio.Task | None = None


@bot_router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    uid = message.from_user.id if message.from_user else None
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Открыть Secret Santa",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            ]
        ]
    )
    await message.answer(
        f"Заходи в Тайного Санту: занимай слот в лобби и дождись распределения пар.\nТвой Telegram ID: {uid}",
        reply_markup=kb,
    )


@bot_router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    uid = message.from_user.id if message.from_user else None
    await message.answer(f"Твой Telegram ID: {uid}\nADMIN_IDS на сервере: {sorted(ADMIN_IDS)}")


@bot_router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    with open_db() as conn:
        count = conn.execute("SELECT COUNT(*) AS cnt FROM participants").fetchone()["cnt"]
        done = is_draw_done(conn)
        round_id = get_round_id(conn)
    state_text = "жеребьёвка проведена" if done else "идёт сбор участников"
    await message.answer(f"Раунд: {round_id}\nУчастников: {count}\nСтатус: {state_text}")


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
    return FileResponse(str(INDEX_FILE))


@app.get("/api/state")
async def api_state(x_telegram_init_data: str | None = Header(default=None)):
    user_id = verify_and_get_user_id(x_telegram_init_data or "")
    admin_flag = is_admin_user(user_id)
    print(f"[DEBUG STATE] user_id={user_id!r}, is_admin={admin_flag!r}, admin_ids={sorted(ADMIN_IDS)!r}", flush=True)

    with open_db() as conn:
        users = conn.execute(
            "SELECT user_id, full_name, username FROM participants ORDER BY joined_at ASC, rowid ASC"
        ).fetchall()
        draw_done = is_draw_done(conn)
        round_id = get_round_id(conn)
        me_row = next((u for u in users if int(u["user_id"]) == user_id), None)

        receiver_obj = None
        if draw_done and me_row:
            pair = conn.execute(
                "SELECT receiver_id FROM pairs WHERE giver_id = ?",
                (user_id,),
            ).fetchone()
            if pair:
                rec = conn.execute(
                    "SELECT user_id, full_name, username FROM participants WHERE user_id = ?",
                    (pair["receiver_id"],),
                ).fetchone()
                if rec:
                    receiver_obj = {
                        "id": rec["user_id"],
                        "full_name": rec["full_name"],
                        "username": rec["username"],
                    }

        players_count = len(users)
        stars_needed = calc_draw_stars(players_count)
        has_unused_pay = has_unused_draw_payment(conn, user_id, round_id, stars_needed) if admin_flag else False
        test_bypass = has_test_bypass(user_id) if admin_flag else False

        participants_list = [
            {
                "user_id": int(u["user_id"]),
                "full_name": u["full_name"],
                "is_me": int(u["user_id"]) == user_id,
            }
            for u in users
        ]

    return {
        "round_id": round_id,
        "draw_done": draw_done,
        "participants_count": players_count,
        "target_count": None,
        "participants": participants_list,
        "participants_names": [u["full_name"] for u in users],
        "draw_stars": stars_needed,
        "invite_url": build_invite_url(),
        "receiver": receiver_obj,
        "me": {
            "id": user_id,
            "full_name": me_row["full_name"] if me_row else f"Игрок {user_id}",
            "username": me_row["username"] if me_row else None,
            "is_joined": me_row is not None,
            "is_admin": admin_flag,
            "has_unused_draw_payment": has_unused_pay,
            "test_bypass_active": test_bypass,
        },
    }


@app.post("/api/join")
async def api_join(body: ActionPayload, x_telegram_init_data: str | None = Header(default=None)):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)

    parsed = dict(parse_qsl(raw, keep_blank_values=True))
    tg_user = json.loads(parsed.get("user") or "{}")
    first_name = str(tg_user.get("first_name") or "").strip()
    last_name = str(tg_user.get("last_name") or "").strip()
    raw_username = tg_user.get("username")
    username = str(raw_username).strip() if isinstance(raw_username, str) and raw_username.strip() else None

    full_name = f"{first_name} {last_name}".strip() or username or f"User {user_id}"
    full_name = full_name[:64]

    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            if is_draw_done(conn):
                conn.rollback()
                raise HTTPException(status_code=400, detail="Жеребьёвка уже проведена")

            conn.execute(
                """
                INSERT INTO participants (user_id, full_name, username)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    username = excluded.username
                """,
                (user_id, full_name, username),
            )
            conn.commit()
        except HTTPException:
            raise
        except Exception:
            conn.rollback()
            raise

    return {"ok": True}


@app.post("/api/draw")
async def api_draw(body: ActionPayload, x_telegram_init_data: str | None = Header(default=None)):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)

    if not is_admin_user(user_id):
        raise HTTPException(status_code=403, detail="Запускать жеребьёвку может только организатор")

    with closing(get_db()) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")

            if is_draw_done(conn):
                conn.rollback()
                raise HTTPException(status_code=409, detail="Жеребьёвка уже выполнена")

            users = conn.execute(
                "SELECT user_id FROM participants ORDER BY joined_at ASC, rowid ASC"
            ).fetchall()
            ids = [int(u["user_id"]) for u in users]
            if len(ids) < 2:
                conn.rollback()
                raise HTTPException(status_code=400, detail="Нужно минимум 2 участника")

            round_id = get_round_id(conn)
            required_stars = calc_draw_stars(len(ids))

            if not consume_draw_payment_in_tx(conn, user_id, round_id, required_stars):
                conn.rollback()
                raise HTTPException(
                    status_code=402,
                    detail=f"Не оплачен запуск жеребьёвки ({required_stars} ★)",
                )

            shuffled = ids[:]
            random.shuffle(shuffled)
            pairs = [(shuffled[i], shuffled[(i + 1) % len(shuffled)]) for i in range(len(shuffled))]

            conn.execute("DELETE FROM pairs")
            conn.executemany("INSERT INTO pairs (giver_id, receiver_id) VALUES (?, ?)", pairs)
            updated = conn.execute(
                """
                UPDATE game_meta
                SET value = '1'
                WHERE key = 'draw_done' AND value = '0'
                """
            )
            if updated.rowcount != 1:
                conn.rollback()
                raise HTTPException(status_code=409, detail="Жеребьёвка уже выполнена")

            conn.commit()
        except HTTPException:
            raise
        except Exception:
            conn.rollback()
            raise

    return {"ok": True, "stars_charged": required_stars}


@app.post("/api/secret-message")
async def api_send_secret_message(
    body: SecretMessagePayload, x_telegram_init_data: str | None = Header(default=None)
):
    raw = body.init_data or x_telegram_init_data or ""
    user_id = verify_and_get_user_id(raw)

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
            conn.execute("BEGIN IMMEDIATE")
            if not is_draw_done(conn):
                conn.rollback()
                raise HTTPException(status_code=400, detail="Передача QR-кода доступна после жеребьёвки")

            pair = conn.execute(
                "SELECT receiver_id FROM pairs WHERE giver_id = ?", (user_id,)
            ).fetchone()
            if not pair:
                conn.rollback()
                raise HTTPException(status_code=403, detail="У тебя нет активной пары")
            receiver_id = int(pair["receiver_id"])
            receiver_exists = conn.execute(
                "SELECT 1 FROM participants WHERE user_id = ?", (receiver_id,)
            ).fetchone()
            if not receiver_exists:
                conn.rollback()
                raise HTTPException(status_code=404, detail="Получатель не найден")

            round_id = get_round_id(conn)
            conn.execute(
                """
                INSERT INTO secret_messages (
                    round_id, sender_id, receiver_id, mime_type, file_name, image_blob
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(round_id, sender_id) DO UPDATE SET
                    receiver_id = excluded.receiver_id,
                    mime_type = excluded.mime_type,
                    file_name = excluded.file_name,
                    image_blob = excluded.image_blob,
                    created_at = CURRENT_TIMESTAMP
                """,
                (round_id, user_id, receiver_id, body.mime_type, file_name, image_bytes),
            )
            conn.commit()
        except HTTPException:
            raise
        except Exception:
            conn.rollback()
            raise

    return {"ok": True}


@app.get("/api/secret-message/state")
async def api_secret_message_state(x_telegram_init_data: str | None = Header(default=None)):
    user_id = verify_and_get_user_id(x_telegram_init_data or "")
    with open_db() as conn:
        if not is_draw_done(conn):
            raise HTTPException(status_code=400, detail="Жеребьёвка ещё не проведена")
        round_id = get_round_id(conn)
        participant = conn.execute(
            "SELECT 1 FROM participants WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not participant:
            raise HTTPException(status_code=403, detail="Ты не участвуешь в этом розыгрыше")

        sent = conn.execute(
            "SELECT created_at FROM secret_messages WHERE round_id = ? AND sender_id = ?",
            (round_id, user_id),
        ).fetchone()
        received = conn.execute(
            "SELECT created_at FROM secret_messages WHERE round_id = ? AND receiver_id = ?",
            (round_id, user_id),
        ).fetchone()

    return {
        "sent": sent is not None,
        "received": received is not None,
        "received_at": received["created_at"] if received else None,
    }


@app.get("/api/secret-message/image")
async def api_secret_message_image(x_telegram_init_data: str | None = Header(default=None)):
    user_id = verify_and_get_user_id(x_telegram_init_data or "")
    with open_db() as conn:
        if not is_draw_done(conn):
            raise HTTPException(status_code=400, detail="Жеребьёвка ещё не проведена")
        row = conn.execute(
            """
            SELECT mime_type, image_blob
            FROM secret_messages
            WHERE round_id = ? AND receiver_id = ?
            """,
            (get_round_id(conn), user_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="QR-код пока не получен")
    return Response(
        content=bytes(row["image_blob"]),
        media_type=row["mime_type"],
        headers={"Cache-Control": "private, no-store", "Content-Disposition": "inline"},
    )
