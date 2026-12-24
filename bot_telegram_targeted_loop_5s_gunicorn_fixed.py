"""Instagram DM command bot (instagrapi). Only the owner can run commands.
The session ID and owner are set from a private Telegram chat."""
import json
import os
import random
import threading
import time
from pathlib import Path

import requests
from flask import Flask, jsonify
from instagrapi import Client
from instagrapi.exceptions import (ChallengeRequired, FeedbackRequired,
                                   LoginRequired, PleaseWaitFewMinutes)

SESSION = Path("session.json")   # keep private: it grants access to the account
PING_COOLDOWN = 60               # seconds before the same user can be pinged again
MIN_GAP = 0.5                    # minimum seconds between inbox checks

DATA = Path("data.json")          # saved quotes, promises, custom commands, settings
STARTED = time.time()
EMPTY = {"autoreact": None, "breact": None, "afk": None, "delay": 30,
         "autoreply": {}, "sudo": {}, "user_react": {}}
state = {**EMPTY, **(json.loads(DATA.read_text()) if DATA.exists() else {})}
last_ping, last_use = {}, {}
loops = {}                       # thread id -> stop event for !loop
loop_send_times = {}             # thread id -> send timestamps
LOOP_RULES = {}                  # thread id -> quote reply rule

LOOP_LOCK = threading.Lock()
RECENT_MSGS = {}                 # tid -> list of recent msg objects
LOOP_MIN_DELAY_SEC = 10.0        # avoid sub-second hammering

HELP = """✨ IGBOT HELP ✨
━━━━━━━━━━━━
!ping [@u]
!minereact 🔥/off
!breact 🔥/off
!react @u 🔥/off
!kick @u · !add @u
!nuke @username <custom text> · !du
!loop <custom text> · !stoploop
!cn <group name>
!autoreply text/off
!status · !afk why · !help
👑 Owner only
!sudo @u · !dsudo @u
!listsudo
━━━━━━━━━━━━"""


def save():
    DATA.write_text(json.dumps(state, ensure_ascii=False, indent=1))


def login(sessionid):
    cl = Client()
    cl.delay_range = [0, 0.5]

    if not cl.login_by_sessionid(sessionid):
        raise RuntimeError(
            "Session login failed. The session may be expired or unsupported."
        )

    # Keep a private local settings backup for this client.
    cl.dump_settings(SESSION)

    # Resolve the bot account name for the existing mention-reply logic.
    bot_name = cl.user_info(cl.user_id).username.lower()
    return cl, bot_name


def stop_loop(tid):
    with LOOP_LOCK:
        event = loops.pop(str(tid), None)
    if event:
        event.set()
    return bool(event)


def record_recent_msg(tid, msg):
    if getattr(msg, "item_type", None) == "action_log":
        return
    with LOOP_LOCK:
        bucket = RECENT_MSGS.setdefault(str(tid), [])
        bucket.append(msg)
        RECENT_MSGS[str(tid)] = bucket[-40:]  # keep a bounded pool


def pick_random_quote_msg(tid, target_uid=None, fallback_msg=None):
    with LOOP_LOCK:
        bucket = list(RECENT_MSGS.get(str(tid), []))
    if target_uid:
        candidates = [m for m in bucket if str(m.user_id) == str(target_uid)]
    else:
        candidates = bucket
    if candidates:
        return random.choice(candidates)
    return fallback_msg


def build_strike_text(custom_text, digits=6):
    nonce = "".join(str(random.randint(0, 9)) for _ in range(digits))
    return f"{custom_text} [{nonce}]"


def start_quoted_pool_loop(cl, tid, custom_text, anchor_msg, target_uid=None):
    stop_loop(tid)
    event = threading.Event()
    with LOOP_LOCK:
        loops[str(tid)] = event

    def run():
        consecutive_errors = 0
        while not event.is_set():
            quote_msg = pick_random_quote_msg(tid, target_uid=target_uid, fallback_msg=anchor_msg)
            if quote_msg is None:
                if event.wait(LOOP_MIN_DELAY_SEC):
                    break
                continue
            payload = build_strike_text(custom_text[:850])
            try:
                cl.direct_send(
                    payload,
                    thread_ids=[int(tid)],
                    reply_to_message=quote_msg,
                )
                consecutive_errors = 0
            except LoginRequired as exc:
                print(f"Quote loop session expired in {tid}: {exc!r}")
                break
            except (ChallengeRequired, FeedbackRequired, PleaseWaitFewMinutes) as exc:
                consecutive_errors += 1
                cooldown = min(600.0, 60.0 * (2 ** min(consecutive_errors - 1, 3)))
                print(f"Quote loop rate-limited in {tid}: {exc!r}; cooling down {cooldown}s")
                if event.wait(cooldown):
                    break
                continue
            except Exception as exc:
                consecutive_errors += 1
                cooldown = min(120.0, 15.0 * consecutive_errors)
                print(f"Quote loop error in {tid}: {exc!r}; retrying in {cooldown}s")
                if event.wait(cooldown):
                    break
                continue

            delay = random.uniform(LOOP_MIN_DELAY_SEC, LOOP_MIN_DELAY_SEC + 4.0)
            if event.wait(delay):
                break

        with LOOP_LOCK:
            if loops.get(str(tid)) is event:
                loops.pop(str(tid), None)

    threading.Thread(target=run, daemon=True).start()


def find_user(cl, thread, name):
    """Return the user ID for @name, checking chat members first."""
    name = name.lstrip("@").lower()
    for u in thread.users:
        if u.username.lower() == name:
            return str(u.pk)
    try:
        return str(cl.user_id_from_username(name))
    except Exception:
        return None


def handle(cl, rt, bot_name, thread, msg, is_owner, is_admin, owner_id):
    text = (msg.text or "").strip()
    parts = text.split()
    if not parts:
        return
    cmd, args = parts[0].lower(), parts[1:]
    rest = text[len(parts[0]):].strip()
    tid = str(thread.id)

    def say(reply):
        rt.direct_send_text(tid, reply[:1000])

    if not is_admin:
        if cmd.startswith("!") and len(cmd) > 1:
            try:                               # swipe reply to their command
                cl.direct_send("Know your place, fool.", thread_ids=[int(tid)],
                               reply_to_message=msg)
            except Exception as e:
                print(f"Swipe reply failed: {e!r}")
                say("Know your place, fool.")
        return

    if cmd == "!help":
        say(HELP)
    elif cmd == "!ping" and not args:
        ms = max(0, int((time.time() - msg.timestamp.timestamp()) * 1000))
        say(f"pong 🏓 {ms} ms")
    elif cmd in ("!sudo", "!dsudo", "!listsudo"):
        if not is_owner:
            say("Owner only.")
        elif cmd == "!listsudo":
            say("🛡️ " + (", ".join(f"@{n}" for n in state["sudo"].values()) or "No admins."))
        elif not args or not (uid := find_user(cl, thread, args[0])):
            say(f"Use {cmd} @username")
        elif cmd == "!sudo":
            state["sudo"][uid] = args[0].lstrip("@").lower()
            say(f"✅ {args[0]} is now admin.")
        else:
            state["sudo"].pop(uid, None)
            say(f"Removed admin: {args[0]}")
    elif cmd == "!kick" or (cmd == "!add" and args and args[0].startswith("@")):
        uid = find_user(cl, thread, args[0]) if args else None
        if not uid:
            say(f"Use {cmd} @username")
        elif cmd == "!kick" and uid in {owner_id, str(cl.user_id), *state["sudo"]}:
            say("Can't kick the owner, an admin or the bot.")
        else:
            try:
                if cmd == "!add":
                    cl.direct_thread_add_users(int(tid), [int(uid)])
                else:
                    cl.private_request(f"direct_v2/threads/{tid}/remove_users/",
                                       data={"_uuid": cl.uuid, "user_ids": json.dumps([int(uid)])},
                                       with_signature=False)
                say(f"✅ {'Added' if cmd == '!add' else 'Removed'} {args[0]}")
            except Exception as e:
                print(f"{cmd} failed: {e!r}")
                say("Failed. Is this a group, and is the bot allowed to do that?")
    elif cmd == "!cn":
        new_title = rest.strip()
        if not new_title:
            say("Usage: !cn <group name>")
        elif len(new_title) > 90:
            say("Group name is too long (max 90 characters before emoji).")
        else:
            stop_loop(tid)
            event = threading.Event()
            with LOOP_LOCK:
                loops[tid] = event
            emojis = ["❤️", "🧡", "💛", "💚", "💙", "💜", "🖤", "🤍", "🤎", "💖", "💗", "💓", "💕", "💞"]

            def rename_loop():
                while not event.is_set():
                    title = f"{new_title} {random.choice(emojis)}"
                    try:
                        cl.private_request(
                            f"direct_v2/threads/{tid}/update_title/",
                            data={"_uuid": cl.uuid, "title": title},
                            with_signature=False,
                        )
                    except Exception as exc:
                        print(f"Group name loop stopped: {exc!r}")
                        break
                    if event.wait(10):
                        return
                with LOOP_LOCK:
                    if loops.get(tid) is event:
                        loops.pop(tid, None)

            threading.Thread(target=rename_loop, daemon=True).start()
            say("name change started😈")
    elif cmd == "!react" and args and args[0].startswith("@"):
        uid = find_user(cl, thread, args[0])
        chosen = state["user_react"].setdefault(tid, {})
        emoji = args[1] if len(args) > 1 else "❤"
        if not uid:
            say("User not found.")
        elif emoji.lower() == "off":
            chosen.pop(uid, None)
            say(f"Stopped reacting to {args[0]}")
        else:
            chosen[uid] = emoji
            say(f"Reacting {emoji} to {args[0]}")
    elif cmd in ("!breact", "!minereact"):
        key = "breact" if cmd == "!breact" else "autoreact"
        state[key] = None if args[:1] == ["off"] else (args[0] if args else "❤")
        say(f"{cmd[1:]}: {state[key] or 'off'}")
    elif cmd == "!autoreply":
        note = rest.replace("@", "")
        if not note or note.lower() == "off":
            state["autoreply"].pop(tid, None)
            say("Auto-reply off.")
        else:
            state["autoreply"][tid] = note[:500]
            say(f"Auto-reply on (at most once every {state['delay']}s).")
    elif cmd == "!nuke":
        if len(args) < 2 or not args[0].startswith("@"):
            say("Usage: !nuke @username <custom text>")
        else:
            target_name = args[0][1:].lower()
            target_id = find_user(cl, thread, target_name)
            custom_text = " ".join(args[1:]).strip()
            if not target_id or not custom_text:
                say("Couldn't find that group member, or custom text is empty.")
            else:
                with LOOP_LOCK:
                    LOOP_RULES[tid] = {
                        "target_id": str(target_id),
                        "target_name": target_name,
                        "text": custom_text[:900],
                        "last_sent": 0.0,
                        "sent_count": 0,
                        "next_gap": random.uniform(15.0, 30.0),
                    }
                    loop_send_times[tid] = []
                say("nuke started 💣")
    elif cmd == "!loop":
        if not rest:
            say("Usage: !loop <custom text>")
        else:
            target_uid = None
            if args and args[0].startswith("@"):
                target_uid = find_user(cl, thread, args[0])
                custom_text = " ".join(args[1:]).strip()
            else:
                custom_text = rest
            if not custom_text:
                say("Usage: !loop <custom text>")
            else:
                start_quoted_pool_loop(cl, tid, custom_text, msg, target_uid=target_uid)
                say("Loop started.")
    elif cmd == "!stoploop":
        say("Loop stopped." if stop_loop(tid) else "No active loop.")
    elif cmd == "!du":
        with LOOP_LOCK:
            removed = LOOP_RULES.pop(tid, None)
            loop_send_times.pop(tid, None)
        stopped = stop_loop(tid)
        say("Stopped." if removed or stopped else "No active loop.")
    elif cmd == "!ping":
        user = args[0].lstrip("@").lower()
        if user not in {u.username.lower() for u in thread.users}:
            say("That user isn't in this chat.")
        elif time.time() - last_ping.get(user, 0) < PING_COOLDOWN:
            say("Already pinged. Try again in a minute.")
        else:
            last_ping[user] = time.time()
            say(f"@{user} 👋 you're being pinged")
    elif cmd == "!afk":
        state["afk"] = rest or "away"
        say(f"💤 AFK: {state['afk']}")
    elif cmd == "!status":
        with LOOP_LOCK:
            nuke_on = tid in LOOP_RULES
            loop_on = tid in loops
        say(f"🟢 Up {int((time.time() - STARTED) // 60)} min | minereact: "
            f"{state['autoreact'] or 'off'} | breact: {state['breact'] or 'off'} | "
            f"loop: {'on' if loop_on else 'off'} | nuke: {'on' if nuke_on else 'off'}")
    elif f"@{bot_name}" in text.lower():
        say("I'm here! Send !help ✨")


def check_inbox(cl, rt, bot_name, owner_id, started, seen):
    owner_name = state['owner']
    for thread in cl.direct_threads(amount=10, thread_message_limit=10):
        tid = str(thread.id)
        for msg in reversed(thread.messages):      # oldest first
            record_recent_msg(thread.id, msg)
            if msg.id in seen:
                continue
            seen.add(msg.id)                       # mark first: never run twice
            if msg.timestamp.timestamp() < started:
                continue
            uid = str(msg.user_id)
            if uid == str(cl.user_id):             # the bot's own messages
                if state["breact"] and msg.item_type != "action_log":
                    rt.direct_send_reaction(tid, str(msg.id), emoji=state["breact"])
                    save()
                continue
            is_owner = uid == owner_id
            is_admin = is_owner or uid in state["sudo"]
            chosen = state["user_react"].get(tid, {}).get(uid)
            if chosen and msg.item_type != "action_log":
                rt.direct_send_reaction(tid, str(msg.id), emoji=chosen)
            text = (msg.text or "").lower()

            # Targeted quote-reply rule: runs until !du / !stoploop with randomized gap.
            with LOOP_LOCK:
                loop_rule = LOOP_RULES.get(tid)
                should_send = False
                if (loop_rule and uid == loop_rule["target_id"]
                        and msg.item_type != "action_log"):
                    now = time.time()
                    if now - loop_rule["last_sent"] >= loop_rule.get("next_gap", 15.0):
                        loop_rule["last_sent"] = now
                        rule_text = loop_rule["text"]
                        should_send = True
            if should_send:
                try:
                    cl.direct_send(
                        rule_text,
                        thread_ids=[int(thread.id)],
                        reply_to_message=msg,
                    )
                    with LOOP_LOCK:
                        rule = LOOP_RULES.get(tid)
                        if rule:
                            rule["last_sent"] = time.time()
                            rule["sent_count"] += 1
                            rule["next_gap"] = random.uniform(15.0, 30.0)
                except Exception as exc:
                    with LOOP_LOCK:
                        rule = LOOP_RULES.get(tid)
                        if rule:
                            rule["last_sent"] = time.time() + 45.0
                    print(f"Quote loop error in {tid}: {exc!r}")

            if is_owner:
                if state["afk"] and not text.startswith("!afk"):
                    state["afk"] = None            # you're back
                if (state["autoreact"] and msg.item_type != "action_log"
                        and not text.startswith("!minereact")):
                    rt.direct_send_reaction(tid, str(msg.id), emoji=state["autoreact"])
            elif (state["afk"] and f"@{owner_name}" in text
                  and time.time() - last_use.get("afk", 0) > 60):
                last_use["afk"] = time.time()
                rt.direct_send_text(tid, f"💤 {owner_name} is AFK: {state['afk']}")
            note = state["autoreply"].get(tid)
            key = ("autoreply", tid)
            if (note and not is_owner and msg.item_type != "action_log"
                    and not text.startswith("!")
                    and time.time() - last_use.get(key, 0) >= state["delay"]):
                last_use[key] = time.time()
                rt.direct_send_text(tid, note)
            handle(cl, rt, bot_name, thread, msg, is_owner, is_admin, owner_id)
            save()


def run_bot(sessionid, owner, stop, box, notify):
    """Instagram worker using paced inbox polling instead of a fragile read loop."""
    try:
        cl, bot_name = login(sessionid)
        owner = owner.lstrip("@")
        if owner.isdecimal():
            owner_id, owner = owner, cl.user_info(owner).username
        else:
            owner_id = str(cl.user_id_from_username(owner))
    except Exception as e:
        notify(f"❌ Login failed: {type(e).__name__}. Check the session ID and owner.")
        print(f"Login failed: {e!r}")
        return

    box["cl"] = cl
    state["owner"] = owner.lower()
    started = time.time() - 5
    seen = set()
    rt = None
    last_check = 0.0
    poll_interval = 10.0

    notify(f"🟢 Running as @{bot_name}. Owner: @{owner}")

    while not stop.is_set():
        try:
            if rt is None:
                rt = cl.realtime_connect()
                rt.direct_subscribe()

            if time.time() - last_check >= poll_interval:
                check_inbox(cl, rt, bot_name, owner_id, started, seen)
                last_check = time.time()

            stop.wait(1.0)

        except (ChallengeRequired, LoginRequired, FeedbackRequired, PleaseWaitFewMinutes) as e:
            notify(
                f"⚠️ Instagram blocked or challenged the account ({type(e).__name__}). "
                "Stopped. Check the Instagram app before restarting."
            )
            break
        except Exception as e:
            if stop.is_set():
                break
            print(f"Instagram worker error: {type(e).__name__}: {e!r}; reconnecting in 10s")
            try:
                cl.realtime_disconnect()
            except Exception:
                pass
            rt = None
            stop.wait(10)

    with LOOP_LOCK:
        tids = list(loops)
        LOOP_RULES.clear()
        loop_send_times.clear()
    for tid in tids:
        stop_loop(tid)
    try:
        cl.realtime_disconnect()
    except Exception:
        pass


def main():
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    admin = os.getenv("TG_ADMIN_ID", "").strip()
    if not token or not admin:
        raise RuntimeError("Set TG_BOT_TOKEN and TG_ADMIN_ID environment variables.")
    api = f"https://api.telegram.org/bot{token}/"

    def tg(method, **data):
        try:
            return requests.post(api + method, json=data, timeout=40).json()
        except (requests.RequestException, ValueError) as e:
            print(f"Telegram error: {type(e).__name__}")   # never print the URL (has token)
            time.sleep(5)
            return {}

    login_keyboard = {
        "inline_keyboard": [
            [{"text": "Session ID", "callback_data": "login_session"}]
        ]
    }
    owner_button_keyboard = {
        "inline_keyboard": [
            [{"text": "Owner ID", "callback_data": "enter_owner"}]
        ]
    }
    stop_keyboard = {
        "inline_keyboard": [
            [{"text": "Stop", "callback_data": "bot_stop"}]
        ]
    }

    def notify(text, markup=None, chat_id=None):
        print(text)
        payload = {"chat_id": chat_id or admin, "text": text}
        if markup is not None:
            payload["reply_markup"] = markup
        tg("sendMessage", **payload)

    def bot_notify(text, markup=None):
        notify(text, markup=markup or stop_keyboard, chat_id=admin)

    sessionid, owner = "", ""
    # None | "awaiting_session" | "owner_ready" | "awaiting_owner"
    stage = None
    worker, stop, box = None, threading.Event(), {}

    def running():
        return worker is not None and worker.is_alive()

    def halt():
        stop.set()
        if running():
            try:
                box["cl"].realtime_disconnect()    # wake the blocked read
            except Exception:
                pass
            worker.join(timeout=90)
        return not running()

    def start_worker(chat_id=None):
        nonlocal worker, stop, box
        if running() and not halt():
            notify("Stopping previous session...", markup=stop_keyboard, chat_id=chat_id)
            return
        stop, box = threading.Event(), {}
        worker = threading.Thread(
            target=run_bot, args=(sessionid, owner, stop, box, bot_notify), daemon=True
        )
        worker.start()
        notify("Logging in...", markup=stop_keyboard, chat_id=chat_id)

    notify("Choose how you want to login:", markup=login_keyboard)
    offset = 0
    while True:
        try:
            for update in tg("getUpdates", offset=offset, timeout=30).get("result", []):
                offset = update["update_id"] + 1

                # Inline button clicks
                cq = update.get("callback_query")
                if cq:
                    from_id = str((cq.get("from") or {}).get("id"))
                    msg = cq.get("message") or {}
                    chat = msg.get("chat") or {}
                    if from_id != admin or chat.get("type") != "private":
                        continue
                    data = cq.get("data") or ""
                    tg("answerCallbackQuery", callback_query_id=cq.get("id"))

                    if data == "login_session":
                        stage = "awaiting_session"
                        notify("Session ID :", chat_id=chat["id"])
                    elif data == "enter_owner":
                        if not sessionid:
                            stage = "awaiting_session"
                            notify("Session ID :", chat_id=chat["id"])
                        else:
                            stage = "awaiting_owner"
                            notify("Owner ID :", chat_id=chat["id"])
                    elif data == "bot_stop":
                        stage = None
                        halt()
                        notify("Choose how you want to login:", markup=login_keyboard, chat_id=chat["id"])
                    continue

                # Text messages
                msg = update.get("message") or {}
                chat = msg.get("chat") or {}
                if str((msg.get("from") or {}).get("id")) != admin or chat.get("type") != "private":
                    continue

                text = (msg.get("text") or "").strip()
                if not text:
                    continue

                if text.lower() == "/start":
                    stage = None
                    if running():
                        notify("Logging in...", markup=stop_keyboard, chat_id=chat["id"])
                    else:
                        notify("Choose how you want to login:", markup=login_keyboard, chat_id=chat["id"])
                    continue

                if stage == "awaiting_session":
                    sessionid = text
                    stage = "owner_ready"
                    notify("Press Owner ID to continue:", markup=owner_button_keyboard, chat_id=chat["id"])
                elif stage == "awaiting_owner":
                    owner = text
                    stage = None
                    start_worker(chat_id=chat["id"])
                elif stage == "owner_ready":
                    notify("Press Owner ID to continue:", markup=owner_button_keyboard, chat_id=chat["id"])
                elif running():
                    notify("Logging in...", markup=stop_keyboard, chat_id=chat["id"])
                else:
                    notify("Choose how you want to login:", markup=login_keyboard, chat_id=chat["id"])
        except KeyboardInterrupt:
            halt()
            break
        except Exception as e:
            print(f"Telegram controller error: {type(e).__name__}: {e!r}; retrying in 5s")
            time.sleep(5)


# Render Web Service health endpoint. The bot itself runs in the main thread.
web_app = Flask(__name__)
app = web_app  # Gunicorn WSGI entry point

@web_app.get("/")
@web_app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "telegram-instagram-bot"}), 200


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)


_bot_thread = None
_bot_thread_lock = threading.Lock()

def start_bot_background():
    """Start the Telegram polling loop once in this process."""
    global _bot_thread
    with _bot_thread_lock:
        if _bot_thread is None or not _bot_thread.is_alive():
            _bot_thread = threading.Thread(
                target=main, name="telegram-controller", daemon=True
            )
            _bot_thread.start()
    return _bot_thread


if __name__ == "__main__":
    threading.Thread(target=start_health_server, daemon=True).start()
    main()