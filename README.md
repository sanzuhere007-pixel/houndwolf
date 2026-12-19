# IGBOT

A small Flask + Telegram control panel for an Instagram group helper using Instagrapi.

## Features
- Telegram `/panel`, `/on`, `/off`, `/status`, `/logs`, `/help`
- Instagram group commands: `!help`, `!ping`, `!status`, `!afk`, `!react`, `!minereact`, `!breact`, `!dl`, `!sudo`, `!dsudo`, `!listsudo`, `!kick`, `!add`
- `!rloop @username text`: swipe-reply to that opted-in member when they message
- `!rloop @everyone text`: swipe-reply to every opted-in member when they message
- Rloop rules remain active until an admin/owner sends `!dl`; each opted-in member has a 60-second cooldown per group
- `!optin` / `!optout` lets each member grant/revoke permission
- Optional welcome message for newly observed group members

## Important limitations
- Instagram's private APIs are unofficial and can change or stop working.
- Instagram may challenge or restrict accounts using unofficial automation.
- Rloop only replies to messages from members who explicitly sent `!optin`; `@everyone` does not bypass consent.
- Each opted-in member can receive at most one automatic rloop reply per 30 seconds per group. Use `!dl` to stop the rule.
- `!uloop` remains limited to five sends, with a minimum 60-second interval; `!du` stops it.
- Requests, Hidden inbox and auto-accept controls are display-only/not implemented.
- Use only accounts and group chats you own or are authorized to administer.
- This project does not bypass Instagram security, login challenges, or rate limits.

## Deploy
1. Create a Telegram bot with BotFather and obtain `TG_TOKEN`.
2. Find your Telegram numeric user ID and set `TG_OWNER`.
3. Add the environment variables from `.env.example` in your hosting provider.
4. Deploy this repository with the included `Procfile`.
5. Open your Telegram bot and send `/panel`, then `/on`.

## GitHub security
Never commit `.env`, session IDs, Telegram tokens, cookies, or passwords.
Use your hosting provider's environment-variable / secrets settings.
If a session ID or token was ever shared publicly, revoke/rotate it immediately.

## Local run
```bash
pip install -r requirements.txt
python app.py
```
