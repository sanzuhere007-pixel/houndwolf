#!/usr/bin/env python3
"""
Instagram Swipe Bot - Owner ID based commands
- Owner: Instagram account ID/username (commands allowed)
- Others: stfu bitch 🙃
"""

import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

import requests
from flask import Flask, jsonify
from instagrapi import Client

app = Flask(__name__)

# Configuration
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_ADMIN_ID = os.getenv("TG_ADMIN_ID", "").strip()  # Telegram admin (optional)
IG_OWNER_ID = os.getenv("IG_OWNER_ID", "").strip()  # Instagram Owner ID (commands allowed)
IG_OWNER_USERNAME = os.getenv("IG_OWNER_USERNAME", "").strip()  # Instagram Owner Username (optional)
IG_POLL_SEC = float(os.getenv("IG_POLL_SEC", "1.5"))
IG_THREADS_AMOUNT = int(os.getenv("IG_THREADS_AMOUNT", "20"))
IG_BACKLOG_LIMIT = int(os.getenv("IG_BACKLOG_LIMIT", "100"))

NON_ADMIN_REPLY = "stfu bitch 🙃"

# Global State
STATE_LOCK = threading.Lock()
WIZARDS: Dict[str, dict] = {}
JOBS: Dict[str, dict] = {}
IG_CLIENT: Optional[Client] = None
IG_USER_ID: str = ""
IG_USERNAME: str = ""
IG_STATUS: str = "logged_out"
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
    except Exception:
        return {}


def tg_send(chat_id: str, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    data = tg_api("sendMessage", payload)
    return data.get("result", {}).get("message_id")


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
    cached = ""
    with STATE_LOCK:
        cached = USER_CACHE.get(uid)
    if cached:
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
    """Check if sender is Instagram Owner (can use commands)"""
    uid = str(user_id or "").strip()
    uname = (username or "").strip().lstrip("@").lower()
    
    # Check by ID first
    if IG_OWNER_ID and uid and uid == IG_OWNER_ID.strip():
        return True
    
    # Check by username
    if IG_OWNER_USERNAME:
        owner_uname = IG_OWNER_USERNAME.strip().lstrip("@").lower()
        if uname and uname == owner_uname:
            return True
    
    # If no owner set, allow everyone (for testing)
    if not IG_OWNER_ID and not IG_OWNER_USERNAME:
        return True
    
    return False


USER_CACHE: Dict[str, str] = {}


def login_instagram(session_id: str, owner_input: str) -> tuple:
    global IG_CLIENT, IG_OWNER_ID, IG_OWNER_USERNAME, IG_USER_ID, IG_USERNAME, IG_STATUS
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

        # Parse owner input
        raw_owner = (owner_input or "").strip().lstrip("@")
        owner_id = raw_owner if raw_owner.isdigit() else ""
        owner_username = "" if raw_owner.isdigit() else raw_owner.lower()

        # Resolve owner username if only ID given
        if owner_id and not owner_username:
            owner_username = resolve_ig_username(cl, owner_id)
        elif owner_username and not owner_id:
            try:
                owner_id = str(getattr(cl.user_info_by_username(owner_username), "pk", "") or "").strip()
            except Exception:
                owner_id = ""

        # Fallback: if no owner set, use bot itself
        if not owner_id:
            owner_id = uid
        if not owner_username:
            owner_username = bot_username

        with STATE_LOCK:
            IG_CLIENT = cl
            IG_USER_ID = uid
            IG_USERNAME = bot_username
            IG_OWNER_USERNAME = owner_username
            IG_OWNER_ID = owner_id
            USER_CACHE.clear()
            if uid:
                USER_CACHE[uid] = bot_username
            if owner_id:
                USER_CACHE[owner_id] = owner_username
            IG_STATUS = f"logged_in:{bot_username or uid}"
        return True, f"id: @{bot_username or uid}\nowner: @{owner_username or owner_id}"
    except Exception as e:
        with STATE_LOCK:
            IG_STATUS = f"login_failed:{type(e).__name__}"
        return False, f"Error: {type(e).__name__}: {e}"


def send_plain(cl: Client, thread_id: str, text: str):
    return cl.direct_send(text, thread_ids=[int(thread_id)])


def send_quoted_reply(cl: Client, thread_id: str, text: str, reply_to_id: Optional[str]):
    tid = int(thread_id)
    res = None
    last_err = None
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
        if res is None and last_err:
            print(f"[QUOTE_FALLBACK] tid={tid} rid={rid} err={type(last_err).__name__}")
    if res is None:
        res = cl.direct_send(text, thread_ids=[tid])
    return res


def fetch_ordered_messages(cl: Client, thread_id: str, limit: int = 100):
    msgs = cl.direct_messages(int(thread_id), amount=limit)
    return list(reversed(msgs))


def stop_and_reset_all(chat_key: Optional[str] = None) -> int:
    global IG_CLIENT, IG_OWNER_ID, IG_OWNER_USERNAME, IG_USER_ID, IG_USERNAME, IG_STATUS
    with STATE_LOCK:
        count = sum(1 for j in JOBS.values() if j.get("running", False))
        for j in JOBS.values():
            j["running"] = False
        JOBS.clear()
        USER_CACHE.clear()
        IG_CLIENT = None
        IG_OWNER_ID = ""
        IG_OWNER_USERNAME = ""
        IG_USER_ID = ""
        IG_USERNAME = ""
        IG_STATUS = "logged_out"
    return count


def format_status_text() -> str:
    with STATE_LOCK:
        session_label = IG_USERNAME or IG_USER_ID or "not_logged_in"
        owner_label = IG_OWNER_USERNAME or "not_set"
        state = "logged_in" if IG_CLIENT else IG_STATUS
    uptime_s = int(time.monotonic() - BOOT_TIME)
    active = len([j for j in JOBS.values() if j.get("running", False)])
    return f"id: @{session_label}\nowner: @{owner_label}\nstate: {state}\nuptime: {uptime_s}s | active: {active}"


def handle_tg_message(chat_id: str, text: str) -> None:
    chat_key = str(chat_id)
    if not is_tg_authorized(chat_key):
        return

    clean = (text or "").strip()
    with STATE_LOCK:
        wiz = WIZARDS.setdefault(chat_key, {"step": "idle", "session_id": None})

    if clean == "/start":
        with STATE_LOCK:
            wiz["step"] = "await_session"
            wiz["session_id"] = None
        tg_send(chat_key, "Send Session Id", reply_markup=control_keyboard())
        return

    if wiz.get("step") == "await_session":
        with STATE_LOCK:
            wiz["session_id"] = clean
            wiz["step"] = "await_owner"
        tg_send(chat_key, "Send Instagram Owner ID (or Username)", reply_markup=control_keyboard())
        return

    if wiz.get("step") == "await_owner":
        session_val = wiz.get("session_id", "")
        with STATE_LOCK:
            wiz["step"] = "idle"
            wiz["session_id"] = None
        ok, status_msg = login_instagram(session_val, clean)
        if ok:
            tg_send(chat_key, status_msg, reply_markup=control_keyboard())
        else:
            tg_send(chat_key, f"Error: {status_msg}", reply_markup=control_keyboard())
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
            reply_markup=control_keyboard(),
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


def handle_ig_command(cl: Client, thread_id: str, sender_id: str, sender_username: str, msg_id: str, text: str) -> None:
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    # Ping
    if cmd in {"ping", "!ping"}:
        uptime_ms = int((time.monotonic() - BOOT_TIME) * 1000)
        send_plain(cl, thread_id, f"{uptime_ms}ms")
        return

    # Nuke/Loop mode
    if cmd in {"!swipe", "!nuke"}:
        target_username, texts = parse_swipe_arg(arg)
        if not texts:
            print(f"[SWIPE_SKIP_EMPTY] tid={thread_id}")
            return
        with STATE_LOCK:
            JOBS[thread_id] = {
                "thread_id": thread_id,
                "target_username": target_username,
                "texts": texts,
                "running": True,
                "backlog_done": False,
                "cursor_idx": 0,
                "seen_msg_ids": [],
            }
        send_plain(cl, thread_id, "🔥 Swipe started")
        print(f"[SWIPE_STARTED] tid={thread_id} target={target_username} texts={texts}")
        return

    # Stop
    if cmd == "!du":
        with STATE_LOCK:
            job = JOBS.pop(thread_id, None)
            if job:
                job["running"] = False
        send_plain(cl, thread_id, "🛑 Swipe stopped")
        print(f"[SWIPE_OFF] tid={thread_id}")
        return

    # Non-owner command check
    with STATE_LOCK:
        bot_uid = IG_USER_ID
    if str(sender_id) != str(bot_uid):
        resolved_username = sender_username or resolve_ig_username(cl, sender_id)
        if not is_ig_owner(sender_id, resolved_username):
            send_quoted_reply(cl, thread_id, NON_ADMIN_REPLY, msg_id)
            return

    # Default: do nothing


def parse_swipe_arg(arg: str) -> tuple:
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


def ig_worker_loop() -> None:
    delayer = UniqueMsDelay(min_ms=2200, max_ms=14500)

    class UniqueMsDelay:
        def __init__(self, min_ms=2200, max_ms=14500):
            self.min_ms = min_ms
            self.max_ms = max_ms
            self.last_ms = None

        def next_sleep(self) -> float:
            ms = random.randint(self.min_ms, self.max_ms)
            if ms == self.last_ms:
                ms = self.max_ms if ms < self.max_ms else self.min_ms
            self.last_ms = ms
            return ms / 1000.0

    handled_cmds: Set[str] = set()

    while True:
        with STATE_LOCK:
            cl = IG_CLIENT
            my_uid = IG_USER_ID
            active_jobs = [(tid, j) for tid, j in JOBS.items() if j.get("running", False)]

        if not cl:
            time.sleep(2.0)
            continue

        try:
            threads = cl.direct_threads(amount=IG_THREADS_AMOUNT)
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
            if not job.get("running", False) or not job.get("texts"):
                continue
            try:
                limit = IG_BACKLOG_LIMIT if not job.get("backlog_done", False) else 30
                msgs = fetch_ordered_messages(cl, tid, limit=limit)
                if not msgs:
                    continue

                target_user = (job.get("target_username") or "").strip().lstrip("@").lower()
                candidates = []
                for m in msgs:
                    mid = str(m.id)
                    if mid in job.get("seen_msg_ids", []):
                        continue
                    m_uid = str(getattr(m, "user_id", "") or "")
                    if my_uid and m_uid == my_uid:
                        continue
                    m_txt = (getattr(m, "text", None) or "").strip()
                    if m_txt.startswith("!") or m_txt.lower() == "ping":
                        continue
                    if target_user:
                        m_uname = (getattr(m, "username", "") or "").strip().lstrip("@").lower()
                        if not m_uname and m_uid:
                            m_uname = resolve_ig_username(cl, m_uid)
                        if m_uname != target_user:
                            continue
                    candidates.append(m)

                if not job.get("backlog_done", False):
                    job["backlog_done"] = True

                batch_size = len(candidates) if not job.get("backlog_done", False) else 5
                for m in candidates[:batch_size]:
                    if not job.get("running", False):
                        break
                    line = job["texts"][job["cursor_idx"] % len(job["texts"])]
                    job["cursor_idx"] += 1
                    send_quoted_reply(cl, tid, line, str(m.id))
                    job["seen_msg_ids"].append(str(m.id))
                    if len(job["seen_msg_ids"]) > 5000:
                        job["seen_msg_ids"] = job["seen_msg_ids"][-2500:]
                    time.sleep(delayer.next_sleep())

            except Exception as e:
                err = str(e).lower()
                streak = job.get("rate_streak", 0) + 1
                job["rate_streak"] = streak
                if "429" in err or "feedback_required" in err or "challenge" in err:
                    cooldown = min(300, 25 * (2 ** min(streak, 4)))
                    print(f"[RATE_LIMIT] thread={tid} streak={streak} sleep={cooldown}s")
                    time.sleep(cooldown)
                else:
                    print(f"[JOB_ERR] thread={tid} err={type(e).__name__}: {e}")
                    time.sleep(3.0)

        time.sleep(IG_POLL_SEC)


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
        session_label = IG_USERNAME or IG_USER_ID or "not_logged_in"
        owner_label = IG_OWNER_USERNAME or "not_set"
        active_jobs = [tid for tid, j in JOBS.items() if j.get("running", False)]
    return jsonify({
        "ok": True,
        "ig_status": IG_STATUS,
        "id": session_label,
        "owner": owner_label,
        "active_jobs": active_jobs,
        "uptime": int(time.monotonic() - BOOT_TIME),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))