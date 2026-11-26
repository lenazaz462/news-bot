import os
import html
import base64
import sqlite3
import threading
import requests
import telebot
from telebot import types as tg_types

# ================= الإعدادات الأساسية =================
STUDY_BOT_TOKEN = os.environ.get("STUDY_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1706002329"))

RECEIVER_CODE = "60874600"

FREE_START_CREDITS = 1
PACK_FILES = 10
PACK_PRICE_TEXT = "12,000 ل.س قديمة (أو 120 ل.س جديدة)"
MAX_PDF_MB = 15

if not STUDY_BOT_TOKEN or not GEMINI_API_KEY:
    raise ValueError("يرجى إضافة STUDY_BOT_TOKEN و GEMINI_API_KEY في متغيرات البيئة.")

bot = telebot.TeleBot(STUDY_BOT_TOKEN, parse_mode="HTML")

# ================= الاتصال المباشر بـ Gemini API =================
def call_gemini_pdf(pdf_bytes: bytes, prompt: str) -> str:
    b64_pdf = base64.b64encode(pdf_bytes).decode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-goog-api-key": GEMINI_API_KEY,
    }
    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "inlineData": {
                            "mimeType": "application/pdf",
                            "data": b64_pdf,
                        }
                    },
                    {"text": prompt},
                ]
            }
        ]
    }

    last_err = ""
    for model_name in ("gemini-flash-latest", "gemini-2.5-flash", "gemini-2.0-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=120)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    text = "".join(
                        p.get("text", "") for p in parts if not p.get("thought")
                    ).strip()
                    if text:
                        return text
                last_err = f"{model_name}: Empty response"
            else:
                last_err = f"{model_name} HTTP {resp.status_code}: {resp.text[:500]}"
                print(last_err, flush=True)
        except Exception as e:
            last_err = f"{model_name} Exception: {e}"
            print(last_err, flush=True)

    raise RuntimeError(last_err or "فشل الاتصال بـ Gemini")

# ================= قاعدة البيانات =================
DB_PATH = "study_users.db"
db_lock = threading.Lock()

def init_db():
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    credits INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.commit()

def register_user_if_new(user_id: int) -> bool:
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO users (user_id, credits) VALUES (?, ?)",
                    (user_id, FREE_START_CREDITS),
                )
                conn.commit()
                return True
            return False

def get_credits(user_id: int) -> int:
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            return row[0] if row else 0

def add_credits(user_id: int, amount: int) -> int:
    with db_lock:
        with sqlite3.connect(DB_PATH) as conn:
            cur = conn.cursor()
            cur.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
            if row is None:
                new_val = max(0, amount)
                cur.execute("INSERT INTO users (user_id, credits) VALUES (?, ?)", (user_id, new_val))
            else:
                new_val = max(0, row[0] + amount)
                cur.execute("UPDATE users SET credits = ? WHERE user_id = ?", (new_val, user_id))
            conn.commit()
            return new_val

init_db()

pending_pdfs = {}
waiting_for_receipt = set()

# ================= القوائم =================
def main_menu_keyboard():
    kb = tg_types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("📄 إرسال ملف PDF", "💰 رصيدي")
    kb.row("💳 شحن الرصيد", "ℹ️ طريقة الاستخدام")
    return kb

def send_long_text(chat_id: int, text: str):
    chunk_size = 3800
    for i in range(0, len(text), chunk_size):
        bot.send_message(chat_id, text[i:i + chunk_size], parse_mode=None)

# ================= الأوامر =================
@bot.message_handler(commands=["start"])
def handle_start(message):
    user_id = message.from_user.id
    is_new = register_user_if_new(user_id)
    credits = get_credits(user_id)

    welcome = (
        f"أهلاً بك يا <b>{html.escape(message.from_user.first_name or 'طالبنا العزيز')}</b> 🎓\n\n"
        "أنا بوت <b>مساعد الطالب الذكي</b> لتلخيص محاضرات الـ PDF وتوليد أسئلة امتحانية.\n\n"
    )
    if is_new:
        welcome += "🎁 <b>هدية الترحيب:</b> تم منحك <b>ملف واحد مجاني</b> للتجربة!\n"
    welcome += (
        f"💰 رصيدك الحالي: <b>{credits}</b> ملف.\n\n"
        "📌 أرسل لي الآن أي ملف <b>PDF</b> وسأقوم بتلخيصه وتوليد أسئلة منه."
    )
    bot.send_message(message.chat.id, welcome, reply_markup=main_menu_keyboard())

@bot.message_handler(func=lambda m: m.text == "💰 رصيدي")
def handle_balance(message):
    register_user_if_new(message.from_user.id)
    credits = get_credits(message.from_user.id)
    bot.send_message(
        message.chat.id,
        f"💰 رصيدك الحالي هو: <b>{credits}</b> ملف متاح.\n\n"
        "لشحن الرصيد اضغط على زر <b>💳 شحن الرصيد</b>.",
    )

@bot.message_handler(func=lambda m: m.text == "📄 إرسال ملف PDF")
def handle_ask_pdf(message):
    bot.send_message(
        message.chat.id,
        f"📎 قم بإرفاق ملف <b>PDF</b> هنا مباشرة (بحد أقصى {MAX_PDF_MB} ميغابايت).",
    )

@bot.message_handler(func=lambda m: m.text == "ℹ️ طريقة الاستخدام")
def handle_help(message):
    bot.send_message(
        message.chat.id,
        "📖 <b>طريقة استخدام البوت:</b>\n\n"
        "1️⃣ أرسل أي ملف PDF لمحاضرتك أو كتابك.\n"
        "2️⃣ اختر نوع المعالجة (تلخيص شامل، أسئلة امتحانية، أو الاثنين معاً).\n"
        f"3️⃣ أول ملف مجاني 🎁، وبعدها باقة <b>{PACK_FILES} ملفات</b> بـ <b>{PACK_PRICE_TEXT}</b>.",
    )

@bot.message_handler(func=lambda m: m.text == "💳 شحن الرصيد")
def handle_recharge(message):
    user_id = message.from_user.id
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
    bot.send_message(message.chat.id, text)

# ================= استقبال PDF =================
@bot.message_handler(content_types=["document"])
def handle_document(message):
    user_id = message.from_user.id
    register_user_if_new(user_id)
    doc = message.document

    is_pdf = (doc.mime_type == "application/pdf") or (
        doc.file_name and doc.file_name.lower().endswith(".pdf")
    )
    if not is_pdf:
        bot.reply_to(message, "⚠️ يرجى إرسال ملف بصيغة <b>PDF</b> فقط.")
        return

    if doc.file_size and doc.file_size > MAX_PDF_MB * 1024 * 1024:
        bot.reply_to(message, f"⚠️ حجم الملف كبير جداً! الحد الأقصى هو {MAX_PDF_MB} ميغابايت.")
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

    pending_pdfs[user_id] = {
        "file_id": doc.file_id,
        "file_name": doc.file_name or "document.pdf",
    }

    kb = tg_types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        tg_types.InlineKeyboardButton("📝 تلخيص شامل ومنظم (1 نقطة)", callback_data="pdf_summary"),
        tg_types.InlineKeyboardButton("❓ توليد أسئلة امتحانية + حلها (1 نقطة)", callback_data="pdf_quiz"),
        tg_types.InlineKeyboardButton("🔥 تلخيص + أسئلة معاً (1 نقطة)", callback_data="pdf_both"),
    )
    bot.reply_to(
        message,
        f"📄 تم استلام الملف: <b>{html.escape(doc.file_name or 'PDF')}</b>\n"
        f"💰 رصيدك الحالي: <b>{credits}</b>\n\n"
        "اختر العملية المطلوبة:",
        reply_markup=kb,
    )

# ================= استقبال صور التحويل =================
@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    user_id = message.from_user.id
    register_user_if_new(user_id)

    if user_id not in waiting_for_receipt:
        bot.reply_to(
            message,
            "ℹ️ إذا كانت هذه صورة تحويل وحدات، اضغط أولاً على زر <b>💳 شحن الرصيد</b> ثم أرسل الصورة.",
        )
        return

    waiting_for_receipt.discard(user_id)
    photo_id = message.photo[-1].file_id
    user_name = html.escape(message.from_user.full_name or "بدون اسم")
    username = f"@{message.from_user.username}" if message.from_user.username else "لا يوجد معرف"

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
    bot.reply_to(
        message,
        "✅ <b>تم استلام إثبات التحويل بنجاح!</b>\n"
        "سيتم مراجعة الطلب وتفعيل رصيدك خلال دقائق وستصلك رسالة تأكيد فوراً.",
    )

# ================= معالجة الأزرار =================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    data = call.data
    user_id = call.from_user.id

    if data == "open_recharge":
        bot.answer_callback_query(call.id)
        handle_recharge(call.message)
        return

    if data in ("pdf_summary", "pdf_quiz", "pdf_both"):
        if get_credits(user_id) < 1:
            bot.answer_callback_query(call.id, "رصيدك غير كافٍ!", show_alert=True)
            return

        pdf_info = pending_pdfs.pop(user_id, None)
        if not pdf_info:
            bot.answer_callback_query(call.id, "انتهت صلاحية الجلسة، أرسل الملف مجدداً.", show_alert=True)
            return

        bot.answer_callback_query(call.id, "جاري المعالجة...")
        status_msg = bot.edit_message_text(
            "⏳ <b>جاري قراءة الملف ومعالجته بالذكاء الاصطناعي...</b>\nانتظر 15-40 ثانية.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
        )

        if data == "pdf_summary":
            prompt = (
                "أنت أستاذ جامعي ومساعد دراسي خبير. اقرأ ملف الـ PDF المرفق وقدّم باللغة العربية:\n"
                "1. ملخصاً شاملاً ومنظماً بأفكار رئيسية ونقاط واضحة.\n"
                "2. أهم التعريفات والمصطلحات والقوانين.\n"
                "3. نقاط تركيز مهمة للامتحان."
            )
        elif data == "pdf_quiz":
            prompt = (
                "أنت أستاذ جامعي خبير بوضع الأسئلة. بناءً على ملف الـ PDF المرفق:\n"
                "1. أنشئ 10 أسئلة اختيار من متعدد (MCQ) متدرجة الصعوبة.\n"
                "2. أنشئ 5 أسئلة صح أو خطأ أو مقالية قصيرة.\n"
                "3. ضع الإجابات النموذجية مع شرح مختصر في النهاية."
            )
        else:
            prompt = (
                "أنت أستاذ جامعي خبير. بناءً على ملف الـ PDF المرفق قدّم باللغة العربية:\n"
                "أولاً: ملخصاً شاملاً ومنظماً لأهم أفكار وتعريفات الملف.\n"
                "ثانياً: 10 أسئلة اختيار من متعدد (MCQ) مهمة للامتحان.\n"
                "ثالثاً: الإجابات الصحيحة مع توضيح سريع في النهاية."
            )

        try:
            file_info = bot.get_file(pdf_info["file_id"])
            pdf_bytes = bot.download_file(file_info.file_path)

            result_text = call_gemini_pdf(pdf_bytes, prompt)
            new_credits = add_credits(user_id, -1)

            bot.delete_message(call.message.chat.id, status_msg.message_id)
            send_long_text(call.message.chat.id, result_text)
            bot.send_message(
                call.message.chat.id,
                f"✅ تمت المعالجة بنجاح! رصيدك المتبقي: <b>{new_credits}</b> ملف.",
            )
        except Exception as e:
            print(f"PDF Error: {e}", flush=True)
            bot.edit_message_text(
                "❌ حدث خطأ أثناء قراءة الملف.\n<b>لم يتم خصم أي نقطة من رصيدك.</b> حاول مرة أخرى.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
            try:
                err_short = html.escape(str(e)[:800])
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
            new_balance = add_credits(target_id, amount)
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
