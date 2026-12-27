import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import requests
from flask import Flask, jsonify
from instagrapi import Client

app = Flask(__name__)

TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_ADMIN_ID = os.getenv("TG_ADMIN_ID", "").strip()
DEFAULT_POLL_SEC = float(os.getenv("IG_POLL_SEC", "1.5"))
DEFAULT_THREADS_AMOUNT = int(os.getenv("IG_THREADS_AMOUNT", "20"))
DEFAULT_BACKLOG_LIMIT = int(os.getenv("IG_BACKLOG_LIMIT", "100"))
NON_ADMIN_REPLY = "stfu bitch \U0001f595\U0001f3fb"


class UniqueMsDelay:
    """Har message ke liye pichhle se alag millisecond delay."""

    def __init__(self, min_ms: int = 2200, max_ms: int = 14500):
        self.min_ms = min_ms
        self.max_ms = max_ms
        self.last_ms: Optional[int] = None

    def next_sleep(self) -> float:
        ms = random.randint(self.min_ms, self.max_ms)
        if ms == self.last_ms:
            ms = self.max_ms if ms < self.max_ms else self.min_ms
        self.last_ms = ms
        return ms / 1000.0


@dataclass
class LoopJob:
    thread_id: str
    target_username: str
    texts: List[str]
    running: bool = True
    cursor_idx: int = 0
    seen_msg_ids: List[str] = field(default_factory=list)
    backlog_done: bool = False
    rate_streak: int = 0

    def mark_seen(self, mid: str) -> None:
        if mid not in self.seen_msg_ids:
            self.seen_msg_ids.append(mid)
            if len(self.seen_msg_ids) > 5000:
                del self.seen_msg_ids[:-2500]


@dataclass
class WizardState:
    step: str = "idle"  # "idle" | "await_session" | "await_owner"
    session_id: Optional[str] = None


STATE_LOCK = threading.Lock()
WIZARDS: Dict[str, WizardState] = {}
JOBS: Dict[str, LoopJob] = {}
IG_CLIENT: Optional[Client] = None
IG_OWNER_USERNAME: str = ""
IG_OWNER_USER_ID: str = ""
IG_USER_ID: str = ""
IG_USERNAME: str = ""
IG_STATUS: str = "logged_out"
TG_OFFSET: Optional[int] = None
USER_CACHE: Dict[str, str] = {}
BOOT_TIME = time.monotonic()


def tg_api(method: str, payload: dict) -> dict:
    if not TG_BOT_TOKEN:
        return {}
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}",
            json=payload,
            timeout=20,
        )
        return r.json() if r.ok else {}
    except Exception as e:
        print(f"[TG_ERR] {method}: {e}")
        return {}


def tg_send(chat_id: str, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    data = tg_api("sendMessage", payload)
    res = data.get("result") or {}
    return res.get("message_id")


def start_keyboard() -> dict:
    return {
        "keyboard": [[{"text": "/start"}]],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def control_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "Status", "callback_data": "status_bot"},
                {"text": "Stop", "callback_data": "stop_bot"},
            ]
        ]
    }


def is_tg_authorized(chat_id: str) -> bool:
    return (not TG_ADMIN_ID) or (str(chat_id) == str(TG_ADMIN_ID))


def resolve_ig_username(cl: Client, user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        return ""
    with STATE_LOCK:
        cached = USER_CACHE.get(uid)
    if cached is not None:
        return cached
    uname = ""
    try:
        if uid.isdigit():
            uinfo = cl.user_info(int(uid))
            uname = (getattr(uinfo, "username", "") or "").strip().lstrip("@").lower()
    except Exception:
        pass
    with STATE_LOCK:
        if len(USER_CACHE) > 2000:
            USER_CACHE.clear()
        USER_CACHE[uid] = uname
    return uname


def is_ig_owner(user_id: str, username: str) -> bool:
    uid = str(user_id or "").strip()
    uname = (username or "").strip().lstrip("@").lower()
    with STATE_LOCK:
        owner_user = IG_OWNER_USERNAME.strip().lstrip("@").lower()
        owner_id = IG_OWNER_USER_ID.strip()
        bot_uid = IG_USER_ID.strip()
        bot_user = IG_USERNAME.strip().lstrip("@").lower()

    if bot_uid and uid == bot_uid:
        return True
    if bot_user and uname == bot_user:
        return True
    if owner_id and uid == owner_id:
        return True
    if owner_user and uname == owner_user:
        return True
    if not owner_id and not owner_user:
        return True
    return False


def login_instagram(session_id: str, owner_input: str) -> Tuple[bool, str]:
    global IG_CLIENT, IG_OWNER_USERNAME, IG_OWNER_USER_ID, IG_USER_ID, IG_USERNAME, IG_STATUS
    try:
        cl = Client()
        cl.login_by_sessionid(session_id.strip())
        uid = str(cl.user_id or "").strip()
        bot_username = ""
        try:
            if uid.isdigit():
                uinfo = cl.user_info(int(uid))
                bot_username = (getattr(uinfo, "username", "") or "").strip().lstrip("@").lower()
        except Exception:
            pass

        raw_owner = (owner_input or "").strip().lstrip("@")
        owner_id = raw_owner if raw_owner.isdigit() else ""
        owner_username = "" if raw_owner.isdigit() else raw_owner.lower()

        if owner_id and not owner_username:
            owner_username = resolve_ig_username(cl, owner_id)
        elif owner_username and not owner_id:
            try:
                owner_id = str(getattr(cl.user_info_by_username(owner_username), "pk", "") or "").strip()
            except Exception:
                owner_id = ""

        if not owner_id:
            owner_id = uid
        if not owner_username:
            owner_username = bot_username

        session_label = bot_username or uid or "unknown"
        owner_label = owner_username or raw_owner or session_label

        with STATE_LOCK:
            IG_CLIENT = cl
            IG_USER_ID = uid
            IG_USERNAME = bot_username
            IG_OWNER_USERNAME = owner_username
            IG_OWNER_USER_ID = owner_id
            USER_CACHE.clear()
            if uid:
                USER_CACHE[uid] = bot_username
            if owner_id:
                USER_CACHE[owner_id] = owner_username
            IG_STATUS = f"logged_in:{session_label}"
        return True, f"id: @{session_label}\nowner: @{owner_label}"
    except Exception as e:
        with STATE_LOCK:
            IG_STATUS = f"login_failed:{type(e).__name__}"
        return False, f"Login failed: {type(e).__name__}: {e}"


def send_plain(cl: Client, thread_id: str, text: str):
    return cl.direct_send(text, thread_ids=[int(thread_id)])


def send_quoted_reply(cl: Client, thread_id: str, text: str, reply_to_id: Optional[str]):
    tid = int(thread_id)
    res = None
    last_err: Optional[Exception] = None

    if reply_to_id:
        rid = str(reply_to_id)
        for kwargs in (
            {"reply_to_message_id": rid},
            {"replied_to_message_id": rid},
        ):
            try:
                res = cl.direct_send(text, thread_ids=[tid], **kwargs)
                if res is not None:
                    break
            except Exception as e:
                last_err = e

        if res is None:
            for fn_name in ("direct_send_v2", "direct_send_v1"):
                fn = getattr(cl, fn_name, None)
                if callable(fn):
                    try:
                        res = fn(text, thread_ids=[tid], reply_to_message_id=rid)
                        if res is not None:
                            break
                    except Exception as e:
                        last_err = e

        if res is None and last_err is not None:
            print(f"[QUOTE_FALLBACK] tid={tid} rid={rid} err={type(last_err).__name__}: {last_err}")

    if res is None:
        res = cl.direct_send(text, thread_ids=[tid])
    return res


def fetch_ordered_messages(cl: Client, thread_id: str, limit: int = 100):
    msgs = cl.direct_messages(int(thread_id), amount=limit)
    return list(reversed(msgs))


def stop_and_reset_all(chat_key: Optional[str] = None) -> int:
    global IG_CLIENT, IG_OWNER_USERNAME, IG_OWNER_USER_ID, IG_USER_ID, IG_USERNAME, IG_STATUS
    with STATE_LOCK:
        count = sum(1 for j in JOBS.values() if j.running)
        for j in JOBS.values():
            j.running = False
        JOBS.clear()
        USER_CACHE.clear()
        IG_CLIENT = None
        IG_OWNER_USERNAME = ""
        IG_OWNER_USER_ID = ""
        IG_USER_ID = ""
        IG_USERNAME = ""
        IG_STATUS = "logged_out"
        if chat_key:
            WIZARDS[chat_key] = WizardState(step="await_session", session_id=None)
        else:
            for wiz in WIZARDS.values():
                wiz.step = "await_session"
                wiz.session_id = None
    return count


def format_status_text() -> str:
    with STATE_LOCK:
        active = [tid for tid, j in JOBS.items() if j.running]
        session_label = IG_USERNAME or IG_USER_ID or "not_logged_in"
        owner_label = IG_OWNER_USERNAME or "not_set"
        state = "logged_in" if IG_CLIENT is not None else IG_STATUS
    uptime_s = int(time.monotonic() - BOOT_TIME)
    return (
        f"id: @{session_label}\n"
        f"owner: @{owner_label}\n"
        f"state: {state} | uptime: {uptime_s}s | active: {len(active)}"
    )


def handle_tg_message(chat_id: str, text: str) -> None:
    chat_key = str(chat_id)
    if not is_tg_authorized(chat_key):
        return

    clean = (text or "").strip()
    with STATE_LOCK:
        wiz = WIZARDS.setdefault(chat_key, WizardState())

    if clean == "/start":
        with STATE_LOCK:
            wiz.step = "await_session"
            wiz.session_id = None
        tg_send(chat_key, "Send Session Id", reply_markup=start_keyboard())
        return

    if wiz.step == "await_session":
        with STATE_LOCK:
            wiz.session_id = clean
            wiz.step = "await_owner"
        tg_send(chat_key, "Send Owner Id", reply_markup=start_keyboard())
        return

    if wiz.step == "await_owner":
        session_val = wiz.session_id or ""
        with STATE_LOCK:
            wiz.step = "idle"
            wiz.session_id = None

        ok, status_msg = login_instagram(session_val, clean)
        if ok:
            tg_send(chat_key, status_msg, reply_markup=control_keyboard())
        else:
            tg_send(chat_key, f"Error: {status_msg}", reply_markup=start_keyboard())
        return

    if clean == "/status":
        tg_send(chat_key, format_status_text(), reply_markup=control_keyboard())


def handle_tg_callback(callback_id: str, chat_id: str, data: str) -> None:
    chat_key = str(chat_id)
    if not is_tg_authorized(chat_key):
        tg_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Unauthorized"})
        return

    if data == "status_bot":
        tg_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Status updated"})
        tg_send(chat_key, format_status_text(), reply_markup=control_keyboard())
    elif data == "stop_bot":
        stopped = stop_and_reset_all(chat_key)
        tg_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Reset"})
        tg_send(
            chat_key,
            f"Stopped & reset ({stopped} active job(s) cleared).\nSend Session Id",
            reply_markup=start_keyboard(),
        )


def telegram_poller_loop() -> None:
    global TG_OFFSET
    if not TG_BOT_TOKEN:
        return
    while True:
        params = {"timeout": 25}
        if TG_OFFSET is not None:
            params["offset"] = TG_OFFSET
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/getUpdates",
                params=params,
                timeout=35,
            )
            data = r.json() if r.ok else {}
            for upd in data.get("result") or []:
                TG_OFFSET = int(upd["update_id"]) + 1

                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                chat_id = chat.get("id")
                text = msg.get("text")
                if chat_id is not None and text is not None:
                    handle_tg_message(str(chat_id), str(text))

                cq = upd.get("callback_query") or {}
                cq_id = cq.get("id")
                cq_data = cq.get("data") or ""
                cq_msg = cq.get("message") or {}
                cq_chat_id = (cq_msg.get("chat") or {}).get("id")
                if cq_id and cq_chat_id is not None:
                    handle_tg_callback(str(cq_id), str(cq_chat_id), str(cq_data))
        except Exception as e:
            print(f"[TG_POLL_ERR] {e}")
            time.sleep(3)


def parse_swipe_arg(arg: str) -> Tuple[str, List[str]]:
    """Parses: '@username text1 | text2' -> ('username', ['text1', 'text2'])."""
    raw = (arg or "").strip()
    if not raw:
        return "", []
    tokens = raw.split(maxsplit=1)
    if tokens[0].startswith("@"):
        target = tokens[0].lstrip("@").strip()
        rest = tokens[1].strip() if len(tokens) > 1 else ""
        texts = [t.strip() for t in rest.split("|") if t.strip()]
        return target, texts
    texts = [t.strip() for t in raw.split("|") if t.strip()]
    return "", texts


def handle_ig_command(cl: Client, thread_id: str, sender_id: str, sender_username: str, msg_id: str, text: str) -> None:
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    # ping -> non-quoted reply with ms only
    if cmd in {"ping", "!ping"}:
        uptime_ms = int((time.monotonic() - BOOT_TIME) * 1000)
        send_plain(cl, thread_id, f"{uptime_ms}ms")
        return

    # Only 2 commands: !swipe and !du
    if cmd not in {"!swipe", "!du"}:
        return

    with STATE_LOCK:
        bot_uid = IG_USER_ID
    if str(sender_id) != str(bot_uid):
        resolved_username = sender_username or resolve_ig_username(cl, sender_id)
        if not is_ig_owner(sender_id, resolved_username):
            send_quoted_reply(cl, thread_id, NON_ADMIN_REPLY, msg_id)
            return

    if cmd == "!du":
        with STATE_LOCK:
            job = JOBS.pop(thread_id, None)
            if job:
                job.running = False
        send_plain(cl, thread_id, "swipe off")
        print(f"[SWIPE_OFF] tid={thread_id}")
        return

    target_username, texts = parse_swipe_arg(arg)
    if not texts:
        print(f"[SWIPE_SKIP_EMPTY] tid={thread_id}")
        return

    with STATE_LOCK:
        JOBS[thread_id] = LoopJob(
            thread_id=thread_id,
            target_username=target_username,
            texts=texts,
            running=True,
            backlog_done=False,
        )
    send_plain(cl, thread_id, "swipe started")
    print(f"[SWIPE_STARTED] tid={thread_id} target={target_username} texts={texts}")


def ig_worker_loop() -> None:
    delayer = UniqueMsDelay(min_ms=2200, max_ms=14500)
    handled_cmds: Set[str] = set()

    while True:
        with STATE_LOCK:
            cl = IG_CLIENT
            my_uid = IG_USER_ID
            active_jobs = [(tid, j) for tid, j in JOBS.items() if j.running]

        if not cl:
            time.sleep(2.0)
            continue

        try:
            threads = cl.direct_threads(amount=DEFAULT_THREADS_AMOUNT)
            for th in threads:
                tid = str(th.id)
                msgs = list(reversed(th.messages or []))
                for m in msgs[-5:]:
                    mid = str(m.id)
                    if mid in handled_cmds:
                        continue
                    txt = (getattr(m, "text", None) or "").strip()
                    low = txt.lower()
                    if txt.startswith("!") or low == "ping":
                        handled_cmds.add(mid)
                        if len(handled_cmds) > 3000:
                            handled_cmds.clear()
                        sender_id = str(getattr(m, "user_id", "") or "")
                        sender_user = str(getattr(m, "username", "") or "")
                        handle_ig_command(cl, tid, sender_id, sender_user, mid, txt)
        except Exception as e:
            print(f"[IG_POLL_ERR] {type(e).__name__}: {e}")

        for tid, job in active_jobs:
            if not job.running or not job.texts:
                continue
            try:
                limit = DEFAULT_BACKLOG_LIMIT if not job.backlog_done else 30
                msgs = fetch_ordered_messages(cl, tid, limit=limit)
                if not msgs:
                    continue

                target_user = (job.target_username or "").strip().lstrip("@").lower()
                candidates = []
                for m in msgs:
                    mid = str(m.id)
                    if mid in job.seen_msg_ids:
                        continue
                    m_uid = str(getattr(m, "user_id", "") or "")
                    if my_uid and m_uid == my_uid:
                        job.mark_seen(mid)
                        continue
                    m_txt = (getattr(m, "text", None) or "").strip()
                    if m_txt.startswith("!") or m_txt.lower() == "ping":
                        job.mark_seen(mid)
                        continue
                    if target_user:
                        m_uname = (getattr(m, "username", "") or "").strip().lstrip("@").lower()
                        if not m_uname and m_uid:
                            m_uname = resolve_ig_username(cl, m_uid)
                        if m_uname != target_user:
                            continue
                    candidates.append(m)

                if not job.backlog_done:
                    job.backlog_done = True

                batch_size = len(candidates) if not job.backlog_done else 5
                for m in candidates[:batch_size]:
                    if not job.running:
                        break
                    line = job.texts[job.cursor_idx % len(job.texts)]
                    job.cursor_idx += 1
                    send_quoted_reply(cl, tid, line, str(m.id))
                    job.mark_seen(str(m.id))
                    time.sleep(delayer.next_sleep())

                job.rate_streak = 0
            except Exception as e:
                err = str(e).lower()
                job.rate_streak += 1
                if "429" in err or "feedback_required" in err or "challenge" in err:
                    cooldown = min(300, 25 * (2 ** min(job.rate_streak, 4)))
                    print(f"[RATE_LIMIT] thread={tid} streak={job.rate_streak} sleep={cooldown}s")
                    time.sleep(cooldown)
                else:
                    print(f"[JOB_ERR] thread={tid} err={type(e).__name__}: {e}")
                    time.sleep(3.0)

        time.sleep(DEFAULT_POLL_SEC)


def start_background_threads() -> None:
    if getattr(app, "_uvbot_started", False):
        return
    app._uvbot_started = True
    threading.Thread(target=telegram_poller_loop, daemon=True).start()
    threading.Thread(target=ig_worker_loop, daemon=True).start()


start_background_threads()


@app.get("/health")
def health():
    with STATE_LOCK:
        session_label = IG_USERNAME or IG_USER_ID or ""
        owner_label = IG_OWNER_USERNAME or ""
        return jsonify({
            "ok": True,
            "ig_status": IG_STATUS,
            "id": session_label,
            "owner": owner_label,
            "active_jobs": [tid for tid, j in JOBS.items() if j.running],
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
