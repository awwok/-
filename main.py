import argparse
import io
import os
import sqlite3
import sys
import time
import uuid
from contextlib import closing, redirect_stdout
from pathlib import Path

import mio


def open_state(bot_id, owner_id):
    data = Path(os.environ.get("DATA_DIR", "/app/data"))
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    mio.DATABASE = data / "mio.sqlite3"
    db = mio.open_database()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS worker (
            slot INTEGER PRIMARY KEY CHECK (slot = 1),
            bot_id INTEGER NOT NULL,
            next_update INTEGER NOT NULL DEFAULT 0,
            last_batch_at INTEGER NOT NULL DEFAULT 0,
            last_poll_at INTEGER NOT NULL DEFAULT 0
        );
    """)
    with mio.locked(db):
        db.execute("INSERT OR IGNORE INTO worker (slot, bot_id) VALUES (1, ?)", (bot_id,))
        db.execute(
            "INSERT OR IGNORE INTO profile VALUES (1, ?, '', X'', 0, 0)",
            (owner_id,),
        )
    if db.execute("SELECT bot_id FROM worker").fetchone()[0] != bot_id:
        db.close()
        raise mio.MioError("Токен принадлежит другому боту. Нужен токен прежнего бота.")
    if db.execute("SELECT owner_id FROM profile").fetchone()[0] != owner_id:
        db.close()
        raise mio.MioError("Telegram ID владельца отличается от сохранённой настройки.")
    return db


def owner_command(message, owner_id):
    chat = message.get("chat", {})
    sender = message.get("from", {})
    return (
        chat.get("type") == "private"
        and chat.get("id") == owner_id
        and sender.get("id") == owner_id
        and message.get("date", 0) > time.time() - 300
    )


def handle_command(db, api, bot, owner_id, message):
    command, _, args = message.get("text", "").partition(" ")
    if command not in ("/start", "/status", "/chats", "/send"):
        return
    result = io.StringIO()
    try:
        with redirect_stdout(result):
            if command == "/start":
                print("Мио готов к работе. Команды /status, /chats и /send @username текст.")
            elif command == "/status":
                show_status(db, api, bot, owner_id)
            elif command == "/chats":
                show_chats(db)
            else:
                recipient, _, body = args.strip().partition(" ")
                if not recipient or not body:
                    raise mio.MioError("Формат команды /send @username текст")
                mio.send(db, api, owner_id, recipient, body, f"tg-{message['message_id']}")
        reply = result.getvalue().strip()
    except mio.MioError as error:
        reply = str(error)
    if len(reply) > 4000:
        reply = reply[:3970] + "\nСписок сокращён."
    api.call("sendMessage", chat_id=owner_id, text=reply)


def poll_once(db, api, bot, owner_id):
    state = db.execute("SELECT * FROM worker").fetchone()
    cursor_is_recent = time.time() - state["last_batch_at"] < 6 * mio.DAY
    offset = state["next_update"] if cursor_is_recent else 0
    batch = mio.updates(api, offset, timeout=10)
    now = int(time.time())
    with mio.locked(db):
        for update in batch:
            mio.remember_update(db, api, owner_id, update)
        if batch:
            db.execute(
                "UPDATE worker SET next_update = ?, last_batch_at = ?",
                (batch[-1]["update_id"] + 1, now),
            )
        db.execute("UPDATE worker SET last_poll_at = ?", (now,))
        db.execute("DELETE FROM chats WHERE last_incoming <= ?", (now - mio.DAY,))
    for update in batch:
        message = update.get("message", {})
        if owner_command(message, owner_id):
            handle_command(db, api, bot, owner_id, message)


def worker_loop(db, api, bot, owner_id):
    print(f"Мио запущен · @{bot['username']}", flush=True)
    while True:
        try:
            poll_once(db, api, bot, owner_id)
        except (mio.TelegramError, sqlite3.OperationalError) as error:
            if isinstance(error, mio.TelegramError) and error.code in (401, 403):
                raise
            print(f"Опрос Telegram · {error}", file=sys.stderr, flush=True)
            time.sleep(10)


def show_status(db, api, bot, owner_id):
    last_poll = db.execute("SELECT last_poll_at FROM worker").fetchone()[0]
    poll = "работает" if time.time() - last_poll < 60 else "нет свежего ответа"
    mode = "включён" if bot.get("can_connect_to_business") else "выключен"
    print(f"@{bot['username']} · опрос Telegram {poll} · Secretary Mode {mode}.")
    connections = db.execute("SELECT id FROM connections").fetchall()
    active = any(mio.active_connection(api, item["id"], owner_id) for item in connections)
    if active:
        print("Telegram подтвердил право отвечать от имени владельца.")
    else:
        print("Добавьте бота в «Автоматизацию чатов» и разрешите отвечать.")


def show_chats(db):
    chats = db.execute("SELECT * FROM chats ORDER BY last_incoming DESC").fetchall()
    available = [chat for chat in chats if mio.is_current(chat)]
    if available:
        mio.print_chats(available)
    else:
        print("Пока нет личных чатов с входящими сообщениями за последние 24 часа.")


def main():
    parser = argparse.ArgumentParser(description="Мио Ассистент на Bothost")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("status", help="проверить процесс, привязку и права")
    commands.add_parser("chats", help="показать недавние личные чаты")
    sender = commands.add_parser("send", help="отправить одно текстовое сообщение")
    sender.add_argument("recipient")
    sender.add_argument("--request-id")
    source = sender.add_mutually_exclusive_group(required=True)
    source.add_argument("--text")
    source.add_argument("--stdin", action="store_true", help="прочитать текст сообщения из stdin")
    args = parser.parse_args()

    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise mio.MioError("Укажите токен Telegram в настройках бота на Bothost.")
    owner_config = Path(__file__).with_name("owner-id.txt")
    owner = os.environ.get("MIO_OWNER_ID")
    if owner is None and owner_config.is_file():
        owner = owner_config.read_text(encoding="utf-8").strip()
    if not owner or not owner.isascii() or not owner.isdecimal() or not 0 < int(owner) < 2**52:
        raise mio.MioError("Укажите числовой Telegram ID владельца в MIO_OWNER_ID.")
    owner_id = int(owner)
    api = mio.Telegram(token)
    bot = api.call("getMe")

    with closing(open_state(bot["id"], owner_id)) as db:
        if args.command is None:
            worker_loop(db, api, bot, owner_id)
        elif args.command == "status":
            show_status(db, api, bot, owner_id)
        elif args.command == "chats":
            show_chats(db)
        else:
            body = sys.stdin.read() if args.stdin else args.text
            mio.send(
                db, api, owner_id, args.recipient.strip(), body,
                args.request_id or uuid.uuid4().hex,
            )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Остановлено.")
    except (mio.MioError, OSError, UnicodeError, sqlite3.Error) as error:
        sys.exit(str(error))
