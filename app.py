"""IGBOT: private Telegram dashboard + paced Instagram !nuke helper with self-react."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
import json
import os
import random
import threading
import time
from pathlib import Path

import requests
from flask import Flask, jsonify
from instagrapi import Client
from instagrapi.exceptions import (
    ChallengeRequired,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)

DATA = Path("data.json")
LOCK = threading.Lock()
STARTED = time.time()
POLL_SECONDS = 12
TG_TIMEOUT = 15
IO_TIMEOUT = 20
LOOP_BASE_DELAY = 8.0
LOOP_MAX_BACKOFF = 300.0
SELF_REACT_EMOJI = "🤣"

IO_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ig-io")
DEFAULTS = {"owner": ""}

HELP = """+------ IGBOT HELP ------+
!ping [@u]    latency / ping
!nuke @ custom text
!du stop nuke"""


def load_state():
    try:
        raw = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {}
        if not isinstance(raw, dict):
            raw = {}
    except Exception as exc:
        print(f"State load error: {type(exc).__name__}: {exc}")
        raw = {}
    result = dict(DEFAULTS)
    result.update(raw)
    return result


state = load_state()
last_ping = {}
seen, seen_lock = set(), threading.Lock()
recent_messages = {}
loop_jobs = {}
loop_lock = threading.Lock()


def save_state():
    with LOCK:
        tmp = DATA.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(DATA)


def call_with_timeout(fn, timeout_sec, *args, **kwargs):
    fut = IO_POOL.submit(fn, *args, **kwargs)
    try:
        return fut.result(timeout=timeout_sec)
    except FuturesTimeout:
        fut.cancel()
        raise TimeoutError(f"{getattr(fn, '__name__', 'io')} timed out after {timeout_sec}s")


def react(cl, tid, mid, emoji=SELF_REACT_EMOJI):
    return cl.direct_send_reaction(str(tid), str(mid), emoji=emoji)


def send_dm_and_self_react(cl, tid, text, reply_to=None):
    args = {"thread_ids": [int(tid)]}
    if reply_to is not None:
        args["reply_to_message"] = reply_to
    msg = cl.direct_send(text[:1000], **args)
    mid = getattr(msg, "id", None) or getattr(msg, "item_id", None)
    if mid:
        try:
            react(cl, tid, mid, SELF_REACT_EMOJI)
        except Exception as exc:
            print(f"Self react error in {tid}: {type(exc).__name__}: {exc}")
    return msg


def login(session_id):
    cl = Client()
    cl.delay_range = [1, 2]
    if not cl.login_by_sessionid(session_id):
        raise RuntimeError("Instagram session login returned false")
    username = cl.user_info(cl.user_id).username.lower()
    return cl, username


def find_user(cl, thread, name):
    name = name.lstrip("@").lower()
    for user in getattr(thread, "users", []) or []:
        if (getattr(user, "username", "") or "").lower() == name:
            return str(user.pk)
    try:
        return str(cl.user_id_from_username(name))
    except Exception:
        return None


def new_message(mid):
    key = str(mid)
    with seen_lock:
        if key in seen:
            return False
        seen.add(key)
        if len(seen) > 3000:
            for old in list(seen)[:1000]:
                seen.discard(old)
        return True


def stop_thread_loop(tid):
    with loop_lock:
        job = loop_jobs.pop(tid, None)
    if job:
        job["stop"].set()
        return job
    return None


def handle_command(cl, thread, msg, owner_id):
    body = (getattr(msg, "text", None) or "").strip()
    if not body.startswith("!"):
        return
    parts = body.split()
    cmd, args = parts[0].lower(), parts[1:]
    tid, uid = str(thread.id), str(msg.user_id)
    if uid != str(owner_id):
        return

    if cmd == "!ping" and not args:
        stamp = getattr(msg, "timestamp", None)
        age = max(0, int((time.time() - stamp.timestamp()) * 1000)) if stamp else 0
        call_with_timeout(send_dm_and_self_react, IO_TIMEOUT, cl, tid, f"pong {age} ms")
    elif cmd == "!ping" and args:
        name = args[0].lstrip("@").lower()
        members = {(getattr(u, "username", "") or "").lower() for u in (getattr(thread, "users", []) or [])}
        if name not in members:
            call_with_timeout(send_dm_and_self_react, IO_TIMEOUT, cl, tid, "User not in chat.")
        else:
            with LOCK:
                prev = last_ping.get((tid, name), 0)
                if time.time() - prev < 60:
                    call_with_timeout(send_dm_and_self_react, IO_TIMEOUT, cl, tid, "Wait 60s.")
                    return
                last_ping[(tid, name)] = time.time()
            call_with_timeout(send_dm_and_self_react, IO_TIMEOUT, cl, tid, f"@{name}")
    elif cmd == "!nuke":
        target_uid = None
        target_name = None
        custom_parts = list(args)
        if custom_parts and custom_parts[0].startswith("@"):
            target_name = custom_parts.pop(0).lstrip("@").lower()
            target_uid = find_user(cl, thread, target_name)
        custom_text = " ".join(custom_parts).strip()[:700]

        if args and args[0].startswith("@") and not target_uid:
            call_with_timeout(
                send_dm_and_self_react, IO_TIMEOUT, cl, tid, f"User @{target_name} is thread mein nahi mila."
            )
            return
        if not custom_text:
            call_with_timeout(send_dm_and_self_react, IO_TIMEOUT, cl, tid, "Usage: !nuke @username <text>")
            return

        stop_thread_loop(tid)
        job = {"stop": threading.Event(), "sent": 0, "backoff": LOOP_BASE_DELAY}
        with loop_lock:
            loop_jobs[tid] = job

        def paced_nuke():
            try:
                while not job["stop"].is_set():
                    with loop_lock:
                        candidates = list(recent_messages.get(tid, []))
                    candidates = [
                        item for item in candidates
                        if str(getattr(item, "user_id", "")) != str(cl.user_id)
                        and getattr(item, "item_type", None) != "action_log"
                    ]
                    if target_uid:
                        candidates = [
                            item for item in candidates
                            if str(getattr(item, "user_id", "")) == str(target_uid)
                        ]

                    if not candidates:
                        if job["stop"].wait(LOOP_BASE_DELAY):
                            break
                        continue

                    quote_msg = random.choice(candidates)
                    try:
                        call_with_timeout(
                            send_dm_and_self_react, IO_TIMEOUT, cl, tid, custom_text, reply_to=quote_msg
                        )
                        job["sent"] += 1
                        job["backoff"] = LOOP_BASE_DELAY
                    except (PleaseWaitFewMinutes, FeedbackRequired) as exc:
                        job["backoff"] = min(LOOP_MAX_BACKOFF, max(30.0, job["backoff"] * 2))
                        print(f"Rate limit in {tid} ({type(exc).__name__}); pausing {job['backoff']:.0f}s")
                        if job["stop"].wait(job["backoff"]):
                            break
                        continue
                    except (ChallengeRequired, LoginRequired) as exc:
                        print(f"Session/challenge in {tid} ({type(exc).__name__}); stopping loop.")
                        break
                    except Exception as exc:
                        job["backoff"] = min(120.0, job["backoff"] * 1.5)
                        print(f"Loop error in {tid}: {type(exc).__name__}: {exc}")
                        if job["stop"].wait(job["backoff"]):
                            break
                        continue

                    jitter = random.uniform(1.5, 5.0)
                    if job["stop"].wait(job["backoff"] + jitter):
                        break
            finally:
                with loop_lock:
                    if loop_jobs.get(tid) is job:
                        loop_jobs.pop(tid, None)
                print(f"Loop ended in {tid}; sent={job['sent']}")

        threading.Thread(target=paced_nuke, name=f"nuke-{tid}", daemon=True).start()
        label = f" @{target_name}" if target_name else " recent messages"
        call_with_timeout(
            send_dm_and_self_react, IO_TIMEOUT, cl, tid, f"Paced !nuke started for{label}. `!du` se stop hoga."
        )
    elif cmd == "!du":
        job = stop_thread_loop(tid)
        if job:
            call_with_timeout(
                send_dm_and_self_react, IO_TIMEOUT, cl, tid, f"Loop stopped ({job['sent']} sent)."
            )
        else:
            call_with_timeout(send_dm_and_self_react, IO_TIMEOUT, cl, tid, "No active loop.")


def process_inbox(cl, owner_id, started):
    threads = call_with_timeout(cl.direct_threads, IO_TIMEOUT, amount=20, thread_message_limit=20)
    for thread in threads:
        tid = str(thread.id)
        for msg in reversed(list(getattr(thread, "messages", []) or [])):
            mid = getattr(msg, "id", None)
            if not mid or not new_message(mid):
                continue
            stamp = getattr(msg, "timestamp", None)
            if stamp and stamp.timestamp() < started:
                continue
            if getattr(msg, "item_type", None) == "action_log":
                continue
            uid = str(getattr(msg, "user_id", ""))

            with loop_lock:
                bucket = recent_messages.setdefault(tid, [])
                bucket.append(msg)
                recent_messages[tid] = bucket[-30:]

            if uid == str(cl.user_id):
                try:
                    call_with_timeout(react, IO_TIMEOUT, cl, tid, mid, SELF_REACT_EMOJI)
                except Exception as exc:
                    print(f"Self react error: {type(exc).__name__}: {exc}")
                continue

            try:
                handle_command(cl, thread, msg, owner_id)
            except Exception as exc:
                print(f"Command handler error in {tid}: {type(exc).__name__}: {exc}")


def instagram_worker(session_id, owner_input, stop_event, notify):
    try:
        cl, bot_name = call_with_timeout(login, IO_TIMEOUT, session_id)
        owner_clean = owner_input.strip().lstrip("@")
        if owner_clean.isdecimal():
            owner_id = str(owner_clean)
            owner_name = call_with_timeout(cl.user_info, IO_TIMEOUT, int(owner_id)).username.lower()
        else:
            owner_id = str(call_with_timeout(cl.user_id_from_username, IO_TIMEOUT, owner_clean))
            owner_name = owner_clean.lower()
        state["owner"] = owner_name
        save_state()
        started = time.time() - 5
        notify(f"Instagram connected: @{bot_name} | Owner: @{owner_name}")
    except Exception as exc:
        notify(f"Instagram login failed: {type(exc).__name__}.")
        print(f"Instagram login error: {type(exc).__name__}: {exc}")
        return

    failures = 0
    while not stop_event.is_set():
        try:
            process_inbox(cl, owner_id, started)
            failures = 0
            stop_event.wait(POLL_SECONDS)
        except (ChallengeRequired, FeedbackRequired, LoginRequired, PleaseWaitFewMinutes) as exc:
            notify(f"Instagram restriction ({type(exc).__name__}). Worker stopped.")
            print(f"Instagram restriction/challenge: {type(exc).__name__}: {exc}")
            break
        except Exception as exc:
            failures += 1
            delay = min(60, failures * 5)
            print(f"Inbox polling error: {type(exc).__name__}: {exc}; retry in {delay}s")
            stop_event.wait(delay)

    with loop_lock:
        active_jobs = list(loop_jobs.values())
        loop_jobs.clear()
    for job in active_jobs:
        job["stop"].set()

    notify("Instagram worker stopped.")
    try:
        call_with_timeout(cl.logout, 10)
    except Exception:
        pass


def main():
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    admin_id = os.getenv("TG_ADMIN_ID", "").strip()
    if not token or not admin_id:
        raise RuntimeError("Set TG_BOT_TOKEN and TG_ADMIN_ID in Render Environment.")
    api = f"https://api.telegram.org/bot{token}/"
    http = requests.Session()
    session_id = ""
    owner_input = state.get("owner", "")
    stage = None
    worker, worker_stop = None, None
    offset = 0

    def tg(method, **payload):
        try:
            response = http.post(api + method, json=payload, timeout=TG_TIMEOUT)
            response.raise_for_status()
            result = response.json()
            if not result.get("ok"):
                print(f"Telegram API {method}: {result}")
            return result
        except (requests.RequestException, ValueError) as exc:
            print(f"Telegram {method} error: {type(exc).__name__}: {exc}")
            return {}

    def send(chat, text, keyboard=None):
        payload = {"chat_id": chat, "text": text}
        if keyboard:
            payload["reply_markup"] = keyboard
        tg("sendMessage", **payload)

    def edit(chat, mid, text, keyboard=None):
        payload = {"chat_id": chat, "message_id": mid, "text": text}
        if keyboard:
            payload["reply_markup"] = keyboard
        tg("editMessageText", **payload)

    def menu():
        return {
            "inline_keyboard": [
                [{"text": "Connect session", "callback_data": "connect"},
                 {"text": "Set owner", "callback_data": "owner"}],
                [{"text": "Start", "callback_data": "start"},
                 {"text": "Stop", "callback_data": "stop"}],
                [{"text": "Status", "callback_data": "status"},
                 {"text": "Help", "callback_data": "help"}],
            ]
        }

    def back():
        return {"inline_keyboard": [[{"text": "Menu", "callback_data": "menu"}]]}

    def running():
        return worker is not None and worker.is_alive()

    def status():
        return (
            f"Status: {'RUNNING' if running() else 'STOPPED'}\n"
            f"Owner: @{owner_input.lstrip('@') if owner_input else 'Not set'}\n"
            f"Session: {'Set' if session_id else 'Not set'}\n"
            f"Uptime: {int((time.time() - STARTED) // 60)} min"
        )

    def show(chat, mid=None):
        text = status() + "\n\n" + HELP
        if mid:
            edit(chat, mid, text, menu())
        else:
            send(chat, text, menu())

    def start_worker(chat):
        nonlocal worker, worker_stop
        if running():
            send(chat, "Already running.", menu())
            return
        if not session_id or not owner_input:
            send(chat, "Session aur owner dono set karo.", menu())
            return
        worker_stop = threading.Event()
        worker = threading.Thread(
            target=instagram_worker,
            args=(session_id, owner_input, worker_stop, lambda message: send(admin_id, message, menu())),
            name="instagram-worker",
            daemon=True,
        )
        worker.start()
        send(chat, "Starting worker...", menu())

    def stop_worker(chat):
        if worker_stop and running():
            worker_stop.set()
            send(chat, "Stopping worker...", menu())
        else:
            send(chat, "Already stopped.", menu())

    send(admin_id, "IGBOT ready.", menu())
    tg_failures = 0
    while True:
        data = tg(
            "getUpdates",
            offset=offset,
            timeout=25,
            allowed_updates=["message", "callback_query"],
        )
        if not data:
            tg_failures += 1
            time.sleep(min(30, tg_failures * 2))
            continue
        tg_failures = 0
        result = data.get("result", [])
        for update in result:
            offset = update["update_id"] + 1
            cb = update.get("callback_query")
            if cb:
                sender = str((cb.get("from") or {}).get("id", ""))
                message = cb.get("message") or {}
                chat = message.get("chat") or {}
                if sender != admin_id or str(chat.get("id")) != admin_id or chat.get("type") != "private":
                    tg("answerCallbackQuery", callback_query_id=cb.get("id"), text="Not authorized.")
                    continue
                data_cb, cid, mid = cb.get("data", ""), chat["id"], message["message_id"]
                tg("answerCallbackQuery", callback_query_id=cb.get("id"))
                if data_cb == "menu":
                    show(cid, mid)
                elif data_cb == "connect":
                    stage = "session"
                    edit(cid, mid, "Send Instagram session ID:", back())
                elif data_cb == "owner":
                    stage = "owner"
                    edit(cid, mid, "Send owner username or numeric ID:", back())
                elif data_cb == "start":
                    start_worker(cid)
                elif data_cb == "stop":
                    stop_worker(cid)
                elif data_cb == "status":
                    edit(cid, mid, status(), menu())
                elif data_cb == "help":
                    edit(cid, mid, HELP, back())
                continue

            message = update.get("message") or {}
            chat = message.get("chat") or {}
            sender = str((message.get("from") or {}).get("id", ""))
            if sender != admin_id or str(chat.get("id")) != admin_id or chat.get("type") != "private":
                continue
            text = (message.get("text") or "").strip()
            if text in ("/start", "/menu"):
                stage = None
                show(chat["id"])
            elif stage == "session" and text:
                session_id = text
                stage = None
                send(chat["id"], "Session set in memory.", menu())
            elif stage == "owner" and text:
                owner_input = text.lstrip("@")
                state["owner"] = owner_input.lower()
                save_state()
                stage = None
                send(chat["id"], "Owner saved.", menu())
            elif text:
                send(chat["id"], "Use buttons or /menu.", menu())


app = Flask(__name__)


@app.get("/")
@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "igbot"}), 200


_controller_thread = None
_controller_lock = threading.Lock()


def start_bot_background():
    global _controller_thread
    if not os.getenv("TG_BOT_TOKEN") or not os.getenv("TG_ADMIN_ID"):
        return None
    with _controller_lock:
        if _controller_thread is None or not _controller_thread.is_alive():
            _controller_thread = threading.Thread(target=main, name="telegram-controller", daemon=True)
            _controller_thread.start()
    return _controller_thread


start_bot_background()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
