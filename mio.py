import argparse
import ctypes
import getpass
import json
import re
import secrets
import sqlite3
import sys
import time
import uuid
from contextlib import closing, contextmanager
from ctypes import wintypes
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


DATABASE = Path(__file__).with_name("mio.sqlite3")
DAY = 24 * 60 * 60
START_LIMIT = 5 * 60
ALLOWED_UPDATES = ["message", "business_connection", "business_message"]


class MioError(Exception):
    pass


class TelegramError(MioError):
    def __init__(self, method, code, description):
        self.code = code
        super().__init__(f"Telegram / {method} ({code}) — {description}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Telegram:
    def __init__(self, token):
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise MioError("Вставьте токен, который выдал @BotFather.")
        self.token = token
        self.opener = build_opener(NoRedirect())

    def call(self, method, **params):
        request = Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                body = response.read()
        except HTTPError as error:
            with error:
                body = error.read()
            status = error.code
        except (URLError, OSError) as error:
            raise TelegramError(method, 0, "Нет подтверждённого ответа от Telegram.") from error
        else:
            status = 200

        try:
            result = json.loads(body)
        except (ValueError, UnicodeError) as error:
            raise TelegramError(method, 0, "Telegram вернул неожиданный ответ.") from error
        if isinstance(result, dict):
            if status == 200 and result.get("ok") is True and "result" in result:
                return result["result"]
            detail = str(result.get("description", "Сбой Telegram API."))
            raise TelegramError(method, result.get("error_code", status), detail.replace(self.token, "[токен]"))
        raise TelegramError(method, 0, "Telegram вернул неожиданный ответ.")


class DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def windows_secret(value, *, decrypt=False):
    """Protect the token for the current Windows user with DPAPI."""
    if sys.platform != "win32":
        raise MioError("Для хранения токена требуется Windows.")
    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source = DataBlob(len(value), buffer)
    target = DataBlob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    operation.argtypes = [
        ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
    ]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise MioError("Windows не смогла обработать токен. Проверьте учётную запись Windows.")
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        if decrypt:
            ctypes.memset(target.data, 0, target.size)
        free(target.data)


def open_database():
    db = sqlite3.connect(DATABASE, timeout=25)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS profile (
            slot INTEGER PRIMARY KEY CHECK (slot = 1),
            owner_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            protected_token BLOB NOT NULL,
            next_update INTEGER NOT NULL,
            last_batch_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS connections (id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY,
            connection_id TEXT NOT NULL,
            username TEXT NOT NULL,
            name TEXT NOT NULL,
            last_incoming INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY,
            chat_id INTEGER NOT NULL,
            state TEXT NOT NULL,
            message_id INTEGER
        );
    """)
    return db


@contextmanager
def locked(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def updates(api, offset, timeout=0):
    return api.call(
        "getUpdates", offset=offset, allowed_updates=ALLOWED_UPDATES,
        timeout=timeout, limit=100,
    )


def setup(db):
    if db.execute("SELECT 1 FROM profile").fetchone():
        raise MioError("Мио уже привязан. Проверьте состояние командой status.")
    if not sys.stdin.isatty():
        raise MioError("Запустите setup в обычном окне PowerShell, чтобы скрыть ввод токена.")
    token = getpass.getpass("Токен нового бота от @BotFather: ").strip()
    api = Telegram(token)
    bot = api.call("getMe")
    if not bot.get("can_connect_to_business"):
        raise MioError("Включите Secretary Mode для бота в @BotFather и повторите setup.")
    username = bot["username"]
    protected_token = windows_secret(token.encode("ascii"))
    code = secrets.token_urlsafe(18)
    print(f"Откройте https://t.me/{username}?start={code} и нажмите «Запустить».", flush=True)
    print("Код действует 5 минут. Откройте ссылку со своего аккаунта Telegram.", flush=True)
    deadline = time.monotonic() + START_LIMIT
    offset = 0
    while time.monotonic() < deadline:
        with locked(db):
            if db.execute("SELECT 1 FROM profile").fetchone():
                raise MioError("Мио уже привязан.")
            for update in updates(api, offset, timeout=5):
                offset = update["update_id"] + 1
                message = update.get("message", {})
                chat = message.get("chat", {})
                sender = message.get("from", {})
                if (
                    chat.get("type") == "private"
                    and sender.get("id") == chat["id"]
                    and message.get("text") == f"/start {code}"
                    and time.monotonic() < deadline
                ):
                    db.execute(
                        "INSERT INTO profile VALUES (1, ?, ?, ?, ?, ?)",
                        (sender["id"], username, protected_token, offset, int(time.time())),
                    )
                    print(f"@{username} привязан. Теперь добавьте его в Telegram → Настройки → Автоматизация чатов.")
                    return
    raise MioError("Код истёк. Запустите setup ещё раз.")


def remember_update(db, api, owner_id, update):
    connection = update.get("business_connection")
    if connection:
        if connection["user"]["id"] == owner_id:
            if connection["is_enabled"]:
                db.execute("INSERT OR IGNORE INTO connections VALUES (?)", (connection["id"],))
            else:
                db.execute("DELETE FROM connections WHERE id = ?", (connection["id"],))
                db.execute("DELETE FROM chats WHERE connection_id = ?", (connection["id"],))
        return

    message = update.get("business_message", {})
    chat = message.get("chat", {})
    if (
        chat.get("type") != "private" or chat["id"] == owner_id
        or message.get("from", {}).get("id") != chat["id"]
        or message.get("sender_business_bot")
        or message["date"] <= time.time() - DAY
    ):
        return

    connection_id = message["business_connection_id"]
    if not db.execute("SELECT 1 FROM connections WHERE id = ?", (connection_id,)).fetchone():
        try:
            connection = api.call("getBusinessConnection", business_connection_id=connection_id)
        except TelegramError as error:
            if error.code in (400, 403, 404):
                return
            raise
        if connection["user"]["id"] != owner_id or not connection["is_enabled"]:
            return
        db.execute("INSERT INTO connections VALUES (?)", (connection_id,))

    name = " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
    db.execute("""
        INSERT INTO chats VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            connection_id = excluded.connection_id,
            username = excluded.username,
            name = excluded.name,
            last_incoming = excluded.last_incoming
        WHERE excluded.last_incoming >= chats.last_incoming
    """, (chat["id"], connection_id, chat.get("username", ""), name, message["date"]))


def sync(db, api, owner_id):
    while True:
        with locked(db):
            cursor = db.execute("SELECT next_update, last_batch_at FROM profile").fetchone()
            now = int(time.time())
            # Telegram may restart update IDs at a random value after a week of inactivity.
            offset = cursor["next_update"] if now - cursor["last_batch_at"] < 6 * DAY else 0
            batch = updates(api, offset)
            for update in batch:
                remember_update(db, api, owner_id, update)
            db.execute("DELETE FROM chats WHERE last_incoming <= ?", (time.time() - DAY,))
            if not batch:
                return
            db.execute(
                "UPDATE profile SET next_update = ?, last_batch_at = ?",
                (batch[-1]["update_id"] + 1, now),
            )


def active_connection(api, connection_id, owner_id):
    try:
        connection = api.call("getBusinessConnection", business_connection_id=connection_id)
    except TelegramError as error:
        if error.code in (400, 403, 404):
            return False
        raise
    return (
        connection["user"]["id"] == owner_id
        and connection["is_enabled"]
        and connection.get("rights", {}).get("can_reply") is True
    )


def is_current(chat):
    return chat["last_incoming"] > time.time() - DAY


def print_chats(chats):
    for chat in chats:
        username = f"@{chat['username']}" if chat["username"] else ""
        print(f"{chat['id']}  {username}  {chat['name']}".rstrip())


def find_recipient(chats, recipient):
    if not recipient or recipient == "@":
        raise MioError("Укажите имя, @username или числовой ID получателя.")
    if recipient.isascii() and recipient.isdecimal():
        matches = [chat for chat in chats if str(chat["id"]) == recipient]
    elif recipient.startswith("@"):
        matches = [chat for chat in chats if chat["username"].casefold() == recipient[1:].casefold()]
    else:
        matches = [chat for chat in chats if chat["name"].casefold() == recipient.casefold()]
    if not matches:
        raise MioError("Чат не найден. Проверьте chats и дождитесь нового входящего сообщения в этом личном чате.")
    if len(matches) > 1:
        print_chats(matches)
        raise MioError("Найдено несколько чатов. Укажите числовой ID из списка.")
    return matches[0]


def sent_before(db, request_id):
    delivery = db.execute("SELECT * FROM deliveries WHERE id = ?", (request_id,)).fetchone()
    if not delivery:
        return False
    if delivery["state"] == "sent":
        print(f"Уже отправлено · чат {delivery['chat_id']} · сообщение {delivery['message_id']}.")
        return True
    raise MioError(f"Исход запроса {request_id} не подтверждён. Проверьте переписку в Telegram перед повтором.")


def send(db, api, owner_id, recipient, body, request_id):
    if not body.strip() or len(body) > 4096:
        raise MioError("Сообщение должно содержать от 1 до 4096 символов.")
    with locked(db):
        if sent_before(db, request_id):
            return
        chats = db.execute("SELECT * FROM chats").fetchall()
        chat = find_recipient([chat for chat in chats if is_current(chat)], recipient)
        if not active_connection(api, chat["connection_id"], owner_id):
            raise MioError("Проверьте подключение Мио и разрешение отвечать в личных чатах.")
        if not is_current(chat):
            raise MioError("С последнего входящего сообщения прошло 24 часа.")
        db.execute("INSERT INTO deliveries VALUES (?, ?, 'pending', NULL)", (request_id, chat["id"]))

    print(f"Запрос {request_id}", flush=True)
    try:
        message = api.call(
            "sendMessage", business_connection_id=chat["connection_id"], chat_id=chat["id"],
            text=body, link_preview_options={"is_disabled": True},
        )
    except TelegramError as error:
        if isinstance(error.code, int) and 400 <= error.code < 500:
            with db:
                db.execute("DELETE FROM deliveries WHERE id = ?", (request_id,))
            raise
        raise MioError(f"{error}. Проверьте переписку в Telegram перед повтором запроса {request_id}.") from error

    message_id = message["message_id"]
    with db:
        db.execute("UPDATE deliveries SET state = 'sent', message_id = ? WHERE id = ?", (message_id, request_id))
    print(f"Отправлено · чат {chat['id']} · сообщение {message_id}.")


def main():
    parser = argparse.ArgumentParser(description="Мио Ассистент для Telegram")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="привязать Telegram-аккаунт")
    commands.add_parser("status", help="проверить подключение и право отправки")
    commands.add_parser("chats", help="показать недавние личные чаты")
    sender = commands.add_parser("send", help="отправить одно текстовое сообщение")
    sender.add_argument("recipient", metavar="ПОЛУЧАТЕЛЬ")
    sender.add_argument("--request-id", help="повторяйте тот же ID при проверке той же отправки")
    source = sender.add_mutually_exclusive_group(required=True)
    source.add_argument("--text")
    source.add_argument("--file", type=Path, help="загрузить текст сообщения из файла UTF-8")
    args = parser.parse_args()

    with closing(open_database()) as db:
        if args.command == "setup":
            setup(db)
            return
        profile = db.execute("SELECT * FROM profile").fetchone()
        if not profile:
            raise MioError("Мио ещё не привязан. Запустите python -B mio.py setup в PowerShell.")
        if args.command == "send" and args.request_id and sent_before(db, args.request_id):
            return
        api = Telegram(windows_secret(profile["protected_token"], decrypt=True).decode("ascii"))
        owner_id = profile["owner_id"]
        sync(db, api, owner_id)
        if args.command == "status":
            connections = db.execute("SELECT id FROM connections").fetchall()
            active = any(active_connection(api, item["id"], owner_id) for item in connections)
            state = "может отвечать в подключённых чатах" if active else "проверьте подключение и право отвечать в Telegram"
            print(f"@{profile['username']} · {state}.")
        elif args.command == "chats":
            chats = db.execute("SELECT * FROM chats ORDER BY last_incoming DESC").fetchall()
            chats = [chat for chat in chats if is_current(chat)]
            if chats:
                print_chats(chats)
            else:
                print("Пока нет личных чатов с входящими сообщениями за последние 24 часа.")
        else:
            body = args.file.read_text(encoding="utf-8-sig") if args.file is not None else args.text
            send(db, api, owner_id, args.recipient.strip(), body, args.request_id or uuid.uuid4().hex)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("Остановлено.")
    except (MioError, OSError, UnicodeError, sqlite3.Error) as error:
        sys.exit(str(error))
