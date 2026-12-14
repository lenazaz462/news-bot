import html
import math
import os
import queue
import re
import sqlite3
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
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

# رابط الموقع الذي يدخل عليه اللاعبون
GAME_SITE_URL = os.environ.get("GAME_SITE_URL", "https://fastchancy.com").strip()

# إعدادات الربط المستقبلي في حال توفر API رسمي
API_ENABLED = os.environ.get("API_ENABLED", "false").lower() == "true"
FASTICHANCY_BASE_URL = os.environ.get("FASTICHANCY_BASE_URL", "https://example.com/api").strip()
FASTICHANCY_API_KEY = os.environ.get("FASTICHANCY_API_KEY", "").strip()

# ================= طريقة الدفع المعتمدة (شام كاش فقط) =================
SHAM_CASH_ACCOUNT = "ff9898043021a4c9f41a5491ee52842a"

PAYMENT_INFO = (
    "💳 <b>طريقة التعبئة المعتمدة (شام كاش فقط):</b>\n"
    f"<code>{SHAM_CASH_ACCOUNT}</code>\n"
    "<i>(اضغط على العنوان أعلاه لنسخه)</i>\n"
)

if not BOT_TOKEN:
    raise ValueError("يرجى إضافة STUDY_BOT_TOKEN أو FASTICHANCY_BOT_TOKEN في متغيرات البيئة.")

# 32 خيط متوازي لتحمل ضغط اللاعبين في وقت واحد بأعلى سرعة
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", num_threads=32, threaded=True)
admin_notify_pool = ThreadPoolExecutor(max_workers=8)


def notify_admin_async(fn, *args, **kwargs):
    def _runner():
        try:
            fn(*args, **kwargs)
        except Exception as e:
            print(f"Admin notify error: {e}", flush=True)

    admin_notify_pool.submit(_runner)


# ================= قالب الربط الرسمي المستقبلي =================
class FastichancyAPI:
    def __init__(self, base_url: str, api_key: str, enabled: bool = False):
        self.base_url = base_url
        self.api_key = api_key
        self.enabled = enabled

    def create_account(self, game_username: str) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يرجى إضافة كود الـ API الرسمي لإنشاء الحساب هنا.")


api_client = FastichancyAPI(FASTICHANCY_BASE_URL, FASTICHANCY_API_KEY, API_ENABLED)


# ================= مجمع الاتصالات والكاش السريع =================
SQLITE_PATH = "fastichancy_bot.db"
sqlite_lock = threading.Lock()
cache_lock = threading.Lock()
_seen_users_cache = {}
_stock_cache = {"count": None, "ts": 0.0}
_kb_cleaned_users = set()

USE_POSTGRES = False
DB_STATUS_MSG = "SQLite (محلية)"
pg_pool = None


class PGPool:
    def __init__(self, max_size: int = 15):
        self._pool = queue.LifoQueue(maxsize=max_size)
        self._ssl_ctx = ssl.create_default_context()
        self._parsed = urlparse(DATABASE_URL)

    def _new_conn(self):
        return pg8000.dbapi.connect(
            user=unquote(self._parsed.username or ""),
            password=unquote(self._parsed.password or ""),
            host=self._parsed.hostname,
            port=self._parsed.port or 5432,
            database=self._parsed.path.lstrip("/"),
            ssl_context=self._ssl_ctx,
            timeout=15,
        )

    def acquire(self):
        now = time.monotonic()
        while True:
            try:
                conn, last_used = self._pool.get_nowait()
            except queue.Empty:
                return self._new_conn()

            if now - last_used > 30.0:
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT 1")
                    cur.fetchone()
                    conn.commit()
                    return conn
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    continue
            return conn

    def release(self, conn, broken: bool = False):
        if conn is None:
            return
        if broken:
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._pool.put_nowait((conn, time.monotonic()))
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass


@contextmanager
def pg_conn_ctx():
    conn = pg_pool.acquire()
    broken = False
    try:
        yield conn
    except Exception:
        broken = True
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        pg_pool.release(conn, broken=broken)


def _invalidate_stock_cache(new_count=None):
    with cache_lock:
        if new_count is None:
            _stock_cache["count"] = None
            _stock_cache["ts"] = 0.0
        else:
            _stock_cache["count"] = int(new_count)
            _stock_cache["ts"] = time.monotonic()


def init_db():
    global USE_POSTGRES, DB_STATUS_MSG, pg_pool
    if DATABASE_URL and pg8000 is not None:
        try:
            pg_pool = PGPool(max_size=15)
            with pg_conn_ctx() as conn:
                cur = conn.cursor()
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_users (
                        user_id BIGINT PRIMARY KEY,
                        username TEXT,
                        full_name TEXT,
                        game_username TEXT,
                        game_password TEXT,
                        game_status TEXT NOT NULL DEFAULT 'none',
                        balance DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                        created_at TEXT
                    )
                """)
                cur.execute("ALTER TABLE fc_users ADD COLUMN IF NOT EXISTS game_password TEXT")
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
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_account_stock (
                        id SERIAL PRIMARY KEY,
                        game_username TEXT UNIQUE NOT NULL,
                        game_password TEXT NOT NULL,
                        is_used INTEGER NOT NULL DEFAULT 0,
                        assigned_to BIGINT,
                        created_at TEXT
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fc_tx_user_id ON fc_transactions (user_id, id DESC)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fc_tx_status ON fc_transactions (status)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fc_stock_unused ON fc_account_stock (is_used, id)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fc_users_game_lower ON fc_users (LOWER(game_username))")
                conn.commit()
            USE_POSTGRES = True
            DB_STATUS_MSG = "PostgreSQL السحابية السريعة (Neon Pool) ✅"
            print("Connected to Neon PostgreSQL with Connection Pool!", flush=True)
            return
        except Exception as e:
            pg_pool = None
            print(f"PostgreSQL connection error: {e}", flush=True)
            DB_STATUS_MSG = f"SQLite (فشل الاتصال بالسحابة: {str(e)[:80]})"

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        full_name TEXT,
                        game_username TEXT,
                        game_password TEXT,
                        game_status TEXT NOT NULL DEFAULT 'none',
                        balance REAL NOT NULL DEFAULT 0.0,
                        created_at TEXT
                    )
                """)
                cols = [r[1] for r in conn.execute("PRAGMA table_info(fc_users)").fetchall()]
                if "game_password" not in cols:
                    conn.execute("ALTER TABLE fc_users ADD COLUMN game_password TEXT")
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
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_account_stock (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        game_username TEXT UNIQUE NOT NULL,
                        game_password TEXT NOT NULL,
                        is_used INTEGER NOT NULL DEFAULT 0,
                        assigned_to INTEGER,
                        created_at TEXT
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fc_tx_user_id ON fc_transactions (user_id, id DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fc_tx_status ON fc_transactions (status)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fc_stock_unused ON fc_account_stock (is_used, id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fc_users_game_lower ON fc_users (LOWER(game_username))")


def _row_to_user(row):
    if not row:
        return None
    return {
        "user_id": int(row[0]),
        "username": row[1] or "",
        "full_name": row[2] or "مستخدم",
        "game_username": row[3],
        "game_password": row[4],
        "game_status": row[5] or "none",
        "balance": float(row[6] or 0.0),
        "created_at": row[7] or "",
    }


def ensure_user(tg_user):
    now_mono = time.monotonic()
    full_name = f"{tg_user.first_name or ''} {tg_user.last_name or ''}".strip() or "مستخدم"
    username = tg_user.username or "بدون معرف"

    with cache_lock:
        cached = _seen_users_cache.get(tg_user.id)
        if cached and cached[0] == username and cached[1] == full_name and (now_mono - cached[2]) < 600.0:
            return

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO fc_users (user_id, username, full_name, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET username = EXCLUDED.username, full_name = EXCLUDED.full_name
                """,
                (tg_user.id, username, full_name, now_str),
            )
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                with conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO fc_users (user_id, username, full_name, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (tg_user.id, username, full_name, now_str),
                    )
                    conn.execute(
                        "UPDATE fc_users SET username = ?, full_name = ? WHERE user_id = ?",
                        (username, full_name, tg_user.id),
                    )

    with cache_lock:
        if len(_seen_users_cache) > 10000:
            _seen_users_cache.clear()
        _seen_users_cache[tg_user.id] = (username, full_name, now_mono)


def get_user(user_id: int):
    sql = (
        "SELECT user_id, username, full_name, game_username, game_password, "
        "game_status, balance, created_at FROM fc_users WHERE user_id = "
    )
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(sql + "%s", (user_id,))
            row = cur.fetchone()
            conn.commit()
            return _row_to_user(row)

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            return _row_to_user(conn.execute(sql + "?", (user_id,)).fetchone())


# ================= دوال مخزون الحسابات الجاهزة =================
def get_stock_count(use_cache: bool = True) -> int:
    if use_cache:
        now = time.monotonic()
        with cache_lock:
            if _stock_cache["count"] is not None and (now - _stock_cache["ts"]) < 10.0:
                return _stock_cache["count"]

    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0")
            cnt = int(cur.fetchone()[0])
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                cnt = int(conn.execute("SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0").fetchone()[0])

    _invalidate_stock_cache(cnt)
    return cnt


def add_stock_accounts(accounts: list):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    added, skipped = 0, 0
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            for g_user, g_pass in accounts:
                cur.execute("SELECT 1 FROM fc_users WHERE LOWER(game_username) = LOWER(%s)", (g_user,))
                if cur.fetchone() is not None:
                    skipped += 1
                    continue
                cur.execute("SELECT 1 FROM fc_account_stock WHERE LOWER(game_username) = LOWER(%s)", (g_user,))
                if cur.fetchone() is not None:
                    skipped += 1
                    continue
                cur.execute(
                    """
                    INSERT INTO fc_account_stock (game_username, game_password, is_used, created_at)
                    VALUES (%s, %s, 0, %s)
                    """,
                    (g_user, g_pass, now),
                )
                added += 1
            cur.execute("SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0")
            total_avail = int(cur.fetchone()[0])
            conn.commit()
        _invalidate_stock_cache(total_avail)
        return added, skipped, total_avail

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                for g_user, g_pass in accounts:
                    if conn.execute(
                        "SELECT 1 FROM fc_users WHERE LOWER(game_username) = LOWER(?)", (g_user,)
                    ).fetchone() is not None:
                        skipped += 1
                        continue
                    if conn.execute(
                        "SELECT 1 FROM fc_account_stock WHERE LOWER(game_username) = LOWER(?)", (g_user,)
                    ).fetchone() is not None:
                        skipped += 1
                        continue
                    conn.execute(
                        """
                        INSERT INTO fc_account_stock (game_username, game_password, is_used, created_at)
                        VALUES (?, ?, 0, ?)
                        """,
                        (g_user, g_pass, now),
                    )
                    added += 1
            total_avail = int(conn.execute("SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0").fetchone()[0])
    _invalidate_stock_cache(total_avail)
    return added, skipped, total_avail


def claim_stock_for_user(user_id: int):
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT game_status FROM fc_users WHERE user_id = %s FOR UPDATE", (user_id,))
            u_row = cur.fetchone()
            if not u_row:
                conn.rollback()
                return "no_user", None, None, 0
            if u_row[0] != "none":
                conn.rollback()
                return "already_has", None, None, 0

            cur.execute("""
                SELECT id, game_username, game_password
                FROM fc_account_stock
                WHERE is_used = 0
                ORDER BY id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """)
            s_row = cur.fetchone()
            if not s_row:
                conn.rollback()
                _invalidate_stock_cache(0)
                return "empty", None, None, 0

            stock_id, g_user, g_pass = int(s_row[0]), s_row[1], s_row[2]
            cur.execute(
                "UPDATE fc_account_stock SET is_used = 1, assigned_to = %s WHERE id = %s",
                (user_id, stock_id),
            )
            cur.execute(
                "UPDATE fc_users SET game_username = %s, game_password = %s, game_status = 'active' WHERE user_id = %s",
                (g_user, g_pass, user_id),
            )
            cur.execute("SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0")
            remaining = int(cur.fetchone()[0])
            conn.commit()
        _invalidate_stock_cache(remaining)
        return "ok", g_user, g_pass, remaining

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            u_row = conn.execute("SELECT game_status FROM fc_users WHERE user_id = ?", (user_id,)).fetchone()
            if not u_row:
                return "no_user", None, None, 0
            if u_row[0] != "none":
                return "already_has", None, None, 0

            s_row = conn.execute(
                "SELECT id, game_username, game_password FROM fc_account_stock WHERE is_used = 0 ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not s_row:
                _invalidate_stock_cache(0)
                return "empty", None, None, 0

            stock_id, g_user, g_pass = int(s_row[0]), s_row[1], s_row[2]
            with conn:
                conn.execute(
                    "UPDATE fc_account_stock SET is_used = 1, assigned_to = ? WHERE id = ?",
                    (user_id, stock_id),
                )
                conn.execute(
                    "UPDATE fc_users SET game_username = ?, game_password = ?, game_status = 'active' WHERE user_id = ?",
                    (g_user, g_pass, user_id),
                )
            remaining = int(conn.execute("SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0").fetchone()[0])
    _invalidate_stock_cache(remaining)
    return "ok", g_user, g_pass, remaining


def reserve_game_username(user_id: int, desired: str, status: str) -> str:
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT user_id FROM fc_users WHERE LOWER(game_username) = LOWER(%s) AND user_id != %s",
                (desired, user_id),
            )
            if cur.fetchone() is not None:
                conn.rollback()
                return "taken"
            cur.execute("SELECT 1 FROM fc_account_stock WHERE LOWER(game_username) = LOWER(%s)", (desired,))
            if cur.fetchone() is not None:
                conn.rollback()
                return "taken"
            cur.execute(
                "UPDATE fc_users SET game_username = %s, game_status = %s WHERE user_id = %s",
                (desired, status, user_id),
            )
            conn.commit()
            return "ok"

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            if conn.execute(
                "SELECT user_id FROM fc_users WHERE LOWER(game_username) = LOWER(?) AND user_id != ?",
                (desired, user_id),
            ).fetchone() is not None:
                return "taken"
            if conn.execute(
                "SELECT 1 FROM fc_account_stock WHERE LOWER(game_username) = LOWER(?)", (desired,)
            ).fetchone() is not None:
                return "taken"
            with conn:
                conn.execute(
                    "UPDATE fc_users SET game_username = ?, game_status = ? WHERE user_id = ?",
                    (desired, status, user_id),
                )
            return "ok"


# ================= دوال الرصيد والمعاملات =================
def create_deposit_tx(user_id: int, amount: float, details: str) -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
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

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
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
        with pg_conn_ctx() as conn:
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

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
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
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(sql + "%s ORDER BY id DESC LIMIT %s", (user_id, limit))
            rows = cur.fetchall()
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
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
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT game_username, game_status FROM fc_users WHERE user_id = %s FOR UPDATE", (target_id,))
            row = cur.fetchone()
            if not row or row[1] != "pending":
                conn.rollback()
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

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            row = conn.execute(
                "SELECT game_username, game_status FROM fc_users WHERE user_id = ?", (target_id,)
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
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, user_id, tx_type, amount, details, status FROM fc_transactions WHERE id = %s FOR UPDATE",
                (tx_id,),
            )
            row = cur.fetchone()
            if not row or row[5] != "pending":
                conn.rollback()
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

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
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
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_users SET balance = GREATEST(0, balance + %s) WHERE user_id = %s RETURNING balance",
                (amount, target_id),
            )
            row = cur.fetchone()
            conn.commit()
            return float(row[0]) if row else None

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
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
    q_stock = "SELECT COUNT(*) FROM fc_account_stock WHERE is_used = 0"
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(q_users)
            u = cur.fetchone()
            cur.execute(q_tx)
            t = cur.fetchone()
            cur.execute(q_stock)
            s = cur.fetchone()
            conn.commit()
            return int(u[0]), int(u[1]), float(u[2]), int(t[0]), int(s[0])

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            u = conn.execute(q_users).fetchone()
            t = conn.execute(q_tx).fetchone()
            s = conn.execute(q_stock).fetchone()
            return int(u[0]), int(u[1]), float(u[2]), int(t[0]), int(s[0])


def get_all_user_ids():
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM fc_users")
            rows = cur.fetchall()
            conn.commit()
            return [int(r[0]) for r in rows]

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            return [int(r[0]) for r in conn.execute("SELECT user_id FROM fc_users").fetchall()]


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


def format_game_card(g_user: str, g_pass: str = None) -> str:
    pass_line = (
        f"🔑 <b>كلمة المرور:</b> <code>{html.escape(g_pass)}</code>\n"
        if g_pass
        else ""
    )
    return (
        f"🎮 <b>بيانات حساب Fastichancy الخاص بك</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>اسم المستخدم:</b> <code>{html.escape(g_user)}</code>\n"
        f"{pass_line}"
        f"🌐 <b>رابط الموقع:</b> {html.escape(GAME_SITE_URL)}\n"
        f"📌 <b>الحالة:</b> ✅ مفعل وجاهز للّعب"
    )


# ================= أوامر البوت والأدمن =================
@bot.message_handler(commands=["start", "cancel"])
def send_welcome(message):
    bot.clear_step_handler_by_chat_id(message.chat.id)
    ensure_user(message.from_user)
    user = get_user(message.from_user.id)

    need_kb_clean = False
    with cache_lock:
        if message.from_user.id not in _kb_cleaned_users:
            _kb_cleaned_users.add(message.from_user.id)
            need_kb_clean = True

    if need_kb_clean:
        try:
            tmp = bot.send_message(message.chat.id, "🔄", reply_markup=types.ReplyKeyboardRemove())
            bot.delete_message(message.chat.id, tmp.message_id)
        except Exception:
            pass

    bot.send_message(message.chat.id, welcome_text(user), reply_markup=main_menu_markup())


@bot.message_handler(commands=["admin"])
def handle_admin_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    total_users, active_games, total_bal, pending_tx, stock_avail = get_admin_stats()
    _invalidate_stock_cache(stock_avail)
    bot.send_message(
        message.chat.id,
        f"👑 <b>لوحة تحكم الأدمن — Fastichancy</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🗄 <b>قاعدة البيانات:</b> {html.escape(DB_STATUS_MSG)}\n"
        f"💳 <b>حساب شام كاش:</b> <code>{SHAM_CASH_ACCOUNT}</code>\n"
        f"👥 <b>إجمالي المستخدمين:</b> <code>{total_users}</code>\n"
        f"🎮 <b>حسابات اللعبة المفعلة:</b> <code>{active_games}</code>\n"
        f"📦 <b>المخزون الجاهز المتاح:</b> <code>{stock_avail}</code>\n"
        f"💰 <b>مجموع الأرصدة:</b> <code>{total_bal:,.2f}</code>\n"
        f"⏳ <b>طلبات بانتظار المراجعة:</b> <code>{pending_tx}</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📌 <b>أوامر الإدارة:</b>\n"
        f"• <code>/addstock</code> (إضافة حسابات جاهزة للمخزون)\n"
        f"• <code>/stock</code> (فحص المخزون المتاح)\n"
        f"• <code>/add الآيدي المبلغ</code> (تعديل رصيد مستخدم)\n"
        f"• <code>/user الآيدي</code> (معلومات مستخدم)\n"
        f"• <code>/broadcast</code> (رسالة جماعية لكل اللاعبين)",
    )


@bot.message_handler(commands=["stock"])
def handle_stock_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    avail = get_stock_count(use_cache=False)
    bot.reply_to(
        message,
        f"📦 <b>المتوفر حالياً في مخزون الحسابات الجاهزة:</b> <code>{avail}</code> حساب.\n"
        f"لإضافة حسابات جديدة أرسل: <code>/addstock</code>",
    )


@bot.message_handler(commands=["addstock"])
def handle_addstock_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    bot.clear_step_handler_by_chat_id(message.chat.id)
    msg = bot.send_message(
        message.chat.id,
        "📦 <b>إضافة حسابات جاهزة إلى المخزون</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "أرسل الآن قائمة الحسابات (كل حساب في سطر جديد) بالصيغة:\n"
        "<code>اسم_المستخدم:كلمة_المرور</code>\n\n"
        "مثال:\n"
        "<code>Az1001:Pass1234\nAz1002:Pass5678</code>",
        reply_markup=cancel_markup(),
    )
    bot.register_next_step_handler(msg, process_add_stock)


def process_add_stock(message):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال الحسابات كنص.", reply_markup=cancel_markup())
        bot.register_next_step_handler(msg, process_add_stock)
        return
    txt = message.text.strip()
    if txt in ("/start", "/cancel"):
        send_welcome(message)
        return

    parsed = []
    invalid_count = 0
    for line in txt.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"[:|\s]+", line, maxsplit=1)
        if len(parts) != 2 or len(parts[0]) < 3 or len(parts[1]) < 3:
            invalid_count += 1
            continue
        parsed.append((parts[0].strip(), parts[1].strip()))

    if not parsed:
        msg = bot.send_message(
            message.chat.id,
            "⚠️ لم يتم العثور على صيغة صحيحة. أرسل كل سطر هكذا:\n<code>username:password</code>",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_add_stock)
        return

    added, skipped, total_avail = add_stock_accounts(parsed)
    bot.send_message(
        message.chat.id,
        f"✅ <b>تم تحديث المخزون بنجاح</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"➕ <b>تمت إضافة:</b> <code>{added}</code> حساب\n"
        f"⏭ <b>تم تجاهل (مكرر/غير صالح):</b> <code>{skipped + invalid_count}</code>\n"
        f"📦 <b>إجمالي المتاح الآن:</b> <code>{total_avail}</code> حساب",
        reply_markup=back_markup(),
    )


@bot.message_handler(commands=["broadcast"])
def handle_broadcast_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    bot.clear_step_handler_by_chat_id(message.chat.id)
    msg = bot.send_message(
        message.chat.id,
        "📢 أرسل الآن الرسالة (أو الصورة) التي تريد إرسالها لجميع المستخدمين:",
        reply_markup=cancel_markup(),
    )
    bot.register_next_step_handler(msg, process_broadcast)


def process_broadcast(message):
    if message.from_user.id != ADMIN_ID:
        return
    if message.text and message.text.strip() in ("/start", "/cancel"):
        send_welcome(message)
        return

    user_ids = get_all_user_ids()
    sent, failed = 0, 0
    status = bot.send_message(message.chat.id, f"⏳ جاري الإرسال إلى <code>{len(user_ids)}</code> مستخدم...")

    for uid in user_ids:
        try:
            if message.photo:
                bot.send_photo(uid, message.photo[-1].file_id, caption=message.caption or "", parse_mode=None)
            elif message.text:
                bot.send_message(uid, message.text, parse_mode=None)
            else:
                continue
            sent += 1
        except Exception:
            failed += 1
        time.sleep(0.04)

    safe_edit(
        status.chat.id,
        status.message_id,
        f"📢 <b>اكتمل الإرسال الجماعي</b>\n✅ وصل: <code>{sent}</code> | ❌ فشل: <code>{failed}</code>",
        back_markup(),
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
        notify_admin_async(
            bot.send_message,
            target_id,
            f"🎁 تمت إضافة <code>{amount:,.2f}</code> لرصيدك من الإدارة!\n💰 رصيدك الحالي: <code>{new_bal:,.2f}</code>.",
        )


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


# ================= معالجة الأزرار (استجابة فورية) =================
@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    ensure_user(call.from_user)
    data = call.data
    user_id = call.from_user.id

    if data.startswith("menu_") or data in ("cancel_action", "claim_stock_account"):
        bot.clear_step_handler_by_chat_id(call.message.chat.id)

    if data == "menu_main" or data == "cancel_action":
        bot.answer_callback_query(call.id)
        user = get_user(user_id)
        safe_edit(call.message.chat.id, call.message.message_id, welcome_text(user), main_menu_markup())

    elif data == "menu_profile":
        bot.answer_callback_query(call.id)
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

    elif data == "menu_game":
        bot.answer_callback_query(call.id)
        user = get_user(user_id)
        if user["game_status"] == "active":
            text = format_game_card(user["game_username"], user["game_password"])
            safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
        elif user["game_status"] == "pending":
            text = (
                f"🎮 <b>حساب Fastichancy الخاص بك</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"▫️ <b>الاسم المطلوب:</b> <code>{html.escape(user['game_username'])}</code>\n"
                f"▫️ <b>الحالة:</b> ⏳ طلبك قيد المراجعة والتفعيل من الإدارة."
            )
            safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())
        else:
            avail = get_stock_count(use_cache=True)
            if avail > 0:
                kb = types.InlineKeyboardMarkup(row_width=1)
                kb.add(
                    types.InlineKeyboardButton("⚡ استلام حساب جاهز فوراً", callback_data="claim_stock_account"),
                    types.InlineKeyboardButton("🔙 القائمة الرئيسية", callback_data="menu_main"),
                )
                text = (
                    f"🎮 <b>إنشاء حساب Fastichancy فوري</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"✅ تتوفر حسابات جاهزة للتسليم الفوري!\n"
                    f"اضغط على الزر أدناه لاستلام <b>اسم المستخدم وكلمة المرور ورابط الموقع</b> مباشرة:"
                )
                safe_edit(call.message.chat.id, call.message.message_id, text, kb)
            else:
                text = (
                    f"🎮 <b>إنشاء حساب Fastichancy جديد</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"أرسل الآن <b>اسم المستخدم</b> الذي ترغب به لحساب اللعبة.\n"
                    f"📌 الشروط: أحرف إنجليزية وأرقام أو (<code>_</code>) فقط، من 4 إلى 20 خانة."
                )
                safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
                bot.register_next_step_handler(call.message, process_game_username)

    elif data == "claim_stock_account":
        status, g_user, g_pass, remaining = claim_stock_for_user(user_id)
        if status == "ok":
            bot.answer_callback_query(call.id, "✅ تم تسليم حسابك بنجاح!")
            safe_edit(
                call.message.chat.id,
                call.message.message_id,
                format_game_card(g_user, g_pass),
                back_markup(),
            )
            warn = "\n⚠️ <b>تنبيه: المخزون منخفض، أضف حسابات جديدة بـ /addstock</b>" if remaining <= 3 else ""
            notify_admin_async(
                bot.send_message,
                ADMIN_ID,
                f"⚡ <b>تم تسليم حساب فوري من المخزون</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 اللاعب: {html.escape(call.from_user.first_name or '')} (<code>{user_id}</code>)\n"
                f"🎮 الحساب: <code>{html.escape(g_user)}</code>\n"
                f"📦 المتبقي بالمخزون: <code>{remaining}</code>{warn}",
            )
        elif status == "already_has":
            bot.answer_callback_query(call.id)
            user = get_user(user_id)
            safe_edit(
                call.message.chat.id,
                call.message.message_id,
                format_game_card(user["game_username"], user["game_password"]),
                back_markup(),
            )
        else:
            bot.answer_callback_query(call.id)
            text = (
                f"🎮 <b>إنشاء حساب Fastichancy جديد</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"أرسل الآن <b>اسم المستخدم</b> الذي ترغب به لحساب اللعبة ليتم تجهيزه لك:"
            )
            safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
            bot.register_next_step_handler(call.message, process_game_username)
            notify_admin_async(
                bot.send_message,
                ADMIN_ID,
                "⚠️ <b>تنبيه:</b> مخزون الحسابات الجاهزة فارغ! أرسل <code>/addstock</code> لإضافة حسابات.",
            )

    elif data == "menu_deposit":
        bot.answer_callback_query(call.id)
        text = (
            f"➕ <b>طلب تعبئة رصيد (شام كاش)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{PAYMENT_INFO}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 حوّل المبلغ ثم أرسل الآن <b>قيمة المبلغ</b> الذي حولته (أرقام فقط):"
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
        bot.register_next_step_handler(call.message, process_deposit_amount)

    elif data == "menu_withdraw":
        user = get_user(user_id)
        if user["balance"] <= 0:
            bot.answer_callback_query(call.id, "⚠️ رصيدك الحالي 0، لا يمكنك تقديم طلب سحب.", show_alert=True)
            return
        bot.answer_callback_query(call.id)
        text = (
            f"➖ <b>طلب سحب رصيد (شام كاش)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💰 رصيدك القابل للسحب: <code>{user['balance']:,.2f}</code>\n\n"
            f"💵 أرسل الآن <b>المبلغ</b> المطلوب سحبه (أرقام فقط):"
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, cancel_markup())
        bot.register_next_step_handler(call.message, process_withdraw_amount)

    elif data == "menu_history":
        bot.answer_callback_query(call.id)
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

    elif data == "menu_help":
        bot.answer_callback_query(call.id)
        text = (
            "ℹ️ <b>مساعدة وتعليمات البوت</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ احصل على حسابك فوراً من زر <b>حساب Fastichancy</b>.\n"
            "2️⃣ لتعبئة الرصيد، حوّل عبر <b>شام كاش</b> للحساب الموضح، ثم أرسل المبلغ وصورة الإيصال أو رقم العملية من زر <b>تعبئة رصيد</b>.\n"
            "3️⃣ عند السحب عبر شام كاش يتم حجز المبلغ تلقائياً لحين تأكيد التحويل من الإدارة، وفي حال الرفض يعود الرصيد فوراً لحسابك."
        )
        safe_edit(call.message.chat.id, call.message.message_id, text, back_markup())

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
        notify_admin_async(
            bot.send_message,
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
        f"📸 أرسل الآن <b>صورة إيصال شام كاش (Screenshot)</b> أو <b>رقم عملية التحويل</b>:",
        reply_markup=cancel_markup(),
    )
    bot.register_next_step_handler(msg, process_deposit_details, amount)


def process_deposit_details(message, amount):
    if message.text and message.text.strip() in ("/start", "/cancel"):
        send_welcome(message)
        return

    photo_id = message.photo[-1].file_id if message.photo else None
    if photo_id:
        details_text = (message.caption or "إيصال شام كاش مصوّر").strip()[:400]
    elif message.text and message.text.strip():
        details_text = message.text.strip()[:400]
    else:
        msg = bot.send_message(
            message.chat.id,
            "⚠️ يرجى إرسال <b>صورة الإيصال (Screenshot)</b> أو <b>رقم عملية شام كاش</b> كنص.",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_deposit_details, amount)
        return

    tx_id = create_deposit_tx(message.from_user.id, amount, details_text)
    bot.send_message(
        message.chat.id,
        f"✅ <b>تم إرسال طلب تعبئة شام كاش رقم #{tx_id}</b>\n"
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
        f"➕ <b>طلب تعبئة شام كاش جديد #{tx_id}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
        f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
        f"🧾 التفاصيل: <code>{html.escape(details_text)}</code>"
    )
    if photo_id:
        notify_admin_async(bot.send_photo, ADMIN_ID, photo_id, caption=admin_caption, reply_markup=admin_kb)
    else:
        notify_admin_async(bot.send_message, ADMIN_ID, admin_caption, reply_markup=admin_kb)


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
        f"أرسل الآن <b>رقم / عنوان حساب شام كاش</b> الخاص بك للاستلام:",
        reply_markup=cancel_markup(),
    )
    bot.register_next_step_handler(msg, process_withdraw_details, amount)


def process_withdraw_details(message, amount):
    if not message.text:
        msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال عنوان شام كاش للاستلام كنص.", reply_markup=cancel_markup())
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
        f"✅ <b>تم تقديم طلب سحب شام كاش رقم #{tx_id}</b>\n"
        f"💵 المبلغ المحجوز: <code>{amount:,.2f}</code>\n"
        f"⏳ سيتم التحويل ومراجعتك قريباً.",
        reply_markup=back_markup(),
    )
    admin_kb = types.InlineKeyboardMarkup()
    admin_kb.add(
        types.InlineKeyboardButton("✅ تم التحويل (موافقة)", callback_data=f"tx_approve_{tx_id}"),
        types.InlineKeyboardButton("❌ رفض وإرجاع الرصيد", callback_data=f"tx_reject_{tx_id}"),
    )
    notify_admin_async(
        bot.send_message,
        ADMIN_ID,
        f"➖ <b>طلب سحب شام كاش جديد #{tx_id}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
        f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
        f"📲 حساب شام كاش للاستلام: <code>{html.escape(txt)}</code>",
        reply_markup=admin_kb,
    )


# ================= معالجة قرارات الأدمن =================
def handle_admin_game_decision(call, target_id: int, approve: bool):
    ok, game_name = decide_game_account(target_id, approve)
    if not ok:
        bot.answer_callback_query(call.id, "تمت معالجة هذا الطلب مسبقاً.", show_alert=True)
        return

    bot.answer_callback_query(call.id)
    base_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")
    if approve:
        safe_edit(call.message.chat.id, call.message.message_id, base_html + "\n\n✅ <b>تم تفعيل الحساب</b>")
        notify_admin_async(
            bot.send_message,
            target_id,
            f"🎉 مبروك! تم تفعيل حسابك في Fastichancy: <code>{html.escape(game_name or '')}</code>",
        )
    else:
        safe_edit(call.message.chat.id, call.message.message_id, base_html + "\n\n❌ <b>تم رفض الحساب</b>")
        notify_admin_async(
            bot.send_message,
            target_id,
            "❌ عذراً، تم رفض طلب إنشاء الحساب من الإدارة. يمكنك اختيار اسم آخر من القائمة.",
        )


def handle_admin_tx_decision(call, tx_id: int, approve: bool):
    tx = decide_transaction(tx_id, approve)
    if tx is None:
        bot.answer_callback_query(call.id, "تمت معالجة هذه العملية مسبقاً.", show_alert=True)
        return

    bot.answer_callback_query(call.id)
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

    notify_admin_async(bot.send_message, tx["user_id"], msg_user)


# ================= تشغيل البوت =================
if __name__ == "__main__":
    print("Fastichancy Bot (High-Concurrency Pool) started successfully...", flush=True)
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
