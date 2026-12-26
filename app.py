import requests, random, time, string

COOKIE = "YOUR_SESSION_COOKIE_HERE"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
APP_ID = "936619743392459"
THREAD_ID = "YOUR_THREAD_ID_HERE"   # numeric thread id
TARGET_USER_ID = "TARGET_IG_USERID_HERE"
LOOP_DELAY = 1.2                    # seconds between strikes

HEADERS = {
    "x-ig-app-id": APP_ID,
    "x-fbx-javaagentkey": "missing",
    "x-csrftoken": COOKIE.split("csrftoken=")[1].split(";")[0],
    "user-agent": USER_AGENT,
    "content-type": "application/x-www-form-urlencoded",
    "cookie": COOKIE,
}

def fetch_thread_msgs():
    """Pull recent messages so we have something real to sandwich-quote."""
    url = "https://www.instagram.com/api/v1/direct_v2/threads/{}/".format(THREAD_ID)
    r = requests.get(url, headers=HEADERS)
    data = r.json()
    items = data.get("thread", {}).get("items", [])
    # only keep text messages with an item_id, from anyone in the thread
    return [i for i in items if i.get("item_type") == "text" and i.get("item_id")]

def random_bloat(n=8):
    """The bunch of random numbers every strike carries."""
    return "".join(random.choice(string.digits) for _ in range(n))

def send_sandwich_quote(custom_text):
    msgs = fetch_thread_msgs()
    if not msgs:
        print("No quotable messages found."); return

    victim = random.choice(msgs)          # random msg of whomever it's quoted to
    quoted_id = victim["item_id"]
    quoted_user = victim["user_id"]
    quoted_text = victim["text"][:80]

    # sandwich: quoted payload wraps the custom text
    reply_text = f"{quoted_text} {custom_text} {random_bloat()}"

    url = "https://www.instagram.com/api/v1/direct_v2/threads/{}/items/".format(THREAD_ID)
    payload = {
        "action": "send_item",
        "is_shh_mode": "0",
        "send_attribution": "thread",          # marks it as a REPLY send
        "client_context": "".join(random.choices("abcdef0123456789", k=32)),
        "message_type": "text",
        "text": reply_text,
        "reply_type": "reply_to_message",      # forces the quote bubble
        "replied_to_message_id": quoted_id,
        "replied_to_user_id": quoted_user,
        "_uuid": "".join(random.choices("abcdef0123456789", k=32)),
        "device": {"user_agent": USER_AGENT},
    }
    r = requests.post(url, headers=HEADERS, json=payload)
    if r.status_code == 200:
        print(f"[OK] quoted msg {quoted_id} | bloat: {reply_text[-9:]}")
    else:
        print(f"[FAIL {r.status_code}] {r.text[:120]}")

def loop_command(custom_text, iterations=0):
    i = 0
    while iterations == 0 or i < iterations:
        send_sandwich_quote(custom_text)
        i += 1
        time.sleep(LOOP_DELAY)

if __name__ == "__main__":
    loop_command("<custom text goes here>")   # 0 = infinite loop, Ctrl+C to stop