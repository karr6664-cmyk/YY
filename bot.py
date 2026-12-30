#!/usr/bin/env python3
"""
Ruijie Portal Admin Bot — safe management upgrade
Python 3.10+
- Admin-only Telegram interface
- Secure configuration via environment variables
- SQLite audit/history
- Bounded portal health checks (no voucher guessing or CAPTCHA automation)
- Structured logging and graceful shutdown
"""
import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlparse

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_IDS_RAW = os.environ.get("ADMIN_IDS", "8674902951").strip()
DB_PATH = os.environ.get("DB_PATH", "ruijie_bot.sqlite3")
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "8"))
MAX_CONNECTIONS = int(os.environ.get("MAX_CONNECTIONS", "20"))

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")
try:
    ADMIN_IDS = {int(x.strip()) for x in ADMIN_IDS_RAW.split(",") if x.strip()}
except ValueError as exc:
    raise RuntimeError("ADMIN_IDS must be comma-separated Telegram numeric IDs.") from exc
if not ADMIN_IDS:
    raise RuntimeError("Set at least one Telegram ID in ADMIN_IDS.")

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("ruijie-admin-bot")
HTTP_SESSION: aiohttp.ClientSession | None = None


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(db()) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS health_checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checked_at INTEGER NOT NULL,
                url TEXT NOT NULL,
                http_status INTEGER,
                latency_ms INTEGER,
                result TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at INTEGER NOT NULL,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT
            )
        """)
        conn.commit()


def audit(admin_id: int, action: str, details: str = "") -> None:
    with closing(db()) as conn:
        conn.execute(
            "INSERT INTO audit_log(created_at,admin_id,action,details) VALUES(?,?,?,?)",
            (int(time.time()), admin_id, action, details[:500]),
        )
        conn.commit()


def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ADMIN_IDS)


def get_portal() -> str | None:
    with closing(db()) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='portal_url'").fetchone()
        return row["value"] if row else None


def validate_portal_url(raw: str) -> str:
    value = raw.strip()
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("HTTPS URL အပြည့်အစုံ ထည့်ပါ။")
    host = parsed.hostname.lower()
    if host != "portal-as.ruijienetworks.com" and not host.endswith(".ruijienetworks.com"):
        raise ValueError("ဒီ Bot က Ruijie Networks domain ကိုသာ လက်ခံပါတယ်။")
    if parsed.username or parsed.password:
        raise ValueError("URL ထဲမှာ username/password မထည့်ပါနဲ့။")
    return value


def save_portal(url: str) -> None:
    with closing(db()) as conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES('portal_url',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (url,),
        )
        conn.commit()


def menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 Portal", callback_data="portal"),
         InlineKeyboardButton("🩺 Health Check", callback_data="health")],
        [InlineKeyboardButton("📊 Statistics", callback_data="stats"),
         InlineKeyboardButton("❔ Help", callback_data="help")],
    ])


async def deny(update: Update) -> None:
    if update.callback_query:
        await update.callback_query.answer("Admin ခွင့်ပြုချက်မရှိပါ။", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("❌ Admin ခွင့်ပြုချက်မရှိပါ။")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    audit(update.effective_user.id, "start")
    await update.effective_message.reply_text(
        "🛠️ *Ruijie Portal Admin Bot*\\n\\n"
        "Portal စီမံခန့်ခွဲမှု Dashboard မှ ကြိုဆိုပါတယ်။\\n"
        "Voucher ခန့်မှန်းစမ်းသပ်ခြင်း မပါဝင်ပါ။",
        parse_mode="Markdown", reply_markup=menu(),
    )


async def setportal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    raw = " ".join(context.args)
    if not raw:
        await update.effective_message.reply_text(
            "အသုံးပြုပုံ: /setportal https://portal-as.ruijienetworks.com/..."
        )
        return
    try:
        url = validate_portal_url(raw)
    except ValueError as exc:
        await update.effective_message.reply_text(f"❌ {exc}")
        return
    save_portal(url)
    audit(update.effective_user.id, "set_portal", url)
    await update.effective_message.reply_text("✅ Portal URL ကို သိမ်းဆည်းပြီးပါပြီ။")


async def portal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    url = get_portal()
    await update.effective_message.reply_text(
        f"🌐 လက်ရှိ Portal: {url or 'မသတ်မှတ်ရသေးပါ'}"
    )


async def health_check(admin_id: int) -> str:
    global HTTP_SESSION
    url = get_portal()
    if not url:
        return "❌ Portal URL မသတ်မှတ်ရသေးပါ။ /setportal ဖြင့် ထည့်ပါ။"
    if HTTP_SESSION is None or HTTP_SESSION.closed:
        return "❌ HTTP session မရရှိပါ။ Bot ကို restart လုပ်ပါ။"
    started = time.perf_counter()
    status = None
    result = "error"
    try:
        async with HTTP_SESSION.get(url, allow_redirects=True) as response:
            status = response.status
            result = "ok" if 200 <= status < 400 else "http_error"
    except asyncio.TimeoutError:
        result = "timeout"
    except aiohttp.ClientError:
        result = "connection_error"
    latency = int((time.perf_counter() - started) * 1000)
    with closing(db()) as conn:
        conn.execute(
            "INSERT INTO health_checks(checked_at,url,http_status,latency_ms,result) "
            "VALUES(?,?,?,?,?)",
            (int(time.time()), url, status, latency, result),
        )
        conn.commit()
    audit(admin_id, "health_check", result)
    status_text = str(status) if status is not None else "N/A"
    return (
        f"🩺 *Portal Health Check*\\n"
        f"Result: `{result}`\\nHTTP: `{status_text}`\\n"
        f"Latency: `{latency} ms`"
    )


async def health_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    await update.effective_message.reply_text(
        await health_check(update.effective_user.id), parse_mode="Markdown"
    )


async def stats_text() -> str:
    with closing(db()) as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM health_checks").fetchone()["n"]
        ok = conn.execute(
            "SELECT COUNT(*) AS n FROM health_checks WHERE result='ok'"
        ).fetchone()["n"]
        last = conn.execute(
            "SELECT checked_at,http_status,latency_ms,result FROM health_checks "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if last:
        last_text = (
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last['checked_at']))} "
            f"| {last['result']} | HTTP {last['http_status'] or 'N/A'} "
            f"| {last['latency_ms']} ms"
        )
    else:
        last_text = "မရှိသေးပါ"
    return (
        "📊 *Statistics*\\n"
        f"Health checks: `{total}`\\n"
        f"Successful: `{ok}`\\n"
        f"Last check: `{last_text}`"
    )


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    await update.effective_message.reply_text(await stats_text(), parse_mode="Markdown")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return await deny(update)
    await update.effective_message.reply_text(
        "📖 *Commands*\\n"
        "/start — Dashboard\\n"
        "/setportal URL — Portal URL သိမ်းရန်\\n"
        "/portal — လက်ရှိ Portal ကြည့်ရန်\\n"
        "/health — Portal reachability စစ်ရန်\\n"
        "/stats — Health-check စာရင်း\\n"
        "/help — အကူအညီ",
        parse_mode="Markdown",
    )


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.from_user.id not in ADMIN_IDS:
        await query.answer("Admin ခွင့်ပြုချက်မရှိပါ။", show_alert=True)
        return
    await query.answer()
    if query.data == "portal":
        url = get_portal()
        await query.edit_message_text(f"🌐 လက်ရှိ Portal: {url or 'မသတ်မှတ်ရသေးပါ'}", reply_markup=menu())
    elif query.data == "health":
        await query.edit_message_text(
            await health_check(query.from_user.id),
            parse_mode="Markdown", reply_markup=menu(),
        )
    elif query.data == "stats":
        await query.edit_message_text(await stats_text(), parse_mode="Markdown", reply_markup=menu())
    else:
        await query.edit_message_text(
            "/setportal URL — Portal သတ်မှတ်ရန်\\n/health — Health check\\n/stats — Statistics",
            reply_markup=menu(),
        )


async def post_init(app: Application) -> None:
    global HTTP_SESSION
    connector = aiohttp.TCPConnector(limit=MAX_CONNECTIONS, ttl_dns_cache=300)
    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT, connect=min(4, HTTP_TIMEOUT))
    HTTP_SESSION = aiohttp.ClientSession(connector=connector, timeout=timeout)
    init_db()
    log.info("Bot initialized")


async def post_shutdown(app: Application) -> None:
    global HTTP_SESSION
    if HTTP_SESSION and not HTTP_SESSION.closed:
        await HTTP_SESSION.close()


def main() -> None:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("setportal", setportal))
    app.add_handler(CommandHandler("portal", portal))
    app.add_handler(CommandHandler("health", health_command))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
