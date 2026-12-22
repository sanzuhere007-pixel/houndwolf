"""Instagram DM command bot (instagrapi). Only the owner can run commands.
The session ID and owner are set from a private Telegram chat."""
import json
import os
import random
import re
import threading
import time
from pathlib import Path

import requests
from instagrapi import Client
from instagrapi.exceptions import (ChallengeRequired, FeedbackRequired,
                                   LoginRequired, PleaseWaitFewMinutes)

SESSION = Path("session.json")   # keep private: it grants access to the account
PING_COOLDOWN = 60               # seconds before the same user can be pinged again
MIN_GAP = 1.0                    # minimum seconds between inbox checks

DATA = Path("data.json")          # saved quotes, promises, custom commands, settings
STARTED = time.time()
EMPTY = {"autoreact": None, "public": False, "afk": None,
         "custom": {"!hello": "Hey there 👋"}, "quotes": {}, "promises": {}, "scores": {},
         "breact": None, "sudo": {}, "user_react": {}}
state = {**EMPTY, **(json.loads(DATA.read_text()) if DATA.exists() else {})}
polls, trivia, timers, last_ping, last_use = {}, {}, [], {}, {}
loops = {}                       # thread id -> stop event for !uloop
LOOP_MAX = 10                    # a loop stops itself after this many messages

QUESTIONS = [("Which planet is known as the Red Planet?", "mars"),
             ("What is the capital of Japan?", "tokyo"),
             ("How many sides does a hexagon have?", "6"),
             ("What gas do plants absorb?", "carbon dioxide"),
             ("Which is the largest ocean?", "pacific")]
PUBLIC = {"!help", "!flip", "!roll", "!pick", "!8ball", "!rps", "!ship", "!poll", "!vote",
          "!results", "!trivia", "!answer", "!scores", "!quote", "!promise", "!promises"}

HELP = """✨ 𝗔𝗨𝗧𝗢𝗕𝗢𝗧 ✨
━━━━━━━━━━━━
🎲 𝗙𝘂𝗻
!flip · !roll 20 · !8ball q
!pick a, b · !rps rock · !ship a b
🗳️ 𝗚𝗿𝗼𝘂𝗽
!poll q | a | b · !vote 1 · !results
!trivia · !answer x · !scores
📌 𝗠𝗲𝗺𝗼𝗿𝘆
!save (reply) · !quote
!promise x · !promises
!kept 1 · !broken 1
⚡ 𝗧𝗼𝗼𝗹𝘀
!ping [@u] · !status · !help
!react 🔥 (reply) · !react @u 🔥/off
!uloop 5m text (x10) · !du
!remind 10m x · !cancel
🛡️ 𝗔𝗱𝗺𝗶𝗻
!kick @u · !add @u
!minereact 🔥/off · !breact 🔥/off
!afk why · !public on/off
!add !cmd reply · !del !cmd
👑 𝗢𝘄𝗻𝗲𝗿
!sudo @u · !dsudo @u · !listsudo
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
    event = loops.pop(tid, None)
    if event:
        event.set()
    return bool(event)


def start_loop(cl, tid, secs, note):
    stop_loop(tid)
    event = loops[tid] = threading.Event()

    def run():
        for _ in range(LOOP_MAX):
            if event.wait(secs):
                return
            try:
                cl.direct_send(note, thread_ids=[int(tid)])
            except Exception as e:           # never keep retrying a blocked send
                print(f"Loop stopped: {e!r}")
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
    who = next((u.username for u in thread.users if str(u.pk) == str(msg.user_id)), "owner")

    def say(reply):
        rt.direct_send_text(tid, reply[:1000])

    if not is_admin:
        if not (state["public"] and (cmd in PUBLIC or cmd in state["custom"])):
            return
        if time.time() - last_use.get(msg.user_id, 0) < 10:   # anti-flood
            return
        last_use[msg.user_id] = time.time()

    reply = getattr(msg, "reply", None)
    ids = [m.id for m in thread.messages]                     # newest first
    older = thread.messages[ids.index(msg.id) + 1:]
    target = reply or (older[0] if older else None)
    promises = state["promises"].setdefault(tid, [])
    quotes = state["quotes"].setdefault(tid, [])
    scores = state["scores"].setdefault(tid, {})

    if cmd == "!help":
        say(HELP + "".join(f"\n{c}" for c in state["custom"])[:200])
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
    elif cmd == "!uloop":
        m = re.fullmatch(r"(\d{1,4})([smh])", args[0].lower()) if args else None
        secs = int(m[1]) * {"s": 1, "m": 60, "h": 3600}[m[2]] if m else 0
        note = " ".join(args[1:]).replace("@", "")     # no repeated mentions
        if not 30 <= secs <= 86400 or not note:
            say("Use !uloop 5m text (30s to 24h).")
        else:
            start_loop(cl, tid, secs, note)
            say(f"🔁 Every {args[0]}, {LOOP_MAX} times. !du to stop.")
    elif cmd == "!du":
        say("Loop stopped." if stop_loop(tid) else "No loop running.")
    elif cmd == "!ping":
        user = args[0].lstrip("@").lower()
        if user not in {u.username.lower() for u in thread.users}:
            say("That user isn't in this chat.")
        elif time.time() - last_ping.get(user, 0) < PING_COOLDOWN:
            say("Already pinged. Try again in a minute.")
        else:
            last_ping[user] = time.time()
            say(f"@{user} 👋 you're being pinged")
    elif cmd == "!react" and target:
        rt.direct_send_reaction(tid, str(target.id), emoji=args[0] if args else "❤")
    elif cmd == "!autoreact":
        state["autoreact"] = None if not args or args[0].lower() == "off" else args[0]
        say(f"Auto-react: {state['autoreact'] or 'off'}")
    elif cmd == "!public":
        state["public"] = args[:1] == ["on"]
        say(f"Public commands: {'on' if state['public'] else 'off'}")
    elif cmd == "!afk":
        state["afk"] = rest or "away"
        say(f"💤 AFK: {state['afk']}")
    elif cmd == "!flip":
        say(random.choice(["🪙 Heads", "🪙 Tails"]))
    elif cmd == "!roll":
        sides = int(args[0]) if args and args[0].isdecimal() and len(args[0]) < 7 else 6
        say(f"🎲 {random.randint(1, max(2, sides))}")
    elif cmd == "!pick" and rest:
        say("👉 " + random.choice(rest.split(",")).strip())
    elif cmd == "!8ball":
        say("🎱 " + random.choice(["Yes", "No", "Maybe", "Definitely", "Ask later", "Doubtful"]))
    elif cmd == "!rps" and args and args[0].lower() in ("rock", "paper", "scissors"):
        mine, you = random.choice(["rock", "paper", "scissors"]), args[0].lower()
        wins = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
        say(f"I chose {mine}. " + ("Draw!" if mine == you else "You win!" if wins[you] == mine else "I win!"))
    elif cmd == "!ship" and len(args) >= 2:
        say(f"💘 {args[0]} + {args[1]}: {random.randint(0, 100)}%")
    elif cmd == "!poll" and "|" in rest:
        q, *options = [p.strip() for p in rest.split("|")]
        polls[tid] = {"q": q, "options": options, "votes": {}}
        say(f"🗳️ {q}\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(options, 1)))
    elif cmd == "!vote" and tid in polls and args:
        if args[0] in [str(i + 1) for i in range(len(polls[tid]["options"]))]:
            polls[tid]["votes"][str(msg.user_id)] = int(args[0]) - 1
    elif cmd == "!results" and tid in polls:
        p = polls[tid]
        say(f"📊 {p['q']}\n" + "\n".join(
            f"{o}: {list(p['votes'].values()).count(i)}" for i, o in enumerate(p["options"])))
    elif cmd == "!trivia":
        q, trivia[tid] = random.choice(QUESTIONS)
        say(f"🧠 {q}\nReply with !answer your-answer")
    elif cmd == "!answer" and tid in trivia and rest.lower() == trivia[tid]:
        del trivia[tid]
        scores[who] = scores.get(who, 0) + 1
        say(f"✅ Correct, {who}!")
    elif cmd == "!scores":
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        say("🏆 " + ("\n".join(f"{n}: {v}" for n, v in ranked) or "No scores yet."))
    elif cmd == "!save" and target and target.text:
        quotes.append(target.text[:300])
        say("📌 Saved.")
    elif cmd == "!quote":
        say(f"💬 {random.choice(quotes)}" if quotes else "No quotes yet.")
    elif cmd == "!promise" and rest:
        promises.append({"who": who, "text": rest[:200], "result": "open"})
        say(f"🤝 Promise #{len(promises)} recorded.")
    elif cmd == "!promises":
        say("\n".join(f"#{i} {p['who']}: {p['text']} ({p['result']})"
                      for i, p in enumerate(promises, 1)) or "No promises yet.")
    elif cmd in ("!kept", "!broken") and args and args[0] in [str(i + 1) for i in range(len(promises))]:
        promises[int(args[0]) - 1]["result"] = cmd[1:]
        say(f"⚖️ Promise #{args[0]}: {cmd[1:]}")
    elif cmd == "!remind":
        m = re.fullmatch(r"(\d{1,4})([smh])", args[0].lower()) if args else None
        secs = int(m[1]) * {"s": 1, "m": 60, "h": 3600}[m[2]] if m else 0
        timers[:] = [t for t in timers if t.is_alive()]
        if not 30 <= secs <= 86400 or len(timers) >= 5:
            say("Use !remind 10m text (30s to 24h, 5 at most).")
        else:
            note = "⏰ " + (" ".join(args[1:]) or "Reminder!")
            t = threading.Timer(secs, lambda: cl.direct_send(note, thread_ids=[int(tid)]))
            t.daemon = True
            t.start()
            timers.append(t)
            say(f"Reminder set for {args[0]}.")
    elif cmd == "!cancel":
        for t in timers:
            t.cancel()
        timers.clear()
        say("Reminders cancelled.")
    elif cmd == "!status":
        say(f"🟢 Up {int((time.time() - STARTED) // 60)} min | auto-react: "
            f"{state['autoreact'] or 'off'} | public: {state['public']}")
    elif cmd == "!add" and len(args) > 1 and args[0].startswith("!"):
        state["custom"][args[0].lower()] = rest[len(args[0]):].strip()
        say(f"Added {args[0].lower()}")
    elif cmd == "!del" and args:
        state["custom"].pop(args[0].lower(), None)
        say("Removed.")
    elif cmd in state["custom"]:
        say(state["custom"][cmd])
    elif f"@{bot_name}" in text.lower():
        say("I'm here! Send !help ✨")


def check_inbox(cl, rt, bot_name, owner_id, started, seen):
    owner_name = state['owner']
    for thread in cl.direct_threads(amount=10, thread_message_limit=10):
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
            is_owner = uid == owner_id
            is_admin = is_owner or uid in state["sudo"]
            chosen = state["user_react"].get(str(thread.id), {}).get(uid)
            if chosen and msg.item_type != "action_log":
                rt.direct_send_reaction(str(thread.id), str(msg.id), emoji=chosen)
            text = (msg.text or "").lower()
            if is_owner:
                if state["afk"] and not text.startswith("!afk"):
                    state["afk"] = None            # you're back
                if (state["autoreact"] and msg.item_type != "action_log"
                        and not text.startswith("!autoreact")):
                    rt.direct_send_reaction(str(thread.id), str(msg.id), emoji=state["autoreact"])
            elif (state["afk"] and f"@{owner_name}" in text
                  and time.time() - last_use.get("afk", 0) > 60):
                last_use["afk"] = time.time()
                rt.direct_send_text(str(thread.id), f"💤 {owner_name} is AFK: {state['afk']}")
            handle(cl, rt, bot_name, thread, msg, is_owner, is_admin, owner_id)
            save()


def run_bot(sessionid, owner, stop, box, notify):
    """Instagram loop. Runs in its own thread until stop is set."""
    try:
        cl, bot_name = login(sessionid)
        owner = owner.lstrip("@")
        if owner.isdecimal():                      # numeric user ID
            owner_id, owner = owner, cl.user_info(owner).username
        else:                                      # username
            owner_id = str(cl.user_id_from_username(owner))
    except Exception as e:
        notify(f"❌ Login failed: {type(e).__name__}. Check the session ID and owner.")
        print(f"Login failed: {e!r}")
        return
    box["cl"] = cl
    state["owner"] = owner.lower()
    started = time.time() - 5
    seen = set()
    wake = threading.Event()       # set whenever a new message event arrives
    rt = None
    last_check = 0
    notify(f"🟢 Running as @{bot_name}. Owner: @{owner}")

    while not stop.is_set():
        try:
            if rt is None:
                cl.realtime_on("message", lambda payload: wake.set())
                rt = cl.realtime_connect()
                rt.direct_subscribe()
                wake.set()                         # catch up after (re)connecting
            if wake.is_set():
                wake.clear()
                time.sleep(max(0, MIN_GAP - (time.time() - last_check)))
                last_check = time.time()
                check_inbox(cl, rt, bot_name, owner_id, started, seen)
            try:
                cl.realtime_read_once()            # waits for the next event
            except TimeoutError:
                rt.ping()                          # quiet connection: keep it alive
                wake.set()
        except (ChallengeRequired, LoginRequired, FeedbackRequired, PleaseWaitFewMinutes) as e:
            notify(f"⚠️ Instagram blocked or challenged the account ({type(e).__name__}). "
                   "Stopped. Check the app before restarting.")
            break
        except Exception as e:
            if stop.is_set():
                break
            print(f"Error: {e!r} (reconnecting in 10s)")
            try:
                cl.realtime_disconnect()
            except Exception:
                pass
            rt = None
            stop.wait(10)

    for t in timers:
        t.cancel()
    timers.clear()
    for tid in list(loops):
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

    def notify(text):
        print(text)
        tg("sendMessage", chat_id=admin, text=text)

    sessionid, owner = "", ""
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

    notify("🤖 Ready. Send /session <id> then /owner <username or user ID>.")
    offset = 0
    while True:
        try:
            for update in tg("getUpdates", offset=offset, timeout=30).get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message") or {}
                chat = msg.get("chat", {})
                # Only you, and only in a private chat with the bot.
                if str(msg.get("from", {}).get("id")) != admin or chat.get("type") != "private":
                    continue
                cmd, _, value = (msg.get("text") or "").strip().partition(" ")
                cmd, value = cmd.lower(), value.strip()
                if cmd == "/session" and value:
                    sessionid = value
                    tg("deleteMessage", chat_id=chat["id"], message_id=msg["message_id"])
                    notify("✅ Session ID saved (message deleted). "
                           + ("Send /run." if owner else "Now send /owner."))
                elif cmd == "/owner" and value:
                    owner = value
                    notify(f"✅ Owner set to {owner}. "
                           + ("Send /run." if sessionid else "Now send /session."))
                elif cmd == "/run":
                    if not sessionid or not owner:
                        notify("Set both /session and /owner first.")
                    elif not halt():
                        notify("Old bot is still stopping. Try /run again shortly.")
                    else:
                        stop, box = threading.Event(), {}
                        worker = threading.Thread(
                            target=run_bot, args=(sessionid, owner, stop, box, notify), daemon=True)
                        worker.start()
                        notify("⏳ Logging in...")
                elif cmd == "/stop":
                    notify("🔴 Stopped." if halt() else "Still stopping...")
                elif cmd == "/status":
                    notify(f"{'🟢 Running' if running() else '🔴 Stopped'} | "
                           f"session: {'set' if sessionid else 'missing'} | owner: {owner or 'missing'}")
                else:
                    notify("/session <id>\n/owner <username or ID>\n/run\n/stop\n/status")
        except KeyboardInterrupt:
            halt()
            break


if __name__ == "__main__":
    main()
