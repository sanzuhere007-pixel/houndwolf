import asyncio
import random
import requests
import time
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, BackgroundTasks

# --- CONFIGURATION ---
# REPLACE THESE WITH YOUR ACTUAL VALUES
SESSION_ID = "YOUR_IG_SESSION_ID_HERE"  # Found in browser cookies -> sessionid
OWNER_ID = "YOUR_IG_USER_ID_HERE"       # Your numeric Instagram User ID

# Instagram Constants
APP_ID = "936619743392459"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
BASE_URL = "https://i.instagram.com/api/v1/direct_v2"

# Headers for Requests
HEADERS = {
    "User-Agent": USER_AGENT,
    "X-IG-Device-ID": "android-1234567890",
    "X-IG-Android-ID": "android-1234567890",
    "X-IG-Application-ID": APP_ID,
    "X-IG-Connection-Type": "WIFI",
    "Accept-Language": "en-US",
    "Cookie": f"sessionid={SESSION_ID}; ds_user_id={OWNER_ID}"
}

# Global State
loop_state = {
    "rloop": {
        "active": False,
        "thread_id": None,
        "target_user_id": None,
        "emoji": None,
        "last_check": 0
    }
}

app = FastAPI()

# --- HELPER FUNCTIONS ---

def get_thread_items(thread_id: str) -> Optional[list]:
    """Fetches the last 20 messages in a thread."""
    url = f"{BASE_URL}/threads/{thread_id}//?client_context=SESSION"
    try:
        resp = requests.get(url, headers=HEADERS)
        if resp.status_code == 200:
            data = resp.json()
            return data.get("thread", {}).get("items", [])
        return None
    except Exception as e:
        print(f"[Error] Fetching thread items: {e}")
        return None

def get_thread_id(inbox_id: str) -> Optional[str]:
    """Resolves an inbox ID (numeric string) to a thread ID."""
    url = f"{BASE_URL}/inbox/{inbox_id}/"
    try:
        resp = requests.get(url, headers=HEADERS)
        if resp.status_code == 200:
            return resp.json().get("thread", {}).get("thread_id")
        return None
    except Exception as e:
        print(f"[Error] Resolving thread ID: {e}")
        return None

def send_sandwich_message(thread_id: str, text: str, reply_to_item_id: str = None):
    """
    Sends a text message using the sandwich-quote method.
    If no reply_to_item_id is provided, it fetches the thread to find a random valid message.
    """
    # 1. Find a valid message to quote if not provided
    if not reply_to_item_id:
        items = get_thread_items(thread_id)
        if items:
            # Pick a random message from the last 10 to ensure it's valid
            reply_to_item_id = random.choice(items[:10]).get("item_id")
    
    if not reply_to_item_id:
        print("[Error] No message found to quote.")
        return False

    # 2. Construct Random Bloat (The "Sandwich" Bread)
    bloat = " ".join([str(random.randint(0, 999999)) for _ in range(3)])

    # 3. Prepare Payload
    url = f"{BASE_URL}/threads/{thread_id}/items/"
    payload = {
        "client_context": str(int(time.time() * 1000)),
        "action": "send_item",
        "thread_id": thread_id,
        "item_type": "text",
        "text": f"{text} {bloat}",  # Text + Bloat
        "reply_type": "reply_to_message",
        "client_context_key": "RANDOM_KEY",
        "mutation_token": str(int(time.time() * 1000)),
        "quoted_message_id": reply_to_item_id
    }

    # 4. Send
    try:
        resp = requests.post(url, headers=HEADERS, json=payload)
        if resp.status_code == 200:
            print(f"[Sent] {text} (Replied to: {reply_to_item_id})")
            return True
        else:
            print(f"[Send Failed] Status: {resp.status_code} - {resp.text}")
            return False
    except Exception as e:
        send_sandwich_message(thread_id, text) # Retry once without reply if fetch failed
        return False

def send_reaction(thread_id: str, item_id: str, emoji: str, target_id: str):
    """Sends a reaction to a specific message."""
    url = f"{BASE_URL}/threads/{thread_id}/items/{item_id}/ react/"
    payload = {
        "action": "send_item",
        "node_type": "react",
        "reaction_type": "like",
        "item_id": item_id,
        "thread_id": thread_id,
        "reaction_action": "add",
        "emoji": emoji,
        "target_app_id": APP_ID,
        "client_context": str(int(time.time() * 1e6))
    }
    try:
        resp = requests.post(url, headers=HEADERS, json=payload)
        # Note: Official endpoint structure for Reacts can vary, 
        # using a generic Like/React payload structure.
        if resp.status_code == 200:
            print(f"[Reacted] {emoji} on {item_id}")
            return True
        return False
    except Exception as e:
        return False

# --- COMMAND HANDLERS ---

def handle_message(thread_id: str, sender_id: str, text: str):
    if sender_id != OWNER_ID:
        return

    print(f"[Command] {text} in {thread_id}")

    # Stop Loop
    if text.startswith("!du"):
        loop_state["rloop"]["active"] = False
        send_sandwich_message(thread_id, "❌ All loops stopped.")

    # Reaction Loop
    elif text.startswith("!rloop"):
        # Format: !rloop @username emoji
        try:
            parts = text.strip().split()
            cmd, target_mention, emoji = parts[0], parts[1], parts[2]
            target_user_id = target_mention.replace("@", "")
            
            # Note: In a real scenario, you'd need to resolve username to ID. 
            # For this script, we assume the target ID is known or we skip ID check 
            # and just react to the latest message from anyone.
            
            loop_state["rloop"] = {
                "active": True,
                "thread_id": thread_id,
                "target_user_id": target_user_id,
                "emoji": emoji,
                "last_check": 0
            }
            send_sandwich_message(thread_id, f"✅ Reaction loop started for @{target_user_id} with {emoji}")
        except IndexError:
            send_sandwich_message(thread_id, "⚠️ Usage: !rloop @username emoji")

    # Basic Commands
    elif text == "!ping":
        send_sandwich_message(thread_id, "Pong! 🏓")
    
    elif text == "!status":
        status = "Running" if loop_state["rloop"]["active"] else "Idle"
        send_sandwich_message(thread_id, f"Bot Status: {status}")

# --- BACKGROUND POLLING & LOOP LOGIC ---

async def reaction_loop_worker():
    """Checks for new messages and reacts if rloop is active."""
    while True:
        if loop_state["rloop"]["active"]:
            thread_id = loop_state["rloop"]["thread_id"]
            emoji = loop_state["rloop"]["emoji"]
            
            items = get_thread_items(thread_id)
            if items:
                # Get the latest message
                latest_item = items[0]
                item_id = latest_item.get("item_id")
                user_id = latest_item.get("user_id")
                timestamp = int(latest_item.get("timestamp", 0))
                
                # Simple logic: React if it's a new message from target user
                # In a real app, maintain a 'last_reacted_ts' state
                if str(user_id) == str(loop_state["rloop"]["target_user_id"]):
                     # Basic debounce: check if we just reacted to this timestamp
                    if timestamp > loop_state["rloop"]["last_check"]:
                        print(f"[RLoop] Found message from target: {item_id}")
                        send_reaction(thread_id