"""
CTF Reminder Bot
----------------
Telegram bot that:
  * pulls upcoming CTFs from CTFtime (times shown in Iraq time by default)
  * lets you mark the ones you registered for (you register manually!)
  * reminds you 6-8 hours before they start
  * has a free Gemini agent (Google AI Studio key) to explain a CTF / answer questions

Requires Python 3.11+.
"""
from __future__ import annotations

import html
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip()  # empty = auto-pick a working Flash model
AGENT_LANGUAGE = os.getenv("AGENT_LANGUAGE", "Arabic")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Baghdad"))
TZ_LABEL = os.getenv("TIMEZONE_LABEL", "Iraq time")
DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "30"))
DB_PATH = os.getenv("DB_PATH", "ctf_bot.db")
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()}

PAGE_SIZE = 8
CACHE_SECONDS = 600
API = "https://ctftime.org/api/v1/events/"
HEADERS = {"User-Agent": "Mozilla/5.0 (ctf-reminder-bot)"}
AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("ctfbot")
logging.getLogger("httpx").setLevel(logging.WARNING)


# ----------------------------------------------------------------------------
# Database (SQLite)
# ----------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS joined (
                user_id INTEGER, event_id INTEGER, title TEXT,
                start_ts INTEGER, finish_ts INTEGER, url TEXT,
                reminded INTEGER DEFAULT 0,
                PRIMARY KEY (user_id, event_id)
            );
            CREATE TABLE IF NOT EXISTS settings (
                user_id INTEGER PRIMARY KEY, remind_hours INTEGER DEFAULT 8
            );
            """
        )


def get_hours(uid: int) -> int:
    with db() as c:
        r = c.execute("SELECT remind_hours FROM settings WHERE user_id=?", (uid,)).fetchone()
    return r["remind_hours"] if r else 8


def set_hours(uid: int, hours: int) -> None:
    with db() as c:
        c.execute(
            "INSERT INTO settings(user_id, remind_hours) VALUES(?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET remind_hours=excluded.remind_hours",
            (uid, hours),
        )
        # re-arm reminders for events that haven't started yet
        c.execute("UPDATE joined SET reminded=0 WHERE user_id=? AND start_ts>?", (uid, int(time.time())))


def is_joined(uid: int, eid: int) -> bool:
    with db() as c:
        return c.execute("SELECT 1 FROM joined WHERE user_id=? AND event_id=?", (uid, eid)).fetchone() is not None


def join_event(uid: int, ev: dict) -> None:
    with db() as c:
        c.execute(
            "INSERT OR REPLACE INTO joined(user_id,event_id,title,start_ts,finish_ts,url,reminded) VALUES(?,?,?,?,?,?,0)",
            (uid, ev["id"], ev["title"], int(ev["start"].timestamp()), int(ev["finish"].timestamp()), ev["url"] or ev["ctftime_url"]),
        )


def leave_event(uid: int, eid: int) -> None:
    with db() as c:
        c.execute("DELETE FROM joined WHERE user_id=? AND event_id=?", (uid, eid))


def my_events(uid: int) -> list[sqlite3.Row]:
    with db() as c:
        return c.execute(
            "SELECT * FROM joined WHERE user_id=? AND finish_ts>? ORDER BY start_ts", (uid, int(time.time()))
        ).fetchall()


# ----------------------------------------------------------------------------
# CTFtime
# ----------------------------------------------------------------------------
_cache: dict = {"t": 0.0, "data": []}


def _parse_dt(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(timezone.utc)


def normalize(e: dict) -> dict:
    return {
        "id": e["id"],
        "title": e.get("title", "?"),
        "start": _parse_dt(e["start"]),
        "finish": _parse_dt(e["finish"]),
        "weight": e.get("weight", 0),
        "onsite": bool(e.get("onsite")),
        "location": e.get("location") or "",
        "format": e.get("format") or "Unknown",
        "url": e.get("url") or "",
        "ctftime_url": e.get("ctftime_url") or f"https://ctftime.org/event/{e['id']}",
        "description": e.get("description") or "",
        "organizers": ", ".join(o.get("name", "") for o in e.get("organizers", [])),
        "participants": e.get("participants", 0),
        "restrictions": e.get("restrictions") or "",
    }


async def fetch_events(force: bool = False) -> list[dict]:
    if not force and _cache["data"] and time.time() - _cache["t"] < CACHE_SECONDS:
        return _cache["data"]
    now = int(time.time())
    params = {"limit": 100, "start": now - 3 * 86400, "finish": now + DAYS_AHEAD * 86400}
    async with httpx.AsyncClient(headers=HEADERS, timeout=20, follow_redirects=True) as c:
        r = await c.get(API, params=params)
        r.raise_for_status()
    events = [normalize(e) for e in r.json()]
    now_dt = datetime.now(timezone.utc)
    events = [e for e in events if e["finish"] > now_dt]
    events.sort(key=lambda e: e["start"])
    _cache.update(t=time.time(), data=events)
    return events


async def get_event(eid: int) -> dict | None:
    for e in await fetch_events():
        if e["id"] == eid:
            return e
    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=20, follow_redirects=True) as c:
            r = await c.get(f"{API}{eid}/")
            r.raise_for_status()
        return normalize(r.json())
    except Exception:
        log.exception("get_event failed")
        return None


# ----------------------------------------------------------------------------
# Formatting helpers
# ----------------------------------------------------------------------------
def esc(s: str) -> str:
    return html.escape(str(s))


def fmt_dt(dt: datetime) -> str:
    d = dt.astimezone(TZ)
    return f"{d:%a %d %b %Y} ({AR_DAYS[d.weekday()]}) — {d:%I:%M %p}"


def human_delta(seconds: float) -> str:
    s = max(int(seconds), 0)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m or not parts:
        parts.append(f"{m}m")
    return " ".join(parts)


def is_live(ev: dict) -> bool:
    return ev["start"] <= datetime.now(timezone.utc) < ev["finish"]


def event_card(ev: dict, joined: bool) -> str:
    now = datetime.now(timezone.utc)
    duration = human_delta((ev["finish"] - ev["start"]).total_seconds())
    if is_live(ev):
        status = f"🔴 <b>LIVE now</b> — ends in {human_delta((ev['finish'] - now).total_seconds())}"
    else:
        status = f"⏳ Starts in <b>{human_delta((ev['start'] - now).total_seconds())}</b>"
    mode = f"📍 Onsite — {esc(ev['location'])}" if ev["onsite"] else "🌐 Online"
    lines = [
        f"🏁 <b>{esc(ev['title'])}</b>",
        "",
        status,
        f"🗓 <b>Start:</b> {fmt_dt(ev['start'])}",
        f"🏁 <b>End:</b> {fmt_dt(ev['finish'])}",
        f"⏱ <b>Duration:</b> {duration}",
        f"🕒 <i>{esc(TZ_LABEL)}</i>",
        "",
        f"⚖️ <b>Weight:</b> {ev['weight']}",
        f"{mode}",
        f"🎯 <b>Format:</b> {esc(ev['format'])}",
        f"👥 <b>Teams interested:</b> {ev['participants']}",
    ]
    if ev["organizers"]:
        lines.append(f"🏢 <b>Organizers:</b> {esc(ev['organizers'])}")
    if ev["restrictions"]:
        lines.append(f"🔒 <b>Restrictions:</b> {esc(ev['restrictions'])}")
    if joined:
        lines += ["", "✅ <b>You're joining this one</b> — I'll remind you before it starts."]
    return "\n".join(lines)


def event_buttons(ev: dict, joined: bool) -> Markup:
    rows = [
        [Btn("❌ Not joining" if joined else "✅ I'll join", callback_data=f"{'leave' if joined else 'join'}:{ev['id']}")],
        [Btn("🤖 Challenges (AI)", callback_data=f"ai:{ev['id']}")],
    ]
    links = [Btn("🔗 CTFtime", url=ev["ctftime_url"])]
    if ev["url"].startswith("http"):
        links.append(Btn("🌍 Website", url=ev["url"]))
    rows.append(links)
    rows.append([Btn("⬅️ Back", callback_data="list:0"), Btn("🏠 Menu", callback_data="menu")])
    return Markup(rows)


def main_menu() -> tuple[str, Markup]:
    text = (
        "🚩 <b>CTF Reminder Bot</b>\n\n"
        "Upcoming CTFs from CTFtime, in Iraq time.\n"
        "Pick the ones you join and I'll remind you before they start."
    )
    kb = Markup(
        [
            [Btn("📅 Upcoming CTFs", callback_data="list:0"), Btn("⏭ Next to start", callback_data="next")],
            [Btn("⭐ My CTFs", callback_data="mine"), Btn("⏰ Reminder time", callback_data="settings")],
            [Btn("🤖 Ask the agent", callback_data="askhelp")],
        ]
    )
    return text, kb


# ----------------------------------------------------------------------------
# Gemini agent (Google AI Studio, free tier)
# ----------------------------------------------------------------------------
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
_model: dict = {"name": ""}


async def pick_model(force: bool = False) -> str:
    """Use GEMINI_MODEL if set, otherwise ask the API which Flash models this key can use."""
    if GEMINI_MODEL:
        return GEMINI_MODEL
    if _model["name"] and not force:
        return _model["name"]
    name = "gemini-flash-latest"
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(f"{GEMINI_BASE}/models", params={"pageSize": 200}, headers={"x-goog-api-key": GEMINI_KEY})
        bad = ("image", "tts", "live", "audio", "embedding", "robotics", "omni", "imagen", "veo", "lyria", "native", "computer", "gemma", "learnlm")
        best, best_key = None, None
        for m in r.json().get("models", []):
            n = m["name"].removeprefix("models/")
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            if "flash" not in n or any(x in n for x in bad):
                continue
            v = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
            key = (float(v.group(1)) if v else 0.0, "preview" not in n, "lite" not in n)
            if best_key is None or key > best_key:
                best, best_key = n, key
        if best:
            name = best
    except Exception:
        log.exception("Could not list Gemini models")
    _model["name"] = name
    log.info("Using Gemini model: %s", name)
    return name


async def gemini(prompt: str, system: str | None = None) -> str:
    if not GEMINI_KEY:
        return "🤖 The AI agent is off. Add GEMINI_API_KEY to your secrets (free from Google AI Studio)."
    body: dict = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    try:
        for attempt in (1, 2):
            model = await pick_model(force=attempt == 2)
            async with httpx.AsyncClient(timeout=90) as c:
                r = await c.post(f"{GEMINI_BASE}/models/{model}:generateContent", headers={"x-goog-api-key": GEMINI_KEY}, json=body)
            if r.status_code == 404 and attempt == 1 and not GEMINI_MODEL:
                continue  # model gone -> re-detect and retry once
            break
        if r.status_code != 200:
            log.warning("Gemini %s: %s", r.status_code, r.text[:300])
            if r.status_code == 429:
                return "🤖 Gemini free-tier limit reached. Try again in a minute."
            try:
                detail = r.json()["error"]["message"][:200]
            except Exception:
                detail = ""
            return f"🤖 Gemini error ({r.status_code}) using model {model}. {detail}"
        parts = r.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts).strip() or "🤖 (empty answer)"
    except Exception:
        log.exception("Gemini call failed")
        return "🤖 Couldn't reach Gemini right now."


async def fetch_page_text(url: str) -> str:
    if not url.startswith("http"):
        return ""
    try:
        async with httpx.AsyncClient(headers=HEADERS, timeout=15, follow_redirects=True) as c:
            r = await c.get(url)
        t = re.sub(r"(?is)<(script|style).*?</\1>", " ", r.text)
        t = re.sub(r"<[^>]+>", " ", t)
        return html.unescape(re.sub(r"\s+", " ", t))[:5000]
    except Exception:
        return ""


async def explain_challenges(ev: dict) -> str:
    site = await fetch_page_text(ev["url"])
    system = (
        f"You are a CTF assistant for a cybersecurity student. Reply in {AGENT_LANGUAGE} "
        "(keep technical terms in English). Be concise and well organised. "
        "Never invent facts: CTFtime does NOT publish the actual challenges before a CTF starts, "
        "so clearly separate what is confirmed from what is an educated guess."
    )
    prompt = f"""CTF: {ev['title']}
Format: {ev['format']} | Weight: {ev['weight']} | {'Onsite: ' + ev['location'] if ev['onsite'] else 'Online'}
Organizers: {ev['organizers']}
Restrictions: {ev['restrictions']}
Description (CTFtime): {ev['description'][:1500]}
Website text (may be empty): {site}

Tell me:
1) Likely challenge categories (web, crypto, pwn, rev, forensics, misc...) and why you think so.
2) Difficulty level and who it suits (beginner / intermediate / hard).
3) A short prep tip.
Mark anything not confirmed by the data above as "expected"."""
    return await gemini(prompt, system)


# ----------------------------------------------------------------------------
# Telegram plumbing
# ----------------------------------------------------------------------------
def allowed(update: Update) -> bool:
    u = update.effective_user
    return bool(u) and (not ALLOWED or u.id in ALLOWED)


async def show(update: Update, text: str, kb: Markup | None = None) -> None:
    """Edit the current message if triggered by a button, otherwise send a new one."""
    q = update.callback_query
    try:
        if q:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        else:
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
            )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def show_list(update: Update, page: int) -> None:
    try:
        events = await fetch_events()
    except Exception:
        log.exception("CTFtime fetch failed")
        await show(update, "⚠️ Couldn't reach CTFtime. Try again in a bit.", Markup([[Btn("🏠 Menu", callback_data="menu")]]))
        return
    if not events:
        await show(update, "No upcoming CTFs found.", Markup([[Btn("🏠 Menu", callback_data="menu")]]))
        return
    pages = max((len(events) - 1) // PAGE_SIZE + 1, 1)
    page = min(max(page, 0), pages - 1)
    chunk = events[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    uid = update.effective_user.id
    rows = []
    for e in chunk:
        d = e["start"].astimezone(TZ)
        icon = "🔴" if is_live(e) else ("📍" if e["onsite"] else "🌐")
        star = "⭐" if is_joined(uid, e["id"]) else ""
        rows.append([Btn(f"{star}{icon} {e['title'][:26]} · {d:%a %d/%m %H:%M}", callback_data=f"ev:{e['id']}")])
    nav = []
    if page > 0:
        nav.append(Btn("◀️", callback_data=f"list:{page - 1}"))
    nav.append(Btn(f"{page + 1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        nav.append(Btn("▶️", callback_data=f"list:{page + 1}"))
    rows.append(nav)
    rows.append([Btn("🔄 Refresh", callback_data="refresh"), Btn("🏠 Menu", callback_data="menu")])
    text = (
        f"📅 <b>Upcoming CTFs</b> — next {DAYS_AHEAD} days ({len(events)})\n"
        f"🕒 {esc(TZ_LABEL)} · 🌐 online · 📍 onsite · 🔴 live · ⭐ joined\n\n"
        "Tap one for details 👇"
    )
    await show(update, text, Markup(rows))


async def show_event(update: Update, eid: int) -> None:
    ev = await get_event(eid)
    if not ev:
        await show(update, "⚠️ Couldn't load that CTF.", Markup([[Btn("⬅️ Back", callback_data="list:0")]]))
        return
    joined = is_joined(update.effective_user.id, eid)
    await show(update, event_card(ev, joined), event_buttons(ev, joined))


async def show_mine(update: Update) -> None:
    rows_db = my_events(update.effective_user.id)
    back = [Btn("🏠 Menu", callback_data="menu")]
    if not rows_db:
        await show(update, "⭐ You haven't joined any upcoming CTF yet.", Markup([[Btn("📅 Browse CTFs", callback_data="list:0")], back]))
        return
    hours = get_hours(update.effective_user.id)
    now = time.time()
    lines = [f"⭐ <b>My CTFs</b> (reminder {hours}h before)\n"]
    kb = []
    for r in rows_db:
        start = datetime.fromtimestamp(r["start_ts"], timezone.utc)
        left = "🔴 live" if r["start_ts"] <= now else f"in {human_delta(r['start_ts'] - now)}"
        lines.append(f"• <b>{esc(r['title'])}</b>\n   {fmt_dt(start)} — {left}")
        kb.append([Btn(r["title"][:40], callback_data=f"ev:{r['event_id']}")])
    kb.append(back)
    await show(update, "\n".join(lines), Markup(kb))


async def show_next(update: Update) -> None:
    events = await fetch_events()
    now = datetime.now(timezone.utc)
    nxt = next((e for e in events if e["start"] > now), None)
    if not nxt:
        await show(update, "No upcoming CTF found.", Markup([[Btn("🏠 Menu", callback_data="menu")]]))
        return
    joined = is_joined(update.effective_user.id, nxt["id"])
    await show(update, "⏭ <b>Next CTF to start</b>\n\n" + event_card(nxt, joined), event_buttons(nxt, joined))


async def show_settings(update: Update) -> None:
    cur = get_hours(update.effective_user.id)
    row = [Btn(("✅ " if h == cur else "") + f"{h}h", callback_data=f"set:{h}") for h in (6, 7, 8)]
    await show(
        update,
        f"⏰ <b>Reminder time</b>\n\nI'll remind you <b>{cur} hours</b> before a CTF you joined starts.",
        Markup([row, [Btn("🏠 Menu", callback_data="menu")]]),
    )


# ----------------------------------------------------------------------------
# Handlers
# ----------------------------------------------------------------------------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    text, kb = main_menu()
    await show(update, text, kb)


async def cmd_upcoming(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await show_list(update, 0)


async def cmd_next(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await show_next(update)


async def cmd_mine(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await show_mine(update)


async def cmd_settings(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await show_settings(update)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not allowed(update):
        return
    action, _, arg = q.data.partition(":")
    uid = update.effective_user.id

    if action == "menu":
        text, kb = main_menu()
        await show(update, text, kb)
    elif action == "list":
        await show_list(update, int(arg or 0))
    elif action == "refresh":
        await fetch_events(force=True)
        await show_list(update, 0)
    elif action == "ev":
        await show_event(update, int(arg))
    elif action == "join":
        ev = await get_event(int(arg))
        if ev:
            join_event(uid, ev)
            await q.answer("✅ Added — I'll remind you!", show_alert=False)
        await show_event(update, int(arg))
    elif action == "leave":
        leave_event(uid, int(arg))
        await show_event(update, int(arg))
    elif action == "mine":
        await show_mine(update)
    elif action == "next":
        await show_next(update)
    elif action == "settings":
        await show_settings(update)
    elif action == "set":
        set_hours(uid, int(arg))
        await show_settings(update)
    elif action == "askhelp":
        await q.message.reply_text(
            "🤖 Just send me a message, for example:\n"
            "• which CTF is best for a beginner this week?\n"
            "• what's the hardest CTF coming up?\n"
            "• ايش المسابقات الاونلاين هذا الاسبوع؟"
        )
    elif action == "ai":
        ev = await get_event(int(arg))
        if not ev:
            return
        wait = await q.message.reply_text("🤖 Analyzing…")
        answer = await explain_challenges(ev)
        await wait.edit_text(f"🤖 {ev['title']}\n\n{answer}"[:4000])


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Free-text questions go to the Gemini agent, with the upcoming CTFs as context."""
    if not allowed(update):
        return
    try:
        events = await fetch_events()
    except Exception:
        events = []
    now = datetime.now(TZ)
    lines = [
        f"- {e['title']} | start {e['start'].astimezone(TZ):%a %d %b %H:%M} | end {e['finish'].astimezone(TZ):%a %d %b %H:%M} "
        f"| weight {e['weight']} | {e['format']} | {'onsite' if e['onsite'] else 'online'} | teams {e['participants']}"
        for e in events[:25]
    ]
    system = (
        f"You are the assistant inside a CTF reminder Telegram bot. Now: {now:%A %d %B %Y %H:%M} ({TZ_LABEL}). "
        "Answer using ONLY the CTF list below plus general CTF knowledge. Reply in the same language the user writes in. "
        "Be short and clear. You cannot register the user anywhere; they register manually.\n\nUpcoming CTFs:\n"
        + "\n".join(lines)
    )
    wait = await update.message.reply_text("🤖 …")
    answer = await gemini(update.message.text, system)
    await wait.edit_text(answer[:4000])


async def reminder_tick(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    now = int(time.time())
    with db() as c:
        c.execute("UPDATE joined SET reminded=1 WHERE reminded=0 AND start_ts<=?", (now,))
        rows = c.execute(
            """SELECT j.*, COALESCE(s.remind_hours, 8) AS h FROM joined j
               LEFT JOIN settings s ON s.user_id=j.user_id
               WHERE j.reminded=0 AND j.start_ts - COALESCE(s.remind_hours, 8)*3600 <= ?""",
            (now,),
        ).fetchall()
    for r in rows:
        start = datetime.fromtimestamp(r["start_ts"], timezone.utc)
        text = (
            f"⏰ <b>Reminder</b>\n\n🏁 <b>{esc(r['title'])}</b> starts in "
            f"<b>{human_delta(r['start_ts'] - now)}</b>\n🗓 {fmt_dt(start)}\n🕒 {esc(TZ_LABEL)}\n\nGood luck! 🚩"
        )
        kb = Markup([[Btn("🔗 Open CTF", url=r["url"])]]) if (r["url"] or "").startswith("http") else None
        try:
            await ctx.bot.send_message(r["user_id"], text, parse_mode=ParseMode.HTML, reply_markup=kb)
            with db() as c:
                c.execute("UPDATE joined SET reminded=1 WHERE user_id=? AND event_id=?", (r["user_id"], r["event_id"]))
        except Exception:
            log.exception("Failed to send reminder")


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Main menu"),
            BotCommand("upcoming", "Upcoming CTFs"),
            BotCommand("next", "Next CTF to start"),
            BotCommand("mine", "CTFs I'm joining"),
            BotCommand("settings", "Reminder time (6-8h)"),
        ]
    )


def register(app: Application) -> None:
    app.add_handler(CommandHandler(["start", "menu", "help"], cmd_start))
    app.add_handler(CommandHandler("upcoming", cmd_upcoming))
    app.add_handler(CommandHandler("next", cmd_next))
    app.add_handler(CommandHandler("mine", cmd_mine))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))


def main() -> None:
    """Normal long-running mode (your PC / VPS). On GitHub Actions use run_once.py."""
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    register(app)
    app.job_queue.run_repeating(reminder_tick, interval=60, first=10)
    log.info("Bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
