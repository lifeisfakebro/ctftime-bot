# 🚩 CTF Reminder Bot

Telegram bot that pulls upcoming CTFs from [CTFtime](https://ctftime.org), shows them in **Iraq time** (Asia/Baghdad), and reminds you **6–8 hours before** the ones you pick. Includes a free AI agent (Google Gemini via AI Studio).

## Features

- 📅 Upcoming CTFs list (paginated buttons): start, end, day (EN + AR), duration, weight, online/onsite, format, teams
- ⏳ "Starts in …" countdown + ⏭ **Next to start** button
- ✅ **I'll join** button: you register on the CTF site manually, the bot only reminds you
- ⏰ Reminder 6, 7 or 8 hours before (`/settings`)
- 🤖 **Challenges (AI)**: Gemini reads the CTFtime info + the CTF website and tells you the expected categories and difficulty
- 💬 Send any question as text, e.g. "which CTF is best for beginners this week?"

> CTFtime does not publish the real challenges before a CTF starts, so the AI gives *expected* categories and says what's confirmed and what's a guess.

## Run it free on GitHub Actions (no server)

1. Push this repo to GitHub (a **public** repo gets unlimited free Actions minutes).
2. Repo → **Settings → Secrets and variables → Actions → New repository secret**, add:
   - `TELEGRAM_BOT_TOKEN` (from @BotFather)
   - `GEMINI_API_KEY` (from https://aistudio.google.com/apikey)
   - `ALLOWED_USER_IDS` (your Telegram ID from @userinfobot)
3. Repo → **Actions** tab → enable workflows → open **CTF bot** → **Run workflow** once.

After that it runs by itself every 10 minutes. Each run listens to Telegram for ~9 minutes, then the next run continues from where it stopped. Your joined CTFs are stored in the Actions cache, not in the repo.

Notes:
- Scheduled runs can be delayed a few minutes by GitHub; Telegram keeps your messages meanwhile, and reminders have a 6-8h window so nothing is missed.
- If the cache is evicted (e.g. the workflow was off for 7+ days) you must re-join your CTFs.
- GitHub may pause scheduled workflows on public repos after 60 days without repo activity; re-enable them from the Actions tab if that happens.
- Private repo? Free minutes are limited (2000/month), so lower `RUN_SECONDS` and raise the cron interval.

## Run locally / on a VPS instead

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                 # fill it in
python bot.py
```

Python **3.11+** required. Never commit `.env` (it's in `.gitignore`).

## Commands

| Command | Action |
|---|---|
| `/start` | Main menu |
| `/upcoming` | Upcoming CTFs |
| `/next` | Next CTF to start |
| `/mine` | CTFs you joined |
| `/settings` | Reminder time (6/7/8h) |

## Upload to GitHub

```bash
git init
git add .
git commit -m "Initial commit: CTF reminder bot"
git branch -M main
git remote add origin https://github.com/<you>/ctf-reminder-bot.git
git push -u origin main
```
