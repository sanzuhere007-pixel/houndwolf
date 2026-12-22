"""Instagram-only DM command bot (instagrapi). Owner is configured via Render env."""
import json
import random
import os
import re
import threading
import time
from pathlib import Path

from instagrapi import Client
from instagrapi.exceptions import (ChallengeRequired, FeedbackRequired,
                                   LoginRequired, PleaseWaitFewMinutes)

SESSION = Path("session.json")   # keep private: it grants access to the account
PING_COOLDOWN = 60               # seconds before the same user can be pinged again
MIN_GAP = 8.0                    # seconds between inbox polling checks

DATA = Path("data.json")          # saved quotes, promises, custom commands, settings
STARTED = time.time()
EMPTY = {"autoreact": None, "breact": None, "afk": None, "delay": 30,
         "autoreply": {}, "sudo": {}, "user_react": {}}
state = {**EMPTY, **(json.loads(DATA.read_text()) if DATA.exists() else {})}
last_ping, last_use = {}, {}
loops = {}                       # thread id -> stop event for !loop
LOOP_MAX = 5                     # bounded replies per run
LOOP_HOURLY_MAX = 5              # strict per-thread hourly safety cap
loop_send_times = {}             # thread id -> send timestamps
LOOP_RULES = {}                    # thread id -> {target_id, text, last_sent}

HELP = """✨ IGBOT HELP ✨
━━━━━━━━━━━━
!ping [@u]
!minereact 🔥/off
!breact 🔥/off
!react @u 🔥/off
!kick @u · !add @u
!nuke @username <custom text> · !du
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

    # Avoid an extra private /users/{id}/info/ request here: some sessions
    # receive HTTP 467 on that endpoint even after session login succeeds.
    # Set BOT_USERNAME in Render if mention-triggered replies are needed.
    bot_name = os.getenv("BOT_USERNAME", "").strip().lstrip("@").lower()
    return cl, bot_name


def stop_loop(tid):
    event = loops.pop(tid, None)
    if event:
        event.set()
    return bool(event)


def start_loop(cl, tid, note, anchor_message):
    """Bounded quote-only loop; timing variation is not rate-limit evasion."""
    stop_loop(tid)
    event = loops[tid] = threading.Event()

    def run():
        sent = 0
        while sent < LOOP_MAX and not event.is_set():
            now = time.time()
            history = loop_send_times.setdefault(tid, [])
            history[:] = [stamp for stamp in history if now - stamp < 3600]
            if len(history) >= LOOP_HOURLY_MAX:
                print(f"Loop paused in {tid}: hourly safety cap reached.")
                break
            try:
                # Keep visible text exactly as supplied; attach real reply metadata.
                cl.direct_send(
                    note,
                    thread_ids=[int(tid)],
                    reply_to_message=anchor_message,
                )
                history.append(time.time())
                sent += 1
            except Exception as e:
                # Stop on API/rate-limit errors; do not retry or rotate timing.
                print(f"Quote loop stopped after API error: {e!r}")
                break

            if sent < LOOP_MAX:
                # At least 10 seconds; small variation for scheduling only.
                if event.wait(random.uniform(10.0, 12.0)):
                    break

        if loops.get(tid) is event:
            loops.pop(tid)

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
            # Repeat the chosen name with a random emoji at the configured delay.
            stop_loop(tid)
            event = loops[tid] = threading.Event()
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
        # Syntax: !nuke @username custom text
        if len(args) < 2 or not args[0].startswith("@"):
            say("Usage: !nuke @username <custom text>")
        else:
            target_name = args[0][1:].lower()
            target_id = find_user(cl, thread, target_name)
            custom_text = " ".join(args[1:]).strip()
            if not target_id or not custom_text:
                say("Couldn't find that group member, or custom text is empty.")
            else:
                LOOP_RULES[tid] = {
                    "target_id": str(target_id),
                    "target_name": target_name,
                    "text": custom_text[:900],
                    "last_sent": 0.0,
                }
                loop_send_times[tid] = []
                say("nuke started 💣")
    elif cmd == "!du":
        removed = LOOP_RULES.pop(tid, None)
        stopped = stop_loop(tid)
        loop_send_times.pop(tid, None)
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
        say(f"🟢 Up {int((time.time() - STARTED) // 60)} min | minereact: "
            f"{state['autoreact'] or 'off'} | breact: {state['breact'] or 'off'} | "
            f"loop: {'on' if tid in loops else 'off'}")
    elif f"@{bot_name}" in text.lower():
        say("I'm here! Send !help ✨")


def check_inbox(cl, rt, bot_name, owner_id, started, seen):
    owner_name = state['owner']
    for thread in cl.direct_threads(amount=10, thread_message_limit=10):
        # Resolve the configured owner only from participants already present
        # in this thread; avoid extra private /users/{id}/info/ lookups.
        thread_owner_id = next(
            (str(user.pk) for user in thread.users
             if (user.username or "").lower() == owner_name.lower()),
            None,
        )
        for msg in reversed(thread.messages):      # oldest first
            if msg.id in seen:
                continue
            seen.add(msg.id)                       # mark first: never run twice
            if msg.timestamp.timestamp() < started:
                continue
            uid = str(msg.user_id)
            if uid == str(cl.user_id):             # the bot's own messages
                if state["breact"] and msg.item_type != "action_log":
                    rt.direct_send_reaction(str(thread.id), str(msg.id), emoji=state["breact"])
                    save()
                continue
            is_owner = (thread_owner_id is not None and uid == thread_owner_id)
            is_admin = is_owner or uid in state["sudo"]
            chosen = state["user_react"].get(str(thread.id), {}).get(uid)
            if chosen and msg.item_type != "action_log":
                rt.direct_send_reaction(str(thread.id), str(msg.id), emoji=chosen)
            text = (msg.text or "").lower()

            # Targeted quote-reply rule: only react to new messages from the
            # selected member; custom text is sent unchanged with reply metadata.
            loop_rule = LOOP_RULES.get(str(thread.id))
            if (loop_rule and uid == loop_rule["target_id"]
                    and msg.item_type != "action_log"):
                now = time.time()
                history = loop_send_times.setdefault(str(thread.id), [])
                history[:] = [stamp for stamp in history if now - stamp < 3600]
                if len(history) >= LOOP_HOURLY_MAX:
                    LOOP_RULES.pop(str(thread.id), None)
                    print(f"Quote loop auto-stopped in {thread.id}: hourly safety cap reached.")
                elif now - loop_rule["last_sent"] >= 10:
                    try:
                        cl.direct_send(
                            loop_rule["text"],
                            thread_ids=[int(thread.id)],
                            reply_to_message=msg,
                        )
                        loop_rule["last_sent"] = time.time()
                        history.append(loop_rule["last_sent"])
                    except Exception as exc:
                        LOOP_RULES.pop(str(thread.id), None)
                        print(f"Quote loop stopped after API error in {thread.id}: {exc!r}")

            if is_owner:
                if state["afk"] and not text.startswith("!afk"):
                    state["afk"] = None            # you're back
                if (state["autoreact"] and msg.item_type != "action_log"
                        and not text.startswith("!minereact")):
                    rt.direct_send_reaction(str(thread.id), str(msg.id), emoji=state["autoreact"])
            elif (state["afk"] and f"@{owner_name}" in text
                  and time.time() - last_use.get("afk", 0) > 60):
                last_use["afk"] = time.time()
                rt.direct_send_text(str(thread.id), f"💤 {owner_name} is AFK: {state['afk']}")
            note = state["autoreply"].get(str(thread.id))
            key = ("autoreply", str(thread.id))
            if (note and not is_owner and msg.item_type != "action_log"
                    and not text.startswith("!")
                    and time.time() - last_use.get(key, 0) >= state["delay"]):
                last_use[key] = time.time()
                rt.direct_send_text(str(thread.id), note)
            handle(cl, rt, bot_name, thread, msg, is_owner, is_admin, owner_id)
            save()


class InboxActions:
    """Small adapter so command handlers work without Instagram realtime."""
    def __init__(self, client):
        self.client = client

    def direct_send_text(self, thread_id, text):
        return self.client.direct_send(text, thread_ids=[int(thread_id)])

    def direct_send_reaction(self, thread_id, message_id, emoji):
        return self.client.direct_send_reaction(
            thread_id=str(thread_id), message_id=str(message_id), emoji=emoji
        )


def run_bot(sessionid, owner, stop, box, notify):
    """Instagram inbox polling loop; avoids realtime item_ack requests."""
    try:
        cl, bot_name = login(sessionid)
        owner = owner.lstrip("@").lower()
        # Do not call user_info() or user_id_from_username() during startup.
        # The owner ID is matched against participants in each inbox thread.
        owner_id = None
    except Exception as e:
        notify(f"❌ Login failed: {type(e).__name__}. Check the session ID and owner.")
        print(f"Login failed: {e!r}")
        return

    box["cl"] = cl
    state["owner"] = owner.lower()
    started = time.time() - 5
    seen = set()
    rt = InboxActions(cl)
    notify(f"🟢 Running as @{bot_name}. Owner: @{owner}")
    print(f"📥 Inbox polling started; checking every {MIN_GAP:.0f}s.")

    while not stop.is_set():
        try:
            check_inbox(cl, rt, bot_name, owner_id, started, seen)
            stop.wait(MIN_GAP)
        except (ChallengeRequired, LoginRequired, FeedbackRequired, PleaseWaitFewMinutes) as e:
            notify(f"⚠️ Instagram blocked or challenged the account ({type(e).__name__}). "
                   "Stopped. Check the app before restarting.")
            print(f"Instagram polling stopped: {e!r}")
            break
        except Exception as e:
            if stop.is_set():
                break
            print(f"Inbox polling error: {e!r} (retrying in 20s)")
            stop.wait(20)

    for tid in list(loops):
        stop_loop(tid)


def main():
    """Render Web Service entry point: HTTP health check + Instagram bot thread."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    sessionid = os.getenv("SESSION_ID", "").strip()
    owner = os.getenv("OWNER_USERNAME", "").strip()
    if not sessionid or not owner:
        raise RuntimeError(
            "Set SESSION_ID and OWNER_USERNAME in Render Environment Variables."
        )

    stop = threading.Event()
    bot_thread = threading.Thread(
        target=run_bot,
        args=(sessionid, owner, stop, {}, lambda message: print(message)),
        daemon=True,
        name="instagram-bot",
    )

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/", "/health"):
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found")
                return
            body = b"Instagram bot service is running"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            print("HTTP:", fmt % args)

    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    server.timeout = 1

    import signal

    def request_stop(_signum, _frame):
        stop.set()
        # shutdown() must be called from a thread other than serve_forever.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_stop)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, request_stop)

    print(f"🌐 Health server listening on port {port}")
    print("🤖 Starting Instagram-only bot thread...")
    bot_thread.start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop.set()
        server.server_close()
        bot_thread.join(timeout=10)


if __name__ == "__main__":
    main()
