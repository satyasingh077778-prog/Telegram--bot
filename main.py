import os
import json
import random
import string
import datetime
import threading
import telebot
from flask import Flask
from telebot import types

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is not set.")

bot = telebot.TeleBot(BOT_TOKEN)

# Replace with your Telegram User ID (send /start to @userinfobot to find it)
OWNER_ID: int = 6222727086

# Co-owners / admins — can use /admin, /addpremium, /removepremium
# Only OWNER_ID can add or remove entries from this set via /addadmin /removeadmin
ADMIN_USERS: set[int] = {8517867339}


def _is_staff(user_id: int) -> bool:
    """True for the owner or any admin."""
    return user_id == OWNER_ID or user_id in ADMIN_USERS


# ---------------------------------------------------------------------------
# JSON persistence
# ---------------------------------------------------------------------------

DATA_FILE = "data.json"


def _load_data() -> None:
    """Load all persistent state from data.json into the global dicts/sets."""
    global user_stage, user_profiles, premium_users, daily_counts
    global referral_counts, referred_by, referral_unlocked, tag_sessions

    if not os.path.exists(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r") as f:
            d = json.load(f)
    except Exception:
        return

    # user_stage — keys stored as strings in JSON
    user_stage.update({int(k): v for k, v in d.get("user_stage", {}).items()})

    # user_profiles — int keys
    user_profiles.update({int(k): v for k, v in d.get("user_profiles", {}).items()})

    # premium_users — list in JSON → set of ints
    for uid in d.get("premium_users", []):
        premium_users.add(int(uid))

    # daily_counts — date stored as ISO string
    for k, v in d.get("daily_counts", {}).items():
        premium_users  # just referencing to avoid lint warning
        uid = int(k)
        try:
            daily_counts[uid] = {
                "date": datetime.date.fromisoformat(v["date"]),
                "count": v["count"],
            }
        except Exception:
            pass

    # referral_counts / referred_by — int keys
    referral_counts.update({int(k): v for k, v in d.get("referral_counts", {}).items()})
    referred_by.update({int(k): int(v) for k, v in d.get("referred_by", {}).items()})

    # referral_unlocked — list → set of ints
    for uid in d.get("referral_unlocked", []):
        referral_unlocked.add(int(uid))

    # tag_sessions — tag → [user_a, user_b] in JSON
    for tag, pair in d.get("tag_sessions", {}).items():
        try:
            tag_sessions[tag] = (int(pair[0]), int(pair[1]))
        except Exception:
            pass


def _save_data() -> None:
    """Persist all durable state to data.json (called after every mutation)."""
    d = {
        "user_stage": {str(k): v for k, v in user_stage.items()},
        "user_profiles": {str(k): v for k, v in user_profiles.items()},
        "premium_users": list(premium_users),
        "daily_counts": {
            str(k): {"date": v["date"].isoformat(), "count": v["count"]}
            for k, v in daily_counts.items()
        },
        "referral_counts": {str(k): v for k, v in referral_counts.items()},
        "referred_by": {str(k): v for k, v in referred_by.items()},
        "referral_unlocked": list(referral_unlocked),
        "tag_sessions": {tag: list(pair) for tag, pair in tag_sessions.items()},
    }
    try:
        with open(DATA_FILE, "w") as f:
            json.dump(d, f, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# In-memory storage
# ---------------------------------------------------------------------------

# Profile setup stage: "gender" | "age" | "state" | "done"
user_stage: dict[int, str] = {}

# Profile data: gender ("boy"/"girl"), age (str), state (str)
user_profiles: dict[int, dict] = {}

# Premium members (user_ids) — owner is always premium
premium_users: set[int] = {OWNER_ID}

# Daily chat counter for free users: {user_id: {"date": date, "count": int}}
daily_counts: dict[int, dict] = {}
FREE_DAILY_LIMIT = 100

# Waiting queues
waiting_random: list[int] = []  # free random match (any gender)
waiting_boys: list[int] = []  # premium: waiting for a girl
waiting_girls: list[int] = []  # premium: waiting for a boy

# Active paired chats: user_id -> partner_id
active_chats: dict[int, int] = {}

# Last chatted partner: user_id -> partner_id (persists after chat ends)
last_chat: dict[int, int] = {}

# Session tag system
# chat_session_tags[user_id]  = tag of their CURRENT active chat (cleared on exit)
# tag_sessions[tag]           = (user_a, user_b) — persists after chat ends for /rechat
chat_session_tags: dict[int, str] = {}
tag_sessions: dict[str, tuple[int, int]] = {}

# Referral system
# referral_counts[referrer_id]  = number of users who joined via their link
# referred_by[new_user_id]      = referrer_id  (prevents duplicate counting)
# referral_unlocked             = users who earned the referral reward (3 joins)
referral_counts: dict[int, int] = {}
referred_by: dict[int, int] = {}
referral_unlocked: set[int] = set()

REFERRAL_GOAL = 3  # friends needed to unlock
REFERRAL_BONUS_CHATS = 5  # extra daily chats on top of FREE_DAILY_LIMIT

# Load persisted data on startup
_load_data()

# ---------------------------------------------------------------------------
# Button labels
# ---------------------------------------------------------------------------

BUTTON_BOY = "♂️ Boy"
BUTTON_GIRL = "♀️ Girl"
BUTTON_CHAT = "💬 Chat"
BUTTON_RECHAT = "🔄 Re-Chat"
BUTTON_SETTINGS = "⚙️ Settings"
BUTTON_PREMIUM = "💎 Premium"
BUTTON_HELP = "❓ Help"
BUTTON_ABOUT = "ℹ️ About"
BUTTON_EXIT = "⛔ Exit Chat"

CB_RANDOM = "random_chat"
CB_FIND_GIRL = "find_girl"
CB_FIND_GUY = "find_guy"
CB_RECHAT_LAST = "rechat_last"
CB_EDIT_LOCATION = "edit_location"

# ---------------------------------------------------------------------------
# Keyboard / inline builders
# ---------------------------------------------------------------------------


def make_gender_keyboard() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    kb.row(types.KeyboardButton(BUTTON_BOY), types.KeyboardButton(BUTTON_GIRL))
    return kb


def make_main_menu() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(types.KeyboardButton(BUTTON_CHAT), types.KeyboardButton(BUTTON_RECHAT))
    kb.row(types.KeyboardButton(BUTTON_SETTINGS), types.KeyboardButton(BUTTON_PREMIUM))
    kb.row(types.KeyboardButton(BUTTON_HELP), types.KeyboardButton(BUTTON_ABOUT))
    return kb


def make_chat_menu() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    kb.add(types.KeyboardButton(BUTTON_EXIT))
    return kb


def remove_keyboard() -> types.ReplyKeyboardRemove:
    return types.ReplyKeyboardRemove()


def make_chat_mode_inline() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton("🔀 Random Chat (Free)", callback_data=CB_RANDOM),
        types.InlineKeyboardButton(
            "🙋‍♂️ Find a Girl (Premium 💎)", callback_data=CB_FIND_GIRL
        ),
        types.InlineKeyboardButton(
            "🙋‍♀️ Find a Guy (Premium 💎)", callback_data=CB_FIND_GUY
        ),
    )
    return kb


# ---------------------------------------------------------------------------
# Daily limit helpers
# ---------------------------------------------------------------------------


def _is_under_daily_limit(user_id: int) -> bool:
    if user_id in premium_users:
        return True
    today = datetime.date.today()
    rec = daily_counts.get(user_id)
    if rec is None or rec["date"] != today:
        return True
    return rec["count"] < FREE_DAILY_LIMIT


def _increment_daily_count(user_id: int) -> None:
    if user_id in premium_users:
        return
    today = datetime.date.today()
    rec = daily_counts.get(user_id)
    if rec is None or rec["date"] != today:
        daily_counts[user_id] = {"date": today, "count": 1}
    else:
        daily_counts[user_id]["count"] += 1
    _save_data()


def _effective_daily_limit(user_id: int) -> int:
    """Returns the daily chat limit for the user, including any referral bonus."""
    if user_id in premium_users:
        return 9999
    bonus = REFERRAL_BONUS_CHATS if user_id in referral_unlocked else 0
    return FREE_DAILY_LIMIT + bonus


def _daily_remaining(user_id: int) -> int:
    limit = _effective_daily_limit(user_id)
    if limit == 9999:
        return 9999
    today = datetime.date.today()
    rec = daily_counts.get(user_id)
    if rec is None or rec["date"] != today:
        return limit
    return max(0, limit - rec["count"])


def _referral_link(user_id: int) -> str:
    """Build the deep-link URL for the user's referral code."""
    try:
        username = bot.get_me().username
    except Exception:
        username = "this_bot"
    return f"https://t.me/{username}?start=ref_{user_id}"


def _referral_progress_text(user_id: int) -> str:
    count = referral_counts.get(user_id, 0)
    done = count >= REFERRAL_GOAL
    bar = "✅" * min(count, REFERRAL_GOAL) + "⬜" * max(0, REFERRAL_GOAL - count)
    if done:
        return f"{bar}  *{count}/{REFERRAL_GOAL}* — 🎉 Reward unlocked!"
    return f"{bar}  *{count}/{REFERRAL_GOAL}* — {REFERRAL_GOAL - count} more needed"


# ---------------------------------------------------------------------------
# Queue helpers
# ---------------------------------------------------------------------------


def _remove_from_queues(user_id: int) -> None:
    for q in (waiting_random, waiting_boys, waiting_girls):
        if user_id in q:
            q.remove(user_id)


def _is_waiting(user_id: int) -> bool:
    return (
        user_id in waiting_random or user_id in waiting_boys or user_id in waiting_girls
    )


# ---------------------------------------------------------------------------
# Profile setup helpers
# ---------------------------------------------------------------------------


def _ask_gender(chat_id: int) -> None:
    bot.send_message(
        chat_id,
        "👤 *Step 1 of 4* — Select your gender:",
        parse_mode="Markdown",
        reply_markup=make_gender_keyboard(),
    )


def _ask_age(chat_id: int) -> None:
    bot.send_message(
        chat_id,
        "🔢 *Step 2 of 4* — Please enter your age:\n_(e.g. 20)_",
        parse_mode="Markdown",
        reply_markup=remove_keyboard(),
    )


def _ask_country(chat_id: int) -> None:
    bot.send_message(
        chat_id,
        "🌍 *Step 3 of 4* — Please enter your country:\n_(e.g. India, Pakistan, USA)_",
        parse_mode="Markdown",
        reply_markup=remove_keyboard(),
    )


def _ask_state(chat_id: int) -> None:
    bot.send_message(
        chat_id,
        "📍 *Step 4 of 4* — Please enter your state/region:\n_(e.g. Uttar Pradesh)_",
        parse_mode="Markdown",
        reply_markup=remove_keyboard(),
    )


def _profile_complete(user_id: int, chat_id: int) -> None:
    p = user_profiles[user_id]
    gender_str = "Boy ♂️" if p["gender"] == "boy" else "Girl ♀️"
    tier = "💎 Premium" if user_id in premium_users else "🆓 Free"
    bot.send_message(
        chat_id,
        f"✅ *Profile saved securely!*\n\n"
        f"👥 Gender: {gender_str}\n"
        f"🔢 Age: {p['age']}\n"
        f"🌍 Country: {p.get('country', '—')}\n"
        f"📍 State: {p['state']}\n"
        f"🏷️ Plan: {tier}\n\n"
        "Tap *💬 Chat* to start matching!",
        parse_mode="Markdown",
        reply_markup=make_main_menu(),
    )


# ---------------------------------------------------------------------------
# Match card
# ---------------------------------------------------------------------------


def _match_card(partner_profile: dict) -> str:
    gender_str = "Male ♂️" if partner_profile["gender"] == "boy" else "Female ♀️"
    country = partner_profile.get("country", "Unknown")
    state = partner_profile.get("state", "—")
    return (
        "✅ *Partner Matched*\n\n"
        f"🔢 Age: {partner_profile['age']}\n"
        f"👥 Gender: {gender_str}\n"
        f"🌍 Country: {country} — {state}\n\n"
        "🚫 Links are restricted\n"
        "⏱️ Media sharing unlocked after 2 minutes\n\n"
        "/exit — Leave the chat"
    )


# ---------------------------------------------------------------------------
# Core pairing / exit logic
# ---------------------------------------------------------------------------


def _generate_session_tag() -> str:
    """Generate a unique 8-character session tag like A1B2C3D4."""
    chars = string.ascii_uppercase + string.digits
    while True:
        tag = "".join(random.choices(chars, k=8))
        if tag not in tag_sessions:
            return tag


def pair_users(user_a: int, user_b: int) -> None:
    active_chats[user_a] = user_b
    active_chats[user_b] = user_a
    _increment_daily_count(user_a)
    _increment_daily_count(user_b)

    # Assign a fresh session tag for this conversation
    tag = _generate_session_tag()
    chat_session_tags[user_a] = tag
    chat_session_tags[user_b] = tag
    tag_sessions[tag] = (user_a, user_b)
    _save_data()

    profile_a = user_profiles.get(user_a, {})
    profile_b = user_profiles.get(user_b, {})
    bot.send_message(
        user_a,
        _match_card(profile_b),
        parse_mode="Markdown",
        reply_markup=make_chat_menu(),
    )
    bot.send_message(
        user_b,
        _match_card(profile_a),
        parse_mode="Markdown",
        reply_markup=make_chat_menu(),
    )


def _rechat_inline(tag: str) -> types.InlineKeyboardMarkup:
    """Inline 'Re-chat Partner' button shown after a chat ends (tag-based)."""
    kb = types.InlineKeyboardMarkup()
    kb.add(
        types.InlineKeyboardButton(
            "🔄 Re-chat Partner",
            callback_data=f"{CB_RECHAT_LAST}:{tag}",
        )
    )
    return kb


def exit_chat(user_id: int) -> None:
    partner_id = active_chats.pop(user_id, None)
    if partner_id:
        active_chats.pop(partner_id, None)

        # Grab and clear the shared session tag
        tag = (
            chat_session_tags.pop(user_id, None)
            or chat_session_tags.pop(partner_id, None)
            or "UNKNOWN"
        )
        chat_session_tags.pop(user_id, None)
        chat_session_tags.pop(partner_id, None)

        # Persist last-chat pointers
        last_chat[user_id] = partner_id
        last_chat[partner_id] = user_id

        # ── Condition 2: user who actively left ─────────────────────────────
        bot.send_message(
            user_id,
            f"🚪 You left the chat\n\n"
            f"/chat \\- Find new partner\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Session TAG: `{tag}`\n"
            f"To reconnect: /rechat {tag}",
            parse_mode="MarkdownV2",
            reply_markup=make_main_menu(),
        )

        # ── Condition 1: partner who was left behind ─────────────────────────
        bot.send_message(
            partner_id,
            f"⚠️ Partner left the chat\n\n"
            f"Session TAG: `{tag}`\n"
            f"To reconnect, use the command below or click the button if you have Premium\\!",
            parse_mode="MarkdownV2",
            reply_markup=make_main_menu(),
        )
        # Show the Re-chat button to everyone — premium check happens on click
        bot.send_message(
            partner_id,
            "👇 Tap to reconnect instantly \\(Premium only\\):",
            parse_mode="MarkdownV2",
            reply_markup=_rechat_inline(tag),
        )

    elif _is_waiting(user_id):
        _remove_from_queues(user_id)
        bot.send_message(
            user_id,
            "❌ Removed from the waiting queue.\nTap *💬 Chat* whenever you're ready.",
            parse_mode="Markdown",
            reply_markup=make_main_menu(),
        )
    else:
        bot.send_message(
            user_id,
            "⚠️ You are not in an active chat.\nTap *💬 Chat* to start.",
            parse_mode="Markdown",
            reply_markup=make_main_menu(),
        )


# ---------------------------------------------------------------------------
# Chat-mode entry: show the picker
# ---------------------------------------------------------------------------


def show_chat_picker(user_id: int, chat_id: int) -> None:
    if user_stage.get(user_id) != "done":
        bot.send_message(
            chat_id,
            "⚠️ Please complete your profile first. Type /start to begin.",
            reply_markup=remove_keyboard(),
        )
        return

    if user_id in active_chats:
        bot.send_message(
            chat_id,
            "⚠️ You are already in a chat. Tap *⛔ Exit Chat* to leave first.",
            parse_mode="Markdown",
            reply_markup=make_chat_menu(),
        )
        return

    if _is_waiting(user_id):
        bot.send_message(
            chat_id,
            "⏳ Already searching… Please wait while we find you a match!",
            reply_markup=make_chat_menu(),
        )
        return

    remaining = _daily_remaining(user_id)
    tier_line = (
        "💎 *Premium* — unlimited chats"
        if user_id in premium_users
        else f"🆓 *Free* — {remaining} chat(s) left today"
    )
    # Step 1: immediately switch the reply keyboard to ⛔ Exit Chat
    bot.send_message(
        chat_id,
        f"💬 *Choose your chat mode:*\n\n{tier_line}",
        parse_mode="Markdown",
        reply_markup=make_chat_menu(),
    )
    # Step 2: send the inline picker (reply keyboard stays as ⛔ Exit Chat)
    bot.send_message(
        chat_id,
        "👇 Select an option:",
        reply_markup=make_chat_mode_inline(),
    )


# ---------------------------------------------------------------------------
# Random matching (free)
# ---------------------------------------------------------------------------


def _do_random_match(user_id: int, chat_id: int) -> None:
    if not _is_under_daily_limit(user_id):
        limit = _effective_daily_limit(user_id)
        link = _referral_link(user_id)
        bot.send_message(
            chat_id,
            f"⛔ You've used all *{limit} chats* for today!\n\n"
            "━━━━━━━━━━━━━━━\n"
            "🔗 *Get +5 Free Bonus Chats — Referral Challenge:*\n"
            f"Share your link with 3 friends to unlock:\n"
            f"✅ +{REFERRAL_BONUS_CHATS} bonus chats every day\n"
            f"✅ Gender filter (Find a Girl / Find a Guy)\n\n"
            f"{_referral_progress_text(user_id)}\n\n"
            f"👇 *Your referral link:*\n`{link}`\n\n"
            "Or upgrade to *Premium* for unlimited chats 👉 /premium",
            parse_mode="Markdown",
            reply_markup=make_main_menu(),
        )
        return

    available = [uid for uid in waiting_random if uid != user_id]
    if available:
        partner_id = available[0]
        waiting_random.remove(partner_id)
        pair_users(user_id, partner_id)
    else:
        waiting_random.append(user_id)
        bot.send_message(
            chat_id,
            "🔀 Searching for a random partner...\nHang tight, we'll connect you shortly!",
            reply_markup=make_chat_menu(),
        )


# ---------------------------------------------------------------------------
# Gender-specific matching (premium)
# ---------------------------------------------------------------------------


def _do_gender_match(user_id: int, chat_id: int, target_gender: str) -> None:
    """target_gender: 'girl' (user wants a girl) or 'boy' (user wants a boy)."""
    if user_id not in premium_users and user_id not in referral_unlocked:
        count = referral_counts.get(user_id, 0)
        link = _referral_link(user_id)
        bot.send_message(
            chat_id,
            "🔒 *Gender Filter Locked*\n\n"
            "This feature is available to *Premiu
