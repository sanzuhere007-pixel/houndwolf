import os
import threading
import time
import requests
from flask import Flask, jsonify
from instagrapi import Client

app = Flask(__name__)

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_ADMIN_ID = int(os.environ.get("TG_ADMIN_ID", "0") or "0")
IG_SESSION_ID = os.environ.get("IG_SESSION_ID", "").strip()
IG_POLL_SEC = max(5.0, float(os.environ.get("IG_POLL_SEC", "5.0")))

TG_API = f"https://api.telegram.org/bot{TG_BOT_TOKEN}" if TG_BOT_TOKEN else ""

state_lock = threading.Lock()
boot_lock = threading.Lock()
bg_started = False
boot_notified = False
tg_offset = 0

ig_client = None
ig_username = None
loop_jobs = {}  # key -> {"stop_event": Event, "target": str, "variants": list, "thread": Thread}


def tg_send(chat_id: int, text: str):
    if not TG_API or not chat_id:
        return
    try:
        requests.post(
            f"{TG_API}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000]},
            timeout=15,
        )
    except Exception:
        pass


def notify_admin(reason: str):
    tg_send(
        TG_ADMIN_ID,
        f"UV-Bot alert: {reason}\n"
        "To restart, send:\n"
        "1) !session <new_session_id>\n"
        "2) !nuke @username msg1 | msg2\n"
        "   or !nuke msg1 | msg2 (for everyone)",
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


def find_target_user_id(client: Client, target: str) -> str:
    clean = target.lstrip("@").strip()
    return str(client.user_id_from_username(clean))


def ig_gc_reactive_worker(job_key: str, target_username: str, variants: list, stop_event: threading.Event):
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

        # Baseline snapshot so old messages do not trigger replies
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
                        # Skip self messages to prevent infinite reply loops
                        if sender_id == my_user_id:
                            continue

                        should_reply = is_global or (sender_id == target_user_id)
                        if should_reply:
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


def stop_all_jobs() -> int:
    with state_lock:
        jobs = list(loop_jobs.values())
        loop_jobs.clear()
    for job in jobs:
        job["stop_event"].set()
    return len(jobs)


def handle_command(chat_id: int, text: str):
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "!status":
        with state_lock:
            active = ["ALL (*)" if j["target"] == "*" else f"@{j['target']}" for j in loop_jobs.values()]
            user = ig_username
        tg_send(
            chat_id,
            f"Session: {user or 'none'}\n"
            f"Poll: {IG_POLL_SEC}s\n"
            f"Active loops: {', '.join(active) if active else 'none'}",
        )

    elif cmd == "!session":
        if not arg:
            tg_send(chat_id, "Usage: !session <sessionid>")
            return
        try:
            user = login_ig_session(arg)
            tg_send(chat_id, f"IG session active: @{user}")
        except Exception as exc:
            tg_send(chat_id, f"Session login failed: {exc}")

    elif cmd == "!nuke":
        with state_lock:
            client_ready = ig_client is not None
        if not client_ready:
            tg_send(chat_id, "Please send !session <id> first.")
            return
        if not arg:
            tg_send(chat_id, "Usage:\n!nuke @username reply1 | reply2\n!nuke reply1 | reply2 (for everyone)")
            return

        if arg.startswith("@"):
            sub = arg.split(maxsplit=1)
            if len(sub) < 2:
                tg_send(chat_id, "Usage: !nuke @username reply1 | reply2")
                return
            target = sub[0].lstrip("@").strip()
            raw_variants = sub[1]
            job_key = target.lower()
            label = f"@{target}"
        else:
            target = "*"
            raw_variants = arg
            job_key = "*"
            label = "ALL (everyone)"

        variants = [v.strip() for v in raw_variants.split("|") if v.strip()]
        if not variants:
            tg_send(chat_id, "Provide at least 1 reply message.")
            return

        with state_lock:
            old = loop_jobs.pop(job_key, None)
            if old:
                old["stop_event"].set()
            stop_event = threading.Event()
            worker = threading.Thread(
                target=ig_gc_reactive_worker,
                args=(job_key, target, variants, stop_event),
                daemon=True,
            )
            loop_jobs[job_key] = {
                "stop_event": stop_event,
                "target": target,
                "variants": variants,
                "thread": worker,
            }
        worker.start()
        tg_send(chat_id, f"Started reactive loop on {label} ({len(variants)} variants).")

    elif cmd == "!du":
        count = stop_all_jobs()
        tg_send(chat_id, f"Stopped {count} active loop(s).")


def poll_telegram():
    global tg_offset
    if not TG_API:
        return
    while True:
        try:
            resp = requests.get(
                f"{TG_API}/getUpdates",
                params={"offset": tg_offset, "timeout": 25},
                timeout=35,
            )
            data = resp.json()
            if not data.get("ok"):
                time.sleep(3)
                continue

            for upd in data.get("result", []):
                tg_offset = int(upd["update_id"]) + 1
                msg = upd.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                user_id = (msg.get("from") or {}).get("id")
                text = msg.get("text") or ""
                if user_id != TG_ADMIN_ID or not chat_id:
                    continue
                if text.startswith("!"):
                    handle_command(chat_id, text)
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


@app.route("/health")
def health():
    ensure_background_started()
    with state_lock:
        active_count = len(loop_jobs)
        logged_in = ig_client is not None
    return jsonify({"status": "ok", "ig_logged_in": logged_in, "active_loops": active_count}), 200


# Start background thread on Gunicorn import as well (-w 1)
ensure_background_started()
