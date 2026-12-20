
import os
import time
import asyncio
import logging
from flask import Flask
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# =============== CONFIG ===============

TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_OWNER = int(os.getenv("TG_OWNER", "0"))
IG_SESSION = os.getenv("IG_SESSION", "")
IG_ADMINS = {
    int(x) for x in os.getenv("IG_ADMINS", "").split(",")
    if x.strip().isdigit()
}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("houndwolf")

web = Flask(__name__)
bot_enabled = False
boot_time = time.time()


@web.route("/")
def health():
    return "Houndwolf is running."


# =============== HELP MENU ===============

HELP_TEXT = """+------ IGBOT HELP ------+
!ping [@u]    latency / ping
!minereact    react owner msgs
!breact       react own msgs
!react @u [e] react @u msgs
!kick @u      remove user
!add @u       add user
!rloop @u t   reply @u's msgs
!dl           stop rloop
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


# =============== TELEGRAM PANEL ===============

def owner(update):
    return (
        update.effective_user is not None
        and update.effective_user.id == TG_OWNER
    )


def keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🟢 ON", callback_data="on"),
            InlineKeyboardButton("🔴 OFF", callback_data="off"),
        ],
        [InlineKeyboardButton("📊 STATUS", callback_data="status")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Welcome to Houndwolf!\nUse /panel to control your bot."
    )


async def panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner(update):
        await update.message.reply_text("Access denied.")
        return

    await update.message.reply_text(
        "🐺 HOUNDWOLF CONTROL PANEL",
        reply_markup=keyboard()
    )


async def turn_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global bot_enabled
    if not owner(update):
        await update.message.reply_text("Access denied.")
        return

    bot_enabled = True
    await update.message.reply_text("Houndwolf is ON.")


async def turn_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global bot_enabled
    if not owner(update):
        await update.message.reply_text("Access denied.")
        return

    bot_enabled = False
    await update.message.reply_text("Houndwolf is OFF.")


async def panel_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global bot_enabled
    q = update.callback_query
    await q.answer()

    if q.from_user.id != TG_OWNER:
        await q.edit_message_text("Access denied.")
        return

    if q.data == "on":
        bot_enabled = True
    elif q.data == "off":
        bot_enabled = False

    status = "ONLINE" if bot_enabled else "OFFLINE"
    await q.edit_message_text(
        f"🐺 HOUNDWOLF\nStatus: {status}",
        reply_markup=keyboard()
    )


# =============== INSTAGRAM COMMAND LOGIC ===============

def group_command(user_id, message):
    if not bot_enabled:
        return None

    args = message.strip().split(maxsplit=1)
    command = args[0].lower()
    rest = args[1] if len(args) > 1 else ""

    is_admin = user_id in IG_ADMINS

    if command == "!ping":
        if not is_admin:
            return "Know your place, brat."
        start = time.perf_counter()
        elapsed = (time.perf_counter() - start) * 1000
        return f"Pong! {elapsed:.2f} ms"

    if command == "!help":
        return HELP_TEXT

    if command == "!status":
        return "Houndwolf is online."

    if command == "!afk":
        reason = rest or "Away"
        return f"AFK: {reason}"

    if command in ("!sudo", "!dsudo", "!listsudo"):
        if user_id != TG_OWNER:
            return "Owner only."
        return "Admin command requires Instagram user resolution."

    if command in (
        "!minereact", "!breact", "!react",
        "!kick", "!add", "!rloop", "!dl",
        "!uloop", "!du"
    ):
        return "Instagram client integration is required for this command."

    return None


# =============== STARTUP ===============

async def run_bot():
    if not TG_TOKEN:
        raise RuntimeError("TG_TOKEN is missing.")
    if not TG_OWNER:
        raise RuntimeError("TG_OWNER is missing.")

    application = Application.builder().token(TG_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("panel", panel))
    application.add_handler(CommandHandler("on", turn_on))
    application.add_handler(CommandHandler("off", turn_off))
    application.add_handler(CallbackQueryHandler(panel_click))

    await application.initialize()
    await application.start()
    await application.updater.start_polling()

    log.info("Telegram bot started.")

    while True:
        await asyncio.sleep(10)


def run_web():
    web.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )


if __name__ == "__main__":
    from threading import Thread
    Thread(target=run_web, daemon=True).start()
    asyncio.run(run_bot())
