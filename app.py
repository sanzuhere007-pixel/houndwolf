import os
import json
import time
import uuid
import random
import threading
import logging
import re
from urllib.parse import unquote
from pathlib import Path
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify
from instagrapi import Client

# -------------------- CONFIG --------------------
TG_TOKEN = os.getenv("TG_TOKEN", "").strip()
TG_OWNER = os.getenv("TG_OWNER", "").strip()  # Telegram numeric user ID
PANEL_PASSWORD = os.getenv("PANEL_PASSWORD", "").strip()

SESSION_FILE = os.getenv("SESSION_FILE", "/tmp/igbot_data/ig_session.json")
if SESSION_FILE.startswith("/tmp/"):
    logging.warning("SESSION_FILE is under /tmp and may be lost on restart; configure it on a persistent disk.")
Path(SESSION_FILE).parent.mkdir(parents=True, exist_ok=True)


def load_saved_session():
    """Load the session saved by the private Telegram setup wizard."""
    try:
        data = json.loads(Path(SESSION_FILE).read_text())
        return str(data.get("session", "")).strip()
    except (OSError, ValueError, TypeError):
        return ""


CFG = {
    "token": os.getenv("IG_SESSION", "").strip() or load_saved_session(),
    "ig_owner": os.getenv("IG_OWNER", "").strip().lower().lstrip("@"),
    "groups": [x.strip() for x in os.getenv("IG_GROUPS", "").split(",") if x.strip()],
    "admins": {
        x.strip().lower().lstrip("@")
        for x in os.getenv("IG_ADMINS", "").split(",") if x.strip()
    },
    "welcome_messages": [
        x.strip() for x in os.getenv(
            "WELCOME_MESSAGES", "Welcome {name}! Please read the group rules."
        ).replace("|", "\n").splitlines() if x.strip()
    ],
    "poll": max(10, int(os.getenv("IG_POLL", "15"))),
    "speed": "fast",
    "max_loop": "1h",
}

HELP = """+------ IGBOT HELP ------+
!ping [@u]    latency / ping
!minereact    react owner msgs
!breact       react own msgs
!react @u [e] react @u msgs
!kick @u      remove user
!add @u       add user
!rloop @u t   request a continuous reply loop
!dl           stop rloop
!uloop d t    send periodic group messages (capped)
!du           stop all loops
!status       bot status
!afk [why]    set afk
!help         this menu
---- owner only ----
!sudo @u      make admin
!dsudo @u     remove admin
!listsudo     list admins
+------------------------+"""

S = {
    "run": False,
    "stop": threading.Event(),
    "logs": [],
    "started": 0.0,
    "client": None,
    "lock": threading.RLock(),
}
RULES = {}          # group_key -> reaction rules
ULOOPS = {}         # group_key -> threading.Event
RLOOPS = {}         # group_key -> threading.Event
RLOOP_PENDING = {}  # (group_key, target_username) -> pending config
AFK = {}            # username -> reason
SEEN = {}           # group_key -> set(message IDs)
KNOWN = {}          # group_key -> set(user IDs)
TG_STATE = {}       # Telegram setup wizard state per chat

app = Flask(__name__)

@app.get("/")
def home():
    return "Houndwolf is running", 200

logging.basicConfig(level=logging.INFO)


def log(message):
    stamp = time.strftime("%H:%M:%S")
    with S["lock"]:
        S["logs"].append(f"{stamp} {message}")
        del S["logs"][:-100]
    logging.info(message)


def tg_call(method, **kwargs):
    if not TG_TOKEN:
        raise RuntimeError("TG_TOKEN is not configured")
    response = requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
        json=kwargs,
        timeout=40,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "Telegram API error"))
    return data.get("result")


def tg_send(chat_id, text, reply_markup=None):
    args = {"chat_id": chat_id, "text": text[:4000]}
    if reply_markup:
        args["reply_markup"] = reply_markup
    return tg_call("sendMessage", **args)


def panel_keyboard():
    def mark(value):
        return "✅ " if CFG["speed"] == value else ""

    return {
        "inline_keyboard": [
            [
                {"text": mark("slow") + "slow", "callback_data": "speed:slow"},
                {"text": mark("fast") + "fast", "callback_data": "speed:fast"},
                {"text": mark("veryfast") + "veryfast", "callback_data": "speed:veryfast"},
            ],
            [
                {"text": ("✅ " if CFG["max_loop"] == "10m" else "") + "loop 10m",
                 "callback_data": "loop:10m"},
                {"text": ("✅ " if CFG["max_loop"] == "1h" else "") + "loop 1h",
                 "callback_data": "loop:1h"},
                {"text": ("✅ " if CFG["max_loop"] == "6h" else "") + "loop 6h",
                 "callback_data": "loop:6h"},
            ],
            [
                {"text": "📨 Requests", "callback_data": "requests"},
                {"text": "👻 Hidden", "callback_data": "hidden"},
                {"text": "Auto-accept: OFF", "callback_data": "autoonfo"},
            ],
            [
                {"text": "🔄 Refresh", "callback_data": "refresh"},
                {"text": "🛑 Stop bot", "callback_data": "stop"},
            ],
            [{"text": "⬅️ Back", "callback_data": "back"}],
        ]
    }


def panel_text():
    uptime = int(time.time() - S["started"]) if S["run"] else 0
    return (
        f"Bot control\n\n"
        f"IG: @{CFG['ig_owner'] or 'not set'}\n"
        f"owner: @{CFG['ig_owner'] or 'not set'}\n"
        f"status: {'🟢 running' if S['run'] else '🔴 stopped'}\n"
        f"speed: {CFG['speed']}\n"
        f"poll: {CFG['poll']}s\n"
        f"max loop: {CFG['max_loop']}\n"
        f"admins: {len(CFG['admins'])}\n"
        f"groups: {len(CFG['groups'])} (auto-discovery)\n"
        f"uptime: {uptime // 60}m\n"
        f"active loops: {len(RLOOPS) + len(ULOOPS)}"
    )


def show_panel(chat_id, message_id=None):
    args = {
        "chat_id": chat_id,
        "text": panel_text(),
        "reply_markup": panel_keyboard(),
    }
    if message_id is not None:
        args["message_id"] = message_id
        tg_call("editMessageText", **args)
    else:
        tg_call("sendMessage", **args)


def authorized_tg(user_id):
    return str(user_id) == TG_OWNER


def handle_callback(query):
    user_id = query.get("from", {}).get("id")
    if not authorized_tg(user_id):
        tg_call("answerCallbackQuery", callback_query_id=query["id"],
                text="Owner only", show_alert=True)
        return

    data = query.get("data", "")
    msg = query.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")

    if data.startswith("speed:"):
        speed = data.split(":", 1)[1]
        values = {"slow": 60, "fast": 25, "veryfast": 15}
        if speed in values:
            CFG["speed"] = speed
            CFG["poll"] = values[speed]
    elif data.startswith("loop:"):
        CFG["max_loop"] = data.split(":", 1)[1]
    elif data == "stop":
        S["stop"].set()
    elif data in ("requests", "hidden", "autoonfo"):
        tg_call("answerCallbackQuery", callback_query_id=query["id"],
                text="This feature is not enabled in this build.")
        return

    tg_call("answerCallbackQuery", callback_query_id=query["id"])
    if chat_id is not None and message_id is not None:
        show_panel(chat_id, message_id)


def reply(cl, group_id, text, message=None):
    kwargs = {"thread_ids": [int(group_id)]}
    if message is not None:
        kwargs["reply_to_message"] = message
    try:
        return cl.direct_send(text, **kwargs)
    except TypeError:
        return cl.direct_send(text, thread_ids=[int(group_id)])


def add_reaction(cl, group_id, message, emoji="❤️"):
    context = str(uuid.uuid4())
    cl.private_request(
        "direct_v2/threads/broadcast/reaction/",
        data={
            "thread_id": str(group_id),
            "item_type": "reaction",
            "reaction_type": "like",
            "reaction_status": "created",
            "node_type": "item",
            "emoji": emoji,
            "item_id": message.id,
            "client_context": context,
            "mutation_token": context,
            "_uuid": cl.uuid,
        },
        with_signature=False,
    )


def parse_target(parts):
    if len(parts) > 1 and parts[1].startswith("@"):
        return parts[1][1:].lower(), " ".join(parts[2:])
    return "", " ".join(parts[1:])


def group_rules(group_id):
    return RULES.setdefault(str(group_id), {"reactions": {}})


def parse_interval(value):
    match = re.fullmatch(r"(\d+)(s|m)", value.lower())
    if not match:
        return 0
    amount = int(match.group(1))
    return amount * (60 if match.group(2) == "m" else 1)


def stop_group_loops(group_key, include_pending=True):
    r_ev = RLOOPS.pop(group_key, None)
    if r_ev:
        r_ev.set()
    u_ev = ULOOPS.pop(group_key, None)
    if u_ev:
        u_ev.set()
    if include_pending:
        for key in [k for k in RLOOP_PENDING if k[0] == group_key]:
            RLOOP_PENDING.pop(key, None)
    return bool(r_ev or u_ev)


def run_uloop(cl, group_id, interval, text, event, anchor_message=None):
    group_key = str(group_id)
    log(f"uloop started in {group_key} (interval={interval}s)")
    for _ in range(5):
        if event.is_set() or S["stop"].is_set():
            break
        try:
            reply(cl, group_id, text, anchor_message)
            log(f"Limited uloop reply sent in {group_key}.")
        except Exception as exc:
            log(f"uloop error in {group_key}: {exc}")
        if event.wait(interval):
            break
    if ULOOPS.get(group_key) is event:
        ULOOPS.pop(group_key, None)
    log(f"uloop stopped in {group_key}")


def run_rloop(cl, group_id, target_username, target_user_id, reply_text, event, seen_ids):
    """Reply only to newly received messages from the confirmed target; !dl stops it."""
    group_key = str(group_id)
    log(f"rloop started for @{target_username} in {group_key}")
    last_sent = 0.0
    processed = {str(x) for x in seen_ids if x}

    while not event.is_set() and not S["stop"].is_set():
        try:
            thread = cl.direct_thread(int(group_id))
            new_target_messages = []

            for candidate in reversed(thread.messages):
                message_id = str(getattr(candidate, "id", ""))
                sender_id = str(getattr(candidate, "user_id", ""))
                if (message_id and message_id not in processed
                        and sender_id == str(target_user_id)):
                    new_target_messages.append(candidate)

            for candidate in new_target_messages:
                if event.is_set() or S["stop"].is_set():
                    break

                message_id = str(getattr(candidate, "id", ""))
                if message_id:
                    processed.add(message_id)

                wait_for = 15 - (time.time() - last_sent)
                if last_sent and wait_for > 0 and event.wait(wait_for):
                    break

                if event.is_set() or S["stop"].is_set():
                    break

                reply(cl, group_id, reply_text, candidate)
                last_sent = time.time()
                log(f"rloop reply sent to @{target_username} in {group_key}")

        except Exception as exc:
            log(f"rloop error in {group_key}: {exc}")

        if event.wait(5):
            break

    if RLOOPS.get(group_key) is event:
        RLOOPS.pop(group_key, None)
    log(f"rloop stopped for @{target_username} in {group_key}")


def handle_command(cl, group_id, message, username, text, members, recent_messages=None):
    parts = text.strip().split()
    if not parts:
        return
    command = parts[0].lower()
    target, rest = parse_target(parts)
    # Only the bot owner and bot-level admins get Pong.
    # Instagram group-chat admin/moderator status is intentionally ignored.
    owner = bool(CFG["ig_owner"]) and username == CFG["ig_owner"]
    is_admin = username in CFG["admins"]
    is_privileged = owner or is_admin
    # Every Instagram command is restricted to the bot owner/admins.
    # Non-admin command attempts receive one consistent response.
    if command.startswith("!") and not is_privileged:
        send = lambda value: reply(cl, group_id, value, message)
        send("Know your place, fool.")
        return

    group_key = str(group_id)
    rules = group_rules(group_key)
    send = lambda value: reply(cl, group_id, value, message)

    if command == "!help":
        send(HELP)
    elif command == "!ping":
        if not is_privileged:
            send("Know your place, brat.")
            return
        try:
            ts = message.timestamp
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            latency = (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
            send(f"Pong: {max(0, latency):.1f}s" + (f" @{target}" if target else ""))
        except Exception:
            send("Pong!")
    elif command == "!status":
        uptime = int(time.time() - S["started"]) if S["run"] else 0
        send(
            f"Running: {S['run']} | uptime: {uptime // 60}m\n"
            f"Groups: {len(CFG['groups'])} | admins: {len(CFG['admins'])}\n"
            f"Reaction rules: {len(rules['reactions'])}"
        )
    elif command == "!afk":
        reason = " ".join(parts[1:]) or "busy"
        AFK[username] = reason
        send(f"AFK enabled: {reason}")
    elif command == "!react" and target:
        if not is_privileged:
            send("Only group admins can set reaction rules.")
        else:
            rules["reactions"][target] = rest or "❤️"
            send(f"Reaction rule set for @{target}.")
    elif command == "!minereact":
        if not is_privileged:
            send("Only group admins can use this command.")
        elif not CFG["ig_owner"]:
            send("IG owner is not set.")
        else:
            rules["reactions"][CFG["ig_owner"]] = " ".join(parts[1:]) or "❤️"
            send("Owner reaction rule set.")
    elif command == "!breact":
        if not is_privileged:
            send("Only group admins can use this command.")
        else:
            rules["reactions"]["__bot__"] = " ".join(parts[1:]) or "❤️"
            send("Bot reaction rule set.")
    elif command == "!sudo" and target:
        if not owner:
            send("Only the bot owner can use this command.")
        else:
            CFG["admins"].add(target)
            send(f"@{target} is now an admin.")
    elif command == "!dsudo" and target:
        if not owner:
            send("Only the bot owner can use this command.")
        else:
            CFG["admins"].discard(target)
            send(f"@{target} is no longer an admin.")
    elif command == "!listsudo":
        if not owner:
            send("Only the bot owner can use this command.")
        else:
            send("Admins: " + (", ".join(sorted(CFG["admins"])) or "none"))
    elif command in ("!kick", "!add") and target:
        if not is_privileged:
            send("Only group admins can use this command.")
            return
        if command == "!kick":
            uid = members.get(target)
            if not uid:
                send("User was not found in this group.")
                return
            if target == CFG["ig_owner"]:
                send("The owner cannot be removed.")
                return
            cl.private_request(
                f"direct_v2/threads/{group_id}/remove_users/",
                data={"user_ids": json.dumps([int(uid)]), "_uuid": cl.uuid},
                with_signature=False,
            )
            send(f"@{target} remove request sent.")
        else:
            uid = cl.user_id_from_username(target)
            cl.private_request(
                f"direct_v2/threads/{group_id}/add_user/",
                data={"user_ids": json.dumps([int(uid)]), "_uuid": cl.uuid},
                with_signature=False,
            )
            send(f"@{target} add request sent.")
    elif command == "!rloop":
        if not is_privileged:
            send("Only group admins can use this command.")
        elif not target or not rest:
            send("Usage: !rloop @username text")
        elif target not in members:
            send(f"@{target} is not a member of this group.")
        else:
            previous = RLOOPS.pop(group_key, None)
            if previous:
                previous.set()
            RLOOP_PENDING[(group_key, target)] = {
                "requester": username,
                "text": rest,
                "target_id": str(members[target]),
            }
            send(
                f"@{target}, reply YES to allow the continuous reply loop. "
                f"Reply text: {rest}"
            )
    elif command == "!dl":
        if not is_privileged:
            send("Only group admins can use this command.")
        else:
            event = RLOOPS.pop(group_key, None)
            pending_removed = False
            for key in [k for k in RLOOP_PENDING if k[0] == group_key]:
                RLOOP_PENDING.pop(key, None)
                pending_removed = True
            if event:
                event.set()
                send("rloop stopped.")
            elif pending_removed:
                send("Pending rloop request cancelled.")
            else:
                send("No active rloop.")
    elif command == "!uloop":
        if not is_privileged:
            send("Only group admins can use this command.")
        elif len(parts) < 3:
            send("Usage: !uloop duration text")
        else:
            interval = max(60, parse_interval(parts[1]))
            loop_text = " ".join(parts[2:])
            prev_uloop = ULOOPS.pop(group_key, None)
            if prev_uloop:
                prev_uloop.set()
            ev = threading.Event()
            ULOOPS[group_key] = ev
            threading.Thread(
                target=run_uloop,
                args=(cl, group_id, interval, loop_text, ev, message),
                daemon=True,
                name=f"uloop-{group_key}",
            ).start()
            send(f"uloop started (every {interval}s, max 5). Use !du to stop.")
    elif command == "!du":
        if not is_privileged:
            send("Only group admins can use this command.")
        else:
            stopped = stop_group_loops(group_key, include_pending=True)
            send("All loops stopped." if stopped else "No active loops to stop.")
    else:
        send("Unknown command. Send !help for the command list.")


def process_passive(cl, group_id, message, username, text):
    rules = group_rules(group_id)
    reaction = rules["reactions"].get("__bot__") if username == "__bot__" else rules["reactions"].get(username)
    if reaction:
        try:
            add_reaction(cl, group_id, message, reaction)
        except Exception as exc:
            log(f"Reaction failed in {group_id}: {exc}")

    if not username or username == "__bot__":
        return

    if username in AFK:
        AFK.pop(username, None)
        try:
            reply(cl, group_id, f"@{username} is back. AFK disabled.", message)
        except Exception as exc:
            log(f"AFK reply failed: {exc}")

    lowered = (text or "").lower()
    for afk_user, reason in list(AFK.items()):
        if afk_user != username and f"@{afk_user}" in lowered:
            try:
                reply(cl, group_id, f"@{afk_user} AFK hai: {reason}", message)
            except Exception as exc:
                log(f"AFK notice failed: {exc}")


def run_instagram():
    cl = Client()
    cl.delay_range = [2, 5]
    try:
        cl.login_by_sessionid(CFG["token"])
        S["client"] = cl
        log("Instagram login successful.")
        if TG_TOKEN and TG_OWNER:
            tg_send(int(TG_OWNER), "🟢 Instagram login successful. /panel")
    except Exception as exc:
        log(f"Instagram login failed: {exc}")
        S["run"] = False
        if TG_TOKEN and TG_OWNER:
            try:
                tg_send(int(TG_OWNER), f"🔴 Instagram login failed: {str(exc)[:500]}")
            except Exception:
                pass
        return

    last_discovery = 0.0
    while not S["stop"].is_set():
        if time.time() - last_discovery >= 120:
            try:
                inbox_threads = cl.direct_threads(amount=100)
                discovered = []
                for inbox_thread in inbox_threads:
                    users = getattr(inbox_thread, "users", []) or []
                    thread_id = getattr(inbox_thread, "id", None) or getattr(inbox_thread, "thread_id", None)
                    if thread_id and len(users) > 2:
                        discovered.append(str(thread_id))
                CFG["groups"] = sorted(set(str(g) for g in CFG["groups"]) | set(discovered))
                log(f"Group discovery refreshed: {len(CFG['groups'])} group chats.")
            except Exception as exc:
                log(f"Group discovery error: {exc}")
            last_discovery = time.time()

        for group_id in list(CFG["groups"]):
            if S["stop"].is_set():
                break
            group_key = str(group_id)
            try:
                thread = cl.direct_thread(int(group_id))
                members = {
                    str(user.username).lower(): str(user.pk)
                    for user in thread.users if getattr(user, "username", None)
                }
                if group_key not in SEEN:
                    SEEN[group_key] = {str(item.id) for item in thread.messages}
                    KNOWN[group_key] = set(members.values())
                    log(f"Watching group {group_key}.")
                    continue

                for item in reversed(thread.messages):
                    item_id = str(item.id)
                    if item_id in SEEN[group_key]:
                        continue
                    SEEN[group_key].add(item_id)
                    sender_id = str(item.user_id)
                    username = next(
                        (name for name, uid in members.items() if uid == sender_id), ""
                    )
                    if sender_id == str(cl.user_id):
                        username = "__bot__"
                    body = (item.text or "").strip()

                    pending_key = (group_key, username)
                    pending = RLOOP_PENDING.get(pending_key)
                    if pending and body.upper() == "YES" and sender_id == pending["target_id"]:
                        RLOOP_PENDING.pop(pending_key, None)
                        prev_rloop = RLOOPS.pop(group_key, None)
                        if prev_rloop:
                            prev_rloop.set()
                        event = threading.Event()
                        seen_before_start = {
                            str(getattr(existing, "id", ""))
                            for existing in thread.messages
                        }
                        RLOOPS[group_key] = event
                        threading.Thread(
                            target=run_rloop,
                            args=(
                                cl, group_id, username, sender_id,
                                pending["text"], event, seen_before_start
                            ),
                            daemon=True,
                            name=f"rloop-{group_key}",
                        ).start()
                        reply(cl, group_id, f"Rloop enabled for @{username}. Use !dl to stop.", item)
                        log(f"rloop consent received from @{username} in {group_key}")
                        continue

                    command_name = body.split(maxsplit=1)[0].lower() if body else ""
                    is_privileged_sender = username in (
                        CFG["admins"] | ({CFG["ig_owner"]} if CFG["ig_owner"] else set())
                    )

                    # Pass every command to handle_command; it sends the
                    # standard response to non-admin command attempts.
                    if body.startswith("!"):
                        try:
                            handle_command(
                                cl, group_id, item, username, body,
                                members, thread.messages
                            )
                            log(f"{command_name} by @{username} in {group_key}")
                        except Exception as exc:
                            log(f"Command error in {group_key}: {exc}")
                    else:
                        process_passive(cl, group_id, item, username, body)

                current_ids = set(members.values())
                added_ids = current_ids - KNOWN.get(group_key, set())
                if added_ids and CFG["welcome_messages"]:
                    added_names = [
                        name for name, uid in members.items() if uid in added_ids
                    ]
                    if added_names:
                        names = " ".join("@" + name for name in added_names)
                        welcome = random.choice(CFG["welcome_messages"]).replace("{name}", names)
                        cl.direct_send(welcome, thread_ids=[int(group_id)])
                        log(f"Welcome message sent in {group_key}.")
                KNOWN[group_key] = current_ids

            except Exception as exc:
                log(f"Group {group_key} error: {exc}")

        S["stop"].wait(CFG["poll"])

    for group_key in list(set(RLOOPS) | set(ULOOPS)):
        stop_group_loops(group_key, include_pending=False)

    S["run"] = False
    S["client"] = None
    log("Instagram bot stopped.")
    if TG_TOKEN and TG_OWNER:
        try:
            tg_send(int(TG_OWNER), "⏹ Instagram bot stopped.")
        except Exception:
            pass


def launch():
    with S["lock"]:
        if S["run"]:
            return False, "Bot already running."
        if not CFG["token"] or not CFG["ig_owner"]:
            return False, "Complete Instagram session and username setup through Telegram /start first."
        CFG["admins"].add(CFG["ig_owner"])
        S["stop"] = threading.Event()
        S["run"] = True
        S["started"] = time.time()
        thread = threading.Thread(target=run_instagram, daemon=True)
        thread.start()
    return True, "Bot starting."


def telegram_loop():
    offset = 0
    try:
        tg_call("deleteWebhook", drop_pending_updates=True)
        log("Telegram webhook cleared; polling started.")
    except Exception as exc:
        log(f"Telegram webhook cleanup warning: {exc}")
    while True:
        try:
            updates = tg_call("getUpdates", offset=offset, timeout=30,
                              allowed_updates=["message", "callback_query"])
            for update in updates:
                offset = update["update_id"] + 1
                if "callback_query" in update:
                    handle_callback(update["callback_query"])
                    continue

                message = update.get("message", {})
                user_id = message.get("from", {}).get("id")
                chat = message.get("chat", {})
                chat_id = chat.get("id")
                text = (message.get("text") or "").strip()
                if not authorized_tg(user_id) or not text:
                    continue
                if chat.get("type") != "private":
                    tg_send(chat_id, "Security: setup commands sirf bot ke private chat mein bhejo.")
                    continue

                command = text.split()[0].lower().split("@")[0]
                if command == "/start":
                    TG_STATE[int(user_id)] = "session"
                    tg_send(chat_id, "IGBOT setup\nStep 1/2: Apna Instagram session ID private chat mein bhejo. Isse kisi group mein share mat karna.")
                    continue
                if command == "/panel":
                    show_panel(chat_id)
                    continue
                if command == "/on":
                    ok, msg = launch()
                    tg_send(chat_id, ("🟢 " if ok else "ℹ️ ") + msg)
                    continue
                if command == "/off":
                    S["stop"].set()
                    tg_send(chat_id, "⏹ Bot stop request sent.")
                    continue

                state = TG_STATE.get(int(user_id))
                if state == "session":
                    candidate = unquote(text.strip()).strip()
                    try:
                        test_client = Client()
                        test_client.delay_range = [1, 2]
                        test_client.login_by_sessionid(candidate)
                        CFG["token"] = candidate
                        session_path = Path(SESSION_FILE)
                        session_path.parent.mkdir(parents=True, exist_ok=True)
                        session_path.write_text(json.dumps({"session": candidate}))
                        try:
                            session_path.chmod(0o600)
                        except OSError:
                            pass
                        TG_STATE[int(user_id)] = "owner"
                        tg_send(chat_id, "✅ Session verified.\nStep 2/2: Send the Instagram owner username, with or without @.")
                    except Exception as exc:
                        tg_send(chat_id, "❌ Session verify nahi hua. Sahi session ID bhejo; login challenge ko bypass nahi kiya jayega.")
                        log(f"Telegram session verification failed: {exc}")
                    continue
                if state == "owner":
                    owner = text.strip().lstrip("@").lower()
                    if not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", owner):
                        tg_send(chat_id, "That username does not look valid. Please send the Instagram @username again.")
                        continue
                    CFG["ig_owner"] = owner
                    CFG["admins"].add(owner)
                    TG_STATE.pop(int(user_id), None)
                    tg_send(
                        chat_id,
                        "✅ Owner set: @" + owner + "\n"
                        "Joined group chats automatically discover honge. /on bhejkar bot start karo.",
                    )
                    show_panel(chat_id)
                    continue

                tg_send(chat_id, "Commands: /start (session setup), /panel, /on (start), /off (stop).")
        except Exception as exc:
            log(f"Telegram polling error: {exc}")
            time.sleep(5)


@app.get("/ping")
def ping():
    return "ok", 200


@app.get("/status")
def status():
    uptime = int(time.time() - S["started"]) if S["run"] else 0
    return jsonify(
        running=S["run"],
        uptime_seconds=uptime,
        logs=S["logs"][-10:],
    )


def validate_config():
    missing = []
    if not TG_TOKEN:
        missing.append("TG_TOKEN")
    if not TG_OWNER:
        missing.append("TG_OWNER")
    if not CFG["token"]:
        missing.append("Instagram session: Telegram /start required")
    if not CFG["ig_owner"]:
        missing.append("IG_OWNER")
    if missing:
        log("Missing environment variables: " + ", ".join(missing))


_TELEGRAM_THREAD = None
if TG_TOKEN and TG_OWNER:
    _TELEGRAM_THREAD = threading.Thread(target=telegram_loop, daemon=True)
    _TELEGRAM_THREAD.start()

if __name__ == "__main__":
    validate_config()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
