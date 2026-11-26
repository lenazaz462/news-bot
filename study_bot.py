import os
import io
import ssl
import time
import html
import base64
import zipfile
import sqlite3
import threading
import xml.etree.ElementTree as ET
from urllib.parse import urlparse, unquote
import requests
import telebot
from telebot import types as tg_types

try:
    import pg8000.dbapi
except ImportError:
    pg8000 = None

# ================= الإعدادات الأساسية =================
STUDY_BOT_TOKEN = os.environ.get("STUDY_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1706002329"))

raw_db_url = os.environ.get("DATABASE_URL", "").strip()
if raw_db_url.startswith("psql "):
    raw_db_url = raw_db_url[5:].strip()
DATABASE_URL = raw_db_url.strip("'\"")

# إعدادات الدفع المحلي والعالمي
RECEIVER_CODE = "60874600"
SY_PACK_FILES = 5
SY_PACK_PRICE = "4,500 ل.س قديمة (أو 45 ل.س جديدة)"

TRON_WALLET = "TAyt9AqftJkUtUG814C6P82ZmZWmT9tC1D"
CRYPTO_PACK_1_FILES, CRYPTO_PACK_1_USDT = 20, "2 USDT"
CRYPTO_PACK_2_FILES, CRYPTO_PACK_2_USDT = 60, "5 USDT"

FREE_START_CREDITS = 1
REFERRALS_FOR_REWARD = 3
FREE_FOLLOWUPS_PER_FILE = 5
MAX_FILE_MB = 15

if not STUDY_BOT_TOKEN or not GEMINI_API_KEY:
    raise ValueError("يرجى إضافة STUDY_BOT_TOKEN و GEMINI_API_KEY في متغيرات البيئة.")

bot = telebot.TeleBot(STUDY_BOT_TOKEN, parse_mode="HTML", num_threads=8)

try:
    BOT_USERNAME = bot.get_me().username or "SyriaStudyHelper_bot"
except Exception:
    BOT_USERNAME = "SyriaStudyHelper_bot"

# ================= قاعدة البيانات (Neon PostgreSQL أو SQLite) =================
SQLITE_PATH = "study_users.db"
db_lock = threading.Lock()
USE_POSTGRES = False
DB_STATUS_MSG = "SQLite (مؤقتة)"
lang_cache = {}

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
                    CREATE TABLE IF NOT EXISTS users (
                        user_id BIGINT PRIMARY KEY,
                        credits INTEGER NOT NULL DEFAULT 0,
                        total_used INTEGER NOT NULL DEFAULT 0,
                        total_recharged INTEGER NOT NULL DEFAULT 0,
                        referred_by BIGINT,
                        referral_count INTEGER NOT NULL DEFAULT 0,
                        lang VARCHAR(5) NOT NULL DEFAULT 'ar',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT")
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_count INTEGER NOT NULL DEFAULT 0")
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS lang VARCHAR(5) NOT NULL DEFAULT 'ar'")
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
        with sqlite3.connect(SQLITE_PATH) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    credits INTEGER NOT NULL DEFAULT 0,
                    total_used INTEGER NOT NULL DEFAULT 0,
                    total_recharged INTEGER NOT NULL DEFAULT 0,
                    referred_by INTEGER,
                    referral_count INTEGER NOT NULL DEFAULT 0,
                    lang TEXT NOT NULL DEFAULT 'ar',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
            if "referred_by" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN referred_by INTEGER")
            if "referral_count" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN referral_count INTEGER NOT NULL DEFAULT 0")
            if "lang" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN lang TEXT NOT NULL DEFAULT 'ar'")
            conn.commit()

def register_user_if_new(user_id: int, referred_by: int = None, default_lang: str = "ar"):
    if referred_by == user_id:
        referred_by = None
    default_lang = "en" if default_lang == "en" else "ar"

    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT lang FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            if row is not None:
                lang_cache[user_id] = row[0] or "ar"
                return False, 0, False

            valid_ref = None
            if referred_by:
                cur.execute("SELECT user_id FROM users WHERE user_id = %s", (referred_by,))
                if cur.fetchone() is not None:
                    valid_ref = referred_by

            cur.execute(
                "INSERT INTO users (user_id, credits, referred_by, lang) VALUES (%s, %s, %s, %s) ON CONFLICT (user_id) DO NOTHING",
                (user_id, FREE_START_CREDITS, valid_ref, default_lang),
            )
            inserted = cur.rowcount > 0
            lang_cache[user_id] = default_lang
            ref_count, reward_given = 0, False
            if inserted and valid_ref:
                cur.execute(
                    "UPDATE users SET referral_count = referral_count + 1 WHERE user_id = %s RETURNING referral_count",
                    (valid_ref,),
                )
                r = cur.fetchone()
                if r:
                    ref_count = int(r[0])
                    if ref_count % REFERRALS_FOR_REWARD == 0:
                        cur.execute("UPDATE users SET credits = credits + 1 WHERE user_id = %s", (valid_ref,))
                        reward_given = True
            conn.commit()
            return inserted, ref_count, reward_given
        finally:
            conn.close()

    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            if row is not None:
                lang_cache[user_id] = row[0] or "ar"
                return False, 0, False

            valid_ref = None
            if referred_by:
                cur.execute("SELECT user_id FROM users WHERE user_id = ?", (referred_by,))
                if cur.fetchone() is not None:
                    valid_ref = referred_by

            cur.execute(
                "INSERT INTO users (user_id, credits, referred_by, lang) VALUES (?, ?, ?, ?)",
                (user_id, FREE_START_CREDITS, valid_ref, default_lang),
            )
            lang_cache[user_id] = default_lang
            ref_count, reward_given = 0, False
            if valid_ref:
                cur.execute("UPDATE users SET referral_count = referral_count + 1 WHERE user_id = ?", (valid_ref,))
                cur.execute("SELECT referral_count FROM users WHERE user_id = ?", (valid_ref,))
                r = cur.fetchone()
                if r:
                    ref_count = int(r[0])
                    if ref_count % REFERRALS_FOR_REWARD == 0:
                        cur.execute("UPDATE users SET credits = credits + 1 WHERE user_id = ?", (valid_ref,))
                        reward_given = True
            conn.commit()
            return True, ref_count, reward_given

def get_user_lang(user_id: int) -> str:
    if user_id in lang_cache:
        return lang_cache[user_id]
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT lang FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            l = row[0] if (row and row[0] in ("ar", "en")) else "ar"
            lang_cache[user_id] = l
            return l
        finally:
            conn.close()
    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            row = conn.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,)).fetchone()
            l = row[0] if (row and row[0] in ("ar", "en")) else "ar"
            lang_cache[user_id] = l
            return l

def set_user_lang(user_id: int, lang: str):
    lang = "en" if lang == "en" else "ar"
    lang_cache[user_id] = lang
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE users SET lang = %s WHERE user_id = %s", (lang, user_id))
            conn.commit()
        finally:
            conn.close()
        return
    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            conn.execute("UPDATE users SET lang = ? WHERE user_id = ?", (lang, user_id))
            conn.commit()

def get_credits(user_id: int) -> int:
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return int(row[0]) if row else 0

def get_user_info(user_id: int):
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT credits, total_used, total_recharged, referral_count, lang FROM users WHERE user_id = %s",
                (user_id,),
            )
            return cur.fetchone()
        finally:
            conn.close()
    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            return conn.execute(
                "SELECT credits, total_used, total_recharged, referral_count, lang FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()

def add_credits(user_id: int, amount: int, is_usage: bool = False, is_recharge: bool = False) -> int:
    used_inc = 1 if is_usage else 0
    rech_inc = amount if (is_recharge and amount > 0) else 0

    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            if row is None:
                new_val = max(0, amount)
                cur.execute(
                    "INSERT INTO users (user_id, credits, total_used, total_recharged) VALUES (%s, %s, %s, %s)",
                    (user_id, new_val, used_inc, rech_inc),
                )
            else:
                new_val = max(0, int(row[0]) + amount)
                cur.execute(
                    "UPDATE users SET credits = %s, total_used = total_used + %s, total_recharged = total_recharged + %s WHERE user_id = %s",
                    (new_val, used_inc, rech_inc, user_id),
                )
            conn.commit()
            return new_val
        finally:
            conn.close()

    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            if row is None:
                new_val = max(0, amount)
                cur.execute(
                    "INSERT INTO users (user_id, credits, total_used, total_recharged) VALUES (?, ?, ?, ?)",
                    (user_id, new_val, used_inc, rech_inc),
                )
            else:
                new_val = max(0, int(row[0]) + amount)
                cur.execute(
                    "UPDATE users SET credits = ?, total_used = total_used + ?, total_recharged = total_recharged + ? WHERE user_id = ?",
                    (new_val, used_inc, rech_inc, user_id),
                )
            conn.commit()
            return new_val

def get_stats():
    query = "SELECT COUNT(*), COALESCE(SUM(credits), 0), COALESCE(SUM(total_used), 0), COALESCE(SUM(total_recharged), 0), COALESCE(SUM(referral_count), 0) FROM users"
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(query)
            return cur.fetchone()
        finally:
            conn.close()
    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            return conn.execute(query).fetchone()

def get_all_user_ids():
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM users")
            return [int(r[0]) for r in cur.fetchall()]
        finally:
            conn.close()
    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            return [int(r[0]) for r in conn.execute("SELECT user_id FROM users").fetchall()]

init_db()

pending_files = {}
last_context = {}
waiting_for_receipt = {}     # user_id -> "syria" | "crypto"
waiting_followup = set()
waiting_direct_question = set()
admin_state = {}

def clear_user_modes(user_id: int):
    waiting_followup.discard(user_id)
    waiting_direct_question.discard(user_id)
    waiting_for_receipt.pop(user_id, None)

def tr(lang: str, ar: str, en: str) -> str:
    return ar if lang == "ar" else en

# ================= استخراج نص Word (.docx) =================
def extract_docx_text(docx_bytes: bytes) -> str:
    if not zipfile.is_zipfile(io.BytesIO(docx_bytes)):
        raise ValueError("Unsupported .doc format. Please convert to .docx or PDF.")
    texts = []
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as z:
        if "word/document.xml" not in z.namelist():
            raise ValueError("Empty Word file.")
        xml_content = z.read("word/document.xml")
        tree = ET.fromstring(xml_content)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        for p in tree.iter(f"{ns}p"):
            p_texts = [t.text for t in p.iter(f"{ns}t") if t.text]
            if p_texts:
                texts.append("".join(p_texts))
    result = "\n".join(texts).strip()
    if not result:
        raise ValueError("Word file has no readable text.")
    return result

# ================= Gemini API =================
def fetch_available_models():
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    headers = {"X-goog-api-key": GEMINI_API_KEY}
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return []
        models = []
        for m in r.json().get("models", []):
            methods = m.get("supportedGenerationMethods", [])
            name = m.get("name", "").replace("models/", "")
            low = name.lower()
            if "generateContent" in methods and "gemini" in low:
                if not any(x in low for x in ("embedding", "imagen", "veo", "tts", "audio", "robotics", "computer-use", "gemini-1.", "gemini-2.0")):
                    models.append(name)
        flash = [m for m in models if "flash" in m.lower()]
        other = [m for m in models if "flash" not in m.lower()]
        return flash + other
    except Exception as e:
        print(f"Fetch models error: {e}", flush=True)
        return []

def call_gemini(prompt: str, file_bytes: bytes = None, mime_type: str = None, extra_text: str = None) -> str:
    headers = {
        "Content-Type": "application/json",
        "X-goog-api-key": GEMINI_API_KEY,
    }
    parts = []
    if file_bytes and mime_type:
        b64_data = base64.b64encode(file_bytes).decode("utf-8")
        parts.append({"inlineData": {"mimeType": mime_type, "data": b64_data}})

    full_prompt = f"{prompt}\n\n--- Content ---\n{extra_text}" if extra_text else prompt
    parts.append({"text": full_prompt})
    payload = {"contents": [{"parts": parts}]}

    priority = ["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-3.8-flash"]
    dynamic = fetch_available_models()
    models_to_try = []
    for m in priority + dynamic:
        if m not in models_to_try:
            models_to_try.append(m)
        if len(models_to_try) >= 6:
            break

    errors = []
    for model_name in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=(15, 80))
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    res_parts = candidates[0].get("content", {}).get("parts", [])
                    text = "".join(p.get("text", "") for p in res_parts if not p.get("thought")).strip()
                    if text:
                        print(f"Success with model: {model_name}", flush=True)
                        return text
                err_msg = f"{model_name}: Empty response"
            else:
                err_msg = f"{model_name} HTTP {resp.status_code}: {resp.text[:250]}"
                if resp.status_code in (503, 429):
                    time.sleep(2)
            print(err_msg, flush=True)
            errors.append(err_msg)
        except Exception as e:
            err_msg = f"{model_name} Exception: {e}"
            print(err_msg, flush=True)
            errors.append(err_msg)

    raise RuntimeError("\n".join(errors) or "Gemini API failed")

# ================= القوائم والأزرار ثنائية اللغة =================
SEND_FILE_BTNS = ("📄 إرسال ملف / صوت / صورة", "📄 Send File / Audio / Photo", "📄 إرسال ملف / صورة", "📄 إرسال ملف PDF")
ASK_Q_BTNS = ("🧠 حل سؤال / شرح فكرة", "🧠 Solve / Explain Question")
BALANCE_BTNS = ("💰 رصيدي", "💰 My Credits")
RECHARGE_BTNS = ("💳 شحن الرصيد", "💳 Recharge Credits")
REFERRAL_BTNS = ("🎁 ادعُ أصدقاءك واربح", "🎁 Invite & Earn")
HELP_BTNS = ("ℹ️ طريقة الاستخدام", "ℹ️ How to Use")
LANG_BTNS = ("🌐 English / اللغة", "🌐 العربية / Language")
ALL_MENU_BTNS = SEND_FILE_BTNS + ASK_Q_BTNS + BALANCE_BTNS + RECHARGE_BTNS + REFERRAL_BTNS + HELP_BTNS + LANG_BTNS

def main_menu_keyboard(lang: str):
    kb = tg_types.ReplyKeyboardMarkup(resize_keyboard=True)
    if lang == "ar":
        kb.row("📄 إرسال ملف / صوت / صورة", "🧠 حل سؤال / شرح فكرة")
        kb.row("💰 رصيدي", "💳 شحن الرصيد")
        kb.row("🎁 ادعُ أصدقاءك واربح", "ℹ️ طريقة الاستخدام")
        kb.row("🌐 English / اللغة")
    else:
        kb.row("📄 Send File / Audio / Photo", "🧠 Solve / Explain Question")
        kb.row("💰 My Credits", "💳 Recharge Credits")
        kb.row("🎁 Invite & Earn", "ℹ️ How to Use")
        kb.row("🌐 العربية / Language")
    return kb

def admin_menu_keyboard():
    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        tg_types.InlineKeyboardButton("📊 إحصائيات البوت", callback_data="adm_stats"),
        tg_types.InlineKeyboardButton("📢 إرسال رسالة جماعية للطلاب", callback_data="adm_broadcast"),
        tg_types.InlineKeyboardButton("➕ شحن / تعديل رصيد طالب", callback_data="adm_add_prompt"),
    )
    return kb

def processing_options_keyboard(lang: str):
    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    if lang == "ar":
        kb.add(
            tg_types.InlineKeyboardButton("📝 تلخيص شامل ومنظم (1 نقطة)", callback_data="proc_summary"),
            tg_types.InlineKeyboardButton("⚡ مراجعة سريعة ليلة الامتحان (1 نقطة)", callback_data="proc_cram"),
            tg_types.InlineKeyboardButton("❓ بنك أسئلة امتحانية + الحل (1 نقطة)", callback_data="proc_quiz"),
            tg_types.InlineKeyboardButton("🔥 تلخيص + أسئلة معاً (1 نقطة)", callback_data="proc_both"),
            tg_types.InlineKeyboardButton("🌐 ترجمة وشرح بالعربية للمراجع الأجنبية (1 نقطة)", callback_data="proc_translate"),
        )
    else:
        kb.add(
            tg_types.InlineKeyboardButton("📝 Comprehensive Summary (1 credit)", callback_data="proc_summary"),
            tg_types.InlineKeyboardButton("⚡ Exam Night Quick Review (1 credit)", callback_data="proc_cram"),
            tg_types.InlineKeyboardButton("❓ Exam Quiz (MCQ + Answers) (1 credit)", callback_data="proc_quiz"),
            tg_types.InlineKeyboardButton("🔥 Summary + Quiz Together (1 credit)", callback_data="proc_both"),
            tg_types.InlineKeyboardButton("🌐 Translate & Simplify to English (1 credit)", callback_data="proc_translate"),
        )
    return kb

def send_long_text(chat_id: int, text: str):
    chunk_size = 3800
    for i in range(0, len(text), chunk_size):
        bot.send_message(chat_id, text[i:i + chunk_size], parse_mode=None)

def send_recharge_options(chat_id: int, user_id: int):
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    lang = get_user_lang(user_id)

    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    if lang == "ar":
        kb.add(
            tg_types.InlineKeyboardButton(f"🇸🇾 داخل سوريا — تحويل وحدات ({SY_PACK_FILES} ملفات بـ 4,500 ل.س)", callback_data="pay_syria"),
            tg_types.InlineKeyboardButton("🌍 خارج سوريا / عالمي — USDT (شبكة TRON TRC-20)", callback_data="pay_crypto"),
        )
        msg = "💳 <b>شحن رصيد البوت</b>\n\nاختر طريقة الدفع المناسبة لك:"
    else:
        kb.add(
            tg_types.InlineKeyboardButton("🌍 Global Payment — USDT (TRON TRC-20)", callback_data="pay_crypto"),
            tg_types.InlineKeyboardButton(f"🇸🇾 Inside Syria — Mobile Units ({SY_PACK_FILES} files)", callback_data="pay_syria"),
        )
        msg = "💳 <b>Recharge Bot Credits</b>\n\nChoose your preferred payment method:"
    bot.send_message(chat_id, msg, reply_markup=kb)

def send_receipt_to_admin(user, method: str, photo_id: str = None, tx_text: str = None):
    user_id = user.id
    user_name = html.escape(user.full_name or "No Name")
    username = f"@{user.username}" if user.username else "No Username"

    if method == "crypto":
        tron_link = f"https://tronscan.org/#/address/{TRON_WALLET}"
        caption = (
            "🌍 <b>طلب شحن عالمي جديد (USDT TRC-20)!</b>\n\n"
            f"👤 المستخدم: {user_name}\n"
            f"🔗 المعرف: {html.escape(username)}\n"
            f"🆔 الآيدي: <code>{user_id}</code>\n"
            f"🔍 <a href='{tron_link}'>اضغط هنا لفحص وصول USDT على TronScan</a>\n"
        )
        if tx_text:
            caption += f"\n📝 <b>بيانات العملية المرسلة:</b>\n<code>{html.escape(tx_text[:500])}</code>"

        kb = tg_types.InlineKeyboardMarkup(row_width=1)
        kb.add(
            tg_types.InlineKeyboardButton(f"✅ تفعيل {CRYPTO_PACK_1_FILES} ملف ({CRYPTO_PACK_1_USDT})", callback_data=f"approve_{user_id}_{CRYPTO_PACK_1_FILES}"),
            tg_types.InlineKeyboardButton(f"✅ تفعيل {CRYPTO_PACK_2_FILES} ملف ({CRYPTO_PACK_2_USDT})", callback_data=f"approve_{user_id}_{CRYPTO_PACK_2_FILES}"),
            tg_types.InlineKeyboardButton("❌ رفض الطلب", callback_data=f"reject_{user_id}"),
        )
    else:
        caption = (
            "🔔 <b>طلب شحن محلي جديد (وحدات سوريا)!</b>\n\n"
            f"👤 الطالب: {user_name}\n"
            f"🔗 المعرف: {html.escape(username)}\n"
            f"🆔 الآيدي: <code>{user_id}</code>\n"
            f"📦 الباقة: {SY_PACK_FILES} ملفات ({SY_PACK_PRICE})"
        )
        kb = tg_types.InlineKeyboardMarkup(row_width=2)
        kb.add(
            tg_types.InlineKeyboardButton(f"✅ تفعيل {SY_PACK_FILES} ملفات", callback_data=f"approve_{user_id}_{SY_PACK_FILES}"),
            tg_types.InlineKeyboardButton("❌ رفض الطلب", callback_data=f"reject_{user_id}"),
        )

    if photo_id:
        bot.send_photo(ADMIN_ID, photo_id, caption=caption, reply_markup=kb)
    else:
        bot.send_message(ADMIN_ID, caption, reply_markup=kb, disable_web_page_preview=True)

# ================= أوامر الأدمن =================
@bot.message_handler(commands=["admin"])
def handle_admin(message):
    if message.from_user.id != ADMIN_ID:
        return
    admin_state[ADMIN_ID] = None
    bot.send_message(
        message.chat.id,
        "👑 <b>لوحة تحكم الأدمن</b>\n\n"
        f"🗄 <b>قاعدة البيانات:</b> {html.escape(DB_STATUS_MSG)}\n"
        f"🇸🇾 <b>المحلي:</b> {SY_PACK_FILES} ملفات ({SY_PACK_PRICE})\n"
        f"🌍 <b>العالمي:</b> {CRYPTO_PACK_1_FILES} ملف ({CRYPTO_PACK_1_USDT}) | {CRYPTO_PACK_2_FILES} ملف ({CRYPTO_PACK_2_USDT})\n\n"
        "📌 <b>أوامر سريعة:</b>\n"
        "• <code>/add الآيدي العدد</code>\n"
        "• <code>/user الآيدي</code>\n"
        "• <code>/cancel</code>",
        reply_markup=admin_menu_keyboard(),
    )

@bot.message_handler(commands=["cancel"])
def handle_cancel(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    if user_id == ADMIN_ID:
        admin_state[ADMIN_ID] = None
    lang = get_user_lang(user_id)
    bot.reply_to(message, tr(lang, "✅ تم إلغاء العملية الحالية.", "✅ Current action cancelled."))

@bot.message_handler(commands=["add"])
def handle_cmd_add(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 3:
        bot.reply_to(message, "⚠️ <code>/add 1706002329 5</code>")
        return
    try:
        target_id, amount = int(parts[1]), int(parts[2])
    except ValueError:
        bot.reply_to(message, "⚠️ أرقام فقط.")
        return

    new_bal = add_credits(target_id, amount, is_recharge=(amount > 0))
    bot.reply_to(message, f"✅ تم تعديل <code>{target_id}</code> بمقدار <b>{amount:+d}</b>. الرصيد: <b>{new_bal}</b>.")
    if amount > 0:
        t_lang = get_user_lang(target_id)
        try:
            bot.send_message(
                target_id,
                tr(
                    t_lang,
                    f"🎁 تمت إضافة <b>{amount} ملفات</b> لرصيدك!\n💰 رصيدك الحالي: <b>{new_bal}</b>.",
                    f"🎁 <b>{amount} credits</b> added to your balance!\n💰 Current credits: <b>{new_bal}</b>.",
                ),
            )
        except Exception:
            pass

@bot.message_handler(commands=["user"])
def handle_cmd_user(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 2:
        bot.reply_to(message, "⚠️ <code>/user 1706002329</code>")
        return
    try:
        target_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ آيدي غير صحيح.")
        return
    info = get_user_info(target_id)
    if not info:
        bot.reply_to(message, "❌ غير مسجل.")
        return
    bot.reply_to(
        message,
        f"👤 <code>{target_id}</code> ({info[4]})\n💰 الرصيد: <b>{info[0]}</b> | 📄 المستخدم: <b>{info[1]}</b> | 💳 المشحون: <b>{info[2]}</b> | 🤝 الدعوات: <b>{info[3]}</b>",
    )

# ================= الأوامر والقوائم =================
def send_welcome(chat_id: int, first_name: str, user_id: int, is_new: bool):
    lang = get_user_lang(user_id)
    credits = get_credits(user_id)
    name = html.escape(first_name or "Friend")

    if lang == "ar":
        msg = (
            f"أهلاً بك يا <b>{name}</b> 🎓\n\n"
            "أنا بوت <b>مساعد الطالب الذكي</b> للجامعات والمدارس:\n"
            "✅ أدعم: <b>PDF</b>، و<b>Word (.docx)</b>، و<b>الصور</b>، و<b>التسجيلات الصوتية 🎙️</b>.\n"
            "✅ أقدّم: تلخيص شامل، مراجعة ليلة الامتحان، بنوك أسئلة، وترجمة المراجع الأجنبية!\n\n"
        )
        if is_new:
            msg += "🎁 <b>هدية الترحيب:</b> تم منحك <b>ملفاً واحداً مجانياً</b> للتجربة!\n"
        msg += f"💰 رصيدك الحالي: <b>{credits}</b> ملف.\n\n📌 أرسل الآن أي ملف أو صوت أو صورة!"
    else:
        msg = (
            f"Welcome <b>{name}</b> 🎓\n\n"
            "I'm your <b>AI Study Assistant</b> for university & school:\n"
            "✅ Supports: <b>PDF</b>, <b>Word (.docx)</b>, <b>Images</b>, and <b>Voice/Audio Lectures 🎙️</b>.\n"
            "✅ Features: Full summaries, exam cram notes, MCQ quizzes, and translation!\n\n"
        )
        if is_new:
            msg += "🎁 <b>Welcome Gift:</b> You received <b>1 free credit</b> to try the bot!\n"
        msg += f"💰 Your credits: <b>{credits}</b>.\n\n📌 Send any file, lecture audio, or photo now!"

    bot.send_message(chat_id, msg, reply_markup=main_menu_keyboard(lang))

    if is_new:
        lkb = tg_types.InlineKeyboardMarkup(row_width=2)
        lkb.add(
            tg_types.InlineKeyboardButton("🇸🇾 العربية", callback_data="setlang_ar"),
            tg_types.InlineKeyboardButton("🇬🇧 English", callback_data="setlang_en"),
        )
        bot.send_message(chat_id, "🌐 اختر لغتك / Choose your language:", reply_markup=lkb)

@bot.message_handler(commands=["start"])
def handle_start(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)

    referred_by = None
    parts = (message.text or "").split()
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            referred_by = int(parts[1][4:])
        except ValueError:
            referred_by = None

    tg_lang = (message.from_user.language_code or "").lower()
    default_lang = "ar" if tg_lang.startswith("ar") else "en"

    is_new, ref_count, reward_given = register_user_if_new(user_id, referred_by=referred_by, default_lang=default_lang)

    if is_new and referred_by and ref_count > 0:
        r_lang = get_user_lang(referred_by)
        try:
            if reward_given:
                bot.send_message(
                    referred_by,
                    tr(
                        r_lang,
                        f"🎉 <b>مبروك! ربحت +1 ملف مجاني!</b>\nأكملت دعوة <b>{REFERRALS_FOR_REWARD} أصدقاء</b> جدد 🎁.",
                        f"🎉 <b>Congrats! You earned +1 free credit!</b>\nYou invited <b>{REFERRALS_FOR_REWARD} new friends</b> 🎁.",
                    ),
                )
            else:
                rem = ref_count % REFERRALS_FOR_REWARD
                bot.send_message(
                    referred_by,
                    tr(
                        r_lang,
                        f"👥 انضم صديق جديد عبر رابطك! تقدمك للمكافأة: <b>{rem}/{REFERRALS_FOR_REWARD}</b>.",
                        f"👥 A new friend joined via your link! Progress: <b>{rem}/{REFERRALS_FOR_REWARD}</b>.",
                    ),
                )
        except Exception:
            pass

    send_welcome(message.chat.id, message.from_user.first_name, user_id, is_new)

@bot.message_handler(func=lambda m: m.text in LANG_BTNS)
def handle_switch_lang(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    cur_lang = get_user_lang(user_id)
    new_lang = "en" if cur_lang == "ar" else "ar"
    set_user_lang(user_id, new_lang)
    bot.send_message(
        message.chat.id,
        tr(new_lang, "✅ تم تحويل اللغة إلى <b>العربية 🇸🇾</b>", "✅ Language switched to <b>English 🇬🇧</b>"),
        reply_markup=main_menu_keyboard(new_lang),
    )

@bot.message_handler(func=lambda m: m.text in BALANCE_BTNS)
def handle_balance(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    lang = get_user_lang(user_id)
    info = get_user_info(user_id)
    credits, used, refs = (info[0], info[1], info[3]) if info else (0, 0, 0)

    bot.send_message(
        message.chat.id,
        tr(
            lang,
            f"💰 رصيدك الحالي: <b>{credits}</b> ملف متاح.\n📄 الملفات المنجزة: <b>{used}</b>\n🤝 الأصدقاء المدعوون: <b>{refs}</b>",
            f"💰 Your Credits: <b>{credits}</b>\n📄 Files Processed: <b>{used}</b>\n🤝 Friends Invited: <b>{refs}</b>",
        ),
    )

@bot.message_handler(func=lambda m: m.text in SEND_FILE_BTNS)
def handle_ask_file(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    lang = get_user_lang(user_id)
    bot.send_message(
        message.chat.id,
        tr(
            lang,
            f"📎 أرسل الآن (بحد أقصى {MAX_FILE_MB} ميغابايت):\n• ملف <b>PDF</b> أو <b>Word (.docx)</b>\n• <b>صورة</b> كتاب أو سبورة\n• <b>تسجيل صوتي (Voice / MP3)</b>\n• أو <b>نص طويل</b> منسوخ.",
            f"📎 Send any of the following (max {MAX_FILE_MB} MB):\n• <b>PDF</b> or <b>Word (.docx)</b> file\n• <b>Photo</b> of notes/slides/board\n• <b>Voice note / MP3</b> lecture\n• Or paste a <b>long text</b>.",
        ),
    )

@bot.message_handler(func=lambda m: m.text in ASK_Q_BTNS)
def handle_ask_direct(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    lang = get_user_lang(user_id)
    if get_credits(user_id) < 1:
        kb = tg_types.InlineKeyboardMarkup()
        kb.add(tg_types.InlineKeyboardButton(tr(lang, "💳 شحن الرصيد", "💳 Recharge Credits"), callback_data="open_recharge"))
        bot.send_message(message.chat.id, tr(lang, "❌ رصيدك انتهى (0 نقاط)!", "❌ Out of credits (0)!"), reply_markup=kb)
        return
    waiting_direct_question.add(user_id)
    bot.send_message(
        message.chat.id,
        tr(
            lang,
            "🧠 <b>وضع المعلم الذكي (1 نقطة):</b>\nأرسل الآن سؤالك أو مسألتك (نصاً أو صورة) وسأشرحها بالتفصيل! <i>(/cancel للإلغاء)</i>",
            "🧠 <b>AI Tutor Mode (1 credit):</b>\nSend your question or problem (text or photo) for a step-by-step solution! <i>(/cancel to stop)</i>",
        ),
    )

@bot.message_handler(func=lambda m: m.text in REFERRAL_BTNS)
def handle_referral(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    lang = get_user_lang(user_id)
    info = get_user_info(user_id)
    refs = int(info[3]) if info else 0
    rem = refs % REFERRALS_FOR_REWARD
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{user_id}"

    bot.send_message(
        message.chat.id,
        tr(
            lang,
            f"🎁 <b>ادعُ أصدقاءك واربح مجاناً!</b>\n\nكل <b>{REFERRALS_FOR_REWARD} أصدقاء</b> جدد عبر رابطك = <b>+1 ملف مجاني</b> 🎉\n👥 دعوت حتى الآن: <b>{refs}</b> | 📊 التقدم: <b>{rem}/{REFERRALS_FOR_REWARD}</b>\n\n🔗 <b>رابطك الخاص:</b>\n<code>{ref_link}</code>",
            f"🎁 <b>Invite Friends & Earn Free Credits!</b>\n\nEvery <b>{REFERRALS_FOR_REWARD} new friends</b> via your link = <b>+1 free credit</b> 🎉\n👥 Invited: <b>{refs}</b> | 📊 Progress: <b>{rem}/{REFERRALS_FOR_REWARD}</b>\n\n🔗 <b>Your Invite Link:</b>\n<code>{ref_link}</code>",
        ),
    )

@bot.message_handler(func=lambda m: m.text in HELP_BTNS)
def handle_help(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    lang = get_user_lang(user_id)
    bot.send_message(
        message.chat.id,
        tr(
            lang,
            f"📖 <b>طريقة الاستخدام:</b>\n\n1️⃣ أرسل PDF أو Word أو صورة أو تسجيلاً صوتياً.\n2️⃣ اختر التلخيص أو الأسئلة أو المراجعة السريعة أو الترجمة.\n3️⃣ بعد المعالجة يمكنك طرح أسئلة مجانية حول نفس الملف!\n4️⃣ الباقات: محلياً <b>{SY_PACK_FILES} ملفات بـ {SY_PACK_PRICE}</b> | عالمياً عبر <b>USDT (TRC-20)</b>.",
            f"📖 <b>How to Use:</b>\n\n1️⃣ Send any PDF, Word (.docx), photo, or audio lecture.\n2️⃣ Pick Summary, Cram Notes, Exam Quiz, or Translation.\n3️⃣ Ask up to {FREE_FOLLOWUPS_PER_FILE} free follow-up questions per file!\n4️⃣ Pricing: <b>{CRYPTO_PACK_1_FILES} credits for {CRYPTO_PACK_1_USDT}</b> or <b>{CRYPTO_PACK_2_FILES} credits for {CRYPTO_PACK_2_USDT}</b> (USDT TRC-20).",
        ),
    )

@bot.message_handler(func=lambda m: m.text in RECHARGE_BTNS)
def handle_recharge(message):
    send_recharge_options(message.chat.id, message.from_user.id)

# ================= استقبال الملفات والصوتيات والصور =================
@bot.message_handler(content_types=["document"])
def handle_document(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    lang = get_user_lang(user_id)
    doc = message.document
    fname = (doc.file_name or "").lower()
    mime = (doc.mime_type or "").lower()

    if mime == "application/pdf" or fname.endswith(".pdf"):
        kind, final_mime = "pdf", "application/pdf"
    elif fname.endswith(".docx") or "wordprocessingml" in mime:
        kind, final_mime = "docx", "docx"
    elif fname.endswith(".doc") or mime == "application/msword":
        bot.reply_to(message, tr(lang, "⚠️ صيغة .doc القديمة غير مدعومة، يرجى إرسال .docx أو PDF.", "⚠️ Legacy .doc is unsupported. Please send .docx or PDF."))
        return
    elif mime.startswith("image/") or fname.endswith((".jpg", ".jpeg", ".png", ".webp")):
        kind = "image"
        final_mime = mime if mime.startswith("image/") else "image/jpeg"
    elif mime.startswith("audio/") or fname.endswith((".mp3", ".ogg", ".wav", ".m4a", ".aac")):
        kind = "audio"
        if "mp3" in mime or fname.endswith(".mp3"):
            final_mime = "audio/mpeg"
        elif "m4a" in fname or "mp4" in mime:
            final_mime = "audio/mp4"
        elif fname.endswith(".wav"):
            final_mime = "audio/wav"
        else:
            final_mime = mime if mime.startswith("audio/") else "audio/ogg"
    else:
        bot.reply_to(message, tr(lang, "⚠️ يرجى إرسال PDF أو Word (.docx) أو صورة أو صوت.", "⚠️ Please send PDF, Word (.docx), image, or audio."))
        return

    if doc.file_size and doc.file_size > MAX_FILE_MB * 1024 * 1024:
        bot.reply_to(message, tr(lang, f"⚠️ الحد الأقصى للحجم {MAX_FILE_MB} ميغابايت.", f"⚠️ Max file size is {MAX_FILE_MB} MB."))
        return

    credits = get_credits(user_id)
    if credits < 1:
        kb = tg_types.InlineKeyboardMarkup()
        kb.add(tg_types.InlineKeyboardButton(tr(lang, "💳 شحن الرصيد الآن", "💳 Recharge Now"), callback_data="open_recharge"))
        bot.reply_to(message, tr(lang, "❌ <b>رصيدك انتهى (0)!</b>", "❌ <b>Out of credits (0)!</b>"), reply_markup=kb)
        return

    pending_files[user_id] = {"file_id": doc.file_id, "file_name": doc.file_name or "file", "kind": kind, "mime_type": final_mime}
    bot.reply_to(
        message,
        tr(
            lang,
            f"📄 تم استلام: <b>{html.escape(doc.file_name or 'ملف')}</b>\n💰 رصيدك: <b>{credits}</b>\n\nاختر العملية المطلوبة:",
            f"📄 Received: <b>{html.escape(doc.file_name or 'file')}</b>\n💰 Credits: <b>{credits}</b>\n\nChoose an action:",
        ),
        reply_markup=processing_options_keyboard(lang),
    )

@bot.message_handler(content_types=["voice", "audio"])
def handle_audio_voice(message):
    user_id = message.from_user.id
    clear_user_modes(user_id)
    register_user_if_new(user_id)
    lang = get_user_lang(user_id)

    media = message.voice if message.content_type == "voice" else message.audio
    if (getattr(media, "file_size", 0) or 0) > MAX_FILE_MB * 1024 * 1024:
        bot.reply_to(message, tr(lang, f"⚠️ الحد الأقصى {MAX_FILE_MB} ميغابايت.", f"⚠️ Max size is {MAX_FILE_MB} MB."))
        return

    mime = (getattr(media, "mime_type", "") or "").lower()
    if message.content_type == "voice" or not mime:
        final_mime = "audio/ogg"
    elif "mp3" in mime:
        final_mime = "audio/mpeg"
    elif "m4a" in mime or "x-m4a" in mime:
        final_mime = "audio/mp4"
    else:
        final_mime = mime

    credits = get_credits(user_id)
    if credits < 1:
        kb = tg_types.InlineKeyboardMarkup()
        kb.add(tg_types.InlineKeyboardButton(tr(lang, "💳 شحن الرصيد الآن", "💳 Recharge Now"), callback_data="open_recharge"))
        bot.reply_to(message, tr(lang, "❌ <b>رصيدك انتهى (0)!</b>", "❌ <b>Out of credits (0)!</b>"), reply_markup=kb)
        return

    fname = getattr(media, "file_name", None) or "audio.ogg"
    pending_files[user_id] = {"file_id": media.file_id, "file_name": fname, "kind": "audio", "mime_type": final_mime}
    bot.reply_to(
        message,
        tr(lang, f"🎙️ تم استلام التسجيل الصوتي!\n💰 رصيدك: <b>{credits}</b>\n\nاختر المطلوب:", f"🎙️ Audio received!\n💰 Credits: <b>{credits}</b>\n\nChoose an action:"),
        reply_markup=processing_options_keyboard(lang),
    )

@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    user_id = message.from_user.id
    photo_id = message.photo[-1].file_id

    if user_id == ADMIN_ID and admin_state.get(ADMIN_ID) == "broadcast":
        admin_state[ADMIN_ID] = None
        caption = message.caption or ""
        user_ids = get_all_user_ids()
        sent, failed = 0, 0
        status = bot.reply_to(message, f"⏳ جاري الإرسال إلى {len(user_ids)} طالب...")
        for uid in user_ids:
            try:
                bot.send_photo(uid, photo_id, caption=caption, parse_mode=None)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)
        bot.edit_message_text(f"✅ وصلت إلى: <b>{sent}</b> | ❌ فشل: <b>{failed}</b>", chat_id=status.chat.id, message_id=status.message_id)
        return

    register_user_if_new(user_id)
    lang = get_user_lang(user_id)

    if user_id in waiting_for_receipt:
        pay_mode = waiting_for_receipt.pop(user_id)
        send_receipt_to_admin(message.from_user, pay_mode, photo_id=photo_id)
        bot.reply_to(
            message,
            tr(
                lang,
                "✅ <b>تم استلام إثبات التحويل!</b> ستصلك رسالة التفعيل خلال دقائق.",
                "✅ <b>Payment proof received!</b> Your credits will be activated shortly.",
            ),
        )
        return

    if user_id in waiting_direct_question:
        waiting_direct_question.discard(user_id)
        if get_credits(user_id) < 1:
            bot.reply_to(message, tr(lang, "❌ رصيدك غير كافٍ.", "❌ Insufficient credits."))
            return
        status_msg = bot.reply_to(message, tr(lang, "⏳ <b>جاري قراءة الصورة وحل السؤال...</b>", "⏳ <b>Analyzing image and solving...</b>"))
        user_note = (message.caption or "").strip()
        prompt = tr(
            lang,
            "أنت أستاذ خبير. حل واشرح السؤال في الصورة باللغة العربية خطوة بخطوة.\n" + (f"ملاحظة: {user_note}" if user_note else ""),
            "You are an expert tutor. Solve and explain the question in the image step by step in clear English.\n" + (f"Note: {user_note}" if user_note else ""),
        )
        try:
            tg_file = bot.get_file(photo_id)
            img_bytes = bot.download_file(tg_file.file_path)
            result_text = call_gemini(prompt, file_bytes=img_bytes, mime_type="image/jpeg")
            new_credits = add_credits(user_id, -1, is_usage=True)
            last_context[user_id] = {"context": result_text[:7000], "file_name": "Image Q&A", "free_left": FREE_FOLLOWUPS_PER_FILE}
            bot.delete_message(message.chat.id, status_msg.message_id)
            send_long_text(message.chat.id, result_text)
            kb = tg_types.InlineKeyboardMarkup()
            kb.add(tg_types.InlineKeyboardButton(tr(lang, "💬 اسأل عن نقطة لم تفهمها (مجاناً)", "💬 Ask follow-up question (Free)"), callback_data="ask_followup"))
            bot.send_message(message.chat.id, tr(lang, f"✅ تم الحل! رصيدك: <b>{new_credits}</b>.", f"✅ Done! Credits left: <b>{new_credits}</b>."), reply_markup=kb)
        except Exception as e:
            print(f"Photo Q Error: {e}", flush=True)
            bot.edit_message_text(tr(lang, "❌ تعذر الحل. لم يُخصم شيء.", "❌ Failed. No credit deducted."), chat_id=status_msg.chat.id, message_id=status_msg.message_id)
        return

    clear_user_modes(user_id)
    credits = get_credits(user_id)
    pending_files[user_id] = {"file_id": photo_id, "file_name": "image.jpg", "kind": "image", "mime_type": "image/jpeg"}

    if credits >= 1:
        kb = processing_options_keyboard(lang)
    else:
        kb = tg_types.InlineKeyboardMarkup(row_width=1)
        kb.add(tg_types.InlineKeyboardButton(tr(lang, "💳 شحن الرصيد الآن", "💳 Recharge Now"), callback_data="open_recharge"))

    kb.add(tg_types.InlineKeyboardButton(tr(lang, "🧾 هذه صورة دفع (وحدات / USDT)", "🧾 This is a Payment Screenshot"), callback_data="is_receipt"))
    bot.reply_to(
        message,
        tr(lang, f"🖼 تم استلام الصورة!\n💰 رصيدك: <b>{credits}</b>\n\nاختر المطلوب:", f"🖼 Image received!\n💰 Credits: <b>{credits}</b>\n\nChoose an action:"),
        reply_markup=kb,
    )

# ================= إدخال الأدمن =================
@bot.message_handler(func=lambda m: m.from_user.id == ADMIN_ID and admin_state.get(ADMIN_ID) is not None, content_types=["text"])
def handle_admin_input(message):
    state = admin_state.get(ADMIN_ID)
    admin_state[ADMIN_ID] = None

    if state == "broadcast":
        user_ids = get_all_user_ids()
        sent, failed = 0, 0
        status = bot.reply_to(message, f"⏳ جاري الإرسال إلى {len(user_ids)} طالب...")
        for uid in user_ids:
            try:
                bot.send_message(uid, message.text, parse_mode=None)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)
        bot.edit_message_text(f"✅ وصلت إلى: <b>{sent}</b> | ❌ فشل: <b>{failed}</b>", chat_id=status.chat.id, message_id=status.message_id)
        return

    if state == "manual_add":
        parts = message.text.strip().split()
        if len(parts) != 2:
            bot.reply_to(message, "⚠️ الصيغة: <code>الآيدي العدد</code>")
            return
        try:
            target_id, amount = int(parts[0]), int(parts[1])
        except ValueError:
            bot.reply_to(message, "⚠️ أرقام فقط.")
            return
        new_bal = add_credits(target_id, amount, is_recharge=(amount > 0))
        bot.reply_to(message, f"✅ تم التعديل لـ <code>{target_id}</code> ({amount:+d}). الرصيد: <b>{new_bal}</b>.")
        if amount > 0:
            t_lang = get_user_lang(target_id)
            try:
                bot.send_message(
                    target_id,
                    tr(t_lang, f"🎁 تمت إضافة <b>{amount} ملفات</b> لرصيدك! الرصيد: <b>{new_bal}</b>.", f"🎁 <b>{amount} credits</b> added! Balance: <b>{new_bal}</b>."),
                )
            except Exception:
                pass

# ================= النصوص (TxID / متابعة / سؤال مباشر / نص طويل) =================
@bot.message_handler(content_types=["text"])
def handle_student_text(message):
    user_id = message.from_user.id
    text = (message.text or "").strip()
    if not text or text in ALL_MENU_BTNS or text.startswith("/"):
        return

    register_user_if_new(user_id)
    lang = get_user_lang(user_id)

    # 1) إذا كان بانتظار إرسال TxID الخاص بـ USDT
    if user_id in waiting_for_receipt:
        pay_mode = waiting_for_receipt.pop(user_id)
        send_receipt_to_admin(message.from_user, pay_mode, tx_text=text)
        bot.reply_to(
            message,
            tr(
                lang,
                "✅ <b>تم استلام رقم العملية!</b> سنراجعها على TronScan ونفعّل رصيدك خلال دقائق.",
                "✅ <b>Transaction details received!</b> We will verify on TronScan and activate your credits shortly.",
            ),
        )
        return

    # 2) سؤال متابعة مجاني عن آخر ملف
    if user_id in waiting_followup:
        waiting_followup.discard(user_id)
        ctx = last_context.get(user_id)
        if not ctx or ctx["free_left"] <= 0:
            bot.reply_to(message, tr(lang, "⚠️ انتهت الأسئلة المجانية لهذا الملف.", "⚠️ No free follow-ups left for this file."))
            return
        status_msg = bot.reply_to(message, tr(lang, "⏳ <b>جاري الشرح...</b>", "⏳ <b>Preparing explanation...</b>"))
        prompt = tr(
            lang,
            f"أنت أستاذ صبور ومبدع. أجب عن سؤال الطالب بناءً على المحتوى المرفق وبأسلوب مبسط بالعربية:\nسؤال الطالب: {text}",
            f"You are a helpful tutor. Answer the student's question clearly in English based on the material below:\nQuestion: {text}",
        )
        try:
            ans = call_gemini(prompt, extra_text=ctx["context"])
            ctx["free_left"] -= 1
            bot.delete_message(message.chat.id, status_msg.message_id)
            send_long_text(message.chat.id, ans)
            if ctx["free_left"] > 0:
                kb = tg_types.InlineKeyboardMarkup()
                kb.add(tg_types.InlineKeyboardButton(tr(lang, f"💬 سؤال آخر (متبقي {ctx['free_left']})", f"💬 Ask another ({ctx['free_left']} left)"), callback_data="ask_followup"))
                bot.send_message(message.chat.id, tr(lang, "✨ هل لديك استفسار آخر؟", "✨ Any other question?"), reply_markup=kb)
        except Exception as e:
            print(f"Followup Error: {e}", flush=True)
            bot.edit_message_text(tr(lang, "❌ حدث خطأ مؤقت.", "❌ Temporary error."), chat_id=status_msg.chat.id, message_id=status_msg.message_id)
        return

    # 3) سؤال مباشر (1 نقطة)
    if user_id in waiting_direct_question:
        waiting_direct_question.discard(user_id)
        if get_credits(user_id) < 1:
            kb = tg_types.InlineKeyboardMarkup()
            kb.add(tg_types.InlineKeyboardButton(tr(lang, "💳 شحن الرصيد", "💳 Recharge"), callback_data="open_recharge"))
            bot.reply_to(message, tr(lang, "❌ رصيدك غير كافٍ!", "❌ Insufficient credits!"), reply_markup=kb)
            return
        status_msg = bot.reply_to(message, tr(lang, "⏳ <b>جاري الحل...</b>", "⏳ <b>Solving...</b>"))
        prompt = tr(
            lang,
            f"أنت أستاذ جامعي خبير. اشرح وحل التالي بالعربية خطوة بخطوة:\n\n{text}",
            f"You are an expert professor. Solve and explain the following in clear English step by step:\n\n{text}",
        )
        try:
            ans = call_gemini(prompt)
            new_credits = add_credits(user_id, -1, is_usage=True)
            last_context[user_id] = {"context": f"Q:\n{text}\n\nA:\n{ans}"[:7000], "file_name": "Q&A", "free_left": FREE_FOLLOWUPS_PER_FILE}
            bot.delete_message(message.chat.id, status_msg.message_id)
            send_long_text(message.chat.id, ans)
            kb = tg_types.InlineKeyboardMarkup()
            kb.add(tg_types.InlineKeyboardButton(tr(lang, "💬 اسأل عن الشرح (مجاناً)", "💬 Ask follow-up (Free)"), callback_data="ask_followup"))
            bot.send_message(message.chat.id, tr(lang, f"✅ تم الشرح! رصيدك: <b>{new_credits}</b>.", f"✅ Done! Credits left: <b>{new_credits}</b>."), reply_markup=kb)
        except Exception as e:
            print(f"Direct Q Error: {e}", flush=True)
            bot.edit_message_text(tr(lang, "❌ حدث خطأ. لم يُخصم شيء.", "❌ Error. No credit deducted."), chat_id=status_msg.chat.id, message_id=status_msg.message_id)
        return

    # 4) نص طويل مباشرة
    if len(text) >= 150:
        credits = get_credits(user_id)
        if credits < 1:
            kb = tg_types.InlineKeyboardMarkup()
            kb.add(tg_types.InlineKeyboardButton(tr(lang, "💳 شحن الرصيد", "💳 Recharge"), callback_data="open_recharge"))
            bot.reply_to(message, tr(lang, "❌ <b>رصيدك انتهى (0)!</b>", "❌ <b>Out of credits (0)!</b>"), reply_markup=kb)
            return
        pending_files[user_id] = {"file_id": None, "file_name": "text.txt", "kind": "text", "mime_type": "text/plain", "text": text}
        bot.reply_to(
            message,
            tr(lang, f"📝 تم استلام النص ({len(text)} حرف)!\n💰 رصيدك: <b>{credits}</b>\n\nاختر المطلوب:", f"📝 Text received ({len(text)} chars)!\n💰 Credits: <b>{credits}</b>\n\nChoose an action:"),
            reply_markup=processing_options_keyboard(lang),
        )
        return

    bot.reply_to(
        message,
        tr(
            lang,
            "📌 أرسل ملف <b>PDF</b> أو <b>Word</b> أو <b>صورة</b> أو <b>صوتاً</b>، أو اضغط <b>🧠 حل سؤال / شرح فكرة</b>.",
            "📌 Send a <b>PDF</b>, <b>Word</b>, <b>Photo</b>, or <b>Audio</b>, or tap <b>🧠 Solve / Explain Question</b>.",
        ),
    )

# ================= معالجة الأزرار =================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    data = call.data
    user_id = call.from_user.id
    lang = get_user_lang(user_id)

    if data in ("setlang_ar", "setlang_en"):
        new_lang = "ar" if data == "setlang_ar" else "en"
        register_user_if_new(user_id, default_lang=new_lang)
        set_user_lang(user_id, new_lang)
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            tr(new_lang, "✅ تم ضبط اللغة على <b>العربية 🇸🇾</b>!", "✅ Language set to <b>English 🇬🇧</b>!"),
            reply_markup=main_menu_keyboard(new_lang),
        )
        return

    if data in ("adm_stats", "adm_broadcast", "adm_add_prompt"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "Admin only.", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        if data == "adm_stats":
            total_users, total_credits, total_used, total_rech, total_refs = get_stats()
            bot.send_message(
                call.message.chat.id,
                f"📊 <b>إحصائيات البوت:</b>\n\n👥 الطلاب: <b>{total_users}</b>\n📄 الملفات المعالجة: <b>{total_used}</b>\n💳 المشحون: <b>{total_rech}</b>\n💰 الأرصدة المتاحة: <b>{total_credits}</b>\n🤝 الدعوات: <b>{total_refs}</b>\n🗄 <b>{html.escape(DB_STATUS_MSG)}</b>",
            )
        elif data == "adm_broadcast":
            admin_state[ADMIN_ID] = "broadcast"
            bot.send_message(call.message.chat.id, "📢 أرسل الرسالة أو الصورة للإذاعة (/cancel للإلغاء).")
        elif data == "adm_add_prompt":
            admin_state[ADMIN_ID] = "manual_add"
            bot.send_message(call.message.chat.id, "✏️ أرسل: <code>الآيدي العدد</code> (/cancel للإلغاء).")
        return

    if data == "open_recharge":
        bot.answer_callback_query(call.id)
        send_recharge_options(call.message.chat.id, user_id)
        return

    if data == "pay_syria":
        bot.answer_callback_query(call.id)
        waiting_for_receipt[user_id] = "syria"
        bot.send_message(
            call.message.chat.id,
            "🇸🇾 <b>الدفع داخل سوريا (تحويل وحدات)</b>\n\n"
            f"📦 <b>الباقة:</b> {SY_PACK_FILES} ملفات\n"
            f"💵 <b>السعر:</b> {SY_PACK_PRICE}\n\n"
            f"📲 <b>كود الاستلام (اضغط للنسخ):</b>\n<code>{RECEIVER_CODE}</code>\n\n"
            "اطلب <code>*150#</code> وحوّل 4,500 وحدة لهذا الكود، ثم أرسل <b>صورة رسالة التأكيد (Screenshot)</b> هنا فوراً ✅.",
        )
        return

    if data == "pay_crypto":
        bot.answer_callback_query(call.id)
        waiting_for_receipt[user_id] = "crypto"
        bot.send_message(
            call.message.chat.id,
            tr(
                lang,
                "🌍 <b>الدفع العالمي عبر العملات الرقمية (USDT)</b>\n\n"
                f"💎 <b>الباقة الأولى:</b> {CRYPTO_PACK_1_FILES} ملفاً بـ <b>{CRYPTO_PACK_1_USDT}</b>\n"
                f"🔥 <b>الباقة الثانية:</b> {CRYPTO_PACK_2_FILES} ملفاً بـ <b>{CRYPTO_PACK_2_USDT}</b>\n\n"
                "🌐 <b>الشبكة (Network):</b> <code>TRON (TRC-20)</code> فقط!\n"
                "💵 <b>العملة:</b> <code>USDT</code>\n\n"
                f"💼 <b>عنوان المحفظة (اضغط للنسخ):</b>\n<code>{TRON_WALLET}</code>\n\n"
                "📸 <b>بعد التحويل:</b> أرسل هنا <b>صورة الإيصال (Screenshot)</b> أو انسخ وأرسل <b>رقم العملية (TxID)</b> ليتم تفعيل باقتك فوراً ✅.",
                "🌍 <b>Global Payment via Crypto (USDT)</b>\n\n"
                f"💎 <b>Pack 1:</b> {CRYPTO_PACK_1_FILES} Credits — <b>{CRYPTO_PACK_1_USDT}</b>\n"
                f"🔥 <b>Pack 2:</b> {CRYPTO_PACK_2_FILES} Credits — <b>{CRYPTO_PACK_2_USDT}</b>\n\n"
                "🌐 <b>Network:</b> <code>TRON (TRC-20)</code> ONLY!\n"
                "💵 <b>Coin:</b> <code>USDT</code>\n\n"
                f"💼 <b>Wallet Address (Tap to copy):</b>\n<code>{TRON_WALLET}</code>\n\n"
                "📸 <b>After transfer:</b> Send your <b>Screenshot</b> OR paste your <b>Transaction Hash (TxID)</b> right here to get activated ✅.",
            ),
        )
        return

    if data == "ask_followup":
        ctx = last_context.get(user_id)
        if not ctx or ctx["free_left"] <= 0:
            bot.answer_callback_query(call.id, tr(lang, "انتهت الأسئلة المجانية.", "No free follow-ups left."), show_alert=True)
            return
        bot.answer_callback_query(call.id)
        waiting_direct_question.discard(user_id)
        waiting_followup.add(user_id)
        bot.send_message(
            call.message.chat.id,
            tr(
                lang,
                f"💬 اكتب سؤالك حول الملف الآن! <i>(متبقي {ctx['free_left']} أسئلة مجانية)</i>",
                f"💬 Type your question about the file now! <i>({ctx['free_left']} free questions left)</i>",
            ),
        )
        return

    if data == "is_receipt":
        finfo = pending_files.pop(user_id, None)
        if not finfo or finfo.get("kind") != "image":
            bot.answer_callback_query(call.id, tr(lang, "انتهت الجلسة.", "Session expired."), show_alert=True)
            return
        bot.answer_callback_query(call.id)
        send_receipt_to_admin(call.from_user, "crypto" if lang == "en" else "syria", photo_id=finfo["file_id"])
        bot.edit_message_text(
            tr(lang, "✅ تم إرسال إثبات الدفع للإدارة! سيتم التفعيل خلال دقائق.", "✅ Payment proof sent! Credits will be activated shortly."),
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
        )
        return

    if data in ("proc_summary", "proc_cram", "proc_quiz", "proc_both", "proc_translate"):
        if get_credits(user_id) < 1:
            bot.answer_callback_query(call.id, tr(lang, "رصيدك غير كافٍ!", "Insufficient credits!"), show_alert=True)
            return
        finfo = pending_files.pop(user_id, None)
        if not finfo:
            bot.answer_callback_query(call.id, tr(lang, "أرسل الملف مجدداً.", "Please resend the file."), show_alert=True)
            return

        bot.answer_callback_query(call.id)
        status_msg = bot.edit_message_text(
            tr(lang, "⏳ <b>جاري القراءة والمعالجة بالذكاء الاصطناعي...</b>\nانتظر 15-40 ثانية.", "⏳ <b>Processing with AI...</b>\nPlease wait 15-40 seconds."),
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
        )

        if lang == "ar":
            prompts = {
                "proc_summary": "أنت أستاذ جامعي خبير. اقرأ أو استمع للمحتوى المرفق وقدّم باللغة العربية:\n1. ملخصاً شاملاً ومنظماً بأفكار رئيسية.\n2. أهم التعريفات والمصطلحات والقوانين.\n3. نقاط تركيز مهمة للامتحان.",
                "proc_cram": "أنت أستاذ جامعي خبير. الطالب في ليلة الامتحان. قدّم باللغة العربية:\n1. الزبدة وأهم النقاط الحاسمة باختصار وتركيز.\n2. الأرقام والتواريخ والقوانين والمقارنات الأساسية.\n3. تنبيهات سريعة لأسئلة الصح/الخطأ والاختيار.",
                "proc_quiz": "أنت أستاذ جامعي خبير بوضع الأسئلة. بناءً على المحتوى المرفق قدّم باللغة العربية:\n1. 10 أسئلة اختيار من متعدد (MCQ) متدرجة الصعوبة.\n2. 5 أسئلة صح/خطأ أو مقالية قصيرة.\n3. الإجابات النموذجية مع شرح مختصر في النهاية.",
                "proc_translate": "أنت أستاذ جامعي ومترجم علمي محترف. قدّم باللغة العربية المبسطة:\n1. ترجمة وشرحاً كاملاً لأهم فقرات ومفاهيم المحتوى.\n2. قائمة بالمصطلحات العلمية الأجنبية ومعناها بالعربية.\n3. خلاصة مركزة للحفظ والفهم.",
                "proc_both": "أنت أستاذ جامعي خبير. بناءً على المحتوى المرفق قدّم باللغة العربية:\nأولاً: ملخصاً شاملاً ومنظماً.\nثانياً: 10 أسئلة اختيار من متعدد (MCQ) مهمة للامتحان.\nثالثاً: الإجابات الصحيحة مع التوضيح في النهاية.",
            }
        else:
            prompts = {
                "proc_summary": "You are an expert university professor. Analyze the attached content and provide in clear English:\n1. A well-structured comprehensive summary with bullet points.\n2. Key definitions, formulas, and concepts.\n3. High-yield exam focus points.",
                "proc_cram": "You are an expert tutor helping a student cram the night before an exam. Provide in concise English:\n1. Ultra-concise high-yield bullet points.\n2. Key facts, numbers, formulas, and comparisons.\n3. Common exam traps & true/false highlights.",
                "proc_quiz": "You are an expert exam writer. Based on the attached content, provide in English:\n1. 10 well-crafted Multiple Choice Questions (MCQ).\n2. 5 True/False or short-answer questions.\n3. Full Answer Key with brief explanations at the end.",
                "proc_translate": "You are an expert academic translator and tutor. Translate/simplify this material into clear, easy-to-understand English:\n1. Full clear explanation & translation of all key concepts.\n2. Glossary of important technical terms.\n3. Quick study takeaway.",
                "proc_both": "You are an expert university professor. Based on the attached content, provide in clear English:\nPart 1: Well-organized comprehensive summary.\nPart 2: 10 exam-style Multiple Choice Questions (MCQ).\nPart 3: Answer Key with short explanations.",
            }

        prompt = prompts[data]
        try:
            ctx_extra = ""
            if finfo["kind"] == "text":
                ctx_extra = finfo["text"][:8000]
                result_text = call_gemini(prompt, extra_text=finfo["text"])
            else:
                tg_file = bot.get_file(finfo["file_id"])
                file_bytes = bot.download_file(tg_file.file_path)
                if finfo["kind"] == "docx":
                    doc_text = extract_docx_text(file_bytes)
                    ctx_extra = doc_text[:8000]
                    result_text = call_gemini(prompt, extra_text=doc_text)
                else:
                    result_text = call_gemini(prompt, file_bytes=file_bytes, mime_type=finfo["mime_type"])

            new_credits = add_credits(user_id, -1, is_usage=True)
            last_context[user_id] = {
                "context": (ctx_extra + "\n\n---\n" + result_text)[:8000],
                "file_name": finfo["file_name"],
                "free_left": FREE_FOLLOWUPS_PER_FILE,
            }
            bot.delete_message(call.message.chat.id, status_msg.message_id)
            send_long_text(call.message.chat.id, result_text)

            kb = tg_types.InlineKeyboardMarkup()
            kb.add(tg_types.InlineKeyboardButton(tr(lang, "💬 اسأل سؤالاً عن هذا الملف (مجاناً)", "💬 Ask a question about this file (Free)"), callback_data="ask_followup"))
            bot.send_message(
                call.message.chat.id,
                tr(lang, f"✅ تمت المعالجة! رصيدك المتبقي: <b>{new_credits}</b>.", f"✅ Done! Credits left: <b>{new_credits}</b>."),
                reply_markup=kb,
            )
        except Exception as e:
            print(f"File Error: {e}", flush=True)
            bot.edit_message_text(
                tr(lang, "❌ حدث خطأ أثناء المعالجة.\n<b>لم يتم خصم أي نقطة.</b> حاول مجدداً.", "❌ Processing error.\n<b>No credit was deducted.</b> Please try again."),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            try:
                bot.send_message(ADMIN_ID, f"⚠️ <b>تفاصيل الخطأ:</b>\n<code>{html.escape(str(e)[:1200])}</code>")
            except Exception:
                pass
        return

    if data.startswith("approve_") or data.startswith("reject_"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "Admin only.", show_alert=True)
            return

        parts = data.split("_")
        target_id = int(parts[1])
        t_lang = get_user_lang(target_id)
        has_photo = bool(call.message.photo)

        if data.startswith("approve_"):
            amount = int(parts[2])
            new_balance = add_credits(target_id, amount, is_recharge=True)
            bot.answer_callback_query(call.id, f"تم تفعيل {amount} ملف!")
            new_text = (call.message.caption or call.message.text or "") + f"\n\n✅ <b>تم التفعيل (+{amount} ملف)</b>"
            if has_photo:
                bot.edit_message_caption(caption=new_text, chat_id=call.message.chat.id, message_id=call.message.message_id)
            else:
                bot.edit_message_text(text=new_text, chat_id=call.message.chat.id, message_id=call.message.message_id)
            try:
                bot.send_message(
                    target_id,
                    tr(
                        t_lang,
                        f"🎉 <b>مبروك! تم قبول طلب الشحن الخاص بك.</b>\nتمت إضافة <b>{amount} ملفات</b> لرصيدك.\n💰 رصيدك الحالي: <b>{new_balance}</b>.",
                        f"🎉 <b>Payment Approved!</b>\n<b>{amount} credits</b> have been added to your account.\n💰 Current balance: <b>{new_balance}</b>.",
                    ),
                )
            except Exception:
                pass
        else:
            bot.answer_callback_query(call.id, "تم الرفض.")
            new_text = (call.message.caption or call.message.text or "") + "\n\n❌ <b>تم رفض الطلب</b>"
            if has_photo:
                bot.edit_message_caption(caption=new_text, chat_id=call.message.chat.id, message_id=call.message.message_id)
            else:
                bot.edit_message_text(text=new_text, chat_id=call.message.chat.id, message_id=call.message.message_id)
            try:
                bot.send_message(
                    target_id,
                    tr(
                        t_lang,
                        "❌ عذراً، لم يتم تأكيد الدفع. يرجى التأكد وإعادة المحاولة.",
                        "❌ Sorry, your payment could not be verified. Please double-check and try again.",
                    ),
                )
            except Exception:
                pass

if __name__ == "__main__":
    print("Study Bot started successfully...", flush=True)
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
