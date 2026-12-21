import asyncio, json, logging, uuid, os, random, re, threading, time
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import aiosqlite
from cryptography.fernet import Fernet
from instagrapi import Client
from instagrapi.exceptions import (BadPassword, ChallengeRequired, ClientError,
                                   ClientThrottledError, LoginRequired,
                                   PleaseWaitFewMinutes, RateLimitError,
                                   TwoFactorRequired)
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as KB, Update
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler,
                          CommandHandler, ContextTypes, MessageHandler, filters)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("igbot")

# ===================== CONFIG =====================
BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("TG_TOKEN")
    or os.getenv("TG_BOT_TOKEN")
)
if not BOT_TOKEN:
    raise RuntimeError(
        "Set TELEGRAM_BOT_TOKEN, TG_TOKEN, or TG_BOT_TOKEN in Render Environment."
    )

# Use ENCRYPTION_KEY when provided. Otherwise derive a stable Fernet key
# from the bot token so the app can start without a separate PC-generated key.
# Keep the bot token unchanged or previously encrypted sessions cannot be decrypted.
import base64
import hashlib

_encryption_secret = os.getenv("ENCRYPTION_KEY") or BOT_TOKEN
_fernet_key = base64.urlsafe_b64encode(
    hashlib.sha256(("houndwolf-session-v1:" + _encryption_secret).encode()).digest()
)
FERNET = Fernet(_fernet_key)
DB_PATH = os.getenv("DB_PATH", "igbot.db")
PORT = int(os.getenv("PORT", "10000"))

SPEED_MIN, SPEED_MAX = 30, 3600
LOOP_MIN, LOOP_MAX = 1, 360
LIMIT_MIN, LIMIT_MAX = 1, 60
MSG_MAX = 500
POLL_SECONDS = 20
COOLDOWN_RATE_LIMIT = 900
LOG_KEEP = 200

USER_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9%._:\-]{20,200}$")


def enc(s: str) -> str:
    return FERNET.encrypt(s.encode()).decode()


def dec(s: str) -> str:
    return FERNET.decrypt(s.encode()).decode()


# ===================== STORAGE =====================
_db = None
_dblock = asyncio.Lock()
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  tg_id INTEGER PRIMARY KEY, ig_username TEXT, session_enc TEXT, admin TEXT,
  speed INTEGER DEFAULT 60, loop_min INTEGER DEFAULT 30, req_limit INTEGER DEFAULT 30,
  hidden INTEGER DEFAULT 0, auto_accept INTEGER DEFAULT 0, message TEXT,
  enabled INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL,
  ts INTEGER NOT NULL, line TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_logs_user ON logs(tg_id, id);
"""
FIELDS = {"sudo", "ig_username", "session_enc", "admin", "speed", "loop_min",
          "req_limit", "hidden", "auto_accept", "message", "enabled"}


async def db_init():
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.executescript(SCHEMA)
    try:
        await _db.execute("ALTER TABLE users ADD COLUMN sudo TEXT DEFAULT '[]'")
    except Exception:
        pass
    await _db.commit()


async def get_user(tg_id: int) -> dict:
    async with _dblock:
        await _db.execute("INSERT OR IGNORE INTO users(tg_id) VALUES(?)", (tg_id,))
        await _db.commit()
        cur = await _db.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        return dict(await cur.fetchone())


async def update_user(tg_id: int, **kw):
    if not kw or set(kw) - FIELDS:
        raise ValueError("bad fields")
    cols = ", ".join(f"{k}=?" for k in kw)
    async with _dblock:
        await _db.execute(f"UPDATE users SET {cols} WHERE tg_id=?", (*kw.values(), tg_id))
        await _db.commit()


async def enabled_users():
    async with _dblock:
        cur = await _db.execute("SELECT tg_id FROM users WHERE enabled=1 AND session_enc IS NOT NULL")
        return [r[0] for r in await cur.fetchall()]


async def delete_user(tg_id: int):
    async with _dblock:
        await _db.execute("DELETE FROM users WHERE tg_id=?", (tg_id,))
        await _db.execute("DELETE FROM logs WHERE tg_id=?", (tg_id,))
        await _db.commit()


async def add_log(tg_id: int, line: str):
    async with _dblock:
        await _db.execute("INSERT INTO logs(tg_id,ts,line) VALUES(?,?,?)",
                          (tg_id, int(time.time()), line[:300]))
        await _db.execute(
            "DELETE FROM logs WHERE tg_id=? AND id NOT IN "
            "(SELECT id FROM logs WHERE tg_id=? ORDER BY id DESC LIMIT ?)",
            (tg_id, tg_id, LOG_KEEP))
        await _db.commit()


async def get_logs(tg_id: int, n: int = 15):
    async with _dblock:
        cur = await _db.execute("SELECT ts,line FROM logs WHERE tg_id=? ORDER BY id DESC LIMIT ?", (tg_id, n))
        return [(r[0], r[1]) for r in await cur.fetchall()][::-1]


# ===================== INSTAGRAM =====================
OFF, IDLE, RUNNING, PAUSED = "OFF", "IDLE", "RUNNING", "PAUSED"
HELP = """+------ IGBOT HELP ------+
!ping [@u]    latency / ping
!minereact    react owner msgs
!breact       react own msgs
!react @u [e] react @u msgs
!kick @u      remove user
!add @u       add user
!uloop d t    loop text (30s/5m)
!du           stop uloop
!status       bot status
!afk [why]    set afk
!help         this menu
---- owner only ----
!sudo @u      make admin
!dsudo @u     remove admin
!listsudo     list admins
+------------------------+"""
DUR = re.compile(r"(\d+)([smh])", re.I)


def parse_dur(t):
    m = DUR.fullmatch(t or "")
    return int(m[1]) * {"s": 1, "m": 60, "h": 3600}[m[2].lower()] if m else None


def login_password(username, password, code=""):
    cl = Client()
    cl.delay_range = [1, 3]
    cl.login(username, password, verification_code=code)
    return json.dumps(cl.get_settings()), username


def login_sessionid(sessionid):
    cl = Client()
    cl.delay_range = [1, 3]
    cl.login_by_sessionid(sessionid)
    return json.dumps(cl.get_settings()), cl.account_info().username


def build_client(session_json):
    cl = Client()
    cl.delay_range = [1, 3]
    cl.set_settings(json.loads(session_json))
    return cl


class Worker:
    """One Worker per Telegram user - fully isolated."""

    def __init__(self, tg_id, app):
        self.tg_id, self.app = tg_id, app
        self.cl = None
        self.lock = asyncio.Lock()
        self.task = None
        self.state = OFF
        self.thread_id = None
        self.ends_at = self.next_send = self.paused_at = self.cool_until = 0.0
        self.sent = deque()
        self.total_sent = 0
        self.seen = {}
        self.baselined = False
        self.admin_pk = None
        self.cfg = {}
        self.sudo = set()
        self.me_pk = None
        self.loop_delay = 60
        self.react_rules = {}
        self.afk = None
        self.afk_last = {}

    async def log(self, line):
        await add_log(self.tg_id, line)

    async def notify(self, text):
        try:
            await self.app.bot.send_message(self.tg_id, text)
        except Exception:
            pass

    async def _call(self, fn, *a, **kw):
        async with self.lock:
            return await asyncio.to_thread(fn, *a, **kw)

    async def reload_cfg(self):
        self.cfg = await get_user(self.tg_id)
        try:
            self.sudo = set(json.loads(self.cfg.get("sudo") or "[]"))
        except Exception:
            self.sudo = set()

    async def start(self):
        if self.task and not self.task.done():
            return None
        await self.reload_cfg()
        c = self.cfg
        if not c["session_enc"]:
            return "Instagram session is not set up."
        if not c["admin"]:
            return "Instagram admin is not set."
        try:
            self.cl = build_client(dec(c["session_enc"]))
            await self._call(self.cl.account_info)
            self.admin_pk = await self._resolve_admin(c["admin"])
            self.me_pk = str(self.cl.user_id)
        except (LoginRequired, ChallengeRequired):
            return "Your session expired or Instagram needs verification. Verify in the Instagram app, then set up the session again."
        except Exception as e:
            return f"Could not start: {type(e).__name__}"
        self.state, self.baselined, self.seen, self.thread_id = IDLE, False, {}, None
        await update_user(self.tg_id, enabled=1)
        self.task = asyncio.create_task(self._run())
        await self.log("Worker started")
        return None

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        self.task, self.state, self.thread_id = None, OFF, None
        await update_user(self.tg_id, enabled=0)
        await self.log("Worker stopped")

    async def _resolve_admin(self, admin):
        if admin.isdigit():
            return admin
        return str(await self._call(self.cl.user_id_from_username, admin))

    async def _save_session(self):
        await update_user(self.tg_id, session_enc=enc(json.dumps(self.cl.get_settings())))

    async def _run(self):
        last_poll, polls = 0.0, 0
        try:
            while True:
                now = time.time()
                if now < self.cool_until:
                    await asyncio.sleep(5)
                    continue
                try:
                    await self.reload_cfg()
                    if now - last_poll >= POLL_SECONDS:
                        last_poll, polls = now, polls + 1
                        await self._poll(polls)
                        if polls % 10 == 0:
                            await self._save_session()
                    await self._maybe_send()
                except (PleaseWaitFewMinutes, RateLimitError, ClientThrottledError):
                    self.cool_until = time.time() + COOLDOWN_RATE_LIMIT
                    await self.log("Rate limited; 15 min cooldown")
                    await self.notify("Instagram rate-limited your account. Activity paused for 15 minutes.")
                except (LoginRequired, ChallengeRequired):
                    await self.log("Login required / challenge")
                    await self.notify("Instagram requires a new login or a security check (do it in the Instagram app). Automation stopped.")
                    self.task, self.state = None, OFF
                    await update_user(self.tg_id, enabled=0)
                    return
                except ClientError as e:
                    self.cool_until = time.time() + 60
                    await self.log(f"Client error: {type(e).__name__}")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.cool_until = time.time() + 60
                    await self.log(f"Error: {type(e).__name__}: {str(e)[:120]}")
                await asyncio.sleep(2 + random.random())
        except asyncio.CancelledError:
            pass

    async def _poll(self, polls):
        threads = await self._call(self.cl.direct_threads, amount=10)
        for t in threads:
            tid = str(t.id)
            msgs = list(t.messages or [])
            ids = {str(m.id) for m in msgs}
            known = self.seen.get(tid)
            if known is None:
                self.seen[tid] = ids
                if not self.baselined:
                    continue
                new = msgs
            else:
                new = [m for m in msgs if str(m.id) not in known]
                known |= ids
            for m in reversed(new):
                await self._on_message(tid, m)
        self.baselined = True
        if self.cfg.get("auto_accept") and polls % 3 == 0:
            await self._accept_pending()

    async def _accept_pending(self):
        pending = await self._call(self.cl.direct_pending_inbox, 10)
        for t in pending:
            await self._call(self.cl.private_request, f"direct_v2/threads/{t.id}/approve/",
                             data={"_uuid": self.cl.uuid}, with_signature=False)
            await self.log(f"Accepted pending chat {t.id}")
            await asyncio.sleep(random.uniform(2, 5))

    async def _reply(self, tid, text):
        if self.cfg.get("hidden"):
            await self.notify(f"[hidden mode] {text}")
        else:
            await self._call(self.cl.direct_send, text, thread_ids=[tid])
            self.sent.append(time.time())

    def _allowed(self, sender):
        return sender == self.admin_pk or sender in self.sudo

    async def _on_message(self, tid, m):
        text = (m.text or "").strip()
        sender = str(m.user_id)
        if text.startswith("!"):
            if self._allowed(sender):
                await self._command(tid, text, sender, m)
            return
        if sender == self.me_pk and sender != self.admin_pk:
            return
        rule = self.react_rules.get(tid, {}).get(sender)
        if rule and self._sent_last_hour() < self.cfg["req_limit"]:
            await self._react(tid, m.id, rule)
        uname = (self.cfg.get("ig_username") or "").lower()
        if self.afk is not None:
            if sender == self.admin_pk:
                self.afk = None
            elif uname and "@" + uname in text.lower() and time.time() - self.afk_last.get(tid, 0) > 600:
                self.afk_last[tid] = time.time()
                await self._reply(tid, f"Owner is AFK: {self.afk}")

    async def _react(self, tid, item_id, emoji):
        await self._call(self.cl.private_request, "direct_v2/threads/broadcast/reaction/",
                         data={"thread_id": tid, "item_id": str(item_id), "node_type": "item",
                               "reaction_type": "like", "reaction_status": "created",
                               "emoji": emoji, "client_context": str(uuid.uuid4()),
                               "_uuid": self.cl.uuid}, with_signature=False)
        self.sent.append(time.time())
        await asyncio.sleep(random.uniform(1, 3))

    async def _resolve(self, tok):
        tok = (tok or "").lstrip("@")
        if tok.isdigit():
            return tok
        if not USER_RE.match(tok):
            return None
        return str(await self._call(self.cl.user_id_from_username, tok))

    async def _toggle_react(self, tid, pk, emoji, label):
        rules = self.react_rules.setdefault(tid, {})
        if pk in rules:
            del rules[pk]
            return await self._reply(tid, f"Reactions OFF for {label}.")
        rules[pk] = emoji
        await self._reply(tid, f"Reactions ON for {label} ({emoji}).")

    async def _command(self, tid, text, sender, m):
        now = time.time()
        parts = text.split()
        cmd, args = parts[0].lower(), parts[1:]
        owner = sender == self.admin_pk
        await self.log(f"IG command {cmd} in {tid}")
        if cmd == "!help":
            await self._reply(tid, HELP)
        elif cmd == "!status":
            await self._reply(tid, self.status_text() + f"\nAdmins: {len(self.sudo) + 1}" + (f"\nAFK: {self.afk}" if self.afk is not None else ""))
        elif cmd == "!ping":
            try:
                lat = (datetime.now(m.timestamp.tzinfo) - m.timestamp).total_seconds()
                extra = f" {args[0]}" if args else ""
                await self._reply(tid, f"Pong!{extra} latency ~{max(lat, 0):.1f}s")
            except Exception:
                await self._reply(tid, "Pong!")
        elif cmd == "!afk":
            self.afk = " ".join(args)[:100] or "away"
            await self._reply(tid, f"AFK set: {self.afk}")
        elif cmd == "!minereact":
            await self._toggle_react(tid, self.admin_pk, "\u2764\ufe0f", "owner")
        elif cmd == "!breact":
            await self._toggle_react(tid, self.me_pk, "\u2764\ufe0f", "own account")
        elif cmd == "!react":
            pk = await self._resolve(args[0]) if args else None
            if not pk:
                return await self._reply(tid, "Usage: !react @user [emoji]")
            await self._toggle_react(tid, pk, args[1] if len(args) > 1 else "\u2764\ufe0f", args[0])
        elif cmd in ("!kick", "!add"):
            pk = await self._resolve(args[0]) if args else None
            if not pk:
                return await self._reply(tid, f"Usage: {cmd} @user")
            if cmd == "!kick" and pk in (self.admin_pk, self.me_pk):
                return await self._reply(tid, "Cannot remove the owner or the bot account.")
            ep = "add_user" if cmd == "!add" else "remove_users"
            await self._call(self.cl.private_request, f"direct_v2/threads/{tid}/{ep}/",
                             data={"user_ids": json.dumps([pk]), "_uuid": self.cl.uuid}, with_signature=False)
            self.sent.append(time.time())
            await self._reply(tid, "Done.")
        elif cmd == "!uloop":
            if not self.cfg.get("message"):
                return await self._reply(tid, "No message configured. Set it in the Telegram bot.")
            if self.state in (RUNNING, PAUSED):
                return await self._reply(tid, "Loop already active. Use !du first.")
            d = parse_dur(args[0]) if args else self.cfg["speed"]
            t = parse_dur(args[1]) if len(args) > 1 else self.cfg["loop_min"] * 60
            if d is None or t is None:
                return await self._reply(tid, "Usage: !uloop 30s 5m")
            self.loop_delay = max(d, SPEED_MIN)
            self.state, self.thread_id = RUNNING, tid
            self.ends_at = now + min(t, LOOP_MAX * 60)
            self.next_send = now + 2
            await self._reply(tid, f"Loop started: every {self.loop_delay}s for {int(min(t, LOOP_MAX * 60) // 60)} min.")
        elif cmd == "!du":
            self.state, self.thread_id = IDLE, None
            await self._reply(tid, "Loop stopped.")
        elif cmd in ("!sudo", "!dsudo", "!listsudo"):
            if not owner:
                return await self._reply(tid, "Owner only.")
            if cmd == "!listsudo":
                return await self._reply(tid, "Admins: " + (", ".join(sorted(self.sudo)) or "none"))
            pk = await self._resolve(args[0]) if args else None
            if not pk:
                return await self._reply(tid, f"Usage: {cmd} @user")
            if cmd == "!sudo":
                self.sudo.add(pk)
            else:
                self.sudo.discard(pk)
            await update_user(self.tg_id, sudo=json.dumps(sorted(self.sudo)))
            await self._reply(tid, "Admin list updated.")

    def _sent_last_hour(self):
        cutoff = time.time() - 3600
        while self.sent and self.sent[0] < cutoff:
            self.sent.popleft()
        return len(self.sent)

    async def _maybe_send(self):
        if self.state != RUNNING:
            return
        now = time.time()
        if now >= self.ends_at:
            tid, self.state, self.thread_id = self.thread_id, IDLE, None
            await self.log("Loop finished")
            await self.notify("Loop duration finished; automation is idle.")
            if tid:
                await self._reply(tid, "Automation finished.")
            return
        if now < self.next_send:
            return
        if self._sent_last_hour() >= self.cfg["req_limit"]:
            self.next_send = now + 60
            return
        await self._call(self.cl.direct_send, self.cfg["message"], thread_ids=[self.thread_id])
        self.sent.append(time.time())
        self.total_sent += 1
        self.next_send = time.time() + self.loop_delay * (1 + random.random() * 0.2)

    def status_text(self):
        c = self.cfg or {}
        left = max(0, int(self.ends_at - time.time())) // 60 if self.state == RUNNING else 0
        return (f"State: {self.state}\nSent this run: {self.total_sent}\n"
                f"Last hour: {self._sent_last_hour()}/{c.get('req_limit')}\n"
                f"Speed: {c.get('speed')}s | Loop: {c.get('loop_min')} min"
                f"{f' ({left} min left)' if self.state == RUNNING else ''}")


# ===================== TELEGRAM =====================
WORKERS: dict[int, Worker] = {}


def worker(app, uid) -> Worker:
    if uid not in WORKERS:
        WORKERS[uid] = Worker(uid, app)
    return WORKERS[uid]


def menu(c) -> KB:
    on = lambda v: "ON" if v else "OFF"
    return KB([
        [B("🍪 Session ID (recommended)", callback_data="set:sid")],
        [B("🔑 Login (user/pass)", callback_data="set:login")],
        [B("👤 IG Admin", callback_data="set:admin"), B("💬 Message", callback_data="set:message")],
        [B(f"⚡ Speed {c['speed']}s", callback_data="set:speed"), B(f"⏱ Loop {c['loop_min']}m", callback_data="set:loop")],
        [B(f"📊 Limit {c['req_limit']}/h", callback_data="set:limit")],
        [B(f"🕶 Hidden: {on(c['hidden'])}", callback_data="tog:hidden"),
         B(f"✅ Auto-accept: {on(c['auto_accept'])}", callback_data="tog:auto_accept")],
        [B("▶️ Enable", callback_data="ctl:start"), B("⏹ Disable", callback_data="ctl:stop")],
        [B("📋 Status", callback_data="ctl:status"), B("🧾 Logs", callback_data="ctl:logs")],
        [B("🚪 Logout & delete my data", callback_data="ctl:wipe")],
    ])


async def show_menu(update, ctx, text="Control panel"):
    uid = update.effective_user.id
    c = await get_user(uid)
    w = worker(ctx.application, uid)
    body = (f"{text}\n\nInstagram: {c['ig_username'] or 'not connected'}\nAdmin: {c['admin'] or 'not set'}\n"
            f"Message: {'set' if c['message'] else 'not set'}\nState: {w.state}")
    await ctx.bot.send_message(update.effective_chat.id, body, reply_markup=menu(c))


PROMPTS = {
    "login": "Send your Instagram username. (Your password message will be deleted right away. The Session ID option is safer and works better.)",
    "sid": "Send your Instagram sessionid cookie value. I will delete your message right after reading it.",
    "admin": "Send the Instagram username or numeric ID of the admin who can control the bot in Instagram groups.",
    "message": f"Send the message to post in the group (max {MSG_MAX} characters).",
    "speed": f"Send the delay between messages in seconds ({SPEED_MIN}-{SPEED_MAX}).",
    "loop": f"Send the loop duration in minutes ({LOOP_MIN}-{LOOP_MAX}).",
    "limit": f"Send the max messages per hour ({LIMIT_MIN}-{LIMIT_MAX}).",
}


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await show_menu(update, ctx, "Welcome! This bot automates only YOUR Instagram group chats. Your data is private to you.")


async def cmd_status(update: Update, ctx):
    uid = update.effective_user.id
    w = worker(ctx.application, uid)
    w.cfg = await get_user(uid)
    await update.message.reply_text(w.status_text())


async def cmd_stop(update: Update, ctx):
    await worker(ctx.application, update.effective_user.id).stop()
    await update.message.reply_text("Automation stopped.")


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    kind, _, arg = q.data.partition(":")
    w = worker(ctx.application, uid)
    c = await get_user(uid)
    if kind == "set" and arg in PROMPTS:
        ctx.user_data["await"] = arg
        await q.message.reply_text(PROMPTS[arg])
    elif kind == "tog" and arg in ("hidden", "auto_accept"):
        await update_user(uid, **{arg: 0 if c[arg] else 1})
        await q.message.delete()
        await show_menu(update, ctx, "Updated")
    elif kind == "ctl":
        if arg == "start":
            err = await w.start()
            await q.message.reply_text(err or "Enabled. Now send !uloop in your Instagram group from the admin account (see !help).")
        elif arg == "stop":
            await w.stop()
            await q.message.reply_text("Disabled.")
        elif arg == "status":
            w.cfg = c
            await q.message.reply_text(w.status_text())
        elif arg == "logs":
            rows = await get_logs(uid)
            txt = "\n".join(f"{time.strftime('%H:%M:%S', time.localtime(t))} {l}" for t, l in rows)
            await q.message.reply_text(txt or "No logs yet.")
        elif arg == "wipe":
            await w.stop()
            WORKERS.pop(uid, None)
            await delete_user(uid)
            await q.message.reply_text("Your credentials, session, settings and logs have been deleted.")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    msg = update.message
    text = (msg.text or "").strip()
    step = ctx.user_data.get("await")
    if not step:
        return await msg.reply_text("Use /start to open the control panel.")

    async def done(note):
        ctx.user_data.pop("await", None)
        await msg.reply_text(note)
        await show_menu(update, ctx)

    async def num(lo, hi, field, label):
        if not text.isdigit() or not lo <= int(text) <= hi:
            return await msg.reply_text(f"Send a whole number between {lo} and {hi}.")
        await update_user(uid, **{field: int(text)})
        await done(f"{label} saved.")

    if step == "speed":
        return await num(SPEED_MIN, SPEED_MAX, "speed", "Speed")
    if step == "loop":
        return await num(LOOP_MIN, LOOP_MAX, "loop_min", "Loop duration")
    if step == "limit":
        return await num(LIMIT_MIN, LIMIT_MAX, "req_limit", "Request limit")
    if step == "admin":
        t = text.lstrip("@")
        if not (t.isdigit() or USER_RE.match(t)):
            return await msg.reply_text("Invalid username or ID.")
        await update_user(uid, admin=t)
        w = worker(ctx.application, uid)
        if w.task:
            await w.stop()
            await w.start()
        return await done("Admin saved.")
    if step == "message":
        if not 1 <= len(text) <= MSG_MAX:
            return await msg.reply_text(f"The message must be 1-{MSG_MAX} characters long.")
        await update_user(uid, message=text)
        return await done("Message saved.")

    try:
        await msg.delete()
    except Exception:
        pass

    if step == "login":
        if not USER_RE.match(text.lstrip("@")):
            return await ctx.bot.send_message(uid, "Invalid username.")
        ctx.user_data.update({"ig_user": text.lstrip("@"), "await": "password"})
        return await ctx.bot.send_message(uid, "Now send your password (it will be deleted).")

    if step in ("password", "2fa"):
        user = ctx.user_data["ig_user"]
        pw = ctx.user_data.get("ig_pw") if step == "2fa" else text
        code = text if step == "2fa" else ""
        try:
            sess, uname = await asyncio.to_thread(login_password, user, pw, code)
        except TwoFactorRequired:
            ctx.user_data.update({"ig_pw": pw, "await": "2fa"})
            return await ctx.bot.send_message(uid, "Send your 2FA code.")
        except BadPassword:
            ctx.user_data.clear()
            return await ctx.bot.send_message(uid, "Wrong username or password.")
        except ChallengeRequired:
            ctx.user_data.clear()
            return await ctx.bot.send_message(uid, "Instagram requires a security check. Complete it in the official Instagram app, then use the Session ID option.")
        except (PleaseWaitFewMinutes, RateLimitError):
            ctx.user_data.clear()
            return await ctx.bot.send_message(uid, "Instagram rate-limited the login. Try again later.")
        except Exception as e:
            ctx.user_data.clear()
            return await ctx.bot.send_message(uid, f"Login failed ({type(e).__name__}).")
        ctx.user_data.clear()
        await update_user(uid, session_enc=enc(sess), ig_username=uname)
        await add_log(uid, "Logged in")
        await ctx.bot.send_message(uid, f"Connected as {uname}. Your password was not stored.")
        return await show_menu(update, ctx)

    if step == "sid":
        if not SESSION_RE.match(text):
            return await ctx.bot.send_message(uid, "That doesn't look like a valid sessionid.")
        try:
            sess, uname = await asyncio.to_thread(login_sessionid, text)
        except Exception as e:
            ctx.user_data.clear()
            return await ctx.bot.send_message(uid, f"Session rejected ({type(e).__name__}).")
        ctx.user_data.clear()
        await update_user(uid, session_enc=enc(sess), ig_username=uname)
        await ctx.bot.send_message(uid, f"Connected as {uname}.")
        return await show_menu(update, ctx)


# ===================== HEALTH SERVER (for Render web service) =====================
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def start_health():
    srv = HTTPServer(("0.0.0.0", PORT), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


# ===================== MAIN =====================
async def post_init(app: Application):
    await db_init()
    for uid in await enabled_users():
        err = await worker(app, uid).start()
        log.info("restored %s: %s", uid, err or "ok")


async def post_shutdown(app: Application):
    for w in list(WORKERS.values()):
        if w.task:
            w.task.cancel()
    if _db:
        await _db.close()


def main():
    start_health()
    app = (ApplicationBuilder().token(BOT_TOKEN).post_init(post_init)
           .post_shutdown(post_shutdown).concurrent_updates(True).build())
    priv = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", cmd_start, filters=priv))
    app.add_handler(CommandHandler("status", cmd_status, filters=priv))
    app.add_handler(CommandHandler("stop", cmd_stop, filters=priv))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(priv & filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
