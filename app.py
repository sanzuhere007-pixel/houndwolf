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
NON_ADMIN_REPLY = "stfu bitch"

DEFAULT_TEXTS = [
    "yo",
    "still here",
    "running",
    "check dm",
]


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
    mode: str  # "nuke" | "rloop" | "autoreply"
    thread_id: str
    texts: List[str]
    target_username: Optional[str] = None
    running: bool = True
    cursor_idx: int = 0
    seen_msg_ids: List[str] = field(default_factory=list)
    rate_streak: int = 0

    def mark_seen(self, mid: str) -> None:
        if mid not in self.seen_msg_ids:
            self.seen_msg_ids.append(mid)
            if len(self.seen_msg_ids) > 2000:
                del self.seen_msg_ids[:-1000]


@dataclass
class WizardState:
    step: str = "idle"  # "idle" | "await_session" | "await_owner"
    session_id: Optional[str] = None


STATE_LOCK = threading.Lock()
WIZARDS: Dict[str, WizardState] = {}
JOBS: Dict[str, LoopJob] = {}
IG_CLIENT: Optional[Client] = None
IG_OWNER_USERNAME: str = ""
IG_USER_ID: str = ""
IG_STATUS: str = "logged_out"
TG_OFFSET: Optional[int] = None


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


def stop_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Stop", "callback_data": "stop_bot"}]
        ]
    }


def is_tg_authorized(chat_id: str) -> bool:
    return (not TG_ADMIN_ID) or (str(chat_id) == str(TG_ADMIN_ID))


def is_ig_admin(user_id: str, username: str) -> bool:
    owner = IG_OWNER_USERNAME.strip().lstrip("@").lower()
    uname = (username or "").strip().lstrip("@").lower()
    if owner and uname == owner:
        return True
    if IG_USER_ID and str(user_id) == str(IG_USER_ID):
        return True
    return False


def login_instagram(session_id: str, owner_id_or_user: str) -> Tuple[bool, str]:
    global IG_CLIENT, IG_OWNER_USERNAME, IG_USER_ID, IG_STATUS
    try:
        cl = Client()
        cl.login_by_sessionid(session_id.strip())
        uid = str(cl.user_id or "")
        info_user = ""
        try:
            uinfo = cl.user_info(int(uid)) if uid.isdigit() else None
            info_user = (getattr(uinfo, "username", "") or "").lower()
        except Exception:
            pass

        owner_clean = owner_id_or_user.strip().lstrip("@").lower()
        with STATE_LOCK:
            IG_CLIENT = cl
            IG_USER_ID = uid
            IG_OWNER_USERNAME = owner_clean or info_user
            IG_STATUS = f"logged_in:{uid}"
        return True, f"Logged in (@{IG_OWNER_USERNAME or uid}, id={uid})"
    except Exception as e:
        with STATE_LOCK:
            IG_STATUS = f"login_failed:{type(e).__name__}"
        return False, f"Login failed: {type(e).__name__}: {e}"


def send_swipe_reply(cl: Client, thread_id: str, text: str, reply_to_id: Optional[str]):
    tid = int(thread_id)
    if reply_to_id:
        try:
            return cl.direct_send(
                text,
                thread_ids=[tid],
                reply_to_message_id=str(reply_to_id),
            )
        except Exception:
            pass
    return cl.direct_send(text, thread_ids=[tid])


def fetch_ordered_messages(cl: Client, thread_id: str, limit: int = 25):
    msgs = cl.direct_messages(int(thread_id), amount=limit)
    return list(reversed(msgs))


def stop_all_jobs() -> int:
    with STATE_LOCK:
        count = sum(1 for j in JOBS.values() if j.running)
        for j in JOBS.values():
            j.running = False
        JOBS.clear()
    return count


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
        tg_send(chat_key, "send session id")
        return

    if wiz.step == "await_session":
        with STATE_LOCK:
            wiz.session_id = clean
            wiz.step = "await_owner"
        tg_send(chat_key, "send owner id")
        return

    if wiz.step == "await_owner":
        session_val = wiz.session_id or ""
        with STATE_LOCK:
            wiz.step = "idle"
            wiz.session_id = None

        ok, status_msg = login_instagram(session_val, clean)
        if ok:
            tg_send(chat_key, status_msg, reply_markup=stop_keyboard())
        else:
            tg_send(chat_key, f"Error: {status_msg}")
        return

    if clean == "/status":
        with STATE_LOCK:
            active = [f"{tid}:{j.mode}" for tid, j in JOBS.items() if j.running]
            st = IG_STATUS
        tg_send(chat_key, f"status={st} | jobs={active or 'none'}", reply_markup=stop_keyboard())


def handle_tg_callback(callback_id: str, chat_id: str, data: str) -> None:
    chat_key = str(chat_id)
    if not is_tg_authorized(chat_key):
        tg_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Unauthorized"})
        return

    if data == "stop_bot":
        stopped = stop_all_jobs()
        tg_api("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Stopped"})
        tg_send(chat_key, f"Bot stopped ({stopped} active job(s) cleared).")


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


def handle_ig_command(cl: Client, thread_id: str, sender_id: str, sender_username: str, msg_id: str, text: str) -> None:
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd not in {"!nuke", "!rloop", "!autoreply", "!du"}:
        return

    if not is_ig_admin(sender_id, sender_username):
        send_swipe_reply(cl, thread_id, NON_ADMIN_REPLY, msg_id)
        return

    with STATE_LOCK:
        if cmd == "!du":
            job = JOBS.pop(thread_id, None)
            if job:
                job.running = False
            return

        if cmd == "!nuke":
            texts = [arg] if arg else DEFAULT_TEXTS
            JOBS[thread_id] = LoopJob(mode="nuke", thread_id=thread_id, texts=texts)
        elif cmd == "!rloop":
            target = (arg or sender_username or "").lstrip("@")
            JOBS[thread_id] = LoopJob(
                mode="rloop",
                thread_id=thread_id,
                texts=DEFAULT_TEXTS,
                target_username=target,
            )
        elif cmd == "!autoreply":
            texts = [arg] if arg else DEFAULT_TEXTS
            JOBS[thread_id] = LoopJob(mode="autoreply", thread_id=thread_id, texts=texts)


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
                    if txt.startswith("!"):
                        handled_cmds.add(mid)
                        if len(handled_cmds) > 3000:
                            handled_cmds.clear()
                        sender_id = str(getattr(m, "user_id", "") or "")
                        handle_ig_command(cl, tid, sender_id, "", mid, txt)
        except Exception as e:
            print(f"[IG_POLL_ERR] {type(e).__name__}: {e}")

        for tid, job in active_jobs:
            try:
                msgs = fetch_ordered_messages(cl, tid, limit=25)
                if not msgs:
                    continue

                if job.mode == "nuke":
                    candidates = [m for m in msgs if str(m.id) not in job.seen_msg_ids]
                    if not candidates:
                        candidates = [msgs[-1]]
                    for m in candidates[:3]:
                        line = job.texts[job.cursor_idx % len(job.texts)]
                        job.cursor_idx += 1
                        send_swipe_reply(cl, tid, line, str(m.id))
                        job.mark_seen(str(m.id))
                        time.sleep(delayer.next_sleep())

                elif job.mode == "rloop":
                    target = msgs[-1]
                    handle = f"@{job.target_username}" if job.target_username else ""
                    line = job.texts[job.cursor_idx % len(job.texts)]
                    job.cursor_idx += 1
                    payload = f"{handle} {line}".strip()
                    send_swipe_reply(cl, tid, payload, str(target.id))
                    time.sleep(delayer.next_sleep())

                elif job.mode == "autoreply":
                    for m in msgs:
                        mid = str(m.id)
                        if mid in job.seen_msg_ids:
                            continue
                        if str(m.user_id) == str(my_uid):
                            job.mark_seen(mid)
                            continue
                        line = job.texts[job.cursor_idx % len(job.texts)]
                        job.cursor_idx += 1
                        send_swipe_reply(cl, tid, line, mid)
                        job.mark_seen(mid)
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
        return jsonify({
            "ok": True,
            "ig_status": IG_STATUS,
            "active_jobs": [tid for tid, j in JOBS.items() if j.running],
        })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
