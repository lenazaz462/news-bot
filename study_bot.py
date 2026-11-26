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

RECEIVER_CODE = "60874600"

FREE_START_CREDITS = 1
PACK_FILES = 10
PACK_PRICE_TEXT = "12,000 ل.س قديمة (أو 120 ل.س جديدة)"
MAX_FILE_MB = 15

if not STUDY_BOT_TOKEN or not GEMINI_API_KEY:
    raise ValueError("يرجى إضافة STUDY_BOT_TOKEN و GEMINI_API_KEY في متغيرات البيئة.")

bot = telebot.TeleBot(STUDY_BOT_TOKEN, parse_mode="HTML", num_threads=8)

# ================= قاعدة البيانات (Neon PostgreSQL أو SQLite احتياطياً) =================
SQLITE_PATH = "study_users.db"
db_lock = threading.Lock()
USE_POSTGRES = False
DB_STATUS_MSG = "SQLite (مؤقتة)"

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
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
        with sqlite3.connect(SQLITE_PATH) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    credits INTEGER NOT NULL DEFAULT 0,
                    total_used INTEGER NOT NULL DEFAULT 0,
                    total_recharged INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()

def register_user_if_new(user_id: int) -> bool:
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = %s", (user_id,))
            if cur.fetchone() is None:
                cur.execute(
                    "INSERT INTO users (user_id, credits) VALUES (%s, %s) ON CONFLICT (user_id) DO NOTHING",
                    (user_id, FREE_START_CREDITS),
                )
                conn.commit()
                return True
            return False
        finally:
            conn.close()

    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
            if cur.fetchone() is None:
                cur.execute(
                    "INSERT INTO users (user_id, credits) VALUES (?, ?)",
                    (user_id, FREE_START_CREDITS),
                )
                conn.commit()
                return True
            return False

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
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            return int(row[0]) if row else 0

def get_user_info(user_id: int):
    if USE_POSTGRES:
        conn = get_pg_conn()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT credits, total_used, total_recharged FROM users WHERE user_id = %s",
                (user_id,),
            )
            return cur.fetchone()
        finally:
            conn.close()

    with db_lock:
        with sqlite3.connect(SQLITE_PATH) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT credits, total_used, total_recharged FROM users WHERE user_id = ?",
                (user_id,),
            )
            return cur.fetchone()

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
    query = "SELECT COUNT(*), COALESCE(SUM(credits), 0), COALESCE(SUM(total_used), 0), COALESCE(SUM(total_recharged), 0) FROM users"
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
            cur = conn.cursor()
            cur.execute(query)
            return cur.fetchone()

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
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM users")
            return [int(r[0]) for r in cur.fetchall()]

init_db()

pending_files = {}
waiting_for_receipt = set()
admin_state = {}  # ADMIN_ID -> None | "broadcast" | "manual_add"

# ================= استخراج نص ملفات Word (.docx) =================
def extract_docx_text(docx_bytes: bytes) -> str:
    if not zipfile.is_zipfile(io.BytesIO(docx_bytes)):
        raise ValueError("ملف Word قديم (.doc) أو غير صالح. يرجى حفظه بصيغة .docx أو PDF.")
    texts = []
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as z:
        if "word/document.xml" not in z.namelist():
            raise ValueError("ملف Word لا يحتوي على نص مقروء.")
        xml_content = z.read("word/document.xml")
        tree = ET.fromstring(xml_content)
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        for p in tree.iter(f"{ns}p"):
            p_texts = [t.text for t in p.iter(f"{ns}t") if t.text]
            if p_texts:
                texts.append("".join(p_texts))
    result = "\n".join(texts).strip()
    if not result:
        raise ValueError("ملف Word فارغ أو يحتوي على صور فقط (حوّله إلى PDF).")
    return result

# ================= جلب الموديلات المتاحة تلقائياً من جوجل =================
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

# ================= الاتصال المباشر بـ Gemini API =================
def call_gemini(prompt: str, file_bytes: bytes = None, mime_type: str = None, extra_text: str = None) -> str:
    headers = {
        "Content-Type": "application/json",
        "X-goog-api-key": GEMINI_API_KEY,
    }

    parts = []
    if file_bytes and mime_type:
        b64_data = base64.b64encode(file_bytes).decode("utf-8")
        parts.append({
            "inlineData": {
                "mimeType": mime_type,
                "data": b64_data,
            }
        })

    full_prompt = prompt
    if extra_text:
        full_prompt = f"{prompt}\n\n--- محتوى الملف ---\n{extra_text}"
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
            resp = requests.post(url, headers=headers, json=payload, timeout=(15, 75))
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    res_parts = candidates[0].get("content", {}).get("parts", [])
                    text = "".join(
                        p.get("text", "") for p in res_parts if not p.get("thought")
                    ).strip()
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

    raise RuntimeError("\n".join(errors) or "فشل الاتصال بـ Gemini")

# ================= القوائم والدوال المساعدة =================
def main_menu_keyboard():
    kb = tg_types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("📄 إرسال ملف / صورة", "💰 رصيدي")
    kb.row("💳 شحن الرصيد", "ℹ️ طريقة الاستخدام")
    return kb

def admin_menu_keyboard():
    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        tg_types.InlineKeyboardButton("📊 إحصائيات البوت", callback_data="adm_stats"),
        tg_types.InlineKeyboardButton("📢 إرسال رسالة جماعية للطلاب", callback_data="adm_broadcast"),
        tg_types.InlineKeyboardButton("➕ شحن / تعديل رصيد طالب", callback_data="adm_add_prompt"),
    )
    return kb

def send_long_text(chat_id: int, text: str):
    chunk_size = 3800
    for i in range(0, len(text), chunk_size):
        bot.send_message(chat_id, text[i:i + chunk_size], parse_mode=None)

def send_recharge_info(chat_id: int, user_id: int):
    register_user_if_new(user_id)
    waiting_for_receipt.add(user_id)

    text = (
        "💳 <b>شحن رصيد البوت (تحويل وحدات)</b>\n\n"
        f"📦 <b>الباقة:</b> {PACK_FILES} ملفات\n"
        f"💵 <b>السعر:</b> {PACK_PRICE_TEXT}\n\n"
        "📲 <b>كود التحويل (اضغط على الرقم للنسخ):</b>\n"
        f"<code>{RECEIVER_CODE}</code>\n\n"
        "📝 <b>طريقة التحويل:</b>\n"
        "اطلب كود تحويل الوحدات <code>*150#</code> واختر تحويل وحدات، ثم الصق الكود أعلاه والمبلغ (12,000 وحدة).\n\n"
        "📸 <b>الخطوة الأخيرة:</b>\n"
        "أرسل هنا صورة (Screenshot) لرسالة تأكيد التحويل ليتم تفعيل رصيدك فوراً ✅."
    )
    bot.send_message(chat_id, text)

def send_receipt_to_admin(user, photo_id: str):
    user_id = user.id
    user_name = html.escape(user.full_name or "بدون اسم")
    username = f"@{user.username}" if user.username else "لا يوجد معرف"

    admin_caption = (
        "🔔 <b>طلب شحن رصيد جديد!</b>\n\n"
        f"👤 الطالب: {user_name}\n"
        f"🔗 المعرف: {html.escape(username)}\n"
        f"🆔 الآيدي: <code>{user_id}</code>\n"
        f"📦 الباقة المطلوبة: {PACK_FILES} ملفات ({PACK_PRICE_TEXT})"
    )

    kb = tg_types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        tg_types.InlineKeyboardButton(f"✅ تفعيل {PACK_FILES} ملفات", callback_data=f"approve_{user_id}_{PACK_FILES}"),
        tg_types.InlineKeyboardButton("❌ رفض الطلب", callback_data=f"reject_{user_id}"),
    )
    bot.send_photo(ADMIN_ID, photo_id, caption=admin_caption, reply_markup=kb)

# ================= أوامر الأدمن =================
@bot.message_handler(commands=["admin"])
def handle_admin(message):
    if message.from_user.id != ADMIN_ID:
        return
    admin_state[ADMIN_ID] = None
    bot.send_message(
        message.chat.id,
        "👑 <b>لوحة تحكم الأدمن</b>\n\n"
        f"🗄 <b>حالة قاعدة البيانات:</b> {html.escape(DB_STATUS_MSG)}\n\n"
        "📌 <b>أوامر سريعة:</b>\n"
        "• <code>/add الآيدي العدد</code> — لشحن أو خصم رصيد طالب\n"
        "• <code>/user الآيدي</code> — لمعرفة رصيد واستهلاك طالب\n"
        "• <code>/cancel</code> — لإلغاء أي وضع حالي",
        reply_markup=admin_menu_keyboard(),
    )

@bot.message_handler(commands=["cancel"])
def handle_cancel(message):
    if message.from_user.id != ADMIN_ID:
        return
    admin_state[ADMIN_ID] = None
    bot.reply_to(message, "✅ تم إلغاء العملية الحالية.")

@bot.message_handler(commands=["add"])
def handle_cmd_add(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 3:
        bot.reply_to(message, "⚠️ الصيغة الصحيحة:\n<code>/add 1706002329 10</code>")
        return
    try:
        target_id = int(parts[1])
        amount = int(parts[2])
    except ValueError:
        bot.reply_to(message, "⚠️ يرجى إدخال أرقام صحيحة فقط.")
        return

    new_bal = add_credits(target_id, amount, is_recharge=(amount > 0))
    bot.reply_to(
        message,
        f"✅ تم تحديث رصيد الطالب <code>{target_id}</code> بمقدار <b>{amount:+d}</b>.\n"
        f"💰 رصيده الجديد: <b>{new_bal}</b> ملف.",
    )
    if amount > 0:
        try:
            bot.send_message(
                target_id,
                f"🎁 تمت إضافة <b>{amount} ملفات</b> إلى رصيدك من قِبل الإدارة!\n"
                f"💰 رصيدك الحالي: <b>{new_bal}</b> ملف.",
            )
        except Exception:
            pass

@bot.message_handler(commands=["user"])
def handle_cmd_user(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 2:
        bot.reply_to(message, "⚠️ الصيغة الصحيحة:\n<code>/user 1706002329</code>")
        return
    try:
        target_id = int(parts[1])
    except ValueError:
        bot.reply_to(message, "⚠️ يرجى إدخال آيدي صحيح.")
        return

    info = get_user_info(target_id)
    if not info:
        bot.reply_to(message, "❌ هذا الطالب غير مسجل في البوت بعد.")
        return
    bot.reply_to(
        message,
        f"👤 <b>بيانات الطالب:</b> <code>{target_id}</code>\n\n"
        f"💰 الرصيد المتبقي: <b>{info[0]}</b> ملف\n"
        f"📄 الملفات المستخدمة: <b>{info[1]}</b>\n"
        f"💳 إجمالي ما شحنه: <b>{info[2]}</b>",
    )

# ================= الأوامر العادية =================
@bot.message_handler(commands=["start"])
def handle_start(message):
    user_id = message.from_user.id
    is_new = register_user_if_new(user_id)
    credits = get_credits(user_id)

    welcome = (
        f"أهلاً بك يا <b>{html.escape(message.from_user.first_name or 'طالبنا العزيز')}</b> 🎓\n\n"
        "أنا بوت <b>مساعد الطالب الذكي</b> لتلخيص المحاضرات وتوليد أسئلة امتحانية.\n"
        "✅ أدعم ملفات: <b>PDF</b>، وملفات <b>Word (.docx)</b>، و<b>الصور</b>.\n\n"
    )
    if is_new:
        welcome += "🎁 <b>هدية الترحيب:</b> تم منحك <b>ملف واحد مجاني</b> للتجربة!\n"
    welcome += (
        f"💰 رصيدك الحالي: <b>{credits}</b> ملف.\n\n"
        "📌 أرسل لي الآن أي ملف أو صورة وسأقوم بتلخيصه وتوليد أسئلة منه."
    )
    bot.send_message(message.chat.id, welcome, reply_markup=main_menu_keyboard())

@bot.message_handler(func=lambda m: m.text == "💰 رصيدي")
def handle_balance(message):
    register_user_if_new(message.from_user.id)
    credits = get_credits(message.from_user.id)
    bot.send_message(
        message.chat.id,
        f"💰 رصيدك الحالي هو: <b>{credits}</b> ملف/صورة متاحة.\n\n"
        "لشحن الرصيد اضغط على زر <b>💳 شحن الرصيد</b>.",
    )

@bot.message_handler(func=lambda m: m.text in ("📄 إرسال ملف / صورة", "📄 إرسال ملف PDF"))
def handle_ask_file(message):
    bot.send_message(
        message.chat.id,
        f"📎 قم بإرسال أي ملف <b>PDF</b> أو <b>Word (.docx)</b> أو <b>صورة محاضرة</b> هنا مباشرة (بحد أقصى {MAX_FILE_MB} ميغابايت).",
    )

@bot.message_handler(func=lambda m: m.text == "ℹ️ طريقة الاستخدام")
def handle_help(message):
    bot.send_message(
        message.chat.id,
        "📖 <b>طريقة استخدام البوت:</b>\n\n"
        "1️⃣ أرسل أي ملف <b>PDF</b> أو <b>Word (.docx)</b> أو <b>صورة</b> لمحاضرتك.\n"
        "2️⃣ اختر نوع المعالجة (تلخيص شامل، أسئلة امتحانية، أو الاثنين معاً).\n"
        f"3️⃣ أول ملف مجاني 🎁، وبعدها باقة <b>{PACK_FILES} ملفات</b> بـ <b>{PACK_PRICE_TEXT}</b>.",
    )

@bot.message_handler(func=lambda m: m.text == "💳 شحن الرصيد")
def handle_recharge(message):
    send_recharge_info(message.chat.id, message.from_user.id)

# ================= استقبال الملفات =================
@bot.message_handler(content_types=["document"])
def handle_document(message):
    user_id = message.from_user.id
    register_user_if_new(user_id)
    doc = message.document
    fname = (doc.file_name or "").lower()
    mime = (doc.mime_type or "").lower()

    if mime == "application/pdf" or fname.endswith(".pdf"):
        kind, final_mime = "pdf", "application/pdf"
    elif fname.endswith(".docx") or "wordprocessingml" in mime:
        kind, final_mime = "docx", "docx"
    elif fname.endswith(".doc") or mime == "application/msword":
        bot.reply_to(message, "⚠️ صيغة <b>.doc</b> القديمة غير مدعومة، يرجى حفظ الملف بصيغة <b>.docx</b> أو <b>PDF</b> وإرساله.")
        return
    elif mime.startswith("image/") or fname.endswith((".jpg", ".jpeg", ".png", ".webp")):
        kind = "image"
        final_mime = mime if mime.startswith("image/") else "image/jpeg"
    else:
        bot.reply_to(message, "⚠️ يرجى إرسال ملف بصيغة <b>PDF</b> أو <b>Word (.docx)</b> أو <b>صورة</b> فقط.")
        return

    if doc.file_size and doc.file_size > MAX_FILE_MB * 1024 * 1024:
        bot.reply_to(message, f"⚠️ حجم الملف كبير جداً! الحد الأقصى هو {MAX_FILE_MB} ميغابايت.")
        return

    credits = get_credits(user_id)
    if credits < 1:
        kb = tg_types.InlineKeyboardMarkup()
        kb.add(tg_types.InlineKeyboardButton("💳 شحن 10 ملفات الآن", callback_data="open_recharge"))
        bot.reply_to(
            message,
            "❌ <b>رصيدك انتهى (0 ملفات)!</b>\n\n"
            f"يمكنك شحن <b>{PACK_FILES} ملفات</b> بـ <b>{PACK_PRICE_TEXT}</b>.",
            reply_markup=kb,
        )
        return

    pending_files[user_id] = {
        "file_id": doc.file_id,
        "file_name": doc.file_name or "file",
        "kind": kind,
        "mime_type": final_mime,
    }

    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        tg_types.InlineKeyboardButton("📝 تلخيص شامل ومنظم (1 نقطة)", callback_data="proc_summary"),
        tg_types.InlineKeyboardButton("❓ توليد أسئلة امتحانية + حلها (1 نقطة)", callback_data="proc_quiz"),
        tg_types.InlineKeyboardButton("🔥 تلخيص + أسئلة معاً (1 نقطة)", callback_data="proc_both"),
    )
    bot.reply_to(
        message,
        f"📄 تم استلام الملف: <b>{html.escape(doc.file_name or 'ملف')}</b>\n"
        f"💰 رصيدك الحالي: <b>{credits}</b>\n\n"
        "اختر العملية المطلوبة:",
        reply_markup=kb,
    )

# ================= استقبال الصور =================
@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    user_id = message.from_user.id
    photo_id = message.photo[-1].file_id

    # وضع الإذاعة بالصورة للأدمن
    if user_id == ADMIN_ID and admin_state.get(ADMIN_ID) == "broadcast":
        admin_state[ADMIN_ID] = None
        caption = message.caption or ""
        user_ids = get_all_user_ids()
        sent, failed = 0, 0
        status = bot.reply_to(message, f"⏳ جاري إرسال الإذاعة إلى {len(user_ids)} طالب...")
        for uid in user_ids:
            try:
                bot.send_photo(uid, photo_id, caption=caption, parse_mode=None)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)
        bot.edit_message_text(
            f"✅ <b>اكتملت الإذاعة!</b>\n📩 وصلت إلى: <b>{sent}</b> طالب\n❌ لم تصل: <b>{failed}</b>",
            chat_id=status.chat.id,
            message_id=status.message_id,
        )
        return

    register_user_if_new(user_id)

    if user_id in waiting_for_receipt:
        waiting_for_receipt.discard(user_id)
        send_receipt_to_admin(message.from_user, photo_id)
        bot.reply_to(
            message,
            "✅ <b>تم استلام إثبات التحويل بنجاح!</b>\n"
            "سيتم مراجعة الطلب وتفعيل رصيدك خلال دقائق وستصلك رسالة تأكيد فوراً.",
        )
        return

    credits = get_credits(user_id)
    pending_files[user_id] = {
        "file_id": photo_id,
        "file_name": "image.jpg",
        "kind": "image",
        "mime_type": "image/jpeg",
    }

    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    if credits >= 1:
        kb.add(
            tg_types.InlineKeyboardButton("📝 تلخيص وشرح الصورة (1 نقطة)", callback_data="proc_summary"),
            tg_types.InlineKeyboardButton("❓ توليد أسئلة من الصورة (1 نقطة)", callback_data="proc_quiz"),
            tg_types.InlineKeyboardButton("🔥 شرح + أسئلة معاً (1 نقطة)", callback_data="proc_both"),
        )
    else:
        kb.add(tg_types.InlineKeyboardButton("💳 شحن 10 ملفات الآن", callback_data="open_recharge"))

    kb.add(tg_types.InlineKeyboardButton("🧾 لا، هذه صورة تحويل وحدات (للشحن)", callback_data="is_receipt"))

    bot.reply_to(
        message,
        f"🖼 تم استلام الصورة!\n💰 رصيدك الحالي: <b>{credits}</b>\n\n"
        "اختر ما تريد فعله بهذه الصورة:",
        reply_markup=kb,
    )

# ================= استقبال إدخال الأدمن (إذاعة أو شحن يدوي) =================
@bot.message_handler(func=lambda m: m.from_user.id == ADMIN_ID and admin_state.get(ADMIN_ID) is not None, content_types=["text"])
def handle_admin_input(message):
    state = admin_state.get(ADMIN_ID)
    admin_state[ADMIN_ID] = None

    if state == "broadcast":
        user_ids = get_all_user_ids()
        sent, failed = 0, 0
        status = bot.reply_to(message, f"⏳ جاري إرسال الإذاعة إلى {len(user_ids)} طالب...")
        for uid in user_ids:
            try:
                bot.send_message(uid, message.text, parse_mode=None)
                sent += 1
            except Exception:
                failed += 1
            time.sleep(0.05)
        bot.edit_message_text(
            f"✅ <b>اكتملت الإذاعة!</b>\n📩 وصلت إلى: <b>{sent}</b> طالب\n❌ لم تصل: <b>{failed}</b>",
            chat_id=status.chat.id,
            message_id=status.message_id,
        )
        return

    if state == "manual_add":
        parts = message.text.strip().split()
        if len(parts) != 2:
            bot.reply_to(message, "⚠️ صيغة غير صحيحة. أرسل: <code>الآيدي العدد</code> أو استخدم <code>/add الآيدي العدد</code>")
            return
        try:
            target_id = int(parts[0])
            amount = int(parts[1])
        except ValueError:
            bot.reply_to(message, "⚠️ يرجى إدخال أرقام صحيحة فقط.")
            return

        new_bal = add_credits(target_id, amount, is_recharge=(amount > 0))
        bot.reply_to(
            message,
            f"✅ تم تعديل رصيد الطالب <code>{target_id}</code> بمقدار <b>{amount:+d}</b>.\n"
            f"💰 رصيده الحالي: <b>{new_bal}</b> ملف.",
        )
        if amount > 0:
            try:
                bot.send_message(
                    target_id,
                    f"🎁 تمت إضافة <b>{amount} ملفات</b> إلى رصيدك من قِبل الإدارة!\n"
                    f"💰 رصيدك الحالي: <b>{new_bal}</b> ملف.",
                )
            except Exception:
                pass

# ================= معالجة الأزرار =================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    data = call.data
    user_id = call.from_user.id

    # أزرار لوحة الأدمن
    if data in ("adm_stats", "adm_broadcast", "adm_add_prompt"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "مخصص للإدارة فقط.", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        if data == "adm_stats":
            total_users, total_credits, total_used, total_rech = get_stats()
            bot.send_message(
                call.message.chat.id,
                "📊 <b>إحصائيات البوت الحالية:</b>\n\n"
                f"👥 إجمالي الطلاب: <b>{total_users}</b>\n"
                f"📄 الملفات المعالجة: <b>{total_used}</b>\n"
                f"💳 النقاط المشحونة: <b>{total_rech}</b>\n"
                f"💰 الأرصدة المتوفرة حالياً: <b>{total_credits}</b>\n"
                f"🗄 قاعدة البيانات: <b>{html.escape(DB_STATUS_MSG)}</b>",
            )
        elif data == "adm_broadcast":
            admin_state[ADMIN_ID] = "broadcast"
            bot.send_message(
                call.message.chat.id,
                "📢 <b>وضع الإذاعة:</b>\nأرسل الآن الرسالة النصية (أو صورة مع وصف) وسيتم إرسالها لجميع الطلاب.\nأو أرسل /cancel للإلغاء.",
            )
        elif data == "adm_add_prompt":
            admin_state[ADMIN_ID] = "manual_add"
            bot.send_message(
                call.message.chat.id,
                "✏️ <b>شحن / خصم يدوي:</b>\nأرسل الآن الآيدي ثم مسافة ثم العدد (مثال: <code>1706002329 10</code>).\nأو أرسل /cancel للإلغاء.",
            )
        return

    if data == "open_recharge":
        bot.answer_callback_query(call.id)
        send_recharge_info(call.message.chat.id, user_id)
        return

    if data == "is_receipt":
        file_info = pending_files.pop(user_id, None)
        if not file_info or file_info.get("kind") != "image":
            bot.answer_callback_query(call.id, "انتهت الجلسة، اضغط شحن الرصيد وأرسل الصورة مجدداً.", show_alert=True)
            return
        bot.answer_callback_query(call.id, "تم إرسال الصورة للإدارة!")
        send_receipt_to_admin(call.from_user, file_info["file_id"])
        bot.edit_message_text(
            "✅ <b>تم إرسال إثبات التحويل للإدارة بنجاح!</b>\n"
            "سيتم مراجعة الطلب وتفعيل رصيدك خلال دقائق وستصلك رسالة تأكيد فوراً.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
        )
        return

    if data in ("proc_summary", "proc_quiz", "proc_both"):
        if get_credits(user_id) < 1:
            bot.answer_callback_query(call.id, "رصيدك غير كافٍ!", show_alert=True)
            return

        finfo = pending_files.pop(user_id, None)
        if not finfo:
            bot.answer_callback_query(call.id, "انتهت صلاحية الجلسة، أرسل الملف مجدداً.", show_alert=True)
            return

        bot.answer_callback_query(call.id, "جاري المعالجة...")
        status_msg = bot.edit_message_text(
            "⏳ <b>جاري القراءة والمعالجة بالذكاء الاصطناعي...</b>\nانتظر 15-40 ثانية.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
        )

        if data == "proc_summary":
            prompt = (
                "أنت أستاذ جامعي ومساعد دراسي خبير. اقرأ المحتوى المرفق بالكامل وقدّم باللغة العربية:\n"
                "1. ملخصاً وشرحاً شاملاً ومنظماً بأفكار رئيسية ونقاط واضحة.\n"
                "2. أهم التعريفات والمصطلحات والقوانين.\n"
                "3. نقاط تركيز مهمة للامتحان."
            )
        elif data == "proc_quiz":
            prompt = (
                "أنت أستاذ جامعي خبير بوضع الأسئلة. بناءً على المحتوى المرفق:\n"
                "1. أنشئ 10 أسئلة اختيار من متعدد (MCQ) متدرجة الصعوبة.\n"
                "2. أنشئ 5 أسئلة صح أو خطأ أو مقالية قصيرة.\n"
                "3. ضع الإجابات النموذجية مع شرح مختصر في النهاية."
            )
        else:
            prompt = (
                "أنت أستاذ جامعي خبير. بناءً على المحتوى المرفق قدّم باللغة العربية:\n"
                "أولاً: ملخصاً وشرحاً شاملاً ومنظماً لأهم أفكار وتعريفات المحتوى.\n"
                "ثانياً: 10 أسئلة اختيار من متعدد (MCQ) مهمة للامتحان.\n"
                "ثالثاً: الإجابات الصحيحة مع توضيح سريع في النهاية."
            )

        try:
            tg_file = bot.get_file(finfo["file_id"])
            file_bytes = bot.download_file(tg_file.file_path)

            if finfo["kind"] == "docx":
                doc_text = extract_docx_text(file_bytes)
                result_text = call_gemini(prompt, extra_text=doc_text)
            else:
                result_text = call_gemini(prompt, file_bytes=file_bytes, mime_type=finfo["mime_type"])

            new_credits = add_credits(user_id, -1, is_usage=True)
            bot.delete_message(call.message.chat.id, status_msg.message_id)
            send_long_text(call.message.chat.id, result_text)
            bot.send_message(
                call.message.chat.id,
                f"✅ تمت المعالجة بنجاح! رصيدك المتبقي: <b>{new_credits}</b> ملف.",
            )
        except Exception as e:
            print(f"File Error: {e}", flush=True)
            bot.edit_message_text(
                "❌ حدث خطأ أثناء قراءة الملف أو الصورة.\n<b>لم يتم خصم أي نقطة من رصيدك.</b> حاول مرة أخرى.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            try:
                err_short = html.escape(str(e)[:1200])
                bot.send_message(ADMIN_ID, f"⚠️ <b>تفاصيل الخطأ:</b>\n<code>{err_short}</code>")
            except Exception:
                pass
        return

    if data.startswith("approve_") or data.startswith("reject_"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "مخصص للإدارة فقط.", show_alert=True)
            return

        parts = data.split("_")
        target_id = int(parts[1])

        if data.startswith("approve_"):
            amount = int(parts[2])
            new_balance = add_credits(target_id, amount, is_recharge=True)
            bot.answer_callback_query(call.id, f"تم تفعيل {amount} ملفات!")
            bot.edit_message_caption(
                caption=call.message.caption + f"\n\n✅ <b>تم التفعيل بنجاح (+{amount} ملفات)</b>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            try:
                bot.send_message(
                    target_id,
                    f"🎉 <b>مبروك! تم قبول طلب الشحن الخاص بك.</b>\n"
                    f"تمت إضافة <b>{amount} ملفات</b> لرصيدك.\n"
                    f"💰 رصيدك الحالي: <b>{new_balance}</b> ملف.",
                )
            except Exception:
                pass
        else:
            bot.answer_callback_query(call.id, "تم رفض الطلب.")
            bot.edit_message_caption(
                caption=call.message.caption + "\n\n❌ <b>تم رفض الطلب</b>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            try:
                bot.send_message(
                    target_id,
                    "❌ عذراً، تم رفض طلب الشحن لعدم وضوح الإثبات أو عدم وصول التحويل.\nيرجى التأكد والمحاولة مرة أخرى.",
                )
            except Exception:
                pass

if __name__ == "__main__":
    print("Study Bot started successfully...", flush=True)
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
