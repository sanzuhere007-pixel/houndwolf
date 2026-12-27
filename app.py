import os
import random
import re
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
IG_POLL_SEC = max(0.1, float(os.environ.get("IG_POLL_SEC", "0.25")))
RLOOP_DELAY_SEC = max(2.0, float(os.environ.get("RLOOP_DELAY_SEC", "2.0")))
CN_DELAY_SEC = max(2.0, float(os.environ.get("CN_DELAY_SEC", "3.0")))
IG_THREADS_AMOUNT = max(2, int(os.environ.get("IG_THREADS_AMOUNT", "4") or "4"))
IG_OWNER_USERNAME = os.environ.get("IG_OWNER_USERNAME", "").strip().lstrip("@").lower()

TG_API = f"https://api.telegram.org/bot{TG_BOT_TOKEN}" if TG_BOT_TOKEN else ""

state_lock = threading.Lock()
boot_lock = threading.Lock()
bg_started = False
boot_notified = False
tg_offset = 0

ig_client = None
ig_username = None
loop_jobs = {}  # key -> {"stop_event": Event, "target": str, "mode": str, "variants": list, "thread": Thread}
awaiting_session = set()  # chat_ids waiting for session id on Telegram
awaiting_owner_id = set()  # chat_ids waiting for IG owner username/id after session login
awaiting_swipe_text = {}  # thread_id -> {'target': str, 'job_key': str, 'label': str}
awaiting_rloop_text = {}  # thread_id -> {'gc_name': str, 'job_key': str}
awaiting_cn_text = {}  # thread_id -> {'gc_name': str, 'job_key': str}
awaiting_start_text = {}  # thread_id -> {'job_key': str, 'thread_id': str}
awaiting_autoreply_text = {}  # thread_id -> {'job_key': str}
ig_seen_msg_ids = set()
ig_owner_username = IG_OWNER_USERNAME
ig_owner_user_id = None
_uid_cache = {}
_uname_cache = {}


def _resolve_target_username(client: Client, target: str) -> str:
    clean = str(target or "").lstrip("@").strip().lower()
    if not clean or clean == "*":
        return ""
    if clean in _uname_cache:
        return _uname_cache[clean]
    if clean.isdigit():
        try:
            info = client.user_info(int(clean))
            uname = str(getattr(info, "username", "") or "").strip().lstrip("@").lower()
            if uname:
                _uname_cache[clean] = uname
                return uname
        except Exception:
            pass
        return clean
    _uname_cache[clean] = clean
    return clean


def _format_tagged_reply(text: str, mention_username: str) -> str:
    body = str(text or "").strip()
    uname = str(mention_username or "").lstrip("@").strip()
    if not uname:
        return body
    tag = f"@{uname}"
    if body.lower().startswith(tag.lower()):
        return body
    return f"{tag} {body}".strip()[:3500]
_stfu_last = {}






_last_delay_ms = -1
_delay_lock = threading.Lock()

def _next_msg_delay(rate_streak: int = 0) -> float:
    global _last_delay_ms
    if rate_streak >= 3:
        lo, hi = 18000, 32000
    elif rate_streak == 2:
        lo, hi = 11000, 19000
    elif rate_streak == 1:
        lo, hi = 6500, 12500
    else:
        bucket = random.random()
        if bucket < 0.55:
            lo, hi = 1400, 3600
        elif bucket < 0.90:
            lo, hi = 3700, 7800
        else:
            lo, hi = 8000, 14500
    with _delay_lock:
        ms = random.randint(lo, hi)
        if ms == _last_delay_ms:
            ms = lo + ((ms - lo + 377) % (hi - lo + 1))
        _last_delay_ms = ms
    return ms / 1000.0

def _jitter_delay(min_s: float = 1.8, max_s: float = 5.4) -> float:
    return round(random.uniform(min_s, max_s), 3)


def _is_rate_limit_err(exc: Exception) -> bool:
    s = str(exc).lower()
    return any(k in s for k in ("429", "feedback_required", "rate limit", "too many requests", "wait a few minutes", "try again later", "spam"))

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
    return {"inline_keyboard": [[{"text": "Start", "callback_data": "session_start"}]]}


def enter_session_markup():
    return {"inline_keyboard": [[{"text": "session id", "callback_data": "session_enter"}]]}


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
    tg_send(TG_ADMIN_ID, f"UV-Bot alert: {reason}", reply_markup=start_only_markup())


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


def clear_ig_session():
    global ig_client, ig_username, ig_owner_user_id
    stop_jobs_by_mode(None)
    with state_lock:
        ig_client = None
        ig_username = None
        ig_owner_user_id = None
        awaiting_swipe_text.clear()
        awaiting_rloop_text.clear()
        awaiting_cn_text.clear()
        awaiting_start_text.clear()
        awaiting_autoreply_text.clear()


def login_ig_session(session_id: str) -> str:
    global ig_client, ig_username, ig_seen_msg_ids
    client = Client()
    client.delay_range = [1, 3]
    client.login_by_sessionid(session_id)
    info = client.account_info()
    with state_lock:
        ig_client = client
        ig_username = getattr(info, "username", "logged_in")
        ig_seen_msg_ids.clear()
    return ig_username


def set_ig_owner(client: Client | None, raw_owner: str) -> str:
    global ig_owner_username, ig_owner_user_id
    clean = str(raw_owner or "").strip().lstrip("@").lower()
    if not clean:
        return ""
    if clean.isdigit():
        ig_owner_user_id = clean
        return clean
    ig_owner_username = clean
    ig_owner_user_id = None
    if client is not None:
        try:
            resolved = str(client.user_id_from_username(clean) or "").strip()
            if resolved:
                ig_owner_user_id = resolved
                return resolved
        except Exception:
            pass
    return clean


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
            awaiting_owner_id.add(chat_id)
        tg_send(
            chat_id,
            f"IG session active: @{user}\nowner id :",
            reply_markup=active_session_markup(),
        )
    except Exception as exc:
        tg_send(chat_id, f"Session login failed: {exc}", reply_markup=enter_session_markup())


def send_tg_status(chat_id: int):
    with state_lock:
        active = [f"{j.get('mode')}:{j['target']}" for j in loop_jobs.values()]
        user = ig_username
        owner = ig_owner_user_id or ig_owner_username or (user or "none")
    session_line = f"Session: @{user}\n" if user else "Session: none\n"
    tg_send(
        chat_id,
        f"{session_line}"
        f"Owner: {owner}\n"
        f"Active loops: {', '.join(active) if active else 'none'}",
        reply_markup=session_controls_markup(),
    )


def _norm_title(val: str) -> str:
    s = unicodedata.normalize("NFKC", str(val or "")).strip().lower()
    return re.sub(r"\s+", " ", s)


def _norm_ascii_title(val: str) -> str:
    s = _norm_title(val)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _is_group_thread(thread) -> bool:
    users = getattr(thread, "users", None) or []
    return bool(getattr(thread, "is_group", False)) or len(users) > 1


_last_pending_fetch = 0.0

def _fetch_threads_safe(client: Client, amount: int, include_pending: bool = False):
    global _last_pending_fetch
    threads = []
    seen_ids = set()
    folders = [None]
    now = time.monotonic()
    if include_pending or (now - _last_pending_fetch > 30.0):
        folders.append("pending")
        _last_pending_fetch = now
    for folder in folders:
        try:
            batch = (
                client.direct_threads(amount=amount)
                if folder is None
                else client.direct_threads(amount=amount, selected_filter=folder)
            )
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
        if title and title == wanted and str(getattr(t, "id", "") or "").isdigit():
            return int(t.id)
    for t in threads:
        title = _norm_title(getattr(t, "thread_title", "") or "")
        if wanted and wanted in title and str(getattr(t, "id", "") or "").isdigit():
            return int(t.id)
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
        tid = find_gc_thread_id(client, gc_name)
        if tid is not None:
            for t in threads:
                if str(getattr(t, "id", "")) == str(tid):
                    return t
        return None
    for t in threads:
        if _is_group_thread(t):
            return t
    return threads[0] if threads else None


def _ig_send_quoted_via_private(client: Client, text: str, thread_id: int, reply_to_message_id: str):
    """Send an Instagram Direct text message with a real quoted reply payload (replied_to_item_id)."""
    msg_id = str(reply_to_message_id).strip()
    client_ctx = str(int(time.time() * 1_000_000))
    payloads = [
        (
            "direct_v2/threads/broadcast/text/",
            {
                "thread_ids": f"[{thread_id}]",
                "client_context": client_ctx,
                "action": "send_item",
                "text": text,
                "replied_to_item_id": msg_id,
            },
        ),
        (
            "direct_v2/threads/broadcast/text/",
            {
                "thread_ids": f"[{thread_id}]",
                "client_context": client_ctx,
                "action": "send_item",
                "text": text,
                "replied_to_message": f'{{"item_id":"{msg_id}"}}',
            },
        ),
    ]
    last_exc = None
    for endpoint, data in payloads:
        try:
            return client.private_request(endpoint, data=data)
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"quoted private_request failed: {last_exc}")


def send_direct_reply(client: Client, text: str, thread_id: int, reply_to_message=None, reply_to_message_id=None):
    msg_text = str(text or "")
    if not msg_text:
        return None
    tid = int(thread_id)
    if reply_to_message is None and reply_to_message_id is not None:
        reply_to_message = reply_to_message_id
    target_id = None
    if reply_to_message is not None:
        target_id = str(reply_to_message if isinstance(reply_to_message, (str, int)) else getattr(reply_to_message, "id", "") or "").strip()
        dm_obj = reply_to_message
        if isinstance(reply_to_message, (str, int)):
            dm_obj = None
            for fn_name in ("direct_message", "direct_thread"):
                fn = getattr(client, fn_name, None)
                if not callable(fn):
                    continue
                try:
                    if fn_name == "direct_message":
                        dm_obj = fn(tid, int(target_id))
                    else:
                        th = fn(tid)
                        for m in getattr(th, "messages", None) or []:
                            if str(getattr(m, "id", "") or "") == target_id:
                                dm_obj = m
                                break
                    if dm_obj is not None:
                        break
                except Exception:
                    continue
        if dm_obj is not None:
            for kw in ("reply_to_message", "reply_to_message_id", "replied_to_item_id"):
                val = dm_obj if kw == "reply_to_message" else str(getattr(dm_obj, "id", reply_to_message))
                try:
                    return client.direct_send(msg_text, thread_ids=[tid], **{kw: val})
                except TypeError:
                    continue
                except Exception as exc:
                    log_msg(f"quoted send({kw}) failed: {exc}")
                    break
        if target_id:
            try:
                return _ig_send_quoted_via_private(client, msg_text, tid, target_id)
            except Exception as exc:
                log_msg(f"quoted private fallback failed: {exc}")
    return client.direct_send(msg_text, thread_ids=[tid])


def _ig_send_normal(client: Client, thread_id: str, text: str):
    if text and str(thread_id).isdigit():
        try:
            client.direct_send(str(text), thread_ids=[int(thread_id)])
        except Exception as exc:
            log_msg(f"IG normal send failed: {exc}")


def _ig_send_reply(client: Client, thread_id: str, text: str, reply_to_message_id: str | None = None):
    if text and thread_id.isdigit():
        try:
            send_direct_reply(client, text, int(thread_id), reply_to_message_id=reply_to_message_id)
        except Exception as exc:
            log_msg(f"IG reply failed: {exc}")


def find_target_user_id(client: Client, target: str) -> str:
    clean = target.lstrip("@").strip().lower()
    if clean.isdigit():
        return clean
    if clean in _uid_cache:
        return _uid_cache[clean]
    uid = str(client.user_id_from_username(clean))
    _uid_cache[clean] = uid
    return uid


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
    for t in _fetch_threads_safe(client, IG_THREADS_AMOUNT):
        if str(getattr(t, "id", "")) == str(thread_id):
            msgs = getattr(t, "messages", None) or []
            if msgs:
                mid = str(getattr(msgs[0], "id", "") or "")
                if mid:
                    return mid
    return None


def ig_gc_swipe_worker(job_key: str, target_username: str, variants: list, stop_event: threading.Event):
    seen_ids = set()
    variant_idx = 0
    exit_reason = "stopped"
    is_rloop = str(job_key).startswith("rloop:")
    is_global = target_username == "*"
    last_target_msg = {}  # thread_id -> msg_id
    last_target_uname = {}  # thread_id -> username
    sent_count = 0
    rate_streak = 0
    last_log = time.monotonic()
    try:
        with state_lock:
            client = ig_client
        if client is None:
            return
        my_user_id = str(client.user_id)
        target_user_id = None
        mention_uname = "" if (not is_rloop or is_global) else _resolve_target_username(client, target_username)
        if not is_global:
            try:
                target_user_id = find_target_user_id(client, target_username)
            except Exception as exc:
                log_msg(f"target lookup failed ({target_username}): {exc}")
                target_user_id = None
        for t in _fetch_threads_safe(client, IG_THREADS_AMOUNT, include_pending=False):
            tid = str(getattr(t, "id", ""))
            msgs = getattr(t, "messages", []) or []
            users_map = {
                str(getattr(u, "pk", "") or getattr(u, "id", "") or ""): str(getattr(u, "username", "") or "").strip().lstrip("@").lower()
                for u in (getattr(t, "users", None) or [])
            }
            if tid:
                for m in msgs:
                    uid = str(getattr(m, "user_id", "") or "")
                    if uid == my_user_id:
                        continue
                    if is_global or (target_user_id and uid == target_user_id):
                        mid = str(getattr(m, "id", "") or "")
                        if mid:
                            last_target_msg[tid] = mid
                            if is_rloop:
                                uname = users_map.get(uid) or _resolve_target_username(client, uid)
                                if uname:
                                    last_target_uname[tid] = uname
                            break
        while not stop_event.is_set():
            try:
                with state_lock:
                    client = ig_client
                if client is None:
                    return
                if not is_global and not target_user_id:
                    try:
                        target_user_id = find_target_user_id(client, target_username)
                    except Exception:
                        pass
                if is_rloop and not is_global and not mention_uname:
                    mention_uname = _resolve_target_username(client, target_username)
                threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT, include_pending=False)
                did_new = False
                for t in threads:
                    if stop_event.is_set():
                        return
                    if not _is_group_thread(t):
                        continue
                    thread_id = str(getattr(t, "id", ""))
                    if not thread_id.isdigit():
                        continue
                    tid_int = int(thread_id)
                    msgs = getattr(t, "messages", []) or []
                    users_map = {
                        str(getattr(u, "pk", "") or getattr(u, "id", "") or ""): str(getattr(u, "username", "") or "").strip().lstrip("@").lower()
                        for u in (getattr(t, "users", None) or [])
                    }
                    new_target_events = []
                    for m in reversed(msgs):
                        if stop_event.is_set():
                            return
                        msg_id = str(getattr(m, "id", ""))
                        if not msg_id:
                            continue
                        sender_id = str(getattr(m, "user_id", ""))
                        if sender_id == my_user_id:
                            continue
                        if is_global or (target_user_id and sender_id == target_user_id):
                            sender_uname = ""
                            if is_rloop:
                                sender_uname = (
                                    mention_uname
                                    or users_map.get(sender_id)
                                    or _resolve_target_username(client, sender_id)
                                )
                            last_target_msg[thread_id] = msg_id
                            if sender_uname:
                                last_target_uname[thread_id] = sender_uname
                            if msg_id not in seen_ids:
                                seen_ids.add(msg_id)
                                new_target_events.append((msg_id, sender_uname))
                    events_to_send = new_target_events
                    if not events_to_send and thread_id in last_target_msg:
                        events_to_send = [(last_target_msg[thread_id], last_target_uname.get(thread_id) or mention_uname)]
                    for msg_id, sender_uname in events_to_send:
                        if stop_event.is_set():
                            return
                        if new_target_events:
                            did_new = True
                        raw_text = variants[variant_idx % len(variants)]
                        variant_idx += 1
                        if is_rloop:
                            text = _format_tagged_reply(raw_text, sender_uname or mention_uname)
                        else:
                            text = str(raw_text or "").strip()
                        sent_ok = False
                        try:
                            send_direct_reply(client, text, tid_int, reply_to_message_id=msg_id)
                            sent_ok = True
                        except Exception as send_exc:
                            if _is_rate_limit_err(send_exc):
                                rate_streak = min(rate_streak + 1, 4)
                            log_msg(f"swipe send err ({target_username}): {send_exc}")
                            try:
                                _ig_send_quoted_via_private(client, text, tid_int, msg_id)
                                sent_ok = True
                            except Exception as fb_exc:
                                if _is_rate_limit_err(fb_exc):
                                    rate_streak = min(rate_streak + 1, 4)
                                log_msg(f"swipe fallback err ({target_username}): {fb_exc}")
                        if sent_ok:
                            sent_count += 1
                            rate_streak = max(0, rate_streak - 1)
                        delay_s = _next_msg_delay(rate_streak)
                        if stop_event.wait(delay_s):
                            return
                if not did_new and not last_target_msg:
                    if stop_event.wait(_next_msg_delay(rate_streak)):
                        return
                if time.monotonic() - last_log > 15.0:
                    last_log = time.monotonic()
                    log_msg(f"24/7 swipe active target={target_username} sent={sent_count} rate_streak={rate_streak}")
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    exit_reason = f"IG auth/challenge error: {exc}"
                    return
                rate_streak = min(rate_streak + 1, 4)
                log_msg(f"swipe poll error ({target_username}): {exc}")
                if stop_event.wait(_next_msg_delay(rate_streak)):
                    return
                continue
    except Exception as exc:
        exit_reason = f"swipe worker crash: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)

def ig_autoreply_worker(job_key: str, target_username: str, variants: list, stop_event: threading.Event):
    seen_ids = set()
    variant_idx = 0
    exit_reason = "stopped"
    last_msg_by_thread = {}  # thread_id -> msg_id
    sent_count = 0
    rate_streak = 0
    last_log = time.monotonic()
    try:
        with state_lock:
            client = ig_client
        if client is None:
            return
        my_user_id = str(client.user_id)
        for t in _fetch_threads_safe(client, IG_THREADS_AMOUNT, include_pending=False):
            tid = str(getattr(t, "id", "") or "")
            msgs = getattr(t, "messages", []) or []
            if tid:
                for m in msgs:
                    uid = str(getattr(m, "user_id", "") or "")
                    if uid and uid != my_user_id:
                        mid = str(getattr(m, "id", "") or "")
                        if mid:
                            last_msg_by_thread[tid] = mid
                            break
        while not stop_event.is_set():
            try:
                with state_lock:
                    client = ig_client
                if client is None:
                    return
                threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT, include_pending=False)
                for t in threads:
                    if stop_event.is_set():
                        return
                    if not _is_group_thread(t):
                        continue
                    thread_id = str(getattr(t, "id", "") or "")
                    if not thread_id.isdigit():
                        continue
                    tid_int = int(thread_id)
                    msgs = getattr(t, "messages", []) or []
                    new_mids = []
                    for m in reversed(msgs):
                        if stop_event.is_set():
                            return
                        msg_id = str(getattr(m, "id", "") or "")
                        if not msg_id:
                            continue
                        sender_id = str(getattr(m, "user_id", "") or "")
                        if sender_id == my_user_id:
                            continue
                        last_msg_by_thread[thread_id] = msg_id
                        if msg_id not in seen_ids:
                            seen_ids.add(msg_id)
                            new_mids.append(msg_id)
                    targets_to_reply = new_mids if new_mids else ([last_msg_by_thread[thread_id]] if thread_id in last_msg_by_thread else [])
                    for msg_id in targets_to_reply:
                        if stop_event.is_set():
                            return
                        text = str(variants[variant_idx % len(variants)] or "").strip()
                        variant_idx += 1
                        sent_ok = False
                        try:
                            send_direct_reply(client, text, tid_int, reply_to_message_id=msg_id)
                            sent_ok = True
                        except Exception as send_exc:
                            if _is_rate_limit_err(send_exc):
                                rate_streak = min(rate_streak + 1, 4)
                            log_msg(f"autoreply send err: {send_exc}")
                            try:
                                _ig_send_quoted_via_private(client, text, tid_int, msg_id)
                                sent_ok = True
                            except Exception as fb_exc:
                                if _is_rate_limit_err(fb_exc):
                                    rate_streak = min(rate_streak + 1, 4)
                                log_msg(f"autoreply fallback err: {fb_exc}")
                        if sent_ok:
                            sent_count += 1
                            rate_streak = max(0, rate_streak - 1)
                        if stop_event.wait(_next_msg_delay(rate_streak)):
                            return
                if time.monotonic() - last_log > 15.0:
                    last_log = time.monotonic()
                    log_msg(f"24/7 autoreply active sent={sent_count} rate_streak={rate_streak}")
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    exit_reason = f"IG auth/challenge error: {exc}"
                    return
                rate_streak = min(rate_streak + 1, 4)
                log_msg(f"autoreply poll error: {exc}")
                if stop_event.wait(_next_msg_delay(rate_streak)):
                    return
                continue
    except Exception as exc:
        exit_reason = f"autoreply worker crash: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)

def ig_rloop_worker(job_key: str, gc_name: str, variants: list, stop_event: threading.Event):
    variant_idx = 0
    exit_reason = "stopped"
    try:
        with state_lock:
            client = ig_client
        if client is None:
            return
        thread_id = find_gc_thread_id(client, gc_name)
        if thread_id is None:
            exit_reason = f"GC not found: {gc_name}"
            log_msg(exit_reason)
            return
        while not stop_event.is_set():
            try:
                text = variants[variant_idx % len(variants)]
                variant_idx += 1
                latest_msg_id = get_latest_gc_message_id(client, thread_id)
                if latest_msg_id:
                    send_direct_reply(client, text, thread_id, reply_to_message_id=latest_msg_id)
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    exit_reason = f"IG auth/challenge error in rloop: {exc}"
                    return
                log_msg(f"rloop send error ({gc_name}): {exc}")
                time.sleep(max(RLOOP_DELAY_SEC, 6.0))
                continue
            stop_event.wait(2.0)
    except Exception as exc:
        exit_reason = f"rloop crash: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)


def change_gc_title(client: Client, gc_name: str, new_title: str) -> str:
    thread = find_gc_thread_for_member_op(client, gc_name)
    thread_id = str(getattr(thread, "id", "") or "") if thread else str(find_gc_thread_id(client, gc_name) or "")
    if not thread_id:
        raise RuntimeError(f"GC not found: {gc_name}")
    title_val = str(new_title or "").strip()
    if not title_val:
        raise RuntimeError("Empty GC name")

    for mname in ("direct_thread_update_title", "direct_update_title"):
        fn = getattr(client, mname, None)
        if callable(fn):
            try:
                fn(int(thread_id), title_val)
                return title_val
            except Exception as exc:
                log_msg(f"{mname} fallback: {exc}")

    last_exc = None
    endpoints = (
        f"direct_v2/threads/{thread_id}/update_title/",
        f"direct_v2/threads/{thread_id}/update_group_title/",
    )
    for ep in endpoints:
        for payload in (
            {"title": title_val},
            {"thread_title": title_val},
        ):
            try:
                client.private_request(ep, data=payload)
                return title_val
            except Exception as exc:
                last_exc = exc

    raise RuntimeError(f"Title update failed for {thread_id}: {last_exc}")


def ig_cn_loop_worker(job_key: str, gc_name: str, variants: list, stop_event: threading.Event):
    idx = 0
    exit_reason = "stopped"
    try:
        with state_lock:
            client = ig_client
        if client is None:
            return
        while not stop_event.is_set():
            try:
                new_title = variants[idx % len(variants)]
                idx += 1
                change_gc_title(client, gc_name, new_title)
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    exit_reason = f"IG auth/challenge error in cn: {exc}"
                    return
                log_msg(f"cn loop error ({gc_name}): {exc}")
                time.sleep(max(CN_DELAY_SEC, 3.0))
                continue
            stop_event.wait(CN_DELAY_SEC)
    except Exception as exc:
        exit_reason = f"cn loop crash: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)


def ig_msg_loop_worker(job_key: str, thread_id_str: str, variants: list, stop_event: threading.Event):
    idx = 0
    exit_reason = "stopped"
    try:
        with state_lock:
            client = ig_client
        if client is None or not thread_id_str.isdigit():
            return
        tid = int(thread_id_str)
        while not stop_event.is_set():
            try:
                text = variants[idx % len(variants)]
                idx += 1
                latest_msg = get_latest_gc_message(client, tid)
                if idx % 2 == 1 and latest_msg is not None:
                    send_direct_reply(client, text, tid, latest_msg)
                else:
                    client.direct_send(text, thread_ids=[tid])
            except Exception as exc:
                err_text = str(exc).lower()
                if any(k in err_text for k in ("login_required", "challenge_required", "checkpoint")):
                    exit_reason = f"IG auth/challenge error in msg loop: {exc}"
                    return
                log_msg(f"msg loop error ({tid}): {exc}")
                time.sleep(max(RLOOP_DELAY_SEC, 3.0))
                continue
            stop_event.wait(2.0)
    except Exception as exc:
        exit_reason = f"msg loop crash: {exc}"
    finally:
        with state_lock:
            loop_jobs.pop(job_key, None)
        if not stop_event.is_set():
            notify_admin(exit_reason)


def parse_gc_and_variants(raw_arg: str):
    if "|" in raw_arg:
        parts = [p.strip() for p in raw_arg.split("|")]
        return parts[0], [v for v in parts[1:] if v]
    tokens = raw_arg.rsplit(maxsplit=1)
    return (tokens[0].strip(), [tokens[1].strip()]) if len(tokens) >= 2 else (tokens[0].strip(), [])


def parse_user_and_gc(raw_arg: str):
    parts = [p.strip() for p in raw_arg.split("|", maxsplit=1)]
    return parts[0].lstrip("@").strip(), (parts[1].strip() if len(parts) > 1 and parts[1].strip() else None)


def _call_member_op(client: Client, thread_id: int, uid: int, action: str):
    method_names = (
        ("direct_thread_remove_users", "direct_remove_users", "remove_users_from_thread")
        if action == "remove"
        else ("direct_thread_add_users", "direct_add_users", "add_users_to_thread")
    )
    for mname in method_names:
        fn = getattr(client, mname, None)
        if callable(fn):
            try:
                fn(thread_id, [uid])
                return
            except Exception as exc:
                log_msg(f"{mname} failed: {exc}")

    endpoints = (
        f"direct_v2/threads/{thread_id}/remove_users/"
        if action == "remove"
        else f"direct_v2/threads/{thread_id}/add_users/"
    )
    payloads = (
        {"user_ids": f"[{uid}]"},
        {"user_ids": str(uid)},
        {"users": f"[{uid}]"},
    )
    last_exc = None
    for data in payloads:
        try:
            client.private_request(endpoints, data=data)
            return
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"{action} failed for user {uid} in GC {thread_id}: {last_exc}")


def kick_user_from_gc(client: Client, user: str, gc_name: str | None = None) -> str:
    thread = find_gc_thread_for_member_op(client, gc_name)
    if thread is None:
        raise RuntimeError("GC not found")
    thread_id = int(thread.id)
    uid = int(find_target_user_id(client, user))
    _call_member_op(client, thread_id, uid, "remove")
    return getattr(thread, "thread_title", "") or str(thread_id)


def add_user_to_gc(client: Client, user: str, gc_name: str | None = None) -> str:
    thread = find_gc_thread_for_member_op(client, gc_name)
    if thread is None:
        raise RuntimeError("GC not found")
    thread_id = int(thread.id)
    uid = int(find_target_user_id(client, user))
    _call_member_op(client, thread_id, uid, "add")
    return getattr(thread, "thread_title", "") or str(thread_id)


def start_loop_job(job_key: str, mode: str, target: str, variants: list, worker_fn):
    with state_lock:
        old = loop_jobs.pop(job_key, None)
        if old:
            old["stop_event"].set()
        stop_event = threading.Event()
        worker = threading.Thread(target=worker_fn, args=(job_key, target, variants, stop_event), daemon=True)
        loop_jobs[job_key] = {"mode": mode, "stop_event": stop_event, "target": target, "variants": variants, "thread": worker}
    worker.start()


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
        tg_answer_callback(cb_id, "Status")
        send_tg_status(chat_id)
    elif data == "session_stop":
        with state_lock:
            awaiting_session.discard(chat_id)
            awaiting_owner_id.discard(chat_id)
        clear_ig_session()
        tg_answer_callback(cb_id, "Stopped")
        tg_send(chat_id, "IG session stopped and loops cleared.", reply_markup=start_only_markup())


def poll_telegram():
    global tg_offset
    if not TG_API:
        return
    while True:
        try:
            resp = requests.get(
                f"{TG_API}/getUpdates",
                params={"offset": tg_offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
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
                low = text.lower()
                if low == "/start":
                    with state_lock:
                        awaiting_session.discard(chat_id)
                        awaiting_owner_id.discard(chat_id)
                    tg_send(chat_id, "UV-Bot ready", reply_markup=session_controls_markup())
                elif low == "/status":
                    send_tg_status(chat_id)
                elif low == "/stop":
                    clear_ig_session()
                    tg_send(chat_id, "IG session stopped and loops cleared.", reply_markup=start_only_markup())
                elif low == "/session":
                    with state_lock:
                        awaiting_session.add(chat_id)
                    tg_send(chat_id, "session id :", reply_markup=enter_session_markup())
                else:
                    with state_lock:
                        waiting_owner = chat_id in awaiting_owner_id
                        waiting_session = chat_id in awaiting_session
                    if waiting_owner:
                        with state_lock:
                            awaiting_owner_id.discard(chat_id)
                            client = ig_client
                        owner_val = set_ig_owner(client, text)
                        if owner_val:
                            tg_send(chat_id, f"Owner set: {owner_val}", reply_markup=active_session_markup())
                        else:
                            with state_lock:
                                awaiting_owner_id.add(chat_id)
                            tg_send(chat_id, "owner id :", reply_markup=active_session_markup())
                    elif waiting_session:
                        apply_session_id(chat_id, text)
        except Exception:
            time.sleep(3)


def _ig_owner_user_id(client: Client) -> str:
    global ig_owner_user_id
    if ig_owner_user_id:
        return str(ig_owner_user_id)
    owner_name = (ig_owner_username or IG_OWNER_USERNAME or "").strip().lstrip("@").lower()
    if owner_name:
        if owner_name.isdigit():
            ig_owner_user_id = owner_name
            return owner_name
        try:
            uid = str(client.user_id_from_username(owner_name) or "").strip()
            if uid:
                ig_owner_user_id = uid
                return uid
        except Exception:
            pass
    return str(getattr(client, "user_id", "") or "")


def poll_ig_commands():
    initialized = False
    while True:
        try:
            with state_lock:
                client = ig_client
            if client is None:
                time.sleep(IG_POLL_SEC)
                continue
            owner_uid = _ig_owner_user_id(client)
            if not hasattr(poll_ig_commands, "_last_hb") or (time.monotonic() - poll_ig_commands._last_hb > 60.0):
                poll_ig_commands._last_hb = time.monotonic()
                log_msg(f"IG poll alive user={ig_username} owner_uid={owner_uid}")
            threads = _fetch_threads_safe(client, IG_THREADS_AMOUNT)
            if not initialized:
                with state_lock:
                    for t in threads:
                        for m in getattr(t, "messages", []) or []:
                            mid = str(getattr(m, "id", "") or "")
                            if mid:
                                ig_seen_msg_ids.add(mid)
                initialized = True
                time.sleep(IG_POLL_SEC)
                continue
            for t in threads:
                thread_id = str(getattr(t, "id", "") or "")
                if not _is_group_thread(t):
                    continue
                for m in reversed(getattr(t, "messages", []) or []):
                    mid = str(getattr(m, "id", "") or "")
                    if not mid:
                        continue
                    with state_lock:
                        if mid in ig_seen_msg_ids:
                            continue
                        ig_seen_msg_ids.add(mid)
                    sender_id = str(getattr(m, "user_id", "") or "")
                    text_raw = str(getattr(m, "text", "") or "").strip()
                    if owner_uid and sender_id != owner_uid:
                        if text_raw.startswith("!"): 
                            key = f"{thread_id}:{sender_id}"
                            now_t = time.monotonic()
                            last_t = _stfu_last.get(key, 0.0)
                            if now_t - last_t > 5.0:
                                _stfu_last[key] = now_t
                                threading.Thread(
                                    target=_ig_send_reply,
                                    args=(client, thread_id, "stfu"),
                                    kwargs={"reply_to_message_id": mid},
                                    daemon=True,
                                ).start()
                        continue
                    text = str(getattr(m, "text", "") or "").strip()
                    if not text:
                        continue
                    if not text.startswith("!"):
                        with state_lock:
                            pending_cn = awaiting_cn_text.pop(thread_id, None)
                            pending_rloop = awaiting_rloop_text.pop(thread_id, None)
                            pending_swipe = awaiting_swipe_text.pop(thread_id, None)
                            pending_start = awaiting_start_text.pop(thread_id, None)
                            pending_autoreply = awaiting_autoreply_text.pop(thread_id, None)
                        variants = [v.strip() for v in text.split("|") if v.strip()]
                        if pending_cn and variants:
                            start_loop_job(pending_cn["job_key"], "cn", pending_cn["gc_name"], variants, ig_cn_loop_worker)
                            _ig_send_reply(client, thread_id, f"Started cn loop on '{pending_cn['gc_name']}'.")
                        elif pending_rloop and variants:
                            start_loop_job(pending_rloop["job_key"], "rloop", pending_rloop["gc_name"], variants, ig_rloop_worker)
                            _ig_send_reply(client, thread_id, f"Started rloop on '{pending_rloop['gc_name']}'.")
                        elif pending_swipe and variants:
                            mode = "rloop" if str(pending_swipe.get("job_key", "")).startswith("rloop:") else "swipe"
                            start_loop_job(pending_swipe["job_key"], mode, pending_swipe["target"], variants, ig_gc_swipe_worker)
                            _ig_send_reply(client, thread_id, "loop started" if mode == "rloop" else "nuke started", reply_to_message_id=mid)
                        elif pending_start and variants:
                            start_loop_job(pending_start["job_key"], "msg", pending_start["thread_id"], variants, ig_msg_loop_worker)
                            _ig_send_reply(client, thread_id, "Started msg loop (quoted + normal).", reply_to_message_id=mid)
                        elif pending_autoreply and variants:
                            start_loop_job(pending_autoreply["job_key"], "autoreply", "*", variants, ig_autoreply_worker)
                            _ig_send_reply(client, thread_id, "autoreply started", reply_to_message_id=mid)
                        continue

                    clean_ping = re.sub(r"\s+", "", text.lower())
                    if clean_ping in ("ping!", "!ping"):
                        t0 = time.monotonic()
                        ts = getattr(m, "timestamp", None)
                        ms = 0
                        try:
                            if ts is not None:
                                t_epoch = ts.timestamp() if hasattr(ts, "timestamp") else float(ts)
                                if t_epoch > 1e12:
                                    t_epoch /= 1000.0
                                ms = max(0, int((time.time() - t_epoch) * 1000))
                        except Exception:
                            ms = 0
                        if ms <= 0 or ms > 600000:
                            ms = max(1, int((time.monotonic() - t0) * 1000) + 1)
                        _ig_send_normal(client, thread_id, f"{ms} ms🟢")
                        continue

                    parts = text.split(maxsplit=1)
                    cmd = parts[0].lower()
                    arg = parts[1].strip() if len(parts) > 1 else ""

                    if cmd == "!status":
                        with state_lock:
                            active = [f"{j.get('mode')}:{j['target']}" for j in loop_jobs.values()]
                        _ig_send_normal(client, thread_id, ", ".join(active) if active else "none")
                    elif cmd == "!du":
                        stop_jobs_by_mode(None)
                        with state_lock:
                            awaiting_swipe_text.clear()
                            awaiting_rloop_text.clear()
                            awaiting_cn_text.clear()
                            awaiting_start_text.clear()
                            awaiting_autoreply_text.clear()
                        _ig_send_normal(client, thread_id, "all stopped")
                    elif cmd == "!rdu":
                        stop_jobs_by_mode("rloop")
                        _ig_send_normal(client, thread_id, "loop stop")
                    elif cmd == "!autoreply":
                        variants = [v.strip() for v in arg.split("|") if v.strip()] if arg else []
                        if not variants:
                            with state_lock:
                                awaiting_autoreply_text[thread_id] = {"job_key": "autoreply:*"}
                            _ig_send_reply(client, thread_id, "send text :", reply_to_message_id=mid)
                            continue
                        start_loop_job("autoreply:*", "autoreply", "*", variants, ig_autoreply_worker)
                        _ig_send_normal(client, thread_id, "autoreply started")
                    elif cmd in ("!nuke", "!swipe"):
                        manual_arg = arg[3:].strip() if arg.lower().startswith("me ") else arg.strip()
                        if not manual_arg:
                            continue
                        if manual_arg.startswith("@"):
                            sub = manual_arg.split(maxsplit=1)
                            target = sub[0].lstrip("@").strip()
                            job_key = f"swipe:{target.lower()}"
                            if len(sub) < 2 or not sub[1].strip():
                                with state_lock:
                                    awaiting_swipe_text[thread_id] = {"target": target, "job_key": job_key, "label": f"@{target}"}
                                _ig_send_reply(client, thread_id, "send text :", reply_to_message_id=mid)
                                continue
                            variants = [v.strip() for v in sub[1].split("|") if v.strip()]
                        else:
                            target, job_key = "*", "swipe:*"
                            variants = [v.strip() for v in manual_arg.split("|") if v.strip()]
                        if variants:
                            start_loop_job(job_key, "swipe", target, variants, ig_gc_swipe_worker)
                            _ig_send_normal(client, thread_id, "nuke started")
                    elif cmd == "!rloop":
                        manual_arg = arg[2:].strip() if arg.lower().startswith("me") else arg.strip()
                        if not manual_arg:
                            with state_lock:
                                awaiting_swipe_text[thread_id] = {"target": "*", "job_key": "rloop:*", "label": "ALL"}
                            _ig_send_reply(client, thread_id, "send text :", reply_to_message_id=mid)
                            continue
                        if manual_arg.startswith("@"):
                            sub = manual_arg.split(maxsplit=1)
                            target = sub[0].lstrip("@").strip().lower()
                            job_key = f"rloop:{target}"
                            if len(sub) < 2 or not sub[1].strip():
                                with state_lock:
                                    awaiting_swipe_text[thread_id] = {"target": target, "job_key": job_key, "label": f"@{target}"}
                                _ig_send_reply(client, thread_id, "send text :", reply_to_message_id=mid)
                                continue
                            variants = [v.strip() for v in sub[1].split("|") if v.strip()]
                            if variants:
                                start_loop_job(job_key, "rloop", target, variants, ig_gc_swipe_worker)
                                _ig_send_normal(client, thread_id, "loop started")
                            continue
                        variants = [v.strip() for v in manual_arg.split("|") if v.strip()]
                        if not variants:
                            with state_lock:
                                awaiting_swipe_text[thread_id] = {"target": "*", "job_key": "rloop:*", "label": "ALL"}
                            _ig_send_reply(client, thread_id, "send text :", reply_to_message_id=mid)
                            continue
                        start_loop_job("rloop:*", "rloop", "*", variants, ig_gc_swipe_worker)
                        _ig_send_normal(client, thread_id, "loop started")
        except Exception as exc:
            log_msg(f"IG cmd poll error: {exc}")
            time.sleep(max(IG_POLL_SEC, 1.2))
            continue
        time.sleep(IG_POLL_SEC)


def ensure_background_started():
    global bg_started, boot_notified
    with boot_lock:
        if not bg_started:
            bg_started = True
            threading.Thread(target=poll_telegram, daemon=True).start()
            threading.Thread(target=poll_ig_commands, daemon=True).start()
            if IG_SESSION_ID:
                try:
                    login_ig_session(IG_SESSION_ID)
                    log_msg(f"Boot IG session active: @{ig_username}")
                except Exception as exc:
                    log_msg(f"Boot IG session login failed: {exc}")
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
        return jsonify({"status": "ok", "ig_logged_in": ig_client is not None, "active_loops": len(loop_jobs)}), 200


ensure_background_started()
