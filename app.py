#!/usr/bin/env python3
"""Telegram-controlled, owner-only Instagram DM quote-reply helper."""
import os, sqlite3, threading, time
from pathlib import Path
from typing import Optional, Set
import requests
from flask import Flask, jsonify
from instagrapi import Client

app = Flask(__name__)
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_ADMIN_ID = os.getenv("TG_ADMIN_ID", "").strip()
IG_SESSION_ID = os.getenv("IG_SESSION_ID", "").strip()
IG_OWNER_ID_ENV = os.getenv("IG_OWNER_ID", "").strip()
IG_OWNER_USERNAME_ENV = os.getenv("IG_OWNER_USERNAME", "").strip().lstrip("@").lower()
POLL_SECONDS = max(3.0, float(os.getenv("IG_POLL_SEC", "5")))
THREADS_AMOUNT = max(1, min(30, int(os.getenv("IG_THREADS_AMOUNT", "10"))))
SEND_INTERVAL_SECONDS = max(30, int(os.getenv("SEND_INTERVAL_SECONDS", "30")))
DB_PATH = os.getenv("BOT_DB_PATH", "").strip() or "/tmp/bot_queue.sqlite3"

LOCK = threading.RLock()
CLIENT: Optional[Client] = None
BOT_ID = BOT_USERNAME = OWNER_ID = OWNER_USERNAME = ""
STATUS = "logged_out"
STARTED = False
OFFSET = None
BOOT = time.monotonic()
HANDLED: Set[str] = set()
TG_WIZARD = {}
PANEL_MESSAGE_IDS = {}
RUNTIME_SESSION_ID = IG_SESSION_ID
RUNTIME_OWNER_ID = IG_OWNER_ID_ENV
RUNTIME_OWNER_USERNAME = IG_OWNER_USERNAME_ENV
QUEUE_LOCK = threading.RLock()
QUEUE_PAUSED = False
NEXT_SEND_AT = 0.0


from contextlib import contextmanager


@contextmanager
def db():
    """Open a SQLite connection and always commit/close it safely."""
    path = Path(DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    global QUEUE_PAUSED
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS send_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id TEXT NOT NULL,
            original_message_id TEXT NOT NULL,
            reply_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            created_at REAL NOT NULL,
            error TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS bot_state (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        )""")
        conn.execute("INSERT OR IGNORE INTO bot_state(key,value) VALUES('queue_paused','0')")
        row = conn.execute("SELECT value FROM bot_state WHERE key='queue_paused'").fetchone()
        QUEUE_PAUSED = bool(row and row["value"] == "1")


def set_queue_paused(value):
    global QUEUE_PAUSED
    with QUEUE_LOCK, db() as conn:
        QUEUE_PAUSED = bool(value)
        conn.execute(
            "INSERT INTO bot_state(key,value) VALUES('queue_paused',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("1" if value else "0",)
        )


def enqueue_quote(thread_id, message_id, reply_text):
    with QUEUE_LOCK, db() as conn:
        cur = conn.execute(
            "INSERT INTO send_queue(thread_id,original_message_id,reply_text,created_at) "
            "VALUES(?,?,?,?)",
            (str(thread_id), str(message_id), reply_text, time.time())
        )
        return cur.lastrowid


def queue_counts():
    with db() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM send_queue GROUP BY status"
        ).fetchall()
    return {r["status"]: r["n"] for r in rows}


def mark_queue_item(item_id, status, error=None):
    with QUEUE_LOCK, db() as conn:
        conn.execute(
            "UPDATE send_queue SET status=?, error=? WHERE id=?",
            (status, (str(error)[:500] if error else None), item_id)
        )


def throttle_error(exc):
    message = str(exc).lower()
    return any(code in message for code in (
        "429", "feedback_required", "rate limit", "please wait",
        "challenge_required", "checkpoint"
    ))


def tg(method, payload):
    if not TG_BOT_TOKEN:
        return {}
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}",
                          json=payload, timeout=20)
        data = r.json()
        return data if r.ok and data.get("ok") else {}
    except Exception:
        return {}


def tg_send(chat_id, text):
    tg("sendMessage", {"chat_id": chat_id, "text": text})


def authorized_tg(chat_id):
    return bool(TG_ADMIN_ID) and str(chat_id) == TG_ADMIN_ID


def resolve_owner(client):
    if RUNTIME_OWNER_ID.isdigit():
        owner_id = RUNTIME_OWNER_ID
        try:
            info = client.user_info(int(owner_id))
            username = (getattr(info, "username", "") or "").lower()
        except Exception:
            username = RUNTIME_OWNER_USERNAME
        return owner_id, username
    if RUNTIME_OWNER_USERNAME:
        info = client.user_info_by_username(RUNTIME_OWNER_USERNAME)
        owner_id = str(getattr(info, "pk", "") or "")
        if owner_id.isdigit():
            return owner_id, (getattr(info, "username", "") or RUNTIME_OWNER_USERNAME).lower()
    raise ValueError("Set a valid IG_OWNER_ID or IG_OWNER_USERNAME in Render.")


def login():
    global CLIENT, BOT_ID, BOT_USERNAME, OWNER_ID, OWNER_USERNAME, STATUS
    if not RUNTIME_SESSION_ID:
        return False, "Session ID missing. Use Set Session ID."
    if not RUNTIME_OWNER_ID and not RUNTIME_OWNER_USERNAME:
        return False, "Owner ID missing. Use Set Owner ID."
    try:
        cl = Client()
        cl.login_by_sessionid(RUNTIME_SESSION_ID)
        bot_id = str(cl.user_id or "")
        try:
            me = cl.user_info(int(bot_id))
            bot_username = (getattr(me, "username", "") or "").lower()
        except Exception:
            bot_username = ""
        owner_id, owner_username = resolve_owner(cl)
        with LOCK:
            CLIENT, BOT_ID, BOT_USERNAME = cl, bot_id, bot_username
            OWNER_ID, OWNER_USERNAME = owner_id, owner_username
            STATUS = "logged_in"
        return True, f"Logged in as @{bot_username or bot_id}. Owner: @{owner_username or owner_id}"
    except Exception as e:
        with LOCK:
            CLIENT = None
            STATUS = f"login_failed:{type(e).__name__}"
        raw = str(e)
        low = raw.lower()
        if "exceeded 30 redirects" in low or "too many redirects" in low:
            detail = (
                "Instagram redirected the private API login repeatedly. "
                "A browser sessionid may not be accepted by the mobile API, "
                "or Instagram may be requiring a checkpoint / app-version update. "
                "This is not fixed by increasing the redirect limit. "
                "Verify the account can log in normally in Instagram, complete any "
                "security prompt there, then use a fresh supported session. "
                "Do not share your session cookie."
            )
        elif any(term in low for term in ("challenge_required", "checkpoint", "challenge")):
            detail = (
                "Instagram requires an account security check. Open Instagram "
                "directly, complete the requested verification, and retry only "
                "after the account is cleared."
            )
        elif any(term in low for term in ("login_required", "invalid session", "sessionid")):
            detail = (
                "Instagram rejected the supplied session. It may be expired, "
                "revoked, or incompatible with the private API."
            )
        else:
            detail = raw[:700]
        return False, f"{type(e).__name__}: {detail}"


def logout():
    global CLIENT, BOT_ID, BOT_USERNAME, OWNER_ID, OWNER_USERNAME, STATUS
    with LOCK:
        CLIENT = None
        BOT_ID = BOT_USERNAME = OWNER_ID = OWNER_USERNAME = ""
        STATUS = "logged_out"
        HANDLED.clear()


def status_text():
    with LOCK:
        return (f"Instagram: @{BOT_USERNAME or 'not_logged_in'}\n"
                f"Owner: @{OWNER_USERNAME or OWNER_ID or 'not_set'}\n"
                f"State: {STATUS}\n"
                f"Uptime: {int(time.monotonic()-BOOT)}s\n"
                f"Queue paused: {QUEUE_PAUSED}\n"
                f"Queue: {queue_counts()}\n"
                f"Minimum send interval: {SEND_INTERVAL_SECONDS}s\n"
                "Mode: owner-authorized queued quote replies")


def quoted_reply(cl, thread_id, message_id, text):
    # Current instagrapi API expects the full DirectMessage object, not an ID kwarg.
    original = cl.direct_message(int(thread_id), int(message_id), amount=100)
    sent = cl.direct_send(text, thread_ids=[int(thread_id)],
                          reply_to_message=original)
    return str(getattr(sent, "id", "") or "sent")


def handle_ig_command(cl, thread_id, msg):
    text = (getattr(msg, "text", None) or "").strip()
    if not text.startswith("!") or not getattr(msg, "id", None):
        return
    with LOCK:
        owner_id = OWNER_ID
    if not owner_id or str(getattr(msg, "user_id", "")) != owner_id:
        return

    mid = str(msg.id)
    with LOCK:
        if mid in HANDLED:
            return
        HANDLED.add(mid)
        if len(HANDLED) > 5000:
            HANDLED.clear()
            HANDLED.add(mid)

    parts = text.split(maxsplit=2)
    cmd = parts[0].lower()
    try:
        if cmd == "!ping":
            cl.direct_send(f"{int((time.monotonic()-BOOT)*1000)}ms",
                           thread_ids=[int(thread_id)])
        elif cmd == "!help":
            cl.direct_send("Commands:\n!ping\n!quote <message_id> <reply text>\n!help",
                           thread_ids=[int(thread_id)])
        elif cmd == "!quote":
            if len(parts) != 3 or not parts[1].isdigit() or not parts[2].strip():
                cl.direct_send("Usage: !quote <message_id> <reply text>",
                               thread_ids=[int(thread_id)])
                return
            job_id = enqueue_quote(thread_id, parts[1], parts[2].strip())
            cl.direct_send(f"Quote reply queued (job #{job_id}).",
                           thread_ids=[int(thread_id)])
    except Exception as e:
        print(f"[IG_COMMAND_ERROR] {type(e).__name__}: {e}")
        # No automatic retry: a timed-out POST may already have been delivered.



def queue_worker():
    """Send queued owner-requested quote replies sequentially; pause on throttling."""
    global NEXT_SEND_AT
    while True:
        if QUEUE_PAUSED:
            time.sleep(2)
            continue

        now = time.time()
        if now < NEXT_SEND_AT:
            time.sleep(min(2, NEXT_SEND_AT - now))
            continue

        with LOCK:
            cl = CLIENT
        if cl is None:
            time.sleep(2)
            continue

        try:
            with QUEUE_LOCK, db() as conn:
                item = conn.execute(
                    "SELECT id, thread_id, original_message_id, reply_text "
                    "FROM send_queue WHERE status='queued' ORDER BY id LIMIT 1"
                ).fetchone()

            if item is None:
                time.sleep(2)
                continue

            # Reserve the next slot before making the network request.
            NEXT_SEND_AT = time.time() + SEND_INTERVAL_SECONDS
            try:
                quoted_reply(
                    cl,
                    item["thread_id"],
                    item["original_message_id"],
                    item["reply_text"],
                )
                mark_queue_item(item["id"], "sent")
                print(f"[QUEUE] Job {item['id']} sent.")
            except Exception as exc:
                mark_queue_item(item["id"], "failed", exc)
                print(f"[QUEUE_ERROR] Job {item['id']}: {type(exc).__name__}: {exc}")
                if throttle_error(exc):
                    set_queue_paused(True)
                    print("[QUEUE] Paused after Instagram rate-limit/security response.")
        except Exception as exc:
            print(f"[QUEUE_WORKER_ERROR] {type(exc).__name__}: {exc}")
            time.sleep(5)


def instagram_loop():
    global STATUS
    while True:
        with LOCK:
            cl = CLIENT
        if cl is None:
            time.sleep(2)
            continue
        try:
            for thread in cl.direct_threads(amount=THREADS_AMOUNT):
                tid = str(getattr(thread, "id", "") or "")
                if not tid:
                    continue
                messages = list(reversed(getattr(thread, "messages", None) or []))
                for msg in messages[-10:]:
                    handle_ig_command(cl, tid, msg)
        except Exception as e:
            print(f"[IG_POLL_ERROR] {type(e).__name__}: {e}")
            err = str(e).lower()
            if any(x in err for x in ("429", "feedback_required", "challenge",
                                      "checkpoint", "login_required")):
                with LOCK:
                    STATUS = f"paused:{type(e).__name__}"
                time.sleep(60)
            else:
                time.sleep(10)
        time.sleep(POLL_SECONDS)


def main_keyboard():
    return {"inline_keyboard": [
        [{"text":"🔑 Set Session ID","callback_data":"cfg_session"},
         {"text":"👤 Set Owner ID","callback_data":"cfg_owner"}],
        [{"text":"▶️ Start Bot","callback_data":"bot_start"},
         {"text":"📊 Status","callback_data":"bot_status"}],
        [{"text":"⏸ Pause Queue","callback_data":"bot_pause"},
         {"text":"▶️ Resume Queue","callback_data":"bot_resume"}],
        [{"text":"🚪 Logout","callback_data":"bot_logout"}]
    ]}


def show_panel(chat_id, text="Instagram Bot Control Panel"):
    """Keep one editable control panel per chat instead of sending duplicates."""
    key = str(chat_id)
    message_id = PANEL_MESSAGE_IDS.get(key)
    if message_id:
        edited = tg("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "reply_markup": main_keyboard()
        })
        if edited:
            return
    result = tg("sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "reply_markup": main_keyboard()
    })
    message = result.get("result") or {}
    if message.get("message_id"):
        PANEL_MESSAGE_IDS[key] = message["message_id"]


def tg_delete_message(chat_id, message_id):
    """Best-effort deletion of a credential message from the private bot chat."""
    if message_id:
        tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def handle_tg_text(chat_id, text, message_id=None):
    global RUNTIME_SESSION_ID, RUNTIME_OWNER_ID, RUNTIME_OWNER_USERNAME
    if not authorized_tg(chat_id):
        return
    stage=TG_WIZARD.get(str(chat_id))
    if stage=="session":
        RUNTIME_SESSION_ID=text.strip()
        TG_WIZARD.pop(str(chat_id),None)
        # Delete the message containing the session cookie immediately (best effort).
        tg_delete_message(chat_id, message_id)
        show_panel(chat_id,"✅ Session ID stored in memory; your message was deleted if Telegram permitted it. Now set Owner ID.")
    elif stage=="owner":
        owner=text.strip().lstrip("@")
        if owner.isdigit():
            RUNTIME_OWNER_ID, RUNTIME_OWNER_USERNAME=owner,""
        else:
            RUNTIME_OWNER_ID, RUNTIME_OWNER_USERNAME="",owner.lower()
        TG_WIZARD.pop(str(chat_id),None)
        # Delete the message containing the owner identifier too.
        tg_delete_message(chat_id, message_id)
        show_panel(chat_id,"✅ Owner ID stored in memory; your message was deleted if Telegram permitted it. Press Start Bot.")
    else:
        show_panel(chat_id)


def handle_tg_callback(callback_id, chat_id, data):
    if not authorized_tg(chat_id):
        tg("answerCallbackQuery", {"callback_query_id":callback_id,"text":"Unauthorized"})
        return
    key=str(chat_id)
    if data=="cfg_session":
        TG_WIZARD[key]="session"
        tg("answerCallbackQuery", {"callback_query_id":callback_id})
        tg("sendMessage", {"chat_id":chat_id,
            "text":"🔑 Send your Instagram Session ID in your next private message. It will not be echoed."})
    elif data=="cfg_owner":
        TG_WIZARD[key]="owner"
        tg("answerCallbackQuery", {"callback_query_id":callback_id})
        tg("sendMessage", {"chat_id":chat_id,
            "text":"👤 Send numeric Instagram Owner ID or username separately."})
    elif data=="bot_start":
        tg("answerCallbackQuery", {"callback_query_id":callback_id,"text":"Connecting…"})
        ok,result=login()
        show_panel(chat_id,("✅ " if ok else "❌ ")+result)
    elif data=="bot_status":
        tg("answerCallbackQuery", {"callback_query_id":callback_id})
        show_panel(chat_id,status_text())
    elif data=="bot_pause":
        set_queue_paused(True)
        tg("answerCallbackQuery", {"callback_query_id":callback_id,"text":"Paused"})
        show_panel(chat_id,"⏸ Queue paused.")
    elif data=="bot_resume":
        set_queue_paused(False)
        tg("answerCallbackQuery", {"callback_query_id":callback_id,"text":"Resumed"})
        show_panel(chat_id,"▶️ Queue resumed. Check Instagram restrictions first.")
    elif data=="bot_logout":
        logout()
        tg("answerCallbackQuery", {"callback_query_id":callback_id,"text":"Logged out"})
        show_panel(chat_id,"🚪 Session cleared from memory.")


def telegram_loop():
    global OFFSET
    if not TG_BOT_TOKEN:
        print("[TG] TG_BOT_TOKEN missing; Telegram control disabled.")
        return
    while True:
        try:
            params={"timeout":25}
            if OFFSET is not None: params["offset"]=OFFSET
            r=requests.get(f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates",
                           params=params,timeout=35)
            data=r.json() if r.ok else {}
            for upd in data.get("result",[]):
                OFFSET=int(upd["update_id"])+1
                msg=upd.get("message") or {}
                chat_id=(msg.get("chat") or {}).get("id")
                text=(msg.get("text") or "").strip()
                if chat_id is not None and text:
                    if text=="/start":
                        if authorized_tg(chat_id): show_panel(str(chat_id))
                    else:
                        handle_tg_text(str(chat_id), text, msg.get("message_id"))
                cb=upd.get("callback_query") or {}
                cbid=cb.get("id")
                cbdata=cb.get("data") or ""
                cbchat=((cb.get("message") or {}).get("chat") or {}).get("id")
                if cbid and cbchat is not None:
                    handle_tg_callback(str(cbid),str(cbchat),str(cbdata))
        except Exception as e:
            print(f"[TG_POLL_ERROR] {type(e).__name__}: {e}")
            time.sleep(5)


def start_workers():
    global STARTED
    with LOCK:
        if STARTED:
            return
        STARTED = True
    threading.Thread(target=telegram_loop, daemon=True, name="telegram").start()
    threading.Thread(target=instagram_loop, daemon=True, name="instagram").start()
    threading.Thread(target=queue_worker, daemon=True, name="send-queue").start()


@app.get("/health")
def health():
    with LOCK:
        return jsonify(ok=True, instagram_state=STATUS,
                       instagram_username=BOT_USERNAME or None,
                       owner=OWNER_USERNAME or OWNER_ID or None,
                       uptime_seconds=int(time.monotonic()-BOOT))


try:
    init_db()
except (PermissionError, OSError) as db_error:
    fallback_path = "/tmp/bot_queue.sqlite3"
    print(
        f"[DB] Cannot use {DB_PATH!r}: {db_error}. "
        f"Falling back to {fallback_path!r}; data there is temporary."
    )
    DB_PATH = fallback_path
    init_db()

start_workers()
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")),
            use_reloader=False)
