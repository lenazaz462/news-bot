import html
import math
import os
import re
import sqlite3
import ssl
import threading
from contextlib import closing
from datetime import datetime
from urllib.parse import unquote, urlparse
import telebot
from telebot import types

try:
    import pg8000.dbapi
except ImportError:
    pg8000 = None

# ================= الإعدادات الأساسية =================
BOT_TOKEN = (
    os.environ.get("FASTICHANCY_BOT_TOKEN", "").strip()
    or os.environ.get("STUDY_BOT_TOKEN", "").strip()
)
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1706002329"))

raw_db_url = os.environ.get("DATABASE_URL", "").strip()
if raw_db_url.startswith("psql "):
    raw_db_url = raw_db_url[5:].strip()
DATABASE_URL = raw_db_url.strip("'\"")

# إعدادات الربط مع Fastichancy (للتفعيل الأوتوماتيكي لاحقاً)
API_ENABLED = os.environ.get("API_ENABLED", "false").lower() == "true"
FASTICHANCY_BASE_URL = os.environ.get("FASTICHANCY_BASE_URL", "https://example.com/api").strip()
FASTICHANCY_API_KEY = os.environ.get("FASTICHANCY_API_KEY", "").strip()

# ================= إعدادات الدفع الخاصة بك =================
SHAM_CASH_CODE = "60874600"
TRON_WALLET = "TAyt9AqftJkUtUG814C6P82ZmZWmT9tC1D"

PAYMENT_INFO = (
    "💳 <b>طرق التعبئة المتاحة (اضغط للنسخ):</b>\n"
    f"• <b>شام كاش (Sham Cash):</b>\n<code>{SHAM_CASH_CODE}</code>\n"
    f"• <b>محفظة USDT (شبكة TRC-20 فقط):</b>\n<code>{TRON_WALLET}</code>\n"
)

if not BOT_TOKEN:
    raise ValueError("يرجى إضافة STUDY_BOT_TOKEN أو FASTICHANCY_BOT_TOKEN في متغيرات البيئة.")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", num_threads=8)


# ================= قالب الربط مع Fastichancy =================
class FastichancyAPI:
    def __init__(self, base_url: str, api_key: str, enabled: bool = False):
        self.base_url = base_url
        self.api_key = api_key
        self.enabled = enabled

    def create_account(self, game_username: str) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يرجى إضافة كود الـ API الرسمي لإنشاء الحساب هنا.")

    def deposit(self, game_username: str, amount: float) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يرجى إضافة كود الـ API الرسمي لتعبئة الرصيد هنا.")

    def withdraw(self, game_username: str, amount: float) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يرجى إضافة كود الـ API الرسمي لسحب الرصيد هنا.")


api_client = FastichancyAPI(FASTICHANCY_BASE_URL, FASTICHANCY_API_KEY, API_ENABLED)


# ================= قاعدة البيانات (Neon PostgreSQL أو SQLite) =================
SQLITE_PATH = "fastichancy_bot.db"
db_lock = threading.Lock()
USE_POSTGRES = False
DB_STATUS_MSG = "SQLite (محلية)"


def get_pg_conn():
    u = urlparse(DATABASE_URL)
    ssl_ctx = ssl.create_default_context()
    return pg8000.dbapi.connect(
        user=unquote(u.username or ""),
        password=unquote(u.password or ""),
        host=u.hostname,
        port=u.port or 5432,
        database=u.path.lstrip("/"),
        ssl_context=ssl_ctx,
        timeout=15,
    )


def init_db():
    global USE_POSTGRES, DB_STATUS_MSG
    if DATABASE_URL and pg8000 is not None:
        try:
            conn = get_pg_conn()
            try:
                cur = conn.cursor()
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_users (
                        user_id BIGINT PRIMARY KEY,
                        username TEXT,
                        full_name TEXT,
                        game_username TEXT,
                        game_status TEXT NOT NULL DEFAULT 'none',
                        balance DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                        created_at TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_transactions (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        tx_type TEXT NOT NULL,
                        amount DOUBLE PRECISION NOT NULL,
                        details TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT
                    )
                """)
                conn.commit()
            finally:
                conn.close()
            USE_POSTGRES = True
            DB_STATUS_MSG = "PostgreSQL السحابية الدائمة (Neon) ✅"
            print("Connected to Neon PostgreSQL successfully!", flush=True)
            return
        except Exception as e:
            print(f"PostgreSQL connection error: {e}", flush=True)
            DB_STATUS_MSG = f"SQLite (فشل الاتصال بالسحابة: {str(e)[:80]})"

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        full_name TEXT,
                        game_username TEXT,
                        game_status TEXT NOT NULL DEFAULT 'none',
                        balance REAL NOT NULL DEFAULT 0.0,
                        created_at TEXT
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_transactions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        tx_type TEXT NOT NULL,
                        amount REAL NOT NULL,
                        details TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT
                    )
                """)


def _row_to_user(row):
    if not row:
        return None
    return {
        "user_id": int(row[0]),
        "username": row[1] or "",
        "full_name": row[2] or "مستخدم",
        "game_username": row[3],
        "game_status": row[4] or "none",
        "balance": float(row[5] or 0.0),
        "created_at": row[6] or "",
    }


def ensure_user(tg_user):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    full_name = f"{tg_user.first_name or ''} {tg_user.last_name or ''}".strip() or "مستخدم"
    username = tg_user.username or "بدون معرف"

    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO fc_users (user_id, username, full_name, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET username = EXCLUDED.username, full_name = EXCLUDED.full_name
                """,
                (tg_user.id, username, full_name, now),
            )
            conn.commit()
        finally:
            conn.close()
        return

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            with conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO fc_users (user_id, username, full_name, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (tg_user.id, username, full_name, now),
                )
                conn.execute(
                    "UPDATE fc_users SET username = ?, full_name = ? WHERE user_id = ?",
                    (username, full_name, tg_user.id),
                )


def get_user(user_id: int):
    sql = "SELECT user_id, username, full_name, game_username, game_status, balance, created_at FROM fc_users WHERE user_id = "
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(sql + "%s", (user_id,))
            return _row_to_user(cur.fetchone())
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            return _row_to_user(conn.execute(sql + "?", (user_id,)).fetchone())


def reserve_game_username(user_id: int, desired: str, status: str) -> str:
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT user_id FROM fc_users WHERE LOWER(game_username) = LOWER(%s) AND user_id != %s",
                (desired, user_id),
            )
            if cur.fetchone() is not None:
                return "taken"
            cur.execute(
                "UPDATE fc_users SET game_username = %s, game_status = %s WHERE user_id = %s",
                (desired, status, user_id),
            )
            conn.commit()
            return "ok"
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            exists = conn.execute(
                "SELECT user_id FROM fc_users WHERE LOWER(game_username) = LOWER(?) AND user_id != ?",
                (desired, user_id),
            ).fetchone()
            if exists is not None:
                return "taken"
            with conn:
                conn.execute(
                    "UPDATE fc_users SET game_username = ?, game_status = ? WHERE user_id = ?",
                    (desired, status, user_id),
                )
            return "ok"


def create_deposit_tx(user_id: int, amount: float, details: str) -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO fc_transactions (user_id, tx_type, amount, details, status, created_at)
                VALUES (%s, 'deposit', %s, %s, 'pending', %s) RETURNING id
                """,
                (user_id, amount, details, now),
            )
            tx_id = int(cur.fetchone()[0])
            conn.commit()
            return tx_id
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO fc_transactions (user_id, tx_type, amount, details, status, created_at)
                    VALUES (?, 'deposit', ?, ?, 'pending', ?)
                    """,
                    (user_id, amount, details, now),
                )
                return int(cur.lastrowid)


def create_withdraw_tx(user_id: int, amount: float, details: str):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_users SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (amount, user_id, amount),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            cur.execute(
                """
                INSERT INTO fc_transactions (user_id, tx_type, amount, details, status, created_at)
                VALUES (%s, 'withdraw', %s, %s, 'pending', %s) RETURNING id
                """,
                (user_id, amount, details, now),
            )
            tx_id = int(cur.fetchone()[0])
            conn.commit()
            return tx_id
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            with conn:
                cur = conn.execute(
                    "UPDATE fc_users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
                    (amount, user_id, amount),
                )
                if cur.rowcount == 0:
                    return None
                tx_cur = conn.execute(
                    """
                    INSERT INTO fc_transactions (user_id, tx_type, amount, details, status, created_at)
                    VALUES (?, 'withdraw', ?, ?, 'pending', ?)
                    """,
                    (user_id, amount, details, now),
                )
                return int(tx_cur.lastrowid)


def get_user_history(user_id: int, limit: int = 10):
    sql = "SELECT id, user_id, tx_type, amount, details, status, created_at FROM fc_transactions WHERE user_id = "
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(sql + "%s ORDER BY id DESC LIMIT %s", (user_id, limit))
            rows = cur.fetchall()
        finally:
            conn.close()
    else:
        with db_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                rows = conn.execute(sql + "? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()

    return [
        {
            "id": int(r[0]),
            "user_id": int(r[1]),
            "tx_type": r[2],
            "amount": float(r[3]),
            "details": r[4] or "",
            "status": r[5],
            "created_at": r[6] or "",
        }
        for r in rows
    ]


def decide_game_account(target_id: int, approve: bool):
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT game_username, game_status FROM fc_users WHERE user_id = %s", (target_id,))
            row = cur.fetchone()
            if not row or row[1] != "pending":
                return False, None
            game_name = row[0]
            if approve:
                cur.execute(
                    "UPDATE fc_users SET game_status = 'active' WHERE user_id = %s AND game_status = 'pending'",
                    (target_id,),
                )
            else:
                cur.execute(
                    "UPDATE fc_users SET game_username = NULL, game_status = 'none' WHERE user_id = %s AND game_status = 'pending'",
                    (target_id,),
                )
            if cur.rowcount == 0:
                conn.rollback()
                return False, None
            conn.commit()
            return True, game_name
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            row = conn.execute(
                "SELECT game_username, game_status FROM fc_users WHERE user_id = ?",
                (target_id,),
            ).fetchone()
            if not row or row[1] != "pending":
                return False, None
            game_name = row[0]
            with conn:
                if approve:
                    cur = conn.execute(
                        "UPDATE fc_users SET game_status = 'active' WHERE user_id = ? AND game_status = 'pending'",
                        (target_id,),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE fc_users SET game_username = NULL, game_status = 'none' WHERE user_id = ? AND game_status = 'pending'",
                        (target_id,),
                    )
                if cur.rowcount == 0:
                    return False, None
            return True, game_name


def decide_transaction(tx_id: int, approve: bool):
    new_status = "approved" if approve else "rejected"
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, user_id, tx_type, amount, details, status FROM fc_transactions WHERE id = %s",
                (tx_id,),
            )
            row = cur.fetchone()
            if not row or row[5] != "pending":
                return None
            tx = {
                "id": int(row[0]),
                "user_id": int(row[1]),
                "tx_type": row[2],
                "amount": float(row[3]),
                "details": row[4] or "",
            }
            cur.execute(
                "UPDATE fc_transactions SET status = %s WHERE id = %s AND status = 'pending'",
                (new_status, tx_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            if tx["tx_type"] == "deposit" and approve:
                cur.execute("UPDATE fc_users SET balance = balance + %s WHERE user_id = %s", (tx["amount"], tx["user_id"]))
            elif tx["tx_type"] == "withdraw" and not approve:
                cur.execute("UPDATE fc_users SET balance = balance + %s WHERE user_id = %s", (tx["amount"], tx["user_id"]))
            conn.commit()
            return tx
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            row = conn.execute(
                "SELECT id, user_id, tx_type, amount, details, status FROM fc_transactions WHERE id = ?",
                (tx_id,),
            ).fetchone()
            if not row or row[5] != "pending":
                return None
            tx = {
                "id": int(row[0]),
                "user_id": int(row[1]),
                "tx_type": row[2],
                "amount": float(row[3]),
                "details": row[4] or "",
            }
            with conn:
                cur = conn.execute(
                    "UPDATE fc_transactions SET status = ? WHERE id = ? AND status = 'pending'",
                    (new_status, tx_id),
                )
                if cur.rowcount == 0:
                    return None
                if tx["tx_type"] == "deposit" and approve:
                    conn.execute("UPDATE fc_users SET balance = balance + ? WHERE user_id = ?", (tx["amount"], tx["user_id"]))
                elif tx["tx_type"] == "withdraw" and not approve:
                    conn.execute("UPDATE fc_users SET balance = balance + ? WHERE user_id = ?", (tx["amount"], tx["user_id"]))
            return tx


def add_balance_admin(target_id: int, amount: float):
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_users SET balance = GREATEST(0, balance + %s) WHERE user_id = %s RETURNING balance",
                (amount, target_id),
            )
            row = cur.fetchone()
            conn.commit()
            return float(row[0]) if row else None
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            with conn:
                cur = conn.execute(
                    "UPDATE fc_users SET balance = MAX(0, balance + ?) WHERE user_id = ?",
                    (amount, target_id),
                )
                if cur.rowcount == 0:
                    return None
                row = conn.execute("SELECT balance FROM fc_users WHERE user_id = ?", (target_id,)).fetchone()
                return float(row[0]) if row else None


def get_admin_stats():
    q_users = """
        SELECT
            COUNT(*),
            COALESCE(SUM(CASE WHEN game_status = 'active' THEN 1 ELSE 0 END), 0),
            COALESCE(SUM(balance), 0)
        FROM fc_users
    """
    q_tx = "SELECT COUNT(*) FROM fc_transactions WHERE status = 'pending'"
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(q_users)
            u = cur.fetchone()
            cur.execute(q_tx)
            t = cur.fetchone()
            return int(u[0]), int(u[1]), float(u[2]), int(t[0])
        finally:
            conn.close()

    with db_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            u = conn.execute(q_users).fetchone()
            t = conn.execute(q_tx).fetchone()
            return int(u[0]), int(u[1]), float(u[2]), int(t[0])


init_db()


# ================= واجهات الأزرار والتنسيق =================
def main_menu_markup():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("👤 حسابي ورصيدي", callback_data="menu_profile"),
        types.InlineKeyboardButton("🎮 حساب Fastichancy", callback_data="menu_game"),
    )
    markup.add(
        types.InlineKeyboardButton("➕ تعبئة رصيد", callback_data="menu_deposit"),
        types.InlineKeyboardButton("➖ سحب رصيد", callback_data="menu_withdraw"),
    )
    markup.add(
        types.InlineKeyboardButton("📜 سجل العمليات", callback_data="menu_history"),
        types.InlineKeyboardButton("ℹ️ المساعدة", callback_data="menu_help"),
    )
    return markup


def back_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔙 القائمة الرئيسية", callback_data="menu_main"))
    return markup


def cancel_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ إلغاء العملية", callback_data="cancel_action"))
    return markup


def safe_edit(chat_id, message_id, text, reply_markup=None):
    try:
        bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
        )
    except telebot.apihelper.ApiTelegramException as e:
        if "message is not modified" not in str(e).lower():
            raise


def welcome_text(user_row):
    name = html.escape(user_row["full_name"])
    bal = f"{user_row['balance']:,.2f}"
    game_acc = (
        f"<code>{html.escape(user_row['game_username'])}</code>"
        if user_row["game_username"]
        else "غير مربوط"
    )
    return (
        f"✨ <b>أهلاً بك {name} في بوت Fastichancy</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>رصيدك الحالي:</b> <code>{bal}</code>\n"
        f"🎮 <b>حساب اللعبة:</b> {game_acc}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"اختر الخدمة المطلوبة من القائمة أدناه:"
    )


# ================= أوامر البوت والأدمن =================
@bot.message_handler(commands=["start", "cancel"])
def send_welcome(message):
    bot.clear_step_handler_by_chat_id(message.chat.id)
    ensure_user(message.from_user)
    user = get_user(message.from_user.id)
    bot.send_message(message.chat.id, welcome_text(user), reply_markup=main_menu_markup())


@bot.message_handler(commands=["admin"])
def handle_admin_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    total_users, active_games, total_bal, pending_tx = get_admin_stats()
    bot.send_message(
        message.chat.id,
        f"👑 <b>لوحة تحكم الأدمن — Fastichancy</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🗄 <b>قاعدة البيانات:</b> {html.escape(DB_STATUS_MSG)}\n"
        f"👥 <b>إجمالي المستخدمين:</b> <code>{total_users}</code>\n"
        f"🎮 <b>حسابات اللعبة المفعلة:</b> <code>{active_games}</code>\n"
        f"💰 <b>مجموع الأرصدة:</b> <code>{total_bal:,.2f}</code>\n"
        f"⏳ <b>طلبات بانتظار المراجعة:</b> <code>{pending_tx}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>أوامر سريعة:</b>\n"
        f"• <code>/add الآيدي المبلغ</code> (لتعديل رصيد مستخدم)\n"
        f"• <code>/user الآيدي</code> (لمعلومات مستخدم)",
    )


@bot.message_handler(commands=["add"])
def handle_admin_add(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 3:
        bot.reply_to(message, "⚠️ الصيغة: <code>/add 123456789 500</code>")
        return
    try:
        target_id = int(parts[1])
        amount = float(parts[2])
        if not math.isfinite(amount) or amount == 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "⚠️ أدخل آيدي ومبلغاً صحيحين.")
        return

    new_bal = add_balance_admin(target_id, amount)
    if new_bal is None:
        bot.reply_to(message, "❌ هذا المستخدم غير مسجل بالبوت بعد (يجب أن يضغط /start أولاً).")
        return
    bot.reply_to(message, f"✅ تم تعديل رصيد <code>{target_id}</code> ({amount:+,.2f}). الرصيد الجديد: <code>{new_bal:,.2f}</code>.")
    if amount > 0:
        try:
            bot.send_message(
                target_id,
                f"🎁 تمت إضافة <code>{amount:,.2f}</code> لرصيدك من الإدارة!\n💰 رصيدك الحالي: <code>{new_bal:,.2f}</code>.",
            )
        except Exception:
            pass


@bot.message_handler(commands=["user"])
def handle_admin_user(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        bot.reply_to(message, "⚠️ الصيغة: <code>/user 123456789</code>")
        return
    try:
        target_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ آيدي غير صحيح.")
        return
    u = get_user(target_id)
    if not u:
        bot.reply_to(message, "❌ المستخدم غير موجود.")
        return
    bot.reply_to(
        message,
        f"👤 <b>معلومات المستخدم</b>\n"
        f"▫️ ID: <code>{u['user_id']}</code>\n"
        f"▫️ الاسم: {html.escape(u['full_name'])}\n"
        f"▫️ الرصيد: <code>{u['balance']:,.2f}</code>\n"
        f"▫️ حساب اللعبة: <code>{html.escape(u['game_username'] or '—')}</code> ({u['game_status']})",
    )


# ================= معالجة الأزرار =================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    ensure_user(call.from_user)
    data = call.data
    user_id = call.from_user.id

    if data.startswith("menu_") or data == "cancel_action":
        bot.clear_step_handler_by_chat_id(call.message.chat.id)

    if data == "menu_main" or data == "cancel_action":
        user = get_user(user_id)
        safe_edit(call.message.chat.id, call.message.message_id, welcome_text(user), main_menu_markup())
        bot.answer_callback_query(call.id)

    elif data == "menu_profile":
        user = get_user(user_id)
        status_map = {"none": "⚪ غير منشأ", "pending": "⏳ قيد التفعيل", "active": "✅ مفعل"}
        game_name = f"<code>{html.escape(user['game_username'])}</code>" if user["game_username"] else "—"
        text = (
            f"👤 <b>بطاقة حسابك الشخصية</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"▫️ <b>الاسم:</b> {html.escape(user['full_name'])}\n"
            f"▫️ <b>رقم الحساب (ID):</b> <code>{user['user_id']}</code>\n"
            f"▫️ <b>الرصيد المتاح:</b> <code>{user['balance']:,.2f}</code>\n"
            f"▫️ <b>حساب Fastichancy:</b> {game_name}\n"
            f"▫️ <b>حالة حساب اللعبة:</b> {status_map.get(user['game_status'], '—')}\n"
            f"▫️ <b>تاريخ الانضمام:</b> <code>{user['created_at']}</code>"
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
        bot.answer_callback_query(call.id)

    elif data == "menu_game":
        user = get_user(user_id)
        if user["game_status"] == "active":
            text = (
                f"🎮 <b>حساب Fastichancy الخاص بك</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"▫️ <b>اسم المستخدم:</b> <code>{html.escape(user['game_username'])}</code>\n"
                f"▫️ <b>الحالة:</b> ✅ مفعل وجاهز للاستخدام."
            )
            safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
            bot.answer_callback_query(call.id)
        elif user["game_status"] == "pending":
            text = (
                f"🎮 <b>حساب Fastichancy الخاص بك</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"▫️ <b>الاسم المطلوب:</b> <code>{html.escape(user['game_username'])}</code>\n"
                f"▫️ <b>الحالة:</b> ⏳ طلبك قيد المراجعة والتفعيل من الإدارة."
            )
            safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
            bot.answer_callback_query(call.id)
        else:
            text = (
                f"🎮 <b>إنشاء حساب Fastichancy جديد</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"أرسل الآن <b>اسم المستخدم</b> الذي ترغب به لحساب اللعبة.\n"
                f"📌 الشروط: أحرف إنجليزية وأرقام أو (<code>_</code>) فقط، من 4 إلى 20 خانة."
            )
            safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
            bot.register_next_step_handler(call.message, process_game_username)
            bot.answer_callback_query(call.id)

    elif data == "menu_deposit":
        text = (
            f"➕ <b>طلب تعبئة رصيد</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{PAYMENT_INFO}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 حوّل المبلغ ثم أرسل الآن <b>قيمة المبلغ</b> الذي حولته (أرقام فقط):"
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
        bot.register_next_step_handler(call.message, process_deposit_amount)
        bot.answer_callback_query(call.id)

    elif data == "menu_withdraw":
        user = get_user(user_id)
        if user["balance"] <= 0:
            bot.answer_callback_query(call.id, "⚠️ رصيدك الحالي 0، لا يمكنك تقديم طلب سحب.", show_alert=True)
            return
        text = (
            f"➖ <b>طلب سحب رصيد</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 رصيدك القابل للسحب: <code>{user['balance']:,.2f}</code>\n\n"
            f"💵 أرسل الآن <b>المبلغ</b> المطلوب سحبه (أرقام فقط):"
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
        bot.register_next_step_handler(call.message, process_withdraw_amount)
        bot.answer_callback_query(call.id)

    elif data == "menu_history":
        rows = get_user_history(user_id, limit=10)
        if not rows:
            text = "📜 <b>سجل العمليات</b>\n━━━━━━━━━━━━━━━━━━━━\nلا توجد عمليات مسجلة حتى الآن."
        else:
            lines = ["📜 <b>آخر 10 عمليات لك</b>", "━━━━━━━━━━━━━━━━━━━━"]
            st_icons = {"pending": "⏳ قيد المراجعة", "approved": "✅ مقبول", "rejected": "❌ مرفوض"}
            for r in rows:
                t_label = "➕ تعبئة" if r["tx_type"] == "deposit" else "➖ سحب"
                lines.append(
                    f"#{r['id']} | {t_label} | <code>{r['amount']:,.2f}</code> | {st_icons.get(r['status'], r['status'])}\n"
                    f"   🕒 <code>{r['created_at']}</code>"
                )
            text = "\n".join(lines)
        safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
        bot.answer_callback_query(call.id)

    elif data == "menu_help":
        text = (
            "ℹ️ <b>مساعدة وتعليمات البوت</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ أنشئ حسابك على اللعبة من زر <b>حساب Fastichancy</b>.\n"
            "2️⃣ لتعبئة الرصيد، حوّل عبر شام كاش أو USDT ثم أرسل المبلغ وصورة الإيصال أو رقم العملية من زر <b>تعبئة رصيد</b>.\n"
            "3️⃣ عند السحب يتم حجز المبلغ تلقائياً لحين تأكيد التحويل من الإدارة، وفي حال الرفض يعود الرصيد فوراً لحسابك."
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
        bot.answer_callback_query(call.id)

    elif data.startswith("acc_approve_") or data.startswith("acc_reject_"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "⛔ هذا الإجراء خاص بالأدمن فقط.", show_alert=True)
            return
        target_id = int(data.split("_")[-1])
        handle_admin_game_decision(call, target_id, data.startswith("acc_approve_"))

    elif data.startswith("tx_approve_") or data.startswith("tx_reject_"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "⛔ هذا الإجراء خاص بالأدمن فقط.", show_alert=True)
            return
        tx_id = int(data.split("_")[-1])
        handle_admin_tx_decision(call, tx_id, data.startswith("tx_approve_"))


# ================= خطوات الإدخال =================
def process_game_username(message):
    if not message.text:
        msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال اسم المستخدم كنص.", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_game_username)
        return
    txt = message.text.strip()
    if txt in ("/start", "/cancel"):
        send_welcome(message)
        return
    if not re.match(r"^[A-Za-z0-9_]{4,20}$", txt):
        msg = bot.send_message(
            message.chat.id,
            "⚠️ الاسم غير صالح. استخدم أحرفاً إنجليزية وأرقاماً أو <code>_</code> فقط (من 4 إلى 20 خانة):",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_game_username)
        return

    status = "pending"
    if API_ENABLED:
        res = api_client.create_account(txt)
        status = "active" if res.get("ok") else "pending"

    result = reserve_game_username(message.from_user.id, txt, status)
    if result == "taken":
        msg = bot.send_message(
            message.chat.id,
            "⚠️ هذا الاسم محجوز مسبقاً. اختر اسماً آخر:",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_game_username)
        return

    if status == "active":
        bot.send_message(
            message.chat.id,
            f"✅ تم إنشاء وتفعيل حسابك بنجاح: <code>{html.escape(txt)}</code>",
            reply_markup=back_markup(),
        )
    else:
        bot.send_message(
            message.chat.id,
            f"⏳ تم استلام طلب إنشاء الحساب <code>{html.escape(txt)}</code> وإرساله للإدارة للتفعيل.",
            reply_markup=back_markup(),
        )
        admin_kb = types.InlineKeyboardMarkup()
        admin_kb.add(
            types.InlineKeyboardButton("✅ تأكيد التفعيل", callback_data=f"acc_approve_{message.from_user.id}"),
            types.InlineKeyboardButton("❌ رفض", callback_data=f"acc_reject_{message.from_user.id}"),
        )
        bot.send_message(
            ADMIN_ID,
            f"🎮 <b>طلب إنشاء حساب Fastichancy جديد</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
            f"🏷 الاسم المطلوب: <code>{html.escape(txt)}</code>",
            reply_markup=admin_kb,
        )


def process_deposit_amount(message):
    if not message.text:
        msg = bot.send_message(message.chat.id, "⚠️ يرجى إدخال رقم صحيح للمبلغ.", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_deposit_amount)
        return
    txt = message.text.strip()
    if txt in ("/start", "/cancel"):
        send_welcome(message)
        return
    try:
        amount = float(txt)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        msg = bot.send_message(message.chat.id, "⚠️ المبلغ غير صحيح. أدخل رقماً أكبر من 0:", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_deposit_amount)
        return

    msg = bot.send_message(
        message.chat.id,
        f"📝 المبلغ المختار: <code>{amount:,.2f}</code>\n"
        f"📸 أرسل الآن <b>صورة الإيصال (Screenshot)</b> أو <b>رقم عملية التحويل</b>:",
        reply_markup=cancel_markup(),
    )
    bot.register_next_step_handler(msg, process_deposit_details, amount)


def process_deposit_details(message, amount):
    if message.text and message.text.strip() in ("/start", "/cancel"):
        send_welcome(message)
        return

    photo_id = message.photo[-1].file_id if message.photo else None
    if photo_id:
        details_text = (message.caption or "إيصال مصوّر").strip()[:400]
    elif message.text and message.text.strip():
        details_text = message.text.strip()[:400]
    else:
        msg = bot.send_message(
            message.chat.id,
            "⚠️ يرجى إرسال <b>صورة الإيصال (Screenshot)</b> أو <b>رقم العملية</b> كنص.",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_deposit_details, amount)
        return

    tx_id = create_deposit_tx(message.from_user.id, amount, details_text)
    bot.send_message(
        message.chat.id,
        f"✅ <b>تم إرسال طلب التعبئة رقم #{tx_id}</b>\n"
        f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
        f"⏳ سيتم إضافة الرصيد فور تأكيد الإدارة.",
        reply_markup=back_markup(),
    )
    admin_kb = types.InlineKeyboardMarkup()
    admin_kb.add(
        types.InlineKeyboardButton("✅ قبول وإضافة الرصيد", callback_data=f"tx_approve_{tx_id}"),
        types.InlineKeyboardButton("❌ رفض", callback_data=f"tx_reject_{tx_id}"),
    )
    admin_caption = (
        f"➕ <b>طلب تعبئة رصيد جديد #{tx_id}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
        f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
        f"🧾 التفاصيل: <code>{html.escape(details_text)}</code>"
    )
    if photo_id:
        bot.send_photo(ADMIN_ID, photo_id, caption=admin_caption, reply_markup=admin_kb)
    else:
        bot.send_message(ADMIN_ID, admin_caption, reply_markup=admin_kb)


def process_withdraw_amount(message):
    if not message.text:
        msg = bot.send_message(message.chat.id, "⚠️ يرجى إدخال رقم صحيح للمبلغ.", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_withdraw_amount)
        return
    txt = message.text.strip()
    if txt in ("/start", "/cancel"):
        send_welcome(message)
        return
    try:
        amount = float(txt)
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError
    except ValueError:
        msg = bot.send_message(message.chat.id, "⚠️ المبلغ غير صحيح. أدخل رقماً أكبر من 0:", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_withdraw_amount)
        return

    user = get_user(message.from_user.id)
    if amount > user["balance"]:
        msg = bot.send_message(
            message.chat.id,
            f"⚠️ المبلغ المطلوب أكبر من رصيدك المتاح (<code>{user['balance']:,.2f}</code>). أدخل مبلغاً صحيحاً:",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_withdraw_amount)
        return

    msg = bot.send_message(
        message.chat.id,
        f"📝 مبلغ السحب: <code>{amount:,.2f}</code>\n"
        f"أرسل الآن <b>رقم محفظة شام كاش / عنوان USDT TRC-20</b> للاستلام:",
        reply_markup=cancel_markup(),
    )
    bot.register_next_step_handler(msg, process_withdraw_details, amount)


def process_withdraw_details(message, amount):
    if not message.text:
        msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال بيانات الاستلام كنص.", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_withdraw_details, amount)
        return
    txt = message.text.strip()
    if txt in ("/start", "/cancel"):
        send_welcome(message)
        return

    tx_id = create_withdraw_tx(message.from_user.id, amount, txt)
    if tx_id is None:
        bot.send_message(message.chat.id, "⚠️ رصيدك غير كافٍ لإتمام العملية.", reply_markup=back_markup())
        return

    bot.send_message(
        message.chat.id,
        f"✅ <b>تم تقديم طلب السحب رقم #{tx_id}</b>\n"
        f"💵 المبلغ المحجوز: <code>{amount:,.2f}</code>\n"
        f"⏳ سيتم التحويل ومراجعتك قريباً.",
        reply_markup=back_markup(),
    )
    admin_kb = types.InlineKeyboardMarkup()
    admin_kb.add(
        types.InlineKeyboardButton("✅ تم التحويل (موافقة)", callback_data=f"tx_approve_{tx_id}"),
        types.InlineKeyboardButton("❌ رفض وإرجاع الرصيد", callback_data=f"tx_reject_{tx_id}"),
    )
    bot.send_message(
        ADMIN_ID,
        f"➖ <b>طلب سحب رصيد جديد #{tx_id}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
        f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
        f"📲 الاستلام على: <code>{html.escape(txt)}</code>",
        reply_markup=admin_kb,
    )


# ================= معالجة قرارات الأدمن =================
def handle_admin_game_decision(call, target_id: int, approve: bool):
    ok, game_name = decide_game_account(target_id, approve)
    if not ok:
        bot.answer_callback_query(call.id, "تمت معالجة هذا الطلب مسبقاً.", show_alert=True)
        return

    base_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")
    if approve:
        safe_edit(call.message.chat.id, call.message.message_id, base_html + "\n\n✅ <b>تم تفعيل الحساب</b>")
        try:
            bot.send_message(target_id, f"🎉 مبروك! تم تفعيل حسابك في Fastichancy: <code>{html.escape(game_name or '')}</code>")
        except Exception:
            pass
    else:
        safe_edit(call.message.chat.id, call.message.message_id, base_html + "\n\n❌ <b>تم رفض الحساب</b>")
        try:
            bot.send_message(target_id, "❌ عذراً، تم رفض طلب إنشاء الحساب من الإدارة. يمكنك اختيار اسم آخر من القائمة.")
        except Exception:
            pass
    bot.answer_callback_query(call.id)


def handle_admin_tx_decision(call, tx_id: int, approve: bool):
    tx = decide_transaction(tx_id, approve)
    if tx is None:
        bot.answer_callback_query(call.id, "تمت معالجة هذه العملية مسبقاً.", show_alert=True)
        return

    has_photo = bool(call.message.photo)
    if has_photo:
        base_html = getattr(call.message, "html_caption", None) or html.escape(call.message.caption or "")
    else:
        base_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")

    if approve:
        suffix = "\n\n✅ <b>تم القبول والتنفيذ</b>"
        msg_user = f"✅ تمت الموافقة على طلبك رقم <b>#{tx_id}</b> بمبلغ <code>{tx['amount']:,.2f}</code>."
    else:
        suffix = "\n\n❌ <b>تم الرفض</b>"
        extra = " وتم إرجاع المبلغ لرصيدك." if tx["tx_type"] == "withdraw" else "."
        msg_user = f"❌ تم رفض طلبك رقم <b>#{tx_id}</b> بمبلغ <code>{tx['amount']:,.2f}</code>{extra}"

    try:
        if has_photo:
            bot.edit_message_caption(caption=base_html + suffix, chat_id=call.message.chat.id, message_id=call.message.message_id)
        else:
            safe_edit(call.message.chat.id, call.message.message_id, base_html + suffix)
    except telebot.apihelper.ApiTelegramException as e:
        if "message is not modified" not in str(e).lower():
            raise

    try:
        bot.send_message(tx["user_id"], msg_user)
    except Exception:
        pass
    bot.answer_callback_query(call.id)


# ================= تشغيل البوت =================
if __name__ == "__main__":
    print("Fastichancy Bot started successfully...", flush=True)
    bot.infinity_polling(skip_pending=True, timeout=60, long_polling_timeout=60)
