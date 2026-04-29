# Shakshi Bot — Deployment Guide

A Flask webhook that replies to Instagram DMs using Gemini, deployed free on Render.

## What you'll need

- A GitHub account
- A Render.com account (free tier is fine)
- A Meta Developer account with an app that has Instagram messaging permissions
- A Google AI Studio account for the Gemini API key

## 1. Get fresh credentials

If you ever pasted these anywhere public (chat, prompt, screenshot, etc.), rotate them first.

- **Gemini API key**: https://aistudio.google.com/app/apikey
- **Instagram Page access token**: Meta App Dashboard → Tools → Graph API Explorer. Generate a long-lived Page token (~60 days). Set a calendar reminder to refresh it before expiry, or implement automatic refresh.
- **App Secret**: Meta App Dashboard → Settings → Basic. This is what verifies that webhook requests actually came from Meta.
- **Verify token**: Any random string you make up, e.g. `openssl rand -hex 16`. You'll give the same value to Meta and to the bot.

## 2. Push the code to GitHub

```bash
cd shakshi-bot
git init
git add app.py requirements.txt render.yaml .env.example .gitignore
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/<your-username>/shakshi-bot.git
git push -u origin main
```

Confirm `.env` is **not** in the repo. The `.gitignore` prevents it, but double-check on github.com.

## 3. Deploy on Render

**Option A — using `render.yaml` (recommended):**

1. On Render dashboard: **New +** → **Blueprint**.
2. Connect your GitHub repo. Render reads `render.yaml` and creates the service.
3. It'll prompt you for the secret env vars (`IG_PAGE_ID`, `IG_ACCESS_TOKEN`, `IG_VERIFY_TOKEN`, `IG_APP_SECRET`, `GEMINI_API_KEY`). Paste them in.
4. Click **Apply**. First build takes ~3 minutes.

**Option B — manual:**

1. **New +** → **Web Service** → connect repo.
2. Settings:
   - Runtime: Python 3
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn app:app --workers 2 --threads 4 --timeout 30`
3. Add the env vars above under **Environment**.
4. Create.

When the deploy succeeds, your service URL looks like `https://shakshi-bot.onrender.com`. Hit it in a browser — you should see `{"status":"ok"}`.

> Heads up on the free tier: Render free web services sleep after 15 minutes of inactivity and take ~30 seconds to wake. That means the first DM after a quiet period may time out before the bot replies. If this matters for the use case, the Starter plan ($7/mo) keeps it always-on. A free workaround is a cron-job.org ping every 10 minutes, but that's a band-aid.

## 4. Wire up the Meta webhook

1. Meta App Dashboard → your app → **Webhooks** → **Instagram**.
2. **Callback URL**: `https://shakshi-bot.onrender.com/webhook`
3. **Verify Token**: same string you put in `IG_VERIFY_TOKEN`.
4. Click **Verify and Save**. Meta hits the URL with a GET; if everything's set up, it returns the challenge and the connection saves.
5. Subscribe to the `messages` field (and `messaging_postbacks` if you'll add buttons later).
6. Connect the Instagram Professional account that owns Page ID `IG_PAGE_ID`.

In Instagram app settings on the phone: **Settings → Privacy → Messages → Connected Tools** — make sure third-party access is enabled for the page. Without this, the webhook will verify but no events will arrive.

## 5. Test it

DM the connected Instagram account from a different account. Watch the Render logs (**Logs** tab on the service). You should see:

```
INFO Sent reply to <recipient_id>
```

If nothing arrives:

- Logs show `Bad signature` → `IG_APP_SECRET` doesn't match the app.
- Logs show `Webhook verification failed` → verify token mismatch.
- No logs at all → Instagram account isn't connected to the page, or you're inside Meta's 24-hour messaging window restriction (you can only reply to users who messaged you in the last 24h on standard messaging).
- Logs show `Gemini call failed` → check the API key and that the model name exists for your account.

## 6. Things to plan for

- **Token expiry**: Page tokens expire in ~60 days. Either rotate manually with a calendar reminder, or have the app refresh itself using the long-lived token exchange endpoint.
- **Memory**: conversation history is in-process. If you scale to multiple workers or instances, two messages from the same user can hit different workers and lose continuity. Move `_history` to Redis when you grow (Render has a free Redis tier).
- **Webhook timeouts**: Meta expects a 200 within ~20 seconds. Right now, generation happens inline. Under load, push the work to a background queue (RQ + Redis is the simplest) and return 200 immediately.
- **Disclosure**: the system prompt has the bot identify as Shakshi's AI assistant when asked. Don't remove that — Meta's platform policy requires automated interactions to be identifiable, and removing it puts the account at risk of being flagged.
- **Logging**: don't log full message bodies long-term. Followers' DMs are personal data.

## File reference

- `app.py` — Flask app, webhook handlers, Gemini integration
- `requirements.txt` — pinned dependencies
- `render.yaml` — Render Blueprint config
- `.env.example` — env var template (real `.env` stays local, never committed)
- `.gitignore` — keeps `.env` and junk out of git
