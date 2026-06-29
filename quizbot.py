"""
RealQuiz Telegram Bot — Replit Edition
=======================================
Reads BOT_TOKEN and ADMIN_CHAT_ID from environment variables (Replit Secrets).
Includes admin permissions, /categories, auto-loop mode.

Setup on Replit:
  Secrets already configured: BOT_TOKEN, ADMIN_CHAT_ID

Commands:
  /start          - Welcome + status
  /request        - Request access from admin
  /login          - Log into realquiz.net
  /categories     - Browse categories with tap-to-play buttons
  /play [cat_id]  - Auto-answer a quiz
  /autoloop [id]  - Continuously play rounds back-to-back (optional category)
  /stop           - Stop current quiz or auto-loop
  /stats          - Session stats
  /logout         - Log out

Admin Only:
  /grant <id>     - Grant access to a user
  /revoke <id>    - Revoke access from a user
  /users          - List approved users
  /scrape [n]     - Build/update question bank (n batches per category, default 10)
  /scrapestop     - Stop an in-progress scrape
"""

import asyncio
import json
import logging
import os
import random
import urllib.request
from typing import Optional

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ─── CONFIG (from Replit Secrets) ────────────────────────────────────────────

BOT_TOKEN     = os.environ.get("BOT_TOKEN", "")
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "0"))

QUESTION_BANK_FILE  = os.path.join(os.path.dirname(__file__), "question-bank.json")
APPROVED_USERS_FILE = os.path.join(os.path.dirname(__file__), "approved_users.json")

DELAY_MIN = 3.0   # Human-like min delay per answer (seconds)
DELAY_MAX = 8.0   # Human-like max delay per answer (seconds)

SCRAPE_BATCHES_DEFAULT = 10   # /scrape default batches per category
SCRAPE_PROGRESS_EVERY  = 20   # send a Telegram status update every N questions
SCRAPE_STATE_FILE      = os.path.join(os.path.dirname(__file__), "scrape_state.json")

# ─── CONSTANTS ────────────────────────────────────────────────────────────────

BASE_URL = "https://realquiz.net/api/v1"
BROWSER_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://realquiz.net",
    "Referer": "https://realquiz.net/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
}

ASK_EMAIL, ASK_PASSWORD = range(2)

CAT_EMOJI = {
    "General Knowledge": "🧠", "Science": "🔬", "Technology": "💻",
    "Education": "📚", "Geography": "🌍", "Business & Economy": "💼",
    "Sports": "⚽", "Entertainment": "🎬",
}

# ─── LOGGING ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ─── APPROVED USERS ───────────────────────────────────────────────────────────

approved_users: dict[int, dict] = {}

def load_approved_users():
    global approved_users
    if os.path.exists(APPROVED_USERS_FILE):
        try:
            with open(APPROVED_USERS_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            approved_users = {int(k): v for k, v in raw.items()}
            logger.info(f"Loaded {len(approved_users)} approved users.")
        except Exception as e:
            logger.error(f"Could not load approved users: {e}")

def save_approved_users():
    with open(APPROVED_USERS_FILE, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in approved_users.items()}, f, indent=2)

def is_approved(chat_id: int) -> bool:
    if ADMIN_CHAT_ID and chat_id == ADMIN_CHAT_ID:
        return True
    return chat_id in approved_users

def is_admin(chat_id: int) -> bool:
    return bool(ADMIN_CHAT_ID) and chat_id == ADMIN_CHAT_ID

# ─── QUESTION BANK ────────────────────────────────────────────────────────────

question_bank: dict[int, dict] = {}
scrape_stop_requested: bool = False
scrape_task: "asyncio.Task | None" = None

def load_question_bank():
    global question_bank
    if not os.path.exists(QUESTION_BANK_FILE):
        logger.warning(f"'{QUESTION_BANK_FILE}' not found — run realquiz_scraper.py first.")
        return
    with open(QUESTION_BANK_FILE, "r", encoding="utf-8") as f:
        entries = json.load(f)
    question_bank = {e["id"]: e for e in entries if isinstance(e.get("id"), int)}
    logger.info(f"Loaded {len(question_bank):,} questions from bank.")

def find_answer(q: dict) -> Optional[str]:
    entry = question_bank.get(q["id"])
    return entry["correctAnswer"] if entry else None

# ─── API HELPERS ──────────────────────────────────────────────────────────────

def post_api(endpoint: str, body: dict, auth_token: str = "") -> dict:
    data = json.dumps(body).encode("utf-8")
    headers = dict(BROWSER_HEADERS)
    if auth_token:
        headers["Cookie"] = f"auth_token={auth_token}"
        headers["Authorization"] = f"Bearer {auth_token}"
    req = urllib.request.Request(
        f"{BASE_URL}{endpoint}", data=data, headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        return json.loads(res.read().decode("utf-8"))

def api_get_categories() -> list:
    return post_api("/get_categories", {}).get("data", [])

def api_login(email: str, password: str) -> dict:
    return post_api("/login", {"email": email, "password": password})

def api_fetch_questions(auth_token: str, category_id: Optional[int] = None) -> list:
    body = {} if category_id is None else {"category_id": category_id}
    res = post_api("/fetch_quiz", body, auth_token)
    data = res.get("data", [])
    return data if isinstance(data, list) else []

def api_submit_answer(
    auth_token: str, session_id: str, question_id: int, user_id: int,
    user_answer: str, sub_category: str, time_spent: int,
) -> dict:
    return post_api("/check_answer", {
        "id": session_id, "quiz_id": question_id, "user_id": user_id,
        "user_answer": user_answer, "time_spend": time_spent,
        "sub_category": sub_category,
    }, auth_token)

# ─── SESSION ──────────────────────────────────────────────────────────────────

def get_session(context: ContextTypes.DEFAULT_TYPE) -> dict:
    if "session" not in context.user_data:
        context.user_data["session"] = {
            "auth_token": "", "user_id": 0, "email": "",
            "logged_in": False, "playing": False,
            "auto_loop": False, "quiz_session_id": "",
            "stats": {"correct": 0, "wrong": 0, "total": 0,
                      "not_in_bank": 0, "rounds": 0},
        }
    return context.user_data["session"]

# ─── ACCESS GUARD ─────────────────────────────────────────────────────────────

async def check_access(update: Update) -> bool:
    if is_approved(update.effective_chat.id):
        return True
    await update.message.reply_text(
        "🔒 *Access Required*\n\n"
        "You don't have permission to use this bot.\n\n"
        "👉 Use /request to ask the admin for access.",
        parse_mode="Markdown",
    )
    return False

# ─── ADMIN COMMANDS ───────────────────────────────────────────────────────────

async def cmd_grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not context.args:
        await update.message.reply_text("Usage: `/grant <user_id>`", parse_mode="Markdown")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID.")
        return
    name = " ".join(context.args[1:]) if len(context.args) > 1 else "User"
    approved_users[target_id] = {"name": name, "approved_by": ADMIN_CHAT_ID}
    save_approved_users()
    await update.message.reply_text(f"✅ Access granted to `{target_id}` ({name}).", parse_mode="Markdown")
    try:
        await context.bot.send_message(
            chat_id=target_id,
            text="✅ *Access Granted!*\n\nThe admin approved you. Type /start to begin!",
            parse_mode="Markdown",
        )
    except Exception:
        pass

async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not context.args:
        await update.message.reply_text("Usage: `/revoke <user_id>`", parse_mode="Markdown")
        return
    try:
        target_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID.")
        return
    if target_id in approved_users:
        del approved_users[target_id]
        save_approved_users()
        await update.message.reply_text(f"🚫 Access revoked from `{target_id}`.", parse_mode="Markdown")
        try:
            await context.bot.send_message(chat_id=target_id, text="🚫 Your bot access has been revoked.")
        except Exception:
            pass
    else:
        await update.message.reply_text(f"⚠️ User `{target_id}` not found.", parse_mode="Markdown")

async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not approved_users:
        await update.message.reply_text("📋 No approved users yet.", parse_mode="Markdown")
        return
    lines = [f"📋 *Approved Users* ({len(approved_users)})\n"]
    for uid, info in approved_users.items():
        lines.append(f"• `{uid}` — {info.get('name', 'Unknown')}")
    lines.append(f"\n👑 Admin: `{ADMIN_CHAT_ID}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")

# ─── REQUEST ACCESS ───────────────────────────────────────────────────────────

async def cmd_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    if is_approved(chat_id):
        await update.message.reply_text("✅ You already have access! Use /start.")
        return
    if not ADMIN_CHAT_ID:
        await update.message.reply_text("⚠️ Admin not configured. Contact the bot owner.")
        return
    name = user.full_name if user else "Unknown"
    username = f"@{user.username}" if user and user.username else "no username"
    await update.message.reply_text(
        "📨 *Request sent to admin!*\n\nYou'll be notified once approved.",
        parse_mode="Markdown",
    )
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Grant {name}", callback_data=f"admin_grant:{chat_id}:{name}"),
        InlineKeyboardButton("❌ Deny", callback_data=f"admin_deny:{chat_id}"),
    ]])
    try:
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=(
                f"🔔 *Access Request*\n\n"
                f"👤 {name}\n🔗 {username}\n🆔 `{chat_id}`\n\nGrant access?"
            ),
            parse_mode="Markdown",
            reply_markup=buttons,
        )
    except Exception as e:
        logger.error(f"Admin notify failed: {e}")

async def admin_grant_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_chat.id):
        return
    data = query.data or ""
    if data.startswith("admin_grant:"):
        _, uid_str, name = data.split(":", 2)
        uid = int(uid_str)
        approved_users[uid] = {"name": name, "approved_by": ADMIN_CHAT_ID}
        save_approved_users()
        await query.edit_message_text(f"✅ Access granted to {name} (`{uid}`)", parse_mode="Markdown")
        try:
            await context.bot.send_message(
                chat_id=uid,
                text="✅ *Access Granted!* Type /start to begin!",
                parse_mode="Markdown",
            )
        except Exception:
            pass
    elif data.startswith("admin_deny:"):
        uid = int(data.split(":")[1])
        await query.edit_message_text(f"❌ Denied request from `{uid}`.", parse_mode="Markdown")
        try:
            await context.bot.send_message(chat_id=uid, text="❌ Your access request was denied.")
        except Exception:
            pass

# ─── START / HELP ─────────────────────────────────────────────────────────────

def build_main_keyboard(admin: bool = False) -> ReplyKeyboardMarkup:
    """Build the persistent bottom-button keyboard."""
    rows = [
        [KeyboardButton("📧 Login"),      KeyboardButton("📋 Categories")],
        [KeyboardButton("▶️ Play"),        KeyboardButton("🔁 Auto-loop")],
        [KeyboardButton("⏹ Stop"),         KeyboardButton("📊 Stats")],
        [KeyboardButton("🚪 Logout"),      KeyboardButton("📨 Request Access")],
    ]
    if admin:
        rows += [
            [KeyboardButton("🔍 Scrape"),  KeyboardButton("⏹ Stop Scrape")],
            [KeyboardButton("✅ Grant"),    KeyboardButton("🚫 Revoke")],
            [KeyboardButton("👥 Users"),    KeyboardButton("📋 List Users")],
        ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=False)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    name = user.first_name if user else "there"

    if not is_approved(chat_id):
        await update.message.reply_text(
            f"👋 Hi *{name}*!\n\n"
            "🔒 This bot is invite-only.\n\n"
            "👉 Use /request to ask the admin for access.",
            parse_mode="Markdown",
        )
        return

    session = get_session(context)
    status = f"📧 Logged in as: `{session['email']}`" if session["logged_in"] else "🔴 Not logged in"
    admin_tag = " 👑" if is_admin(chat_id) else ""

    await update.message.reply_text(
        f"👋 Hi *{name}*!{admin_tag}\n\n"
        f"{status}\n"
        f"📚 Bank: *{len(question_bank):,} questions*\n\n"
        "Tap a button below or type a command:",
        parse_mode="Markdown",
        reply_markup=build_main_keyboard(admin=is_admin(chat_id)),
    )

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)

# ─── LOGIN ────────────────────────────────────────────────────────────────────

async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return ConversationHandler.END
    session = get_session(context)
    if session["logged_in"]:
        await update.message.reply_text(
            f"✅ Already logged in as *{session['email']}*\nUse /logout to switch.",
            parse_mode="Markdown",
        )
        return ConversationHandler.END
    await update.message.reply_text(
        "📧 Enter your *realquiz.net email*:",
        parse_mode="Markdown", reply_markup=ReplyKeyboardRemove(),
    )
    return ASK_EMAIL

async def received_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return ConversationHandler.END
    context.user_data["pending_email"] = update.message.text.strip()
    await update.message.reply_text(
        "Got it ✓\n\n🔑 Enter your *password*:\n_(deleted immediately for security)_",
        parse_mode="Markdown",
    )
    return ASK_PASSWORD

async def received_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return ConversationHandler.END
    password = update.message.text.strip()
    email = context.user_data.get("pending_email", "")
    try:
        await update.message.delete()
    except Exception:
        pass
    await update.message.reply_text("🔄 Logging in...")
    try:
        res = api_login(email, password)
    except Exception as e:
        await update.message.reply_text(f"❌ Connection error: {e}")
        return ConversationHandler.END
    if not res.get("status"):
        await update.message.reply_text(
            f"\u274c *{res.get('message', 'Login failed')}*\n\nTry /login again.",
            parse_mode="Markdown",
        )
        return ConversationHandler.END
    data = res.get("data") or {}
    token = (
        data.get("token") or data.get("auth_token") or data.get("access_token")
        or (data.get("user_data") or {}).get("token") or ""
    )
    user_obj = data.get("user_data") or data.get("user") or data or {}
    user_id = user_obj.get("id") or user_obj.get("user_id") or 0
    session = get_session(context)
    session.update(auth_token=str(token), user_id=int(user_id), email=email, logged_in=True)
    logger.info(f"Login: {email} uid={user_id} chat={update.effective_chat.id}")
    await update.message.reply_text(
        f"✅ *Logged in!*\n📧 `{email}`\n\nUse /categories or /play to start!",
        parse_mode="Markdown",
    )
    return ConversationHandler.END

async def cancel_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ Login cancelled.", reply_markup=ReplyKeyboardRemove())
    return ConversationHandler.END

# ─── CATEGORIES ───────────────────────────────────────────────────────────────

async def cmd_categories(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    await update.message.reply_text("📋 Fetching categories...")
    try:
        cats = await asyncio.get_event_loop().run_in_executor(None, api_get_categories)
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
        return
    lines = ["📋 *Quiz Categories*\n"]
    for c in cats:
        emoji = CAT_EMOJI.get(c["category"], "📝")
        lines.append(f"{emoji} `{c['id']}` — *{c['category']}* ({c.get('count','?')} questions)")
    lines.append("\n▶️ Tap a button or type `/play <id>`")
    buttons, row = [], []
    for i, c in enumerate(cats):
        emoji = CAT_EMOJI.get(c["category"], "📝")
        row.append(InlineKeyboardButton(f"{emoji} {c['category']}", callback_data=f"play_cat:{c['id']}"))
        if len(row) == 2 or i == len(cats) - 1:
            buttons.append(row); row = []
    buttons.append([InlineKeyboardButton("🎲 Random (all categories)", callback_data="play_cat:0")])
    buttons.append([InlineKeyboardButton("🔁 Auto-loop random", callback_data="loop_cat:0")])
    await update.message.reply_text(
        "\n".join(lines), parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )

async def category_button_pressed(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_approved(update.effective_chat.id):
        await query.edit_message_text("🔒 Use /request for access.")
        return
    data = query.data or ""
    is_loop = data.startswith("loop_cat:")
    prefix = "loop_cat:" if is_loop else "play_cat:"
    if not data.startswith(prefix):
        return
    cat_id_str = data[len(prefix):]
    category_id = None if cat_id_str == "0" else int(cat_id_str)
    session = get_session(context)
    if not session["logged_in"]:
        await query.edit_message_text("⚠️ Use /login first.")
        return
    if session["playing"]:
        await query.edit_message_text("⚠️ Already running. Use /stop first.")
        return
    cat_label = f"category {category_id}" if category_id else "random"
    mode = "🔁 Auto-loop" if is_loop else "▶️ Quiz"
    await query.edit_message_text(f"{mode} starting ({cat_label})...")
    session["playing"] = True
    session["auto_loop"] = is_loop
    context.user_data["stop_requested"] = False
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=(
            f"{mode} *started!* ({cat_label})\n\n"
            f"📚 Bank: {len(question_bank):,} questions\n"
            f"⏱ Delay: {DELAY_MIN}–{DELAY_MAX}s per answer\n"
            + ("🔁 Will keep playing until you /stop\n" if is_loop else "")
            + "\nUse /stop to stop at any time."
        ),
        parse_mode="Markdown",
    )
    asyncio.create_task(run_quiz_core(context, session, category_id, update.effective_chat.id, is_loop))

# ─── PLAY ─────────────────────────────────────────────────────────────────────

async def cmd_play(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    await _start_quiz(update, context, loop=False)

async def cmd_autoloop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    await _start_quiz(update, context, loop=True)

async def _start_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE, loop: bool):
    session = get_session(context)
    if not session["logged_in"]:
        await update.message.reply_text("⚠️ Use /login first.")
        return
    if session["playing"]:
        await update.message.reply_text("⚠️ Already running. Use /stop first.")
        return
    if not question_bank:
        await update.message.reply_text(
            "⚠️ Question bank empty!\nRun `python3 bot/realquiz_scraper.py` first.",
            parse_mode="Markdown",
        )
        return
    category_id = None
    if context.args:
        try:
            val = int(context.args[0])
            category_id = val if val > 0 else None
        except ValueError:
            pass
    session["playing"] = True
    session["auto_loop"] = loop
    context.user_data["stop_requested"] = False
    cat_label = f"category {category_id}" if category_id else "random"
    mode = "🔁 Auto-loop" if loop else "▶️ Quiz"
    await update.message.reply_text(
        f"{mode} *started!* ({cat_label})\n\n"
        f"📚 Bank: {len(question_bank):,} questions\n"
        f"⏱ Delay: {DELAY_MIN}–{DELAY_MAX}s per answer\n"
        + ("🔁 Will keep playing until you /stop\n" if loop else "")
        + "\nUse /stop to stop.",
        parse_mode="Markdown",
    )
    asyncio.create_task(run_quiz_core(context, session, category_id, update.effective_chat.id, loop))

# ─── QUIZ CORE LOOP ───────────────────────────────────────────────────────────

async def run_quiz_core(
    context: ContextTypes.DEFAULT_TYPE, session: dict,
    category_id: Optional[int], chat_id: int, auto_loop: bool,
):
    round_num = 0

    async def send(text: str):
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")

    try:
        while True:
            if context.user_data.get("stop_requested"):
                break

            round_num += 1
            if auto_loop and round_num > 1:
                await asyncio.sleep(3)
                await send(f"🔁 *Starting round {round_num}...* (auto-loop)\nUse /stop to stop.")

            questions = await asyncio.get_event_loop().run_in_executor(
                None, lambda: api_fetch_questions(session["auth_token"], category_id)
            )
            if not questions:
                await send("❌ Could not fetch questions. Retrying in 10s...")
                await asyncio.sleep(10)
                continue

            total = len(questions)
            if round_num == 1:
                await send(f"📋 Got *{total} questions*. Starting in 2s...")
                await asyncio.sleep(2)

            correct = wrong = not_in_bank = 0
            quiz_session_id = session.get("quiz_session_id", "")

            for i, q in enumerate(questions):
                if context.user_data.get("stop_requested"):
                    break

                choices = q.get("choices", [])
                sub_cat = q.get("sub_category", "")
                correct_answer = find_answer(q)
                in_bank = correct_answer is not None
                if not in_bank:
                    not_in_bank += 1
                    correct_answer = choices[0] if choices else ""

                delay = round(random.uniform(DELAY_MIN, DELAY_MAX), 1)
                choice_lines = "\n".join(f"  {'ABCD'[j]}. {ch}" for j, ch in enumerate(choices))

                round_label = f" _(round {round_num})_" if auto_loop else ""
                await send(
                    f"❓ *Q{i+1}/{total}*{round_label}\n"
                    f"📂 {q.get('category_name','')} › {sub_cat} · {q.get('levels','')}\n\n"
                    f"_{q['question'][:200]}_\n\n"
                    f"{choice_lines}\n\n"
                    f"{'✅ In bank' if in_bank else '🔍 Not in bank'} · answering in {delay}s..."
                )
                await asyncio.sleep(delay)

                if context.user_data.get("stop_requested"):
                    break

                time_spent = int(delay) + random.randint(1, 4)
                try:
                    result = await asyncio.get_event_loop().run_in_executor(
                        None,
                        lambda: api_submit_answer(
                            session["auth_token"], quiz_session_id, q["id"],
                            session["user_id"], correct_answer, sub_cat, time_spent,
                        ),
                    )
                    d = result.get("data") or {}
                    is_correct = d.get("is_correct", False)
                    real_answer = d.get("answer", correct_answer)
                    quiz_session_id = str(d.get("session_id", quiz_session_id))
                    session["quiz_session_id"] = quiz_session_id
                    if is_correct:
                        correct += 1
                    else:
                        wrong += 1
                    icon = "✅" if is_correct else "❌"
                    await send(
                        f"{icon} *{'Correct!' if is_correct else 'Wrong!'}*\n"
                        f"📝 Answer: `{real_answer}`\n"
                        f"📊 Score: {correct}/{i+1} ({round(correct/(i+1)*100)}%)"
                    )
                except Exception as e:
                    wrong += 1
                    logger.error(f"Submit error: {e}")
                    await send(f"⚠️ Error on Q{i+1}: {e}")

            answered = correct + wrong
            session["stats"]["correct"] += correct
            session["stats"]["wrong"] += wrong
            session["stats"]["total"] += answered
            session["stats"]["not_in_bank"] += not_in_bank
            session["stats"]["rounds"] += 1
            accuracy = round(correct / max(answered, 1) * 100, 1)
            stopped = context.user_data.get("stop_requested", False)

            await send(
                f"{'⏹ Stopped.' if stopped else ('🏁 Round complete!' if auto_loop else '🏁 Quiz complete!')}\n\n"
                f"📊 *Round {round_num} Summary*\n"
                f"✅ Correct: {correct}/{answered}\n"
                f"🎯 Accuracy: {accuracy}%\n"
                f"🔍 Not in bank: {not_in_bank}\n\n"
                + (f"🔁 Starting next round in 3s... (/stop to quit)" if auto_loop and not stopped else
                   "Use /play or /categories for another round!")
            )

            if stopped or not auto_loop:
                break

    except Exception as e:
        logger.error(f"Quiz error: {e}")
        await send(f"❌ Error: {e}")
    finally:
        session["playing"] = False
        session["auto_loop"] = False
        context.user_data["stop_requested"] = False

# ─── STOP / STATS / LOGOUT ────────────────────────────────────────────────────

async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    session = get_session(context)
    if not session["playing"]:
        await update.message.reply_text("⚠️ Nothing is running right now.")
        return
    context.user_data["stop_requested"] = True
    mode = "auto-loop" if session.get("auto_loop") else "quiz"
    await update.message.reply_text(f"⏹ Stopping {mode} after this question...")

async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    s = get_session(context)["stats"]
    total = s["total"]
    accuracy = round(s["correct"] / max(total, 1) * 100, 1)
    await update.message.reply_text(
        f"📊 *Lifetime Stats*\n\n"
        f"🔄 Rounds played: {s['rounds']}\n"
        f"📝 Questions answered: {total}\n"
        f"✅ Correct: {s['correct']}\n"
        f"❌ Wrong: {s['wrong']}\n"
        f"🎯 Accuracy: {accuracy}%\n"
        f"🔍 Not in bank: {s['not_in_bank']}\n\n"
        f"📚 Bank size: {len(question_bank):,} questions",
        parse_mode="Markdown",
    )

async def cmd_logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_access(update):
        return
    session = get_session(context)
    if not session["logged_in"]:
        await update.message.reply_text("⚠️ Not logged in.")
        return
    email = session["email"]
    context.user_data.clear()
    await update.message.reply_text(f"👋 Logged out from `{email}`.", parse_mode="Markdown")


# ─── SCRAPE (admin) ───────────────────────────────────────────────────────────

async def run_scraper_core(context: ContextTypes.DEFAULT_TYPE, chat_id: int, batches_per_cat: int, category_id: Optional[int] = None):
    """Background task: scrape question bank and stream progress to Telegram."""
    global question_bank, scrape_stop_requested

    async def send(text: str):
        try:
            await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")
        except Exception as e:
            logger.error(f"Scrape send error: {e}")

    # Load existing bank so we can resume
    bank: list = []
    seen_ids: set = set()
    if os.path.exists(QUESTION_BANK_FILE):
        try:
            with open(QUESTION_BANK_FILE, "r", encoding="utf-8") as f:
                bank = json.load(f)
            if isinstance(bank, list):
                seen_ids = {e["id"] for e in bank if isinstance(e.get("id"), int)}
        except Exception:
            bank, seen_ids = [], set()

    cat_display = f"category {category_id}" if category_id else "all categories"
    await send(
        f"🔍 *Scrape started* ({cat_display})\n"
        f"📚 Resuming from *{len(bank):,}* existing questions\n"
        f"⚙️ Batches: *{batches_per_cat}* | Use /scrapestop to cancel."
    )

    try:
        # Fetch categories
        cats = await asyncio.get_event_loop().run_in_executor(None, api_get_categories)
        if not cats:
            await send("❌ Could not fetch categories. Scrape aborted.")
            return
        if category_id is not None:
            cats = [c for c in cats if c.get("id") == category_id]
            if not cats:
                await send(f"❌ Category {category_id} not found.")
                return
        cat_label = cats[0].get("category", str(category_id)) if category_id else f"{len(cats)} categories"
        await send(f"📋 Scraping *{cat_label}* — *{batches_per_cat}* batches")

        total_new = 0
        next_progress = SCRAPE_PROGRESS_EVERY

        for cat in cats:
            if scrape_stop_requested:
                break
            cat_name = cat.get("category", str(cat.get("id")))
            cat_new = 0
            dups_this_cat = 0
            no_answer = 0

            for batch_num in range(1, batches_per_cat + 1):
                if scrape_stop_requested:
                    break
                try:
                    questions = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: post_api("/fetch_quiz", {"category_id": cat["id"]})
                    )
                    questions = questions.get("data", [])
                    if not isinstance(questions, list):
                        questions = []
                except Exception as e:
                    logger.warning(f"Fetch failed cat={cat['id']} batch={batch_num}: {e}")
                    await asyncio.sleep(1.5)
                    continue

                dups_this_cat += sum(1 for q in questions if q.get("id") in seen_ids)
                new_qs = [q for q in questions if q.get("id") not in seen_ids]

                for q in new_qs:
                    if scrape_stop_requested:
                        break
                    qid = q.get("id")
                    if not isinstance(qid, int):
                        continue
                    seen_ids.add(qid)

                    # Resolve correct answer via check_answer
                    try:
                        result = await asyncio.get_event_loop().run_in_executor(
                            None,
                            lambda: post_api("/check_answer", {
                                "id": "",
                                "quiz_id": q["id"],
                                "user_id": 0,
                                "user_answer": q["choices"][0] if q.get("choices") else "",
                                "time_spend": 5,
                                "sub_category": q.get("sub_category", ""),
                            }),
                        )
                        d = result.get("data")
                        answer = d.get("answer", "") if d else ""
                        explanation = d.get("remark", "") if d else ""
                    except Exception:
                        answer, explanation = "", ""

                    if answer:
                        choices = q.get("choices", [])
                        bank.append({
                            "id": qid,
                            "category":     q.get("category_name", ""),
                            "subCategory":  q.get("sub_category", ""),
                            "difficulty":   q.get("levels", ""),
                            "question":     q["question"],
                            "choices":      choices,
                            "correctAnswer": answer,
                            "correctIndex": choices.index(answer) if answer in choices else -1,
                            "explanation":  explanation,
                        })
                        cat_new += 1
                        total_new += 1
                    else:
                        no_answer += 1

                    await asyncio.sleep(0.35)

                    # Progress ping every SCRAPE_PROGRESS_EVERY new questions
                    if total_new >= next_progress:
                        next_progress = total_new + SCRAPE_PROGRESS_EVERY
                        await send(
                            f"⏳ *Scraping…* {total_new:,} new so far\n"
                            f"📂 Current: *{cat_name}* (batch {batch_num}/{batches_per_cat})\n"
                            f"📚 Bank total: *{len(bank):,}*"
                        )

                # Save after every batch so no data is lost on stop/restart
                try:
                    with open(QUESTION_BANK_FILE, "w", encoding="utf-8") as f:
                        json.dump(bank, f, indent=2, ensure_ascii=False)
                except Exception as e:
                    logger.error(f"Save error: {e}")

                await asyncio.sleep(0.4)


            await send(
                f"{'⏹ Stopped.' if scrape_stop_requested else '✅'} *{cat_name}* — "
                f"+{cat_new} new | {dups_this_cat} dups | {no_answer} no-answer\n"
                f"📚 Bank total: *{len(bank):,}*"
            )

        # Final save & reload
        try:
            with open(QUESTION_BANK_FILE, "w", encoding="utf-8") as f:
                json.dump(bank, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Final save error: {e}")

        # Reload in-memory bank
        question_bank = {e["id"]: e for e in bank if isinstance(e.get("id"), int)}

        stopped_msg = "⏹ *Scrape stopped early.*" if scrape_stop_requested else "🎉 *Scrape complete!*"
        await send(
            f"{stopped_msg}\n\n"
            f"➕ New questions this run: *{total_new:,}*\n"
            f"📚 Bank total: *{len(bank):,}*\n"
            f"💾 Saved to `question-bank.json`"
        )

    except Exception as e:
        logger.error(f"Scraper error: {e}")
        await send(f"❌ Scraper crashed: {e}")
    finally:
        scrape_stop_requested = False
        # Remove resume state so a normal restart does not re-trigger scraping
        try:
            if os.path.exists(SCRAPE_STATE_FILE):
                os.remove(SCRAPE_STATE_FILE)
        except Exception:
            pass


async def cmd_scrape(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show batch-count picker buttons."""
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if scrape_task and not scrape_task.done():
        await update.message.reply_text(
            "⚠️ A scrape is already running. Use /scrapestop to cancel it first."
        )
        return
    buttons = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚡ 100 batches",  callback_data="scrape_b:100"),
            InlineKeyboardButton("🔥 500 batches",  callback_data="scrape_b:500"),
            InlineKeyboardButton("💎 1000 batches", callback_data="scrape_b:1000"),
        ],
        [InlineKeyboardButton("✏️ Custom — type /scrape <n>", callback_data="scrape_b:custom")],
    ])
    await update.message.reply_text(
        "🔍 *Start Scrape*\n\nHow many batches per category?",
        parse_mode="Markdown",
        reply_markup=buttons,
    )


async def scrape_batch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 1 callback: batch count chosen → show category picker."""
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_chat.id):
        return
    if scrape_task and not scrape_task.done():
        await query.edit_message_text("⚠️ A scrape is already running. Use /scrapestop first.")
        return

    batches_str = (query.data or "").split(":")[1]
    if batches_str == "custom":
        await query.edit_message_text(
            "✏️ Type `/scrape <number>` to set a custom batch count, e.g. `/scrape 250`",
            parse_mode="Markdown",
        )
        return

    batches = int(batches_str)

    # Fetch categories for the picker
    try:
        cats = await asyncio.get_event_loop().run_in_executor(None, api_get_categories)
    except Exception as e:
        await query.edit_message_text(f"❌ Could not fetch categories: {e}")
        return

    rows = [[InlineKeyboardButton("🌐 All Categories", callback_data=f"scrape_run:{batches}:0")]]
    row: list = []
    for c in cats:
        emoji = CAT_EMOJI.get(c["category"], "📝")
        btn = InlineKeyboardButton(f"{emoji} {c['category']}", callback_data=f"scrape_run:{batches}:{c['id']}")
        row.append(btn)
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    await query.edit_message_text(
        f"🔍 *{batches} batches* — pick a category:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def scrape_run_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Step 2 callback: category chosen → start scrape."""
    global scrape_task, scrape_stop_requested
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_chat.id):
        return
    if scrape_task and not scrape_task.done():
        await query.edit_message_text("⚠️ A scrape is already running. Use /scrapestop first.")
        return

    parts = (query.data or "").split(":")
    batches = int(parts[1]) if len(parts) > 2 else SCRAPE_BATCHES_DEFAULT
    cat_id_str = parts[2] if len(parts) > 2 else parts[1]
    category_id = None if cat_id_str == "0" else int(cat_id_str)

    cat_label = "all categories" if category_id is None else f"category {category_id}"
    await query.edit_message_text(
        f"✅ Starting scrape — *{batches} batches* on *{cat_label}*...",
        parse_mode="Markdown",
    )

    scrape_stop_requested = False
    try:
        with open(SCRAPE_STATE_FILE, "w") as _sf:
            json.dump({
                "batches": batches,
                "admin_chat_id": update.effective_chat.id,
                "category_id": category_id,
            }, _sf)
    except Exception:
        pass
    scrape_task = asyncio.create_task(
        run_scraper_core(context, update.effective_chat.id, batches, category_id)
    )


async def cmd_scrapestop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global scrape_stop_requested, scrape_task
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Admin only.")
        return
    if not scrape_task or scrape_task.done():
        await update.message.reply_text("⚠️ No scrape is currently running.")
        return
    scrape_stop_requested = True
    await update.message.reply_text("⏹ Stop signal sent — scrape will halt after the current question.")


async def auto_resume_scrape(application):
    """Called once after the bot starts. Resumes any interrupted scrape."""
    global scrape_task, scrape_stop_requested
    if not os.path.exists(SCRAPE_STATE_FILE):
        return
    try:
        with open(SCRAPE_STATE_FILE, "r") as f:
            state = json.load(f)
        batches = int(state.get("batches", SCRAPE_BATCHES_DEFAULT))
        admin_id = int(state.get("admin_chat_id", ADMIN_CHAT_ID))
    except Exception as e:
        logger.warning(f"Could not read scrape state: {e}")
        return

    logger.info(f"Auto-resuming scrape ({batches} batches) → chat {admin_id}")
    scrape_stop_requested = False
    category_id = state.get("category_id")  # None = all categories
    scrape_task = asyncio.create_task(
        run_scraper_core(application, admin_id, batches, category_id)
    )
    try:
        await application.bot.send_message(
            chat_id=admin_id,
            text=(
                "🔄 *Bot restarted — scrape auto-resumed!*\n\n"
                f"⚙️ Batches per category: *{batches}*\n"
                f"📚 Bank currently: *{len(question_bank):,}* questions\n"
                "Use /scrapestop to cancel."
            ),
            parse_mode="Markdown",
        )
    except Exception:
        pass


# ─── BUTTON LABEL → COMMAND ROUTER ───────────────────────────────────────────

BUTTON_MAP = {
    "📧 Login":          cmd_login,
    "📋 Categories":     cmd_categories,
    "▶️ Play":            cmd_play,
    "🔁 Auto-loop":      cmd_autoloop,
    "⏹ Stop":            cmd_stop,
    "📊 Stats":          cmd_stats,
    "🚪 Logout":         cmd_logout,
    "📨 Request Access": cmd_request,
    "🔍 Scrape":         cmd_scrape,
    "⏹ Stop Scrape":     cmd_scrapestop,
    "👥 Users":          cmd_users,
    "📋 List Users":     cmd_users,
}

async def handle_button_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    label = (update.message.text or "").strip()
    # Grant / Revoke buttons need args — just prompt usage
    if label == "✅ Grant":
        await update.message.reply_text("Usage: `/grant <user_id> [name]`", parse_mode="Markdown")
        return
    if label == "🚫 Revoke":
        await update.message.reply_text("Usage: `/revoke <user_id>`", parse_mode="Markdown")
        return
    handler_fn = BUTTON_MAP.get(label)
    if handler_fn:
        await handler_fn(update, context)

# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    if not BOT_TOKEN:
        print("ERROR: BOT_TOKEN secret is not set.")
        return
    if not ADMIN_CHAT_ID:
        print("WARNING: ADMIN_CHAT_ID is not set — no access control active.")

    load_question_bank()
    load_approved_users()

    app = Application.builder().token(BOT_TOKEN).post_init(auto_resume_scrape).build()

    login_conv = ConversationHandler(
        entry_points=[CommandHandler("login", cmd_login)],
        states={
            ASK_EMAIL:    [MessageHandler(filters.TEXT & ~filters.COMMAND, received_email)],
            ASK_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, received_password)],
        },
        fallbacks=[CommandHandler("cancel", cancel_login)],
    )

    app.add_handler(CommandHandler("grant",      cmd_grant))
    app.add_handler(CommandHandler("revoke",     cmd_revoke))
    app.add_handler(CommandHandler("users",      cmd_users))
    app.add_handler(CallbackQueryHandler(admin_grant_button, pattern=r"^admin_(grant|deny):"))
    app.add_handler(CommandHandler("start",      cmd_start))
    app.add_handler(CommandHandler("help",       cmd_help))
    app.add_handler(CommandHandler("request",    cmd_request))
    app.add_handler(login_conv)
    app.add_handler(CommandHandler("categories", cmd_categories))
    app.add_handler(CommandHandler("play",       cmd_play))
    app.add_handler(CommandHandler("autoloop",   cmd_autoloop))
    app.add_handler(CommandHandler("stop",       cmd_stop))
    app.add_handler(CommandHandler("stats",      cmd_stats))
    app.add_handler(CommandHandler("logout",     cmd_logout))
    app.add_handler(CallbackQueryHandler(category_button_pressed, pattern=r"^(play|loop)_cat:"))
    app.add_handler(CommandHandler("scrape",     cmd_scrape))
    app.add_handler(CommandHandler("scrapestop", cmd_scrapestop))
    app.add_handler(CallbackQueryHandler(scrape_batch_callback, pattern=r"^scrape_b:"))
    app.add_handler(CallbackQueryHandler(scrape_run_callback,   pattern=r"^scrape_run:"))
    # Keyboard button text router (low priority — after all command handlers)
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.Regex(
            r"^(📧 Login|📋 Categories|▶️ Play|🔁 Auto-loop|⏹ Stop|📊 Stats|🚪 Logout|📨 Request Access|🔍 Scrape|⏹ Stop Scrape|✅ Grant|🚫 Revoke|👥 Users|📋 List Users)$"
        ),
        handle_button_text,
    ))

    print("=" * 50)
    print("  RealQuiz Bot — Running on Replit")
    print(f"  Bank: {len(question_bank):,} questions")
    print(f"  Admin: {ADMIN_CHAT_ID or 'NOT SET'}")
    print(f"  Approved users: {len(approved_users)}")
    print("=" * 50)
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()