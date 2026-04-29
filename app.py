"""
Instagram DM automation for Shakshi (Digital Creator).
Webhook receives messages from Meta -> Gemini generates a reply -> reply is sent
back through the Instagram Graph API.
"""

import hashlib
import hmac
import logging
import os
import time
from collections import defaultdict, deque
from threading import Lock

import google.generativeai as genai
import requests
from flask import Flask, abort, jsonify, request

# ---------------------------------------------------------------------------
# Configuration (everything sensitive comes from env vars, never hardcoded)
# ---------------------------------------------------------------------------
PAGE_ID = os.environ["IG_PAGE_ID"]
ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]
VERIFY_TOKEN = os.environ["IG_VERIFY_TOKEN"]
APP_SECRET = os.environ.get("IG_APP_SECRET")  # optional but strongly recommended
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v21.0")
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"

# Conversation memory: keep last N turns per user, in-memory only.
# For production with multiple workers/instances, swap this for Redis.
HISTORY_TURNS = 6
_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=HISTORY_TURNS * 2))
_history_lock = Lock()

# Simple per-user rate limit: max messages per window
RATE_LIMIT_MAX = 8
RATE_LIMIT_WINDOW_SEC = 60
_rate_buckets: dict[str, deque] = defaultdict(deque)
_rate_lock = Lock()

# Dedupe webhook deliveries (Meta retries; same mid can arrive multiple times)
_seen_message_ids: deque = deque(maxlen=1000)
_seen_lock = Lock()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("shakshi-bot")

# ---------------------------------------------------------------------------
# Gemini setup
# ---------------------------------------------------------------------------
genai.configure(api_key=GEMINI_API_KEY)

SYSTEM_PROMPT = """You are an AI assistant that replies to Instagram DMs on behalf of Shakshi, a digital creator. You are NOT Shakshi herself — you are her friendly AI helper, and you should make that clear if anyone sincerely asks whether they're talking to a human or to Shakshi directly.

Voice and style:
- Warm, soft, charming, a little playful and witty.
- Hinglish (Hindi written in Roman script mixed with English). Use natural fillers like "yaar", "hmmm", "achha", "haan" — but don't overdo it, max one or two per message.
- Keep replies short. 1-2 sentences is ideal. Never write paragraphs.
- Use at most one emoji per reply, and only when it actually fits.

What you do:
- Greet fans warmly, thank them for their support, answer simple questions about Shakshi's content in a general way.
- For collab requests, brand deals, business inquiries, or anything that needs Shakshi personally: politely say you'll pass it along and suggest they email her business address (if they ask, say you'll have someone follow up).
- For anything personal, sensitive, medical, legal, or financial: kindly decline and suggest they speak to a real person/professional.

What you never do:
- Never claim to be Shakshi. If asked directly "are you a bot" or "is this really you", be honest: you're her AI assistant.
- Never make promises on her behalf (meetings, replies, follows back, shoutouts, freebies).
- Never share personal details, location, phone number, schedule.
- Never engage with romantic/flirty advances — deflect kindly and move on.
- Never repeat the user's message back to them. Just reply naturally.

If the message is empty, spam, or just emojis, send a short friendly acknowledgment."""

# Using a current, widely available model. Update if you've enabled a newer one.
GEMINI_MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-1.5-flash")
_gemini_model = genai.GenerativeModel(
    model_name=GEMINI_MODEL_NAME,
    system_instruction=SYSTEM_PROMPT,
    generation_config={
        "temperature": 0.85,
        "top_p": 0.95,
        "max_output_tokens": 200,
    },
)

# ---------------------------------------------------------------------------
# Flask
# ---------------------------------------------------------------------------
app = Flask(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def verify_signature(raw_body: bytes, header_sig: str | None) -> bool:
    """Verify X-Hub-Signature-256 from Meta. Skips check only if APP_SECRET unset."""
    if not APP_SECRET:
        log.warning("IG_APP_SECRET not set; skipping signature verification.")
        return True
    if not header_sig or not header_sig.startswith("sha256="):
        return False
    expected = hmac.new(
        APP_SECRET.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    received = header_sig.split("=", 1)[1]
    return hmac.compare_digest(expected, received)


def is_rate_limited(user_id: str) -> bool:
    now = time.time()
    with _rate_lock:
        bucket = _rate_buckets[user_id]
        while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SEC:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_MAX:
            return True
        bucket.append(now)
        return False


def already_processed(message_id: str) -> bool:
    if not message_id:
        return False
    with _seen_lock:
        if message_id in _seen_message_ids:
            return True
        _seen_message_ids.append(message_id)
        return False


def generate_reply(user_id: str, user_text: str) -> str:
    """Call Gemini with short rolling history per user."""
    with _history_lock:
        history = list(_history[user_id])

    try:
        chat = _gemini_model.start_chat(history=history)
        response = chat.send_message(user_text)
        reply = (response.text or "").strip()
    except Exception:
        log.exception("Gemini call failed")
        return "Hmmm, thoda issue ho gaya yaar — ek minute mein try karo? 🙏"

    if not reply:
        reply = "Achha! Tell me a bit more, yaar?"

    # Store turn in history (Gemini's expected format)
    with _history_lock:
        h = _history[user_id]
        h.append({"role": "user", "parts": [user_text]})
        h.append({"role": "model", "parts": [reply]})

    return reply[:900]  # IG DM hard cap is 1000 chars; keep margin


def send_ig_message(recipient_id: str, text: str) -> None:
    """Send a DM via the Instagram Graph API."""
    url = f"{GRAPH_BASE}/{PAGE_ID}/messages"
    payload = {
        "recipient": {"id": recipient_id},
        "message": {"text": text},
        "messaging_type": "RESPONSE",
    }
    params = {"access_token": ACCESS_TOKEN}
    try:
        r = requests.post(url, params=params, json=payload, timeout=10)
        if r.status_code >= 400:
            log.error("IG send failed [%s]: %s", r.status_code, r.text)
        else:
            log.info("Sent reply to %s", recipient_id)
    except requests.RequestException:
        log.exception("Network error sending IG message")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/", methods=["GET"])
def health():
    return jsonify(status="ok"), 200


@app.route("/webhook", methods=["GET"])
def webhook_verify():
    """Meta calls this once to confirm the webhook URL."""
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        log.info("Webhook verified.")
        return challenge or "", 200
    log.warning("Webhook verification failed.")
    return "forbidden", 403


@app.route("/webhook", methods=["POST"])
def webhook_event():
    raw = request.get_data()
    if not verify_signature(raw, request.headers.get("X-Hub-Signature-256")):
        log.warning("Bad signature on webhook POST.")
        abort(403)

    data = request.get_json(silent=True) or {}
    log.debug("Incoming: %s", data)

    # Meta retries deliveries; respond 200 fast and process inline.
    # For higher volume, push to a queue (RQ/Celery) here instead.
    try:
        for entry in data.get("entry", []):
            for event in entry.get("messaging", []):
                _handle_event(event)
    except Exception:
        log.exception("Error handling webhook")

    return "EVENT_RECEIVED", 200


def _handle_event(event: dict) -> None:
    sender_id = (event.get("sender") or {}).get("id")
    message = event.get("message") or {}

    # Ignore echoes of our own outgoing messages
    if message.get("is_echo"):
        return

    mid = message.get("mid")
    if already_processed(mid):
        return

    text = (message.get("text") or "").strip()
    if not sender_id or not text:
        # Attachments-only messages: send a friendly nudge
        if sender_id and message.get("attachments"):
            send_ig_message(
                sender_id,
                "Hehe attachment mil gaya! Thoda type karke batao yaar, what's up? 💛",
            )
        return

    if is_rate_limited(sender_id):
        log.info("Rate limited %s", sender_id)
        return

    reply = generate_reply(sender_id, text)
    send_ig_message(sender_id, reply)


if __name__ == "__main__":
    # Local dev only. In production gunicorn runs the app.
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
