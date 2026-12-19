import asyncio
import functools
import os
import sys
import traceback
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
load_dotenv()

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ApplicationBuilder,
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from db_adaptor import (
    get_category_names,
    get_category_help,
    add_payment,
    get_total_stats,
    delete_last_payment,
    delete_payment,
    get_payment,
    update_payment_category,
    get_merchant_category,
    set_merchant_category,
    is_email_processed,
    mark_email_processed,
    get_last_processed_email_date,
)
from mail_worker import YandexMailClient, MailMessage, mail_configured
from parsers import parse_mail, sender_address, PARSERS, CURRENCY

ALLOWED_USER_IDS = [int(x) for x in os.environ["ALLOWED_USER_IDS"].split(",")]
TOKEN = os.environ["TELEGRAM_TOKEN"]

# Mail worker config
# Which user (index into ALLOWED_USER_IDS) categorises each bank's payments:
# K PLUS/Kasikornbank -> first user, Krungsri -> second user. Missing index
# (e.g. only one user configured) falls back to the first user.
BANK_NOTIFY_INDEX = {
    "kplus@kasikornbank.com": 0,
    "admin@krungsri.com": 1,
}
# Category new bank payments are logged under until the user changes it
# (merchants with a remembered category use that instead).
DEFAULT_MAIL_CATEGORY = os.environ.get("MAIL_DEFAULT_CATEGORY", "Shopping")
MAIL_POLL_INTERVAL = int(os.environ.get("MAIL_POLL_INTERVAL", "60"))
MAIL_START_DELAY = int(os.environ.get("MAIL_START_DELAY", "5"))
# Incremental polls rescan mail since (last processed email date - RESCAN_HOURS),
# to catch delayed/out-of-order deliveries. The first poll after each (re)start
# ignores this window and rescans the whole mailbox (see _full_scan_pending).
MAIL_RESCAN_HOURS = int(os.environ.get("MAIL_RESCAN_HOURS", "1"))

# Friendly bank labels keyed by sender address
BANK_NAMES = {
    "kplus@kasikornbank.com": "K PLUS",
    "admin@krungsri.com": "Krungsri",
}


class Stage:
    menu = "menu"
    category_chosen = "category_chosen"

    @classmethod
    def get(cls, user_data: dict[str, str]):
        if "stage" not in user_data:
            return None
        return user_data["stage"]

    @classmethod
    def set(cls, user_data: dict[str, str], stage: str | None):
        if stage is None:
            user_data.pop("stage", None)
            return
        user_data["stage"] = stage


def whitelist_user_deco(handler):
    @functools.wraps(handler)
    async def real_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if context._user_id not in ALLOWED_USER_IDS:
            return await update.message.reply_text("unauthorised")
        await handler(update, context)

    return real_handler


def split_by_3(l: list[str]) -> list[list[str]]:
    return [
        l[i * 3:(i + 1) * 3]
        for i in range((len(l) - 1) // 3 + 1)
    ]


def category_keyboard():
    categories = get_category_names()
    keyboard = split_by_3(categories)
    reply_markup = ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    return reply_markup


# /menu command
@whitelist_user_deco
async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    Stage.set(context.user_data, Stage.menu)

    await update.message.reply_text(
        "Choose category:",
        reply_markup=category_keyboard(),
    )


# /help command
@whitelist_user_deco
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    Stage.set(context.user_data, None)

    await update.message.reply_text(
        get_category_help(),
        reply_markup=category_keyboard(),
    )

# /total command
@whitelist_user_deco
async def total_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    Stage.set(context.user_data, None)
    await update.message.reply_text(
        get_total_stats(),
        reply_markup=category_keyboard(),
    )


# /undo command
@whitelist_user_deco
async def undo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    Stage.set(context.user_data, None)
    result = delete_last_payment()
    text = "No payments to undo."
    if result is not None:
        text = result
    await update.message.reply_text(text, reply_markup=category_keyboard())


# all text comes here
@whitelist_user_deco
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if Stage.get(context.user_data) in (Stage.menu, None):
        return await category_chosen(update, context)
    if Stage.get(context.user_data) == Stage.category_chosen:
        return await amount_entered(update, context)
    print("unknown step:", Stage.get(context.user_data), file=sys.stderr)
    return


# Handle category choice
async def category_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    category = update.message.text
    if category not in get_category_names():
        return await update.message.reply_text(
            f"Unknown category: {category}",
        )

    Stage.set(context.user_data, Stage.category_chosen)
    context.user_data["category"] = category
    await update.message.reply_text(
        f"Enter amount (and comment) for {category}:",
        reply_markup=ReplyKeyboardRemove(),
    )


# Handle amount
async def amount_entered(update: Update, context: ContextTypes.DEFAULT_TYPE):
    category = context.user_data["category"]
    Stage.set(context.user_data, Stage.menu)

    try:
        data = update.message.text.strip().split("\n")
        amount, comment = data[0], "\n".join(data[1:]) or None
        amount = int(amount)
        add_payment(category_name=category, amount=amount, comment=comment)
    except Exception:
        await update.message.reply_text(
            f"Error occurred:\n{traceback.format_exc()}",
            reply_markup=ReplyKeyboardRemove(),
        )
    else:
        await update.message.reply_text(
            f"Category: {category}\nAmount: {amount}\nComment: {comment}",
            reply_markup=category_keyboard(),
        )


# ---------------------------------------------------------------------------
# Mail worker: poll Yandex, parse bank emails, log payments via Telegram.
# ---------------------------------------------------------------------------

# The first poll after every process (re)start rescans the entire mailbox to
# guarantee mail->db consistency (the incremental window could miss anything
# delivered while the bot was down).
# Subsequent polls use the incremental window. Reset per-process.
_full_scan_pending = True


def _category_rows(payment_id: int) -> list[list[InlineKeyboardButton]]:
    """Category buttons, 3 per row; callback data references categories by index."""
    names = get_category_names()
    buttons = [
        InlineKeyboardButton(name, callback_data=f"pcat:{payment_id}:{i}")
        for i, name in enumerate(names)
    ]
    return split_by_3(buttons)


def _change_keyboard(payment_id: int) -> InlineKeyboardMarkup:
    """Pick-a-category keyboard plus an Undo row."""
    rows = _category_rows(payment_id)
    rows.append([InlineKeyboardButton("🗑 Undo", callback_data=f"pdel:{payment_id}")])
    return InlineKeyboardMarkup(rows)


def _notify_chat_id(sender: str) -> int:
    """Telegram chat that should categorise payments from this bank sender."""
    idx = BANK_NOTIFY_INDEX.get(sender, 0)
    if idx >= len(ALLOWED_USER_IDS):
        idx = 0
    return ALLOWED_USER_IDS[idx]


def _to_utc_naive(dt: datetime | None) -> datetime | None:
    """Normalise a (possibly tz-aware) datetime to naive UTC for storage/compare."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _fetch_since(since: datetime | None) -> list[MailMessage]:
    """IMAP fetch, run directly on the bot's single thread. since=None -> all.

    Blocks the event loop for the duration of the fetch (bounded by the IMAP
    socket timeout); Telegram updates queue up meanwhile and are handled after."""
    with YandexMailClient() as client:
        return client.fetch_since(since)


def _fetch_window_start() -> datetime | None:
    """Anchor the incremental fetch: last processed email date - RESCAN_HOURS.
    Returns None on the first run (empty DB) to fetch the entire inbox."""
    last = get_last_processed_email_date()
    if last is None:
        return None
    return last - timedelta(hours=MAIL_RESCAN_HOURS)


async def poll_mail_once(app: Application) -> None:
    """Handle new bank emails (oldest first).

    The first poll after a (re)start rescans the whole mailbox for mail->db
    consistency; later polls fetch only the incremental window. The dedup log
    (processed_email) keeps both idempotent."""
    global _full_scan_pending
    if _full_scan_pending:
        since = None  # full mailbox rescan on (re)start
        _full_scan_pending = False
    else:
        since = _fetch_window_start()
    mails = _fetch_since(since)
    for mail in mails:  # ascending IMAP order == chronological
        if sender_address(mail) not in PARSERS:
            continue  # only bank senders touch the dedup log
        message_id = mail.message_id or f"{mail.sender}|{mail.date}|{mail.subject}"
        if is_email_processed(message_id):
            continue
        parsed = parse_mail(mail)
        mark_email_processed(message_id, email_date=_to_utc_naive(mail.date))
        if parsed is None:
            continue
        await announce_payment(app, mail, parsed)


async def announce_payment(app: Application, mail: MailMessage, parsed) -> None:
    """Log the payment right away and let the user re-categorise it.

    Remembered merchant -> its category (with Change/Undo buttons).
    Unknown merchant -> DEFAULT_MAIL_CATEGORY, category picker shown at once."""
    sender = sender_address(mail)
    bank = BANK_NAMES.get(sender, sender)
    chat_id = _notify_chat_id(sender)

    remembered = get_merchant_category(parsed.merchant)
    category = remembered or DEFAULT_MAIL_CATEGORY
    payment_id = add_payment(category, parsed.amount, parsed.merchant)

    # Line 0 is the header; callbacks keep it when they edit the message.
    if remembered is not None:
        text = (
            f"✅ {bank}: {parsed.merchant}\n"
            f"{parsed.amount} {CURRENCY} → {category}\n"
            f"Auto-logged (remembered)"
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✏️ Change", callback_data=f"pchg:{payment_id}"),
            InlineKeyboardButton("🗑 Undo", callback_data=f"pdel:{payment_id}"),
        ]])
    else:
        text = (
            f"💳 {bank}: {parsed.merchant}\n"
            f"{parsed.amount} {CURRENCY} → {category}\n"
            f"Logged as {category}. Change category?"
        )
        keyboard = _change_keyboard(payment_id)

    await app.bot.send_message(chat_id, text, reply_markup=keyboard)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Buttons under mail payment messages.

    State lives in the DB (callback data carries the payment id), so buttons
    keep working across bot restarts. Data: pcat:<id>:<cat idx>, prem:<id>:<0|1>,
    pchg:<id>, pdel:<id>."""
    query = update.callback_query
    await query.answer()
    if context._user_id not in ALLOWED_USER_IDS:
        return

    action, *args = query.data.split(":")
    if action not in ("pcat", "prem", "pchg", "pdel"):
        # Buttons from older bot versions (in-memory tokens).
        await query.edit_message_text("This button is outdated.")
        return

    lines = (query.message.text or "").splitlines()
    header = lines[0] if lines else ""
    payment = get_payment(int(args[0]))
    if payment is None:
        await query.edit_message_text(f"{header}\nPayment no longer exists.")
        return
    payment_id, merchant, amount = payment.id, payment.comment, payment.sum

    if action == "pcat":
        category = get_category_names()[int(args[1])]
        update_payment_category(payment_id, category)
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⭐ Always", callback_data=f"prem:{payment_id}:1"),
            InlineKeyboardButton("Just once", callback_data=f"prem:{payment_id}:0"),
        ]])
        await query.edit_message_text(
            f"{header}\n{amount} {CURRENCY} → {category}\n\n"
            f"Remember {merchant} as {category}?",
            reply_markup=keyboard,
        )

    elif action == "prem":
        category = payment.category_name
        if args[1] == "1" and merchant:
            set_merchant_category(merchant, category)
            note = f"⭐ Will auto-log to {category} next time."
        else:
            note = "OK, just this once."
        await query.edit_message_text(
            f"{header}\n{amount} {CURRENCY} → {category}\n{note}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✏️ Change", callback_data=f"pchg:{payment_id}"),
            ]]),
        )

    elif action == "pchg":
        await query.edit_message_text(
            f"{header}\n{amount} {CURRENCY} → {payment.category_name}\n"
            f"Choose new category:",
            reply_markup=_change_keyboard(payment_id),
        )

    elif action == "pdel":
        delete_payment(payment_id)
        await query.edit_message_text(f"🗑 Undone: {header}\n{amount} {CURRENCY}")


async def mail_loop(app: Application) -> None:
    await asyncio.sleep(MAIL_START_DELAY)
    while True:
        try:
            await poll_mail_once(app)
        except Exception:
            print("mail_loop error:\n" + traceback.format_exc(), file=sys.stderr)
        await asyncio.sleep(MAIL_POLL_INTERVAL)


async def post_init(app: Application) -> None:
    if mail_configured():
        if DEFAULT_MAIL_CATEGORY not in get_category_names():
            print(f"WARNING: MAIL_DEFAULT_CATEGORY {DEFAULT_MAIL_CATEGORY!r} is not a known category.",
                  file=sys.stderr)
        app.create_task(mail_loop(app))
        print("Mail worker started.", file=sys.stderr)
    else:
        print("YANDEX_EMAIL/YANDEX_APP_PASSWORD not set; mail worker disabled.", file=sys.stderr)


def main():
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("total", total_cmd))
    app.add_handler(CommandHandler("undo", undo_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.run_polling()


if __name__ == "__main__":
    main()
