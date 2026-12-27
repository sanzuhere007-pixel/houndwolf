import os
import threading
import time
import unicodedata
import requests
from flask import Flask, jsonify
from instagrapi import Client

app = Flask(__name__)

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_ADMIN_ID = int(os.environ.get("TG_ADMIN_ID", "0") or "0")
IG_SESSION_ID = os.environ.get("IG_SESSION_ID", "").strip()
IG_POLL_SEC = max(5.0, float(os.environ.get("IG_POLL_SEC", "5.0")))
RLOOP_DELAY_SEC = max(4.0, float(os.environ.get("RLOOP_DELAY_SEC", "4.0")))
IG_THREADS_AMOUNT = max(20, int(os.environ.get("IG_THREADS_AMOUNT", "30") or "30"))

TG_API = f"https://api.telegram.org/bot{TG_BOT_TOKEN}" if TG_BOT_TOKEN else ""

state_lock = threading.Lock()
boot_lock = threading.Lock()
bg_started = False
boot_notified = False
tg_offset = 0

ig_client = None
ig_username = None
loop_jobs = {}  # key -> {"stop_event": Event, "target": str, "mode": str, "variants": list, "thread": Thread}
awaiting_session = set()  # chat_ids waiting for direct session ID input after Start/Stop
awaiting_swipe_text = {}  # chat_id -> {'target': str, 'job_key': str, 'label': str}
awaiting_rloop_text = {}  # chat_id -> {'gc_name': str, 'job_key': str}


def log_msg(msg: str):
    print(f"[UV-Bot] {msg}", flush=True)


def tg_send(chat_id: int, text: str, reply_markup: dict | None = None):
    if not TG_API or not chat_id:
        return
    payload = {"chat_id": chat_id, "text": text[:4000]}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        requests.post(f"{TG_API}/sendMessage", json=payload, timeout=15)
    except Exception:
        pass


def tg_answer_callback(callback_id: str, text: str = ""):
    if not TG_API or not callback_id:
        return
    try:
        requests.post(
            f"{TG_API}/answerCallbackQuery",
            json={"callback_query_id": callback_id, "text": text[:200]},
            timeout=10,
        )
    except Exception:
        pass


def start_only_markup():
    return {
        "inline_keyboard": [
            [{"text": "Start", "callback_data": "session_start"}],
        ]
    }


def enter_session_markup():
    return {
        "inline_keyboard": [
            [{"text": "session id", "callback_data": "session_enter"}],
        ]
    }


def active_session_markup():
    return {
        "inline_keyboard": [
            [
                {"text": "Status", "callback_data": "session_status"},
                {"text": "Stop", "callback_data": "session_stop"},
            ]
        ]
    }


def session_controls_markup():
    with state_lock:
        logged_in = ig_client is not None
        waiting = TG_ADMIN_ID in awaiting_session
    if logged_in:
        return active_session_markup()
    if waiting:
        return enter_session_markup()
    return start_only_markup()


def notify_admin(reason: str):
    tg_send(
        TG_ADMIN_ID,
        f"UV-Bot alert: {reason}",
        reply_markup=start_only_markup(),
    )


def login_ig_session(session_id: str) -> str:
    global ig_client, ig_username
    client = Client()
    client.delay_range = [1, 3]
    client.login_by_sessionid(session_id)
    info = client.account_info()
    with state_lock:
        ig_client = client
        ig_username = getattr(info, "username", "logged_in")
    return ig_username


def clear_ig_session():
    global ig_client, ig_username
    stop_jobs_by_mode(None)
    with state_lock:
        ig_client = None
        ig_username = None


def find_target_user_id(client: Client, target: str) -> str:
    clean = target.lstrip("@").strip()
    return str(client.user_id_from_username(clean))


def _norm_title(val: str) -> str:
    s = unicodedata.normalize("NFKC", str(val or "")).strip().lower()
    return re.sub(r"\s+", " ", s)


def _norm_ascii_title(val: str) -> str:
    s = _norm_title(val)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _fetch_threads_safe(client: Client, amount: int):
    threads = []
    seen_ids = set()
    for folder in (None, "pending"):
        try:
            if folder is None:
                batch = client.direct_threads(amount=amount)
            else:
                batch = client.direct_threads(amount=amount, selected_filter=folder)
        except TypeError:
            if folder is not None:
                continue
            batch = client.direct_threads(amount=amount)
        except Exception:
            continue
        for t in batch or []:
            tid = str(getattr(t, "id", "") or "")
            if tid and tid in seen_ids:
                continue
            if tid:
                seen_ids.add(tid)
            threads.append(t)
    return threads


def find_gc_thread_id(client: Client, gc_name: str):
    raw_tid = gc_name.strip()
    if raw_tid.isdigit():
        return int(raw_tid)

    wanted = _norm_title(gc_name)
    wanted_ascii = _norm_ascii_title(gc_name)
    threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT)
    for t in threads:
        title = _norm_title(getattr(t, "thread_title", "") or "")
        if title and title == wanted:
            tid = str(getattr(t, "id", "") or "")
            if tid.isdigit():
                return int(tid)
    for t in threads:
        title = _norm_title(getattr(t, "thread_title", "") or "")
        if wanted and wanted in title:
            tid = str(getattr(t, "id", "") or "")
            if tid.isdigit():
                return int(tid)
    if wanted_ascii:
        for t in threads:
            title_ascii = _norm_ascii_title(getattr(t, "thread_title", "") or "")
            if title_ascii and (wanted_ascii == title_ascii or wanted_ascii in title_ascii):
                tid = str(getattr(t, "id", "") or "")
                if tid.isdigit():
                    return int(tid)
    return None


def find_gc_thread_for_member_op(client: Client, gc_name: str | None = None):
    threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT)
    if gc_name:
        wanted = _norm_title(gc_name)
        wanted_ascii = _norm_ascii_title(gc_name)
        for t in threads:
            title = _norm_title(getattr(t, "thread_title", "") or "")
            if title and title == wanted:
                return t
        for t in threads:
            title = _norm_title(getattr(t, "thread_title", "") or "")
            if wanted and wanted in title:
                return t
        if wanted_ascii:
            for t in threads:
                title_ascii = _norm_ascii_title(getattr(t, "thread_title", "") or "")
                if title_ascii and (wanted_ascii == title_ascii or wanted_ascii in title_ascii):
                    return t
        return None
    for t in threads:
        users = getattr(t, "users", None) or []
        if getattr(t, "is_group", False) or len(users) > 1:
            return t
    return threads[0] if threads else None



def ig_gc_swipe_worker(job_key: str, target_username: str, variants: list, stop_event: threading.Event):
    seen_ids = set()
    variant_idx = 0
    exit_reason = "stopped"
    is_global = target_username == "*"

    try:
        with state_lock:
            client = ig_client
        if client is None:
            exit_reason = "no active IG session"
            return

        my_user_id = str(client.user_id)
        target_user_id = None if is_global else find_target_user_id(client, target_username)

        # Baseline snapshot so old messages do not trigger swipes
        threads = client.direct_threads(amount=20)
        for t in threads:
            for m in getattr(t, "messages", []) or []:
                seen_ids.add(str(getattr(m, "id", "")))

        while not stop_event.is_set():
            try:
                threads = client.direct_threads(amount=20)
                for t in threads:
                    thread_id = str(getattr(t, "id", ""))
                    messages = list(reversed(getattr(t, "messages", []) or []))
                    for m in messages:
                        msg_id = str(getattr(m, "id", ""))
                        if not msg_id or msg_id in seen_ids:
                            continue
                        seen_ids.add(msg_id)

                        sender_id = str(getattr(m, "user_id", ""))
                        # Skip self messages to prevent infinite swipe loops
                        if sender_id == my_user_id:
                            continue

                        should_swipe = is_global or (sender_id == target_user_id)
                        if should_swipe:
                            text = variants[variant_idx % len(variants)]
                            variant_idx += 1
                            client.direct_send(
                                text,
                                thread_ids=[int(thread_id)] if thread_id.isdigit() else None,
                                reply_to_message_id=msg_id,
                            )
                            time.sleep(2.0)
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    label = "ALL" if is_global else f"@{target_username}"
                    exit_reason = f"IG auth/challenge error for {label}: {exc}"
                    return
                log_msg(f"swipe poll error ({target_username}): {exc}")
                time.sleep(max(IG_POLL_SEC, 8.0))
                continue

            stop_event.wait(IG_POLL_SEC)
    except Exception as exc:
        label = "ALL" if is_global else f"@{target_username}"
        exit_reason = f"worker crash for {label}: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)


def get_latest_gc_message_id(client: Client, thread_id: int) -> str | None:
    try:
        thread = client.direct_thread(thread_id)
        msgs = getattr(thread, "messages", None) or []
        if msgs:
            mid = str(getattr(msgs[0], "id", "") or "")
            if mid:
                return mid
    except Exception:
        pass
    try:
        threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT)
        for t in threads:
            if str(getattr(t, "id", "")) == str(thread_id):
                msgs = getattr(t, "messages", None) or []
                if msgs:
                    mid = str(getattr(msgs[0], "id", "") or "")
                    if mid:
                        return mid
    except Exception:
        pass
    return None


def ig_rloop_worker(job_key: str, gc_name: str, variants: list, stop_event: threading.Event):
    variant_idx = 0
    exit_reason = "stopped"
    thread_id = None

    try:
        with state_lock:
            client = ig_client
        if client is None:
            exit_reason = "no active IG session"
            return

        thread_id = find_gc_thread_id(client, gc_name)
        if thread_id is None:
            exit_reason = f"GC not found in top {IG_THREADS_AMOUNT} inbox threads: {gc_name}"
            log_msg(exit_reason)
            return

        while not stop_event.is_set():
            try:
                text = variants[variant_idx % len(variants)]
                variant_idx += 1
                latest_msg_id = get_latest_gc_message_id(client, thread_id)
                if not latest_msg_id:
                    stop_event.wait(RLOOP_DELAY_SEC)
                    continue
                client.direct_send(
                    text,
                    thread_ids=[thread_id],
                    reply_to_message_id=latest_msg_id,
                )
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    exit_reason = f"IG auth/challenge error in rloop ({gc_name}): {exc}"
                    return
                log_msg(f"rloop send error ({gc_name}): {exc}")
                time.sleep(max(RLOOP_DELAY_SEC, 6.0))
                continue

            stop_event.wait(RLOOP_DELAY_SEC)
    except Exception as exc:
        exit_reason = f"rloop crash for {gc_name}: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)


def stop_jobs_by_mode(mode: str | None = None) -> int:
    with state_lock:
        if mode is None:
            jobs = list(loop_jobs.values())
            loop_jobs.clear()
        else:
            keys = [k for k, v in loop_jobs.items() if v.get("mode") == mode]
            jobs = [loop_jobs.pop(k) for k in keys]
    for job in jobs:
        job["stop_event"].set()
    return len(jobs)


def parse_gc_and_variants(raw_arg: str):
    if "|" in raw_arg:
        parts = [p.strip() for p in raw_arg.split("|")]
        gc_name = parts[0]
        variants = [v for v in parts[1:] if v]
        return gc_name, variants
    tokens = raw_arg.rsplit(maxsplit=1)
    if len(tokens) < 2:
        return tokens[0].strip(), []
    return tokens[0].strip(), [tokens[1].strip()]


def parse_user_and_gc(raw_arg: str):
    parts = [p.strip() for p in raw_arg.split("|", maxsplit=1)]
    user = parts[0].lstrip("@").strip()
    gc_name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    return user, gc_name


def send_help(chat_id: int):
    tg_send(
        chat_id,
        "!swipe @username text | text2  (or !swipe text | text2)\n"
        "!rloop gc name text\n"
        "!du\n"
        "!ru\n"
        "!add @username\n"
        "!kick @username",
        reply_markup=session_controls_markup(),
    )


def apply_session_id(chat_id: int, sid: str):
    clean_sid = sid.strip()
    if clean_sid.lower().startswith("session id"):
        clean_sid = clean_sid.split(":", 1)[-1].strip()
    if not clean_sid:
        tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
        return
    tg_send(chat_id, "logging in", reply_markup=enter_session_markup())
    try:
        user = login_ig_session(clean_sid)
        with state_lock:
            awaiting_session.discard(chat_id)
        tg_send(chat_id, f"IG session active: @{user}", reply_markup=active_session_markup())
    except Exception as exc:
        tg_send(chat_id, f"Session login failed: {exc}", reply_markup=enter_session_markup())


def start_rloop_loop(chat_id: int, gc_name: str, job_key: str, variants: list):
    with state_lock:
        old = loop_jobs.pop(job_key, None)
        if old:
            old["stop_event"].set()
        stop_event = threading.Event()
        worker = threading.Thread(
            target=ig_rloop_worker,
            args=(job_key, gc_name, variants, stop_event),
            daemon=True,
        )
        loop_jobs[job_key] = {
            "mode": "rloop",
            "stop_event": stop_event,
            "target": gc_name,
            "variants": variants,
            "thread": worker,
        }
    worker.start()
    tg_send(chat_id, f"Started 4s rloop on GC '{gc_name}' ({len(variants)} variant(s)). Stop with !ru.")


def start_swipe_loop(chat_id: int, target: str, job_key: str, label: str, variants: list):
    with state_lock:
        old = loop_jobs.pop(job_key, None)
        if old:
            old["stop_event"].set()
        stop_event = threading.Event()
        worker = threading.Thread(
            target=ig_gc_swipe_worker,
            args=(job_key, target, variants, stop_event),
            daemon=True,
        )
        loop_jobs[job_key] = {
            "mode": "swipe",
            "stop_event": stop_event,
            "target": target,
            "variants": variants,
            "thread": worker,
        }
    worker.start()
    tg_send(chat_id, f"Started non-stop swipe on {label} ({len(variants)} variants). Stop with !du.")


def handle_command(chat_id: int, text: str):
    raw = text.strip()
    parts = raw.split(maxsplit=1)
    if not parts:
        return
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/start":
        with state_lock:
            awaiting_session.discard(chat_id)
        tg_send(chat_id, "UV-Bot ready", reply_markup=start_only_markup())
        return

    if cmd == "!help":
        send_help(chat_id)
        return

    if cmd == "!gcs":
        with state_lock:
            client = ig_client
        if client is None:
            tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
            return
        try:
            threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT)
            lines = []
            for t in threads[:15]:
                tid = str(getattr(t, "id", "") or "")
                title = str(getattr(t, "thread_title", "") or "").strip() or "(no title)"
                lines.append(f"{tid} -> {title[:60]}")
            tg_send(chat_id, "\n".join(lines) if lines else "No threads found.")
        except Exception as exc:
            tg_send(chat_id, f"!gcs failed: {exc}")
        return

    if cmd == "!status":
        with state_lock:
            active = []
            for j in loop_jobs.values():
                if j.get("mode") == "rloop":
                    active.append(f"rloop:{j['target']}")
                elif j["target"] == "*":
                    active.append("swipe:ALL (*)")
                else:
                    active.append(f"swipe:@{j['target']}")
            user = ig_username
            waiting = chat_id in awaiting_session
        tg_send(
            chat_id,
            f"Session: {user or 'none'}\n"
            f"Awaiting session id: {'yes' if waiting else 'no'}\n"
            f"Poll: {IG_POLL_SEC}s | Rloop delay: {RLOOP_DELAY_SEC}s\n"
            f"Active loops: {', '.join(active) if active else 'none'}",
            reply_markup=session_controls_markup(),
        )

    elif cmd in ("!session", "/session"):
        if not arg:
            with state_lock:
                awaiting_session.add(chat_id)
            tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
            return
        apply_session_id(chat_id, arg)

    elif cmd == "!swipe":
        with state_lock:
            client_ready = ig_client is not None
        if not client_ready:
            tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
            return
        if not arg:
            tg_send(chat_id, "!swipe @username text | text2  (or !swipe text | text2)")
            return

        if arg.startswith("@"):
            sub = arg.split(maxsplit=1)
            target = sub[0].lstrip("@").strip()
            if not target:
                tg_send(chat_id, "!swipe @username text | text2")
                return
            job_key = f"swipe:{target.lower()}"
            label = f"@{target}"
            if len(sub) < 2 or not sub[1].strip():
                with state_lock:
                    awaiting_swipe_text[chat_id] = {
                        "target": target,
                        "job_key": job_key,
                        "label": label,
                    }
                tg_send(chat_id, "send text :")
                return
            raw_variants = sub[1]
        else:
            target = "*"
            raw_variants = arg
            job_key = "swipe:*"
            label = "ALL (everyone)"

        variants = [v.strip() for v in raw_variants.split("|") if v.strip()]
        if not variants:
            tg_send(chat_id, "send text :")
            return

        start_swipe_loop(chat_id, target, job_key, label, variants)

    elif cmd == "!rloop":
        with state_lock:
            client_ready = ig_client is not None
        if not client_ready:
            tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
            return
        if not arg:
            tg_send(chat_id, "!rloop gc name text")
            return

        if "|" in arg:
            gc_name, variants = parse_gc_and_variants(arg)
            if not gc_name:
                tg_send(chat_id, "!rloop gc name")
                return
            job_key = f"rloop:{gc_name.lower()}"
            if not variants:
                with state_lock:
                    awaiting_rloop_text[chat_id] = {"gc_name": gc_name, "job_key": job_key}
                tg_send(chat_id, "send text :")
                return
            start_rloop_loop(chat_id, gc_name, job_key, variants)
        else:
            gc_name = arg.strip()
            if not gc_name:
                tg_send(chat_id, "!rloop gc name")
                return
            job_key = f"rloop:{gc_name.lower()}"
            with state_lock:
                awaiting_rloop_text[chat_id] = {"gc_name": gc_name, "job_key": job_key}
            tg_send(chat_id, "send text :")

    elif cmd == "!ru":
        count = stop_jobs_by_mode("rloop")
        tg_send(chat_id, f"Stopped {count} active rloop(s).")

    elif cmd == "!du":
        count = stop_jobs_by_mode("swipe")
        tg_send(chat_id, f"Stopped {count} active swipe loop(s).")

    elif cmd == "!kick":
        with state_lock:
            client = ig_client
        if client is None:
            tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
            return
        if not arg:
            tg_send(chat_id, "!kick @username")
            return
        user, gc_name = parse_user_and_gc(arg)
        if not user:
            tg_send(chat_id, "!kick @username")
            return
        try:
            title = kick_user_from_gc(client, user, gc_name)
            tg_send(chat_id, f"Removed @{user} from GC '{title}'.")
        except Exception as exc:
            tg_send(chat_id, f"Kick failed for @{user}: {exc}")

    elif cmd == "!add":
        with state_lock:
            client = ig_client
        if client is None:
            tg_send(chat_id, "session id :", reply_markup=session_controls_markup())
            return
        if not arg:
            tg_send(chat_id, "!add @username")
            return
        user, gc_name = parse_user_and_gc(arg)
        if not user:
            tg_send(chat_id, "!add @username")
            return
        try:
            title = add_user_to_gc(client, user, gc_name)
            tg_send(chat_id, f"Added @{user} to GC '{title}'.")
        except Exception as exc:
            tg_send(chat_id, f"Add failed for @{user}: {exc}")


def handle_callback(callback_query: dict):
    cb_id = callback_query.get("id", "")
    data = (callback_query.get("data") or "").strip()
    msg = callback_query.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = (callback_query.get("from") or {}).get("id")

    if user_id != TG_ADMIN_ID or not chat_id:
        tg_answer_callback(cb_id, "Unauthorized")
        return

    if data == "session_start":
        with state_lock:
            awaiting_session.discard(chat_id)
        tg_answer_callback(cb_id, "Tap session id")
        tg_send(chat_id, "Tap session id to enter it:", reply_markup=enter_session_markup())
    elif data == "session_enter":
        with state_lock:
            awaiting_session.add(chat_id)
        tg_answer_callback(cb_id, "Send session id")
        tg_send(chat_id, "session id :", reply_markup=enter_session_markup())
    elif data == "session_status":
        with state_lock:
            active = []
            for j in loop_jobs.values():
                if j.get("mode") == "rloop":
                    active.append(f"rloop:{j['target']}")
                elif j["target"] == "*":
                    active.append("swipe:ALL (*)")
                else:
                    active.append(f"swipe:@{j['target']}")
            user = ig_username
        tg_answer_callback(cb_id, "Status")
        tg_send(
            chat_id,
            f"Session: {user or 'none'}\n"
            f"Poll: {IG_POLL_SEC}s | Rloop delay: {RLOOP_DELAY_SEC}s\n"
            f"Active loops: {', '.join(active) if active else 'none'}",
            reply_markup=active_session_markup(),
        )
    elif data == "session_stop":
        with state_lock:
            awaiting_session.discard(chat_id)
        clear_ig_session()
        tg_answer_callback(cb_id, "Session stopped")
        tg_send(chat_id, "IG session stopped and all loops cleared.", reply_markup=start_only_markup())


def poll_telegram():
    global tg_offset
    if not TG_API:
        return
    while True:
        try:
            resp = requests.get(
                f"{TG_API}/getUpdates",
                params={
                    "offset": tg_offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=35,
            )
            data = resp.json()
            if not data.get("ok"):
                time.sleep(3)
                continue

            for upd in data.get("result", []):
                tg_offset = int(upd["update_id"]) + 1

                cb = upd.get("callback_query")
                if cb:
                    handle_callback(cb)
                    continue

                msg = upd.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                user_id = (msg.get("from") or {}).get("id")
                text = (msg.get("text") or "").strip()
                if user_id != TG_ADMIN_ID or not chat_id or not text:
                    continue

                if text.startswith("!") or text.lower().startswith("/start") or text.lower().startswith("/session"):
                    handle_command(chat_id, text)
                else:
                    with state_lock:
                        pending_rloop = awaiting_rloop_text.pop(chat_id, None)
                        pending_swipe = awaiting_swipe_text.pop(chat_id, None)
                        waiting = chat_id in awaiting_session
                    if pending_rloop:
                        variants = [v.strip() for v in text.split("|") if v.strip()]
                        if not variants:
                            with state_lock:
                                awaiting_rloop_text[chat_id] = pending_rloop
                            tg_send(chat_id, "send text :")
                            continue
                        start_rloop_loop(
                            chat_id,
                            pending_rloop["gc_name"],
                            pending_rloop["job_key"],
                            variants,
                        )
                    elif pending_swipe:
                        variants = [v.strip() for v in text.split("|") if v.strip()]
                        if not variants:
                            with state_lock:
                                awaiting_swipe_text[chat_id] = pending_swipe
                            tg_send(chat_id, "send text :")
                            continue
                        start_swipe_loop(
                            chat_id,
                            pending_swipe["target"],
                            pending_swipe["job_key"],
                            pending_swipe["label"],
                            variants,
                        )
                    elif waiting:
                        apply_session_id(chat_id, text)
        except Exception:
            time.sleep(3)


def ensure_background_started():
    global bg_started, boot_notified
    with boot_lock:
        if not bg_started:
            bg_started = True
            threading.Thread(target=poll_telegram, daemon=True).start()
            if IG_SESSION_ID:
                try:
                    login_ig_session(IG_SESSION_ID)
                except Exception:
                    pass
        if not boot_notified:
            boot_notified = True
            notify_admin("Render container booted/restarted (RAM loops cleared).")


@app.before_request
def _before_request():
    ensure_background_started()


@app.route("/")
def root():
    ensure_background_started()
    return jsonify({"status": "ok", "service": "UV-Bot"}), 200


@app.route("/health")
def health():
    ensure_background_started()
    with state_lock:
        active_count = len(loop_jobs)
        logged_in = ig_client is not None
    return jsonify({"status": "ok", "ig_logged_in": logged_in, "active_loops": active_count}), 200


# Start background thread on Gunicorn import as well (-w 1)
ensure_background_started()
