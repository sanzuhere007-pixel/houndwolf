"""Gunicorn entry point: serves Flask and starts the Telegram controller."""
from bot_telegram_targeted_loop_5s_gunicorn_fixed import app, start_bot_background

start_bot_background()
