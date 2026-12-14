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
from telebot import apihelper, types

try:
    import pg8000.dbapi
except ImportError:
    pg8000 = None

# ضبط المهل الزمنية لمنع تعليق اتصالات تلغرام نهائياً
apihelper.CONNECT_TIMEOUT = 10
apihelper.READ_TIMEOUT = 35

# ================= الإعدادات الافتراضية الأساسية =================
SUPER_ADMIN_ID = int(os.environ.get("ADMIN_ID", "1706002329"))

raw_db_url = os.environ.get("DATABASE_URL", "").strip()
if raw_db_url.startswith("psql "):
    raw_db_url = raw_db_url[5:].strip()
DATABASE_URL = raw_db_url.strip("'\"")

DEFAULT_SITE_URL = os.environ.get("GAME_SITE_URL", "https://fastchancy.com").strip()
DEFAULT_SHAM_CASH = "ff9898043021a4c9f41a5491ee52842a"

# يُفعّل فقط عند توفر توثيق Agent API الرسمي من Fastichancy
API_ENABLED = os.environ.get("API_ENABLED", "false").lower() == "true"
FASTICHANCY_BASE_URL = os.environ.get("FASTICHANCY_BASE_URL", "https://example.com/api").strip()
FASTICHANCY_API_KEY = os.environ.get("FASTICHANCY_API_KEY", "").strip()

admin_notify_pool = ThreadPoolExecutor(max_workers=10)


def notify_admin_async(fn, *args, **kwargs):
    def _runner():
        try:
            fn(*args, **kwargs)
        except Exception as e:
            print(f"Async notify error: {e}", flush=True)

    admin_notify_pool.submit(_runner)


# ================= قالب الربط الرسمي مع موقع Fastichancy =================
class FastichancyAPI:
    def __init__(self, base_url: str, api_key: str, enabled: bool = False):
        self.base_url = base_url
        self.api_key = api_key
        self.enabled = enabled

    def create_account(self, game_username: str) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يجب إضافة كود الاتصال الرسمي لإنشاء الحساب من توثيق الـ API.")

    def deposit(self, game_username: str, amount: float) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يجب إضافة كود الاتصال الرسمي للتعبئة من توثيق الـ API.")

    def withdraw(self, game_username: str, amount: float) -> dict:
        if not self.enabled:
            return {"ok": True, "mode": "manual"}
        raise NotImplementedError("يجب إضافة كود الاتصال الرسمي للسحب من توثيق الـ API.")


api_client = FastichancyAPI(FASTICHANCY_BASE_URL, FASTICHANCY_API_KEY, API_ENABLED)


# ================= مجمع الاتصالات السريع والمستقر =================
SQLITE_PATH = "fastichancy_bot.db"
sqlite_lock = threading.Lock()
cache_lock = threading.Lock()

_seen_users_cache = {}       # (scope_id, user_id) -> (username, full_name, ts)
_stock_cache = {}            # scope_id -> (count, ts)
_kb_cleaned_users = set()    # (bot_num, user_id)
_bot_configs_cache = {}      # bot_num -> dict
_bot_usernames = {}          # bot_num -> @username
_pending_cfg_wizard = {}     # (host_bot_num, admin_uid) -> dict

USE_POSTGRES = False
DB_STATUS_MSG = "SQLite (محلية)"
pg_pool = None


class PGPool:
    def __init__(self, max_size: int = 20):
        self._pool = queue.LifoQueue(maxsize=max_size)
        self._sem = threading.BoundedSemaphore(max_size)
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
            timeout=12,
        )

    def acquire(self):
        if not self._sem.acquire(timeout=8.0):
            raise TimeoutError("Database connection pool busy timeout")
        try:
            now = time.monotonic()
            while True:
                try:
                    conn, last_used = self._pool.get_nowait()
                except queue.Empty:
                    return self._new_conn()

                if now - last_used > 25.0:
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
        except Exception:
            self._sem.release()
            raise

    def release(self, conn, broken: bool = False):
        try:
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
        finally:
            self._sem.release()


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


def _invalidate_stock_cache(scope_id: int, new_count=None):
    with cache_lock:
        if new_count is None:
            _stock_cache.pop(scope_id, None)
        else:
            _stock_cache[scope_id] = (int(new_count), time.monotonic())


def _default_bot_cfg(bot_num: int) -> dict:
    return {
        "bot_num": bot_num,
        "mode": "main",
        "admin_id": SUPER_ADMIN_ID,
        "sham_cash": DEFAULT_SHAM_CASH,
        "site_url": DEFAULT_SITE_URL,
        "isolated_db": 0,
    }


def _load_all_bot_configs():
    rows_map = {}
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT bot_num, mode, admin_id, sham_cash, site_url, isolated_db FROM fc_bots_config")
            rows = cur.fetchall()
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                rows = conn.execute(
                    "SELECT bot_num, mode, admin_id, sham_cash, site_url, isolated_db FROM fc_bots_config"
                ).fetchall()

    for r in rows:
        b_num = int(r[0])
        rows_map[b_num] = {
            "bot_num": b_num,
            "mode": r[1] or "main",
            "admin_id": int(r[2]),
            "sham_cash": r[3] or DEFAULT_SHAM_CASH,
            "site_url": r[4] or DEFAULT_SITE_URL,
            "isolated_db": int(r[5] or 0),
        }

    with cache_lock:
        for i in range(1, 6):
            _bot_configs_cache[i] = rows_map.get(i, _default_bot_cfg(i))


def get_bot_cfg(bot_num: int) -> dict:
    with cache_lock:
        cfg = _bot_configs_cache.get(bot_num)
        if cfg:
            return dict(cfg)
    return _default_bot_cfg(bot_num)


def get_scope_id(cfg: dict) -> int:
    return cfg["bot_num"] if cfg.get("isolated_db") else 0


def save_bot_config(bot_num: int, mode: str, admin_id: int, sham_cash: str, site_url: str, isolated_db: int):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO fc_bots_config (bot_num, mode, admin_id, sham_cash, site_url, isolated_db, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (bot_num) DO UPDATE SET
                    mode = EXCLUDED.mode,
                    admin_id = EXCLUDED.admin_id,
                    sham_cash = EXCLUDED.sham_cash,
                    site_url = EXCLUDED.site_url,
                    isolated_db = EXCLUDED.isolated_db,
                    updated_at = EXCLUDED.updated_at
                """,
                (bot_num, mode, admin_id, sham_cash, site_url, isolated_db, now),
            )
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                with conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO fc_bots_config
                        (bot_num, mode, admin_id, sham_cash, site_url, isolated_db, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (bot_num, mode, admin_id, sham_cash, site_url, isolated_db, now),
                    )

    with cache_lock:
        _bot_configs_cache[bot_num] = {
            "bot_num": bot_num,
            "mode": mode,
            "admin_id": admin_id,
            "sham_cash": sham_cash,
            "site_url": site_url,
            "isolated_db": isolated_db,
        }


def init_db():
    global USE_POSTGRES, DB_STATUS_MSG, pg_pool
    if DATABASE_URL and pg8000 is not None:
        try:
            pg_pool = PGPool(max_size=20)
            with pg_conn_ctx() as conn:
                cur = conn.cursor()
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_bots_config (
                        bot_num INTEGER PRIMARY KEY,
                        mode TEXT NOT NULL DEFAULT 'main',
                        admin_id BIGINT NOT NULL,
                        sham_cash TEXT NOT NULL,
                        site_url TEXT NOT NULL,
                        isolated_db INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_multi_users (
                        scope_id INTEGER NOT NULL,
                        user_id BIGINT NOT NULL,
                        username TEXT,
                        full_name TEXT,
                        game_username TEXT,
                        game_password TEXT,
                        pending_rename TEXT,
                        game_status TEXT NOT NULL DEFAULT 'none',
                        balance DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                        created_at TEXT,
                        PRIMARY KEY (scope_id, user_id)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_multi_tx (
                        id SERIAL PRIMARY KEY,
                        scope_id INTEGER NOT NULL,
                        bot_num INTEGER NOT NULL DEFAULT 1,
                        user_id BIGINT NOT NULL,
                        tx_type TEXT NOT NULL,
                        amount DOUBLE PRECISION NOT NULL,
                        details TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fc_multi_stock (
                        id SERIAL PRIMARY KEY,
                        scope_id INTEGER NOT NULL,
                        game_username TEXT NOT NULL,
                        game_password TEXT NOT NULL,
                        is_used INTEGER NOT NULL DEFAULT 0,
                        assigned_to BIGINT,
                        created_at TEXT,
                        UNIQUE (scope_id, game_username)
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fcm_tx_scope_user ON fc_multi_tx (scope_id, user_id, id DESC)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fcm_tx_scope_status ON fc_multi_tx (scope_id, status)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fcm_stock_unused ON fc_multi_stock (scope_id, is_used, id)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_fcm_users_game ON fc_multi_users (scope_id, LOWER(game_username))")

                cur.execute("SELECT COUNT(*) FROM fc_multi_users")
                if int(cur.fetchone()[0]) == 0:
                    cur.execute("SELECT to_regclass('public.fc_users')")
                    if cur.fetchone()[0] is not None:
                        cur.execute("ALTER TABLE fc_users ADD COLUMN IF NOT EXISTS game_password TEXT")
                        cur.execute("ALTER TABLE fc_users ADD COLUMN IF NOT EXISTS pending_rename TEXT")
                        cur.execute("""
                            INSERT INTO fc_multi_users (
                                scope_id, user_id, username, full_name, game_username,
                                game_password, pending_rename, game_status, balance, created_at
                            )
                            SELECT 0, user_id, username, full_name, game_username,
                                   game_password, pending_rename, game_status, balance, created_at
                            FROM fc_users
                            ON CONFLICT (scope_id, user_id) DO NOTHING
                        """)
                cur.execute("SELECT COUNT(*) FROM fc_multi_tx")
                if int(cur.fetchone()[0]) == 0:
                    cur.execute("SELECT to_regclass('public.fc_transactions')")
                    if cur.fetchone()[0] is not None:
                        cur.execute("""
                            INSERT INTO fc_multi_tx (id, scope_id, bot_num, user_id, tx_type, amount, details, status, created_at)
                            SELECT id, 0, 1, user_id, tx_type, amount, details, status, created_at
                            FROM fc_transactions
                        """)
                        cur.execute("SELECT COALESCE(MAX(id), 0) FROM fc_multi_tx")
                        max_id = int(cur.fetchone()[0])
                        if max_id > 0:
                            cur.execute("SELECT setval(pg_get_serial_sequence('fc_multi_tx', 'id'), %s, true)", (max_id,))
                cur.execute("SELECT COUNT(*) FROM fc_multi_stock")
                if int(cur.fetchone()[0]) == 0:
                    cur.execute("SELECT to_regclass('public.fc_account_stock')")
                    if cur.fetchone()[0] is not None:
                        cur.execute("""
                            INSERT INTO fc_multi_stock (scope_id, game_username, game_password, is_used, assigned_to, created_at)
                            SELECT 0, game_username, game_password, is_used, assigned_to, created_at
                            FROM fc_account_stock
                            ON CONFLICT (scope_id, game_username) DO NOTHING
                        """)
                conn.commit()
            USE_POSTGRES = True
            DB_STATUS_MSG = "PostgreSQL السحابية السريعة (Neon Multi-Bot Pool) ✅"
            print("Connected to Neon PostgreSQL (Multi-Bot Pool)!", flush=True)
            _load_all_bot_configs()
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
                    CREATE TABLE IF NOT EXISTS fc_bots_config (
                        bot_num INTEGER PRIMARY KEY,
                        mode TEXT NOT NULL DEFAULT 'main',
                        admin_id INTEGER NOT NULL,
                        sham_cash TEXT NOT NULL,
                        site_url TEXT NOT NULL,
                        isolated_db INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_multi_users (
                        scope_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        username TEXT,
                        full_name TEXT,
                        game_username TEXT,
                        game_password TEXT,
                        pending_rename TEXT,
                        game_status TEXT NOT NULL DEFAULT 'none',
                        balance REAL NOT NULL DEFAULT 0.0,
                        created_at TEXT,
                        PRIMARY KEY (scope_id, user_id)
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_multi_tx (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope_id INTEGER NOT NULL,
                        bot_num INTEGER NOT NULL DEFAULT 1,
                        user_id INTEGER NOT NULL,
                        tx_type TEXT NOT NULL,
                        amount REAL NOT NULL,
                        details TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS fc_multi_stock (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope_id INTEGER NOT NULL,
                        game_username TEXT NOT NULL,
                        game_password TEXT NOT NULL,
                        is_used INTEGER NOT NULL DEFAULT 0,
                        assigned_to INTEGER,
                        created_at TEXT,
                        UNIQUE (scope_id, game_username)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fcm_tx_scope_user ON fc_multi_tx (scope_id, user_id, id DESC)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fcm_tx_scope_status ON fc_multi_tx (scope_id, status)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fcm_stock_unused ON fc_multi_stock (scope_id, is_used, id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fcm_users_game ON fc_multi_users (scope_id, LOWER(game_username))")
    _load_all_bot_configs()


def _row_to_user(row):
    if not row:
        return None
    return {
        "user_id": int(row[0]),
        "username": row[1] or "",
        "full_name": row[2] or "مستخدم",
        "game_username": row[3],
        "game_password": row[4],
        "pending_rename": row[5],
        "game_status": row[6] or "none",
        "balance": float(row[7] or 0.0),
        "created_at": row[8] or "",
    }


def ensure_user(scope_id: int, tg_user):
    now_mono = time.monotonic()
    full_name = f"{tg_user.first_name or ''} {tg_user.last_name or ''}".strip() or "مستخدم"
    username = tg_user.username or "بدون معرف"
    key = (scope_id, tg_user.id)

    with cache_lock:
        cached = _seen_users_cache.get(key)
        if cached and cached[0] == username and cached[1] == full_name and (now_mono - cached[2]) < 600.0:
            return

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO fc_multi_users (scope_id, user_id, username, full_name, created_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (scope_id, user_id) DO UPDATE
                SET username = EXCLUDED.username, full_name = EXCLUDED.full_name
                """,
                (scope_id, tg_user.id, username, full_name, now_str),
            )
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                with conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO fc_multi_users (scope_id, user_id, username, full_name, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (scope_id, tg_user.id, username, full_name, now_str),
                    )
                    conn.execute(
                        "UPDATE fc_multi_users SET username = ?, full_name = ? WHERE scope_id = ? AND user_id = ?",
                        (username, full_name, scope_id, tg_user.id),
                    )

    with cache_lock:
        if len(_seen_users_cache) > 20000:
            _seen_users_cache.clear()
        _seen_users_cache[key] = (username, full_name, now_mono)


def get_user(scope_id: int, user_id: int):
    sql = (
        "SELECT user_id, username, full_name, game_username, game_password, "
        "pending_rename, game_status, balance, created_at FROM fc_multi_users "
        "WHERE scope_id = "
    )
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(sql + "%s AND user_id = %s", (scope_id, user_id))
            row = cur.fetchone()
            conn.commit()
            return _row_to_user(row)

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            return _row_to_user(conn.execute(sql + "? AND user_id = ?", (scope_id, user_id)).fetchone())


def get_stock_count(scope_id: int, use_cache: bool = True) -> int:
    if use_cache:
        now = time.monotonic()
        with cache_lock:
            cached = _stock_cache.get(scope_id)
            if cached and (now - cached[1]) < 10.0:
                return cached[0]

    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM fc_multi_stock WHERE scope_id = %s AND is_used = 0", (scope_id,))
            cnt = int(cur.fetchone()[0])
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM fc_multi_stock WHERE scope_id = ? AND is_used = 0", (scope_id,)
                    ).fetchone()[0]
                )

    _invalidate_stock_cache(scope_id, cnt)
    return cnt


def add_stock_accounts(scope_id: int, accounts: list):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT LOWER(game_username) FROM fc_multi_users WHERE scope_id = %s AND game_username IS NOT NULL",
                (scope_id,),
            )
            existing = {r[0] for r in cur.fetchall() if r[0]}
            cur.execute("SELECT LOWER(game_username) FROM fc_multi_stock WHERE scope_id = %s", (scope_id,))
            existing.update(r[0] for r in cur.fetchall() if r[0])

            to_insert = []
            seen_batch = set()
            skipped = 0
            for g_user, g_pass in accounts:
                low = g_user.lower()
                if low in existing or low in seen_batch:
                    skipped += 1
                    continue
                seen_batch.add(low)
                to_insert.append((scope_id, g_user, g_pass, now))

            if to_insert:
                cur.executemany(
                    """
                    INSERT INTO fc_multi_stock (scope_id, game_username, game_password, is_used, created_at)
                    VALUES (%s, %s, %s, 0, %s)
                    ON CONFLICT (scope_id, game_username) DO NOTHING
                    """,
                    to_insert,
                )
            cur.execute("SELECT COUNT(*) FROM fc_multi_stock WHERE scope_id = %s AND is_used = 0", (scope_id,))
            total_avail = int(cur.fetchone()[0])
            conn.commit()
        _invalidate_stock_cache(scope_id, total_avail)
        return len(to_insert), skipped, total_avail

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            existing = {
                r[0]
                for r in conn.execute(
                    "SELECT LOWER(game_username) FROM fc_multi_users WHERE scope_id = ? AND game_username IS NOT NULL",
                    (scope_id,),
                ).fetchall()
                if r[0]
            }
            existing.update(
                r[0]
                for r in conn.execute(
                    "SELECT LOWER(game_username) FROM fc_multi_stock WHERE scope_id = ?", (scope_id,)
                ).fetchall()
                if r[0]
            )
            to_insert = []
            seen_batch = set()
            skipped = 0
            for g_user, g_pass in accounts:
                low = g_user.lower()
                if low in existing or low in seen_batch:
                    skipped += 1
                    continue
                seen_batch.add(low)
                to_insert.append((scope_id, g_user, g_pass, now))

            with conn:
                if to_insert:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO fc_multi_stock (scope_id, game_username, game_password, is_used, created_at)
                        VALUES (?, ?, ?, 0, ?)
                        """,
                        to_insert,
                    )
            total_avail = int(
                conn.execute(
                    "SELECT COUNT(*) FROM fc_multi_stock WHERE scope_id = ? AND is_used = 0", (scope_id,)
                ).fetchone()[0]
            )
    _invalidate_stock_cache(scope_id, total_avail)
    return len(to_insert), skipped, total_avail


def claim_stock_for_user(scope_id: int, user_id: int):
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT game_status FROM fc_multi_users WHERE scope_id = %s AND user_id = %s FOR UPDATE",
                (scope_id, user_id),
            )
            u_row = cur.fetchone()
            if not u_row:
                conn.rollback()
                return "no_user", None, None, 0
            if u_row[0] != "none":
                conn.rollback()
                return "already_has", None, None, 0

            cur.execute("""
                SELECT id, game_username, game_password
                FROM fc_multi_stock
                WHERE scope_id = %s AND is_used = 0
                ORDER BY id ASC
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """, (scope_id,))
            s_row = cur.fetchone()
            if not s_row:
                conn.rollback()
                _invalidate_stock_cache(scope_id, 0)
                return "empty", None, None, 0

            stock_id, g_user, g_pass = int(s_row[0]), s_row[1], s_row[2]
            cur.execute(
                "UPDATE fc_multi_stock SET is_used = 1, assigned_to = %s WHERE id = %s AND scope_id = %s",
                (user_id, stock_id, scope_id),
            )
            cur.execute(
                "UPDATE fc_multi_users SET game_username = %s, game_password = %s, game_status = 'active' "
                "WHERE scope_id = %s AND user_id = %s",
                (g_user, g_pass, scope_id, user_id),
            )
            cur.execute("SELECT COUNT(*) FROM fc_multi_stock WHERE scope_id = %s AND is_used = 0", (scope_id,))
            remaining = int(cur.fetchone()[0])
            conn.commit()
        _invalidate_stock_cache(scope_id, remaining)
        return "ok", g_user, g_pass, remaining

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            u_row = conn.execute(
                "SELECT game_status FROM fc_multi_users WHERE scope_id = ? AND user_id = ?",
                (scope_id, user_id),
            ).fetchone()
            if not u_row:
                return "no_user", None, None, 0
            if u_row[0] != "none":
                return "already_has", None, None, 0

            s_row = conn.execute(
                "SELECT id, game_username, game_password FROM fc_multi_stock "
                "WHERE scope_id = ? AND is_used = 0 ORDER BY id ASC LIMIT 1",
                (scope_id,),
            ).fetchone()
            if not s_row:
                _invalidate_stock_cache(scope_id, 0)
                return "empty", None, None, 0

            stock_id, g_user, g_pass = int(s_row[0]), s_row[1], s_row[2]
            with conn:
                conn.execute(
                    "UPDATE fc_multi_stock SET is_used = 1, assigned_to = ? WHERE id = ? AND scope_id = ?",
                    (user_id, stock_id, scope_id),
                )
                conn.execute(
                    "UPDATE fc_multi_users SET game_username = ?, game_password = ?, game_status = 'active' "
                    "WHERE scope_id = ? AND user_id = ?",
                    (g_user, g_pass, scope_id, user_id),
                )
            remaining = int(
                conn.execute(
                    "SELECT COUNT(*) FROM fc_multi_stock WHERE scope_id = ? AND is_used = 0", (scope_id,)
                ).fetchone()[0]
            )
    _invalidate_stock_cache(scope_id, remaining)
    return "ok", g_user, g_pass, remaining


def _is_username_taken_pg(cur, scope_id: int, desired: str, exclude_uid: int) -> bool:
    cur.execute(
        "SELECT 1 FROM fc_multi_users WHERE scope_id = %s "
        "AND (LOWER(game_username) = LOWER(%s) OR LOWER(pending_rename) = LOWER(%s)) AND user_id != %s",
        (scope_id, desired, desired, exclude_uid),
    )
    if cur.fetchone() is not None:
        return True
    cur.execute(
        "SELECT 1 FROM fc_multi_stock WHERE scope_id = %s AND LOWER(game_username) = LOWER(%s)",
        (scope_id, desired),
    )
    return cur.fetchone() is not None


def _is_username_taken_sqlite(conn, scope_id: int, desired: str, exclude_uid: int) -> bool:
    if conn.execute(
        "SELECT 1 FROM fc_multi_users WHERE scope_id = ? "
        "AND (LOWER(game_username) = LOWER(?) OR LOWER(pending_rename) = LOWER(?)) AND user_id != ?",
        (scope_id, desired, desired, exclude_uid),
    ).fetchone() is not None:
        return True
    return conn.execute(
        "SELECT 1 FROM fc_multi_stock WHERE scope_id = ? AND LOWER(game_username) = LOWER(?)",
        (scope_id, desired),
    ).fetchone() is not None


def reserve_game_username(scope_id: int, user_id: int, desired: str, status: str) -> str:
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            if _is_username_taken_pg(cur, scope_id, desired, user_id):
                conn.rollback()
                return "taken"
            cur.execute(
                "UPDATE fc_multi_users SET game_username = %s, game_status = %s WHERE scope_id = %s AND user_id = %s",
                (desired, status, scope_id, user_id),
            )
            conn.commit()
            return "ok"

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            if _is_username_taken_sqlite(conn, scope_id, desired, user_id):
                return "taken"
            with conn:
                conn.execute(
                    "UPDATE fc_multi_users SET game_username = ?, game_status = ? WHERE scope_id = ? AND user_id = ?",
                    (desired, status, scope_id, user_id),
                )
            return "ok"


def reserve_rename_request(scope_id: int, user_id: int, new_name: str) -> str:
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            if _is_username_taken_pg(cur, scope_id, new_name, user_id):
                conn.rollback()
                return "taken"
            cur.execute(
                "UPDATE fc_multi_users SET pending_rename = %s WHERE scope_id = %s AND user_id = %s AND game_status = 'active'",
                (new_name, scope_id, user_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return "not_active"
            conn.commit()
            return "ok"

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            if _is_username_taken_sqlite(conn, scope_id, new_name, user_id):
                return "taken"
            with conn:
                cur = conn.execute(
                    "UPDATE fc_multi_users SET pending_rename = ? WHERE scope_id = ? AND user_id = ? AND game_status = 'active'",
                    (new_name, scope_id, user_id),
                )
                if cur.rowcount == 0:
                    return "not_active"
            return "ok"


def activate_custom_game_account(scope_id: int, target_id: int, password: str):
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT game_username, game_status FROM fc_multi_users WHERE scope_id = %s AND user_id = %s FOR UPDATE",
                (scope_id, target_id),
            )
            row = cur.fetchone()
            if not row or row[1] != "pending":
                conn.rollback()
                return False, None
            g_name = row[0]
            cur.execute(
                "UPDATE fc_multi_users SET game_status = 'active', game_password = %s "
                "WHERE scope_id = %s AND user_id = %s AND game_status = 'pending'",
                (password, scope_id, target_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return False, None
            conn.commit()
            return True, g_name

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            row = conn.execute(
                "SELECT game_username, game_status FROM fc_multi_users WHERE scope_id = ? AND user_id = ?",
                (scope_id, target_id),
            ).fetchone()
            if not row or row[1] != "pending":
                return False, None
            g_name = row[0]
            with conn:
                cur = conn.execute(
                    "UPDATE fc_multi_users SET game_status = 'active', game_password = ? "
                    "WHERE scope_id = ? AND user_id = ? AND game_status = 'pending'",
                    (password, scope_id, target_id),
                )
                if cur.rowcount == 0:
                    return False, None
            return True, g_name


def reject_custom_game_account(scope_id: int, target_id: int) -> bool:
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_multi_users SET game_username = NULL, game_password = NULL, game_status = 'none' "
                "WHERE scope_id = %s AND user_id = %s AND game_status = 'pending'",
                (scope_id, target_id),
            )
            ok = cur.rowcount > 0
            conn.commit()
            return ok

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                cur = conn.execute(
                    "UPDATE fc_multi_users SET game_username = NULL, game_password = NULL, game_status = 'none' "
                    "WHERE scope_id = ? AND user_id = ? AND game_status = 'pending'",
                    (scope_id, target_id),
                )
                return cur.rowcount > 0


def apply_rename_request(scope_id: int, target_id: int, new_pass_input: str):
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT game_password, pending_rename, game_status FROM fc_multi_users "
                "WHERE scope_id = %s AND user_id = %s FOR UPDATE",
                (scope_id, target_id),
            )
            row = cur.fetchone()
            if not row or row[2] != "active" or not row[1]:
                conn.rollback()
                return False, None, None
            old_pass, new_name = row[0], row[1]
            final_pass = old_pass if new_pass_input == "." else new_pass_input
            cur.execute(
                "UPDATE fc_multi_users SET game_username = %s, game_password = %s, pending_rename = NULL "
                "WHERE scope_id = %s AND user_id = %s",
                (new_name, final_pass, scope_id, target_id),
            )
            conn.commit()
            return True, new_name, final_pass

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            row = conn.execute(
                "SELECT game_password, pending_rename, game_status FROM fc_multi_users "
                "WHERE scope_id = ? AND user_id = ?",
                (scope_id, target_id),
            ).fetchone()
            if not row or row[2] != "active" or not row[1]:
                return False, None, None
            old_pass, new_name = row[0], row[1]
            final_pass = old_pass if new_pass_input == "." else new_pass_input
            with conn:
                conn.execute(
                    "UPDATE fc_multi_users SET game_username = ?, game_password = ?, pending_rename = NULL "
                    "WHERE scope_id = ? AND user_id = ?",
                    (new_name, final_pass, scope_id, target_id),
                )
            return True, new_name, final_pass


def reject_rename_request(scope_id: int, target_id: int) -> bool:
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_multi_users SET pending_rename = NULL "
                "WHERE scope_id = %s AND user_id = %s AND pending_rename IS NOT NULL",
                (scope_id, target_id),
            )
            ok = cur.rowcount > 0
            conn.commit()
            return ok

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                cur = conn.execute(
                    "UPDATE fc_multi_users SET pending_rename = NULL "
                    "WHERE scope_id = ? AND user_id = ? AND pending_rename IS NOT NULL",
                    (scope_id, target_id),
                )
                return cur.rowcount > 0


def create_deposit_tx(scope_id: int, bot_num: int, user_id: int, amount: float, details: str) -> int:
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO fc_multi_tx (scope_id, bot_num, user_id, tx_type, amount, details, status, created_at)
                VALUES (%s, %s, %s, 'deposit', %s, %s, 'pending', %s) RETURNING id
                """,
                (scope_id, bot_num, user_id, amount, details, now),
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
                    INSERT INTO fc_multi_tx (scope_id, bot_num, user_id, tx_type, amount, details, status, created_at)
                    VALUES (?, ?, ?, 'deposit', ?, ?, 'pending', ?)
                    """,
                    (scope_id, bot_num, user_id, amount, details, now),
                )
                return int(cur.lastrowid)


def create_withdraw_tx(scope_id: int, bot_num: int, user_id: int, amount: float, details: str):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_multi_users SET balance = balance - %s WHERE scope_id = %s AND user_id = %s AND balance >= %s",
                (amount, scope_id, user_id, amount),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            cur.execute(
                """
                INSERT INTO fc_multi_tx (scope_id, bot_num, user_id, tx_type, amount, details, status, created_at)
                VALUES (%s, %s, %s, 'withdraw', %s, %s, 'pending', %s) RETURNING id
                """,
                (scope_id, bot_num, user_id, amount, details, now),
            )
            tx_id = int(cur.fetchone()[0])
            conn.commit()
            return tx_id

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                cur = conn.execute(
                    "UPDATE fc_multi_users SET balance = balance - ? WHERE scope_id = ? AND user_id = ? AND balance >= ?",
                    (amount, scope_id, user_id, amount),
                )
                if cur.rowcount == 0:
                    return None
                tx_cur = conn.execute(
                    """
                    INSERT INTO fc_multi_tx (scope_id, bot_num, user_id, tx_type, amount, details, status, created_at)
                    VALUES (?, ?, ?, 'withdraw', ?, ?, 'pending', ?)
                    """,
                    (scope_id, bot_num, user_id, amount, details, now),
                )
                return int(tx_cur.lastrowid)


def get_user_history(scope_id: int, user_id: int, limit: int = 10):
    sql = "SELECT id, user_id, tx_type, amount, details, status, created_at FROM fc_multi_tx WHERE scope_id = "
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(sql + "%s AND user_id = %s ORDER BY id DESC LIMIT %s", (scope_id, user_id, limit))
            rows = cur.fetchall()
            conn.commit()
    else:
        with sqlite_lock:
            with closing(sqlite3.connect(SQLITE_PATH)) as conn:
                conn.execute("PRAGMA busy_timeout=5000;")
                rows = conn.execute(
                    sql + "? AND user_id = ? ORDER BY id DESC LIMIT ?", (scope_id, user_id, limit)
                ).fetchall()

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


def decide_transaction(scope_id: int, tx_id: int, approve: bool):
    new_status = "approved" if approve else "rejected"
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, user_id, tx_type, amount, details, status FROM fc_multi_tx "
                "WHERE id = %s AND scope_id = %s FOR UPDATE",
                (tx_id, scope_id),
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
                "UPDATE fc_multi_tx SET status = %s WHERE id = %s AND scope_id = %s AND status = 'pending'",
                (new_status, tx_id, scope_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            if tx["tx_type"] == "deposit" and approve:
                cur.execute(
                    "UPDATE fc_multi_users SET balance = balance + %s WHERE scope_id = %s AND user_id = %s",
                    (tx["amount"], scope_id, tx["user_id"]),
                )
            elif tx["tx_type"] == "withdraw" and not approve:
                cur.execute(
                    "UPDATE fc_multi_users SET balance = balance + %s WHERE scope_id = %s AND user_id = %s",
                    (tx["amount"], scope_id, tx["user_id"]),
                )
            conn.commit()
            return tx

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            row = conn.execute(
                "SELECT id, user_id, tx_type, amount, details, status FROM fc_multi_tx WHERE id = ? AND scope_id = ?",
                (tx_id, scope_id),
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
                    "UPDATE fc_multi_tx SET status = ? WHERE id = ? AND scope_id = ? AND status = 'pending'",
                    (new_status, tx_id, scope_id),
                )
                if cur.rowcount == 0:
                    return None
                if tx["tx_type"] == "deposit" and approve:
                    conn.execute(
                        "UPDATE fc_multi_users SET balance = balance + ? WHERE scope_id = ? AND user_id = ?",
                        (tx["amount"], scope_id, tx["user_id"]),
                    )
                elif tx["tx_type"] == "withdraw" and not approve:
                    conn.execute(
                        "UPDATE fc_multi_users SET balance = balance + ? WHERE scope_id = ? AND user_id = ?",
                        (tx["amount"], scope_id, tx["user_id"]),
                    )
            return tx


def add_balance_admin(scope_id: int, target_id: int, amount: float):
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE fc_multi_users SET balance = GREATEST(0, balance + %s) "
                "WHERE scope_id = %s AND user_id = %s RETURNING balance",
                (amount, scope_id, target_id),
            )
            row = cur.fetchone()
            conn.commit()
            return float(row[0]) if row else None

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                cur = conn.execute(
                    "UPDATE fc_multi_users SET balance = MAX(0, balance + ?) WHERE scope_id = ? AND user_id = ?",
                    (amount, scope_id, target_id),
                )
                if cur.rowcount == 0:
                    return None
                row = conn.execute(
                    "SELECT balance FROM fc_multi_users WHERE scope_id = ? AND user_id = ?",
                    (scope_id, target_id),
                ).fetchone()
                return float(row[0]) if row else None


def get_admin_stats(scope_id: int):
    q_users = (
        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN game_status = 'active' THEN 1 ELSE 0 END), 0), "
        "COALESCE(SUM(balance), 0) FROM fc_multi_users WHERE scope_id = "
    )
    q_tx = "SELECT COUNT(*) FROM fc_multi_tx WHERE status = 'pending' AND scope_id = "
    q_stock = "SELECT COUNT(*) FROM fc_multi_stock WHERE is_used = 0 AND scope_id = "
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute(q_users + "%s", (scope_id,))
            u = cur.fetchone()
            cur.execute(q_tx + "%s", (scope_id,))
            t = cur.fetchone()
            cur.execute(q_stock + "%s", (scope_id,))
            s = cur.fetchone()
            conn.commit()
            return int(u[0]), int(u[1]), float(u[2]), int(t[0]), int(s[0])

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            u = conn.execute(q_users + "?", (scope_id,)).fetchone()
            t = conn.execute(q_tx + "?", (scope_id,)).fetchone()
            s = conn.execute(q_stock + "?", (scope_id,)).fetchone()
            return int(u[0]), int(u[1]), float(u[2]), int(t[0]), int(s[0])


def get_all_user_ids(scope_id: int):
    if USE_POSTGRES:
        with pg_conn_ctx() as conn:
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM fc_multi_users WHERE scope_id = %s", (scope_id,))
            rows = cur.fetchall()
            conn.commit()
            return [int(r[0]) for r in rows]

    with sqlite_lock:
        with closing(sqlite3.connect(SQLITE_PATH)) as conn:
            conn.execute("PRAGMA busy_timeout=5000;")
            return [
                int(r[0])
                for r in conn.execute("SELECT user_id FROM fc_multi_users WHERE scope_id = ?", (scope_id,)).fetchall()
            ]


init_db()
# === نهاية الجزء الأول (الصق الجزء الثاني تحت هذا السطر مباشرة) ===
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


def active_game_markup(has_pending_rename: bool = False):
    markup = types.InlineKeyboardMarkup(row_width=1)
    if not has_pending_rename:
        markup.add(types.InlineKeyboardButton("🔄 طلب تغيير اسم الحساب", callback_data="request_rename_account"))
    markup.add(types.InlineKeyboardButton("🔙 القائمة الرئيسية", callback_data="menu_main"))
    return markup


def cancel_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ إلغاء العملية", callback_data="cancel_action"))
    return markup


def admin_cancel_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ إلغاء الإدخال", callback_data="admin_cancel_step"))
    return markup


def bots_list_text() -> str:
    lines = ["🤖 <b>إدارة الـ 5 بوتات (لوحة المالك الرئيسي)</b>", "━━━━━━━━━━━━━━━━━━━━"]
    for i in range(1, 6):
        cfg = get_bot_cfg(i)
        uname = _bot_usernames.get(i)
        live_tag = f"🟢 {html.escape(uname)}" if uname else "⚪ بدون توكن"
        mode_tag = "🔗 رئيسي" if cfg["mode"] == "main" else "🔀 حساب آخر"
        iso_tag = "مستقل" if cfg["isolated_db"] else "مشترك"
        lines.append(f"<b>بوت {i}:</b> {live_tag} | {mode_tag} | {iso_tag}")
    lines.append("━━━━━━━━━━━━━━━━━━━━\nاختر البوت لتعديل بياناته:")
    return "\n".join(lines)


def bots_list_markup():
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(
        types.InlineKeyboardButton("🤖 بوت 1", callback_data="cfg_bot_1"),
        types.InlineKeyboardButton("🤖 بوت 2", callback_data="cfg_bot_2"),
        types.InlineKeyboardButton("🤖 بوت 3", callback_data="cfg_bot_3"),
        types.InlineKeyboardButton("🤖 بوت 4", callback_data="cfg_bot_4"),
        types.InlineKeyboardButton("🤖 بوت 5", callback_data="cfg_bot_5"),
    )
    return kb


def bot_detail_text(target_bot: int) -> str:
    cfg = get_bot_cfg(target_bot)
    uname = _bot_usernames.get(target_bot) or "غير مشغّل (أضف التوكن في الاستضافة)"
    mode_lbl = "🔗 مرتبط بالحساب الأساسي" if cfg["mode"] == "main" else "🔀 حساب آخر (مخصّص)"
    iso_lbl = "📦 مخزون وأرصدة مستقلة" if cfg["isolated_db"] else "🔗 مشترك مع الأساسي"
    return (
        f"⚙️ <b>إعدادات البوت رقم {target_bot}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🤖 <b>الحالة/المعرف:</b> <code>{html.escape(uname)}</code>\n"
        f"📌 <b>الوضع:</b> {mode_lbl}\n"
        f"👤 <b>الأدمن:</b> <code>{cfg['admin_id']}</code>\n"
        f"💳 <b>شام كاش:</b> <code>{html.escape(cfg['sham_cash'])}</code>\n"
        f"🌐 <b>الموقع:</b> {html.escape(cfg['site_url'])}\n"
        f"🗄 <b>البيانات والمخزون:</b> {iso_lbl}"
    )


def bot_detail_markup(target_bot: int):
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(
        types.InlineKeyboardButton("🔗 ربط بالأساسي (نفس شام كاش والمخزون)", callback_data=f"cfg_set_main_{target_bot}"),
        types.InlineKeyboardButton("🔀 تعيين كحساب آخر (تعبئة البيانات الآن)", callback_data=f"cfg_set_custom_{target_bot}"),
        types.InlineKeyboardButton("🔙 قائمة الـ 5 بوتات", callback_data="cfg_list"),
    )
    return kb


def safe_edit(bot_obj, chat_id, message_id, text, reply_markup=None):
    try:
        bot_obj.edit_message_text(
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


def format_game_card(site_url: str, g_user: str, g_pass: str = None, pending_rename: str = None) -> str:
    pass_line = (
        f"🔑 <b>كلمة المرور:</b> <code>{html.escape(g_pass)}</code>\n"
        if g_pass
        else ""
    )
    ren_line = (
        f"\n⏳ <b>طلب تغيير الاسم قيد المراجعة إلى:</b> <code>{html.escape(pending_rename)}</code>"
        if pending_rename
        else ""
    )
    return (
        f"🎮 <b>بيانات حساب Fastichancy الخاص بك</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>اسم المستخدم:</b> <code>{html.escape(g_user)}</code>\n"
        f"{pass_line}"
        f"🌐 <b>رابط الموقع:</b> {html.escape(site_url)}\n"
        f"📌 <b>الحالة:</b> ✅ مفعل وجاهز للّعب"
        f"{ren_line}"
    )


# ================= تسجيل المعالجات لكل بوت بشكل مستقل =================
def register_bot_handlers(bot_num: int, bot: telebot.TeleBot):
    def is_bot_admin(uid: int, cfg: dict) -> bool:
        return uid in (cfg["admin_id"], SUPER_ADMIN_ID)

    @bot.message_handler(commands=["start", "cancel"])
    def send_welcome(message):
        bot.clear_step_handler_by_chat_id(message.chat.id)
        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        ensure_user(scope_id, message.from_user)
        user = get_user(scope_id, message.from_user.id)

        kb_key = (bot_num, message.from_user.id)
        need_kb_clean = False
        with cache_lock:
            if kb_key not in _kb_cleaned_users:
                _kb_cleaned_users.add(kb_key)
                need_kb_clean = True

        if need_kb_clean:
            try:
                tmp = bot.send_message(message.chat.id, "🔄", reply_markup=types.ReplyKeyboardRemove())
                bot.delete_message(message.chat.id, tmp.message_id)
            except Exception:
                pass

        bot.send_message(message.chat.id, welcome_text(user), reply_markup=main_menu_markup())

    @bot.message_handler(commands=["bots"])
    def handle_bots_cmd(message):
        if message.from_user.id != SUPER_ADMIN_ID:
            return
        bot.clear_step_handler_by_chat_id(message.chat.id)
        bot.send_message(message.chat.id, bots_list_text(), reply_markup=bots_list_markup())

    @bot.message_handler(commands=["admin"])
    def handle_admin_cmd(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        scope_id = get_scope_id(cfg)
        total_users, active_games, total_bal, pending_tx, stock_avail = get_admin_stats(scope_id)
        _invalidate_stock_cache(scope_id, stock_avail)
        bots_line = "\n• <code>/bots</code> (تبديل وإدارة الـ 5 بوتات)" if message.from_user.id == SUPER_ADMIN_ID else ""
        bot.send_message(
            message.chat.id,
            f"👑 <b>لوحة تحكم الأدمن — بوت رقم {bot_num}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🗄 <b>القاعدة:</b> {html.escape(DB_STATUS_MSG)}\n"
            f"📌 <b>نطاق البيانات:</b> {'مستقل (بوت ' + str(bot_num) + ')' if scope_id else 'مشترك مع الأساسي'}\n"
            f"💳 <b>شام كاش:</b> <code>{html.escape(cfg['sham_cash'])}</code>\n"
            f"👥 <b>المستخدمون:</b> <code>{total_users}</code> | 🎮 <b>المفعلون:</b> <code>{active_games}</code>\n"
            f"📦 <b>المخزون المتاح:</b> <code>{stock_avail}</code> | ⏳ <b>المعلقة:</b> <code>{pending_tx}</code>\n"
            f"💰 <b>مجموع الأرصدة:</b> <code>{total_bal:,.2f}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 <b>الأوامر:</b>\n"
            f"• <code>/addstock</code> | <code>/stock</code>\n"
            f"• <code>/add الآيدي المبلغ</code> | <code>/user الآيدي</code>\n"
            f"• <code>/broadcast</code>{bots_line}",
        )

    @bot.message_handler(commands=["stock"])
    def handle_stock_cmd(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        scope_id = get_scope_id(cfg)
        avail = get_stock_count(scope_id, use_cache=False)
        bot.reply_to(
            message,
            f"📦 <b>المتوفر في المخزون:</b> <code>{avail}</code> حساب.\n"
            f"لإضافة حسابات جديدة أرسل: <code>/addstock</code>",
        )

    @bot.message_handler(commands=["addstock"])
    def handle_addstock_cmd(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        bot.clear_step_handler_by_chat_id(message.chat.id)
        msg = bot.send_message(
            message.chat.id,
            "📦 <b>إضافة حسابات جاهزة إلى المخزون</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "أرسل قائمة الحسابات (حتى 100+ حساب، كل حساب في سطر) بالصيغة:\n"
            "<code>اسم_المستخدم:كلمة_المرور</code>",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_add_stock)

    def _check_admin_slash_interrupt(message, txt: str) -> bool:
        if txt in ("/start", "/cancel"):
            send_welcome(message)
            return True
        if txt == "/bots" and message.from_user.id == SUPER_ADMIN_ID:
            handle_bots_cmd(message)
            return True
        if txt == "/admin":
            handle_admin_cmd(message)
            return True
        return False

    def process_add_stock(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال الحسابات كنص.", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_add_stock)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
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

        scope_id = get_scope_id(cfg)
        added, skipped, total_avail = add_stock_accounts(scope_id, parsed)
        bot.send_message(
            message.chat.id,
            f"✅ <b>تم تحديث المخزون بنجاح</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"➕ <b>تمت إضافة:</b> <code>{added}</code> حساب\n"
            f"⏭ <b>تم تجاهل:</b> <code>{skipped + invalid_count}</code>\n"
            f"📦 <b>إجمالي المتاح الآن:</b> <code>{total_avail}</code> حساب",
            reply_markup=back_markup(),
        )

    @bot.message_handler(commands=["broadcast"])
    def handle_broadcast_cmd(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        bot.clear_step_handler_by_chat_id(message.chat.id)
        msg = bot.send_message(
            message.chat.id,
            "📢 أرسل الآن الرسالة (أو الصورة) التي تريد إرسالها للمستخدمين:",
            reply_markup=cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_broadcast)

    def process_broadcast(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        if message.text and _check_admin_slash_interrupt(message, message.text.strip()):
            return

        scope_id = get_scope_id(cfg)
        user_ids = get_all_user_ids(scope_id)
        status = bot.send_message(message.chat.id, f"⏳ جاري الإرسال بالخلفية إلى <code>{len(user_ids)}</code> مستخدم...")

        photo_id = message.photo[-1].file_id if message.photo else None
        caption_txt = message.caption or ""
        raw_txt = message.text or ""

        def _bg_send():
            sent, failed = 0, 0
            for uid in user_ids:
                try:
                    if photo_id:
                        bot.send_photo(uid, photo_id, caption=caption_txt, parse_mode=None)
                    elif raw_txt:
                        bot.send_message(uid, raw_txt, parse_mode=None)
                    else:
                        continue
                    sent += 1
                except Exception:
                    failed += 1
                time.sleep(0.04)
            safe_edit(
                bot,
                status.chat.id,
                status.message_id,
                f"📢 <b>اكتمل الإرسال الجماعي</b>\n✅ وصل: <code>{sent}</code> | ❌ فشل: <code>{failed}</code>",
                back_markup(),
            )

        threading.Thread(target=_bg_send, daemon=True).start()

    @bot.message_handler(commands=["add"])
    def handle_admin_add(message):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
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

        scope_id = get_scope_id(cfg)
        new_bal = add_balance_admin(scope_id, target_id, amount)
        if new_bal is None:
            bot.reply_to(message, "❌ هذا المستخدم غير مسجل بهذا البوت بعد.")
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
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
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
        u = get_user(get_scope_id(cfg), target_id)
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

    # ================= معالج إعدادات البوتات الـ 5 من التلغرام =================
    def process_cfg_admin(message, target_bot: int, wdata: dict):
        if message.from_user.id != SUPER_ADMIN_ID:
            return
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ أرسل رقم الآيدي أو نقطة <code>.</code>:", reply_markup=admin_cancel_markup())
            bot.register_next_step_handler(msg, process_cfg_admin, target_bot, wdata)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
            return
        if txt == ".":
            wdata["admin_id"] = SUPER_ADMIN_ID
        else:
            try:
                wdata["admin_id"] = int(txt)
            except ValueError:
                msg = bot.send_message(message.chat.id, "⚠️ آيدي غير صحيح. أرسل رقماً أو <code>.</code>:", reply_markup=admin_cancel_markup())
                bot.register_next_step_handler(msg, process_cfg_admin, target_bot, wdata)
                return

        msg = bot.send_message(
            message.chat.id,
            f"2️⃣ أرسل الآن <b>عنوان شام كاش</b> الخاص بالبوت رقم {target_bot}\n"
            f"<i>(أو أرسل نقطة <code>.</code> ليبقى على حسابك الأساسي)</i>:",
            reply_markup=admin_cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_cfg_sham, target_bot, wdata)

    def process_cfg_sham(message, target_bot: int, wdata: dict):
        if message.from_user.id != SUPER_ADMIN_ID:
            return
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ أرسل عنوان شام كاش أو <code>.</code>:", reply_markup=admin_cancel_markup())
            bot.register_next_step_handler(msg, process_cfg_sham, target_bot, wdata)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
            return
        wdata["sham_cash"] = DEFAULT_SHAM_CASH if txt == "." else txt[:150]

        msg = bot.send_message(
            message.chat.id,
            f"3️⃣ أرسل <b>رابط الموقع</b> الخاص بالبوت رقم {target_bot}\n"
            f"<i>(أو أرسل نقطة <code>.</code> للرابط الافتراضي <code>{html.escape(DEFAULT_SITE_URL)}</code>)</i>:",
            reply_markup=admin_cancel_markup(),
        )
        bot.register_next_step_handler(msg, process_cfg_site, target_bot, wdata)

    def process_cfg_site(message, target_bot: int, wdata: dict):
        if message.from_user.id != SUPER_ADMIN_ID:
            return
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ أرسل رابط الموقع أو <code>.</code>:", reply_markup=admin_cancel_markup())
            bot.register_next_step_handler(msg, process_cfg_site, target_bot, wdata)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
            return
        wdata["site_url"] = DEFAULT_SITE_URL if txt == "." else txt[:200]

        with cache_lock:
            _pending_cfg_wizard[(bot_num, message.from_user.id)] = wdata

        kb = types.InlineKeyboardMarkup(row_width=1)
        kb.add(
            types.InlineKeyboardButton("📦 مخزون وأرصدة مستقلة تماماً لهذا البوت", callback_data=f"cfg_iso_1_{target_bot}"),
            types.InlineKeyboardButton("🔗 مشاركة نفس المخزون والأرصدة مع الأساسي", callback_data=f"cfg_iso_0_{target_bot}"),
            types.InlineKeyboardButton("❌ إلغاء الإدخال", callback_data="admin_cancel_step"),
        )
        bot.send_message(
            message.chat.id,
            f"4️⃣ <b>اختر نظام المخزون والأرصدة للبوت رقم {target_bot}:</b>",
            reply_markup=kb,
        )

    # ================= معالجة الأزرار =================
    @bot.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        ensure_user(scope_id, call.from_user)
        data = call.data
        user_id = call.from_user.id

        if data.startswith("menu_") or data in (
            "cancel_action",
            "claim_stock_account",
            "request_custom_account",
            "request_rename_account",
        ):
            bot.clear_step_handler_by_chat_id(call.message.chat.id)

        if data == "admin_cancel_step":
            if not is_bot_admin(user_id, cfg):
                bot.answer_callback_query(call.id)
                return
            bot.clear_step_handler_by_chat_id(call.message.chat.id)
            with cache_lock:
                _pending_cfg_wizard.pop((bot_num, user_id), None)
            bot.answer_callback_query(call.id, "تم الإلغاء.")
            try:
                bot.delete_message(call.message.chat.id, call.message.message_id)
            except Exception:
                pass
            return

        if data == "cfg_list" or data.startswith("cfg_"):
            if user_id != SUPER_ADMIN_ID:
                bot.answer_callback_query(call.id, "⛔ خاص بالمالك الرئيسي فقط.", show_alert=True)
                return

            if data == "cfg_list":
                bot.answer_callback_query(call.id)
                safe_edit(bot, call.message.chat.id, call.message.message_id, bots_list_text(), bots_list_markup())
                return

            if data.startswith("cfg_bot_"):
                t_bot = int(data.split("_")[-1])
                bot.answer_callback_query(call.id)
                safe_edit(bot, call.message.chat.id, call.message.message_id, bot_detail_text(t_bot), bot_detail_markup(t_bot))
                return

            if data.startswith("cfg_set_main_"):
                t_bot = int(data.split("_")[-1])
                save_bot_config(t_bot, "main", SUPER_ADMIN_ID, DEFAULT_SHAM_CASH, DEFAULT_SITE_URL, 0)
                bot.answer_callback_query(call.id, f"✅ تم ربط بوت {t_bot} بالحساب الأساسي!")
                safe_edit(bot, call.message.chat.id, call.message.message_id, bot_detail_text(t_bot), bot_detail_markup(t_bot))
                return

            if data.startswith("cfg_set_custom_"):
                t_bot = int(data.split("_")[-1])
                bot.clear_step_handler_by_chat_id(call.message.chat.id)
                bot.answer_callback_query(call.id)
                msg = bot.send_message(
                    call.message.chat.id,
                    f"1️⃣ أرسل الآن <b>آيدي الأدمن</b> الخاص بالبوت رقم {t_bot}\n"
                    f"<i>(أو أرسل نقطة <code>.</code> ليكون حسابك <code>{SUPER_ADMIN_ID}</code>)</i>:",
                    reply_markup=admin_cancel_markup(),
                )
                bot.register_next_step_handler(msg, process_cfg_admin, t_bot, {"bot_num": t_bot})
                return

            if data.startswith("cfg_iso_"):
                parts = data.split("_")
                iso_val = int(parts[2])
                t_bot = int(parts[3])
                with cache_lock:
                    wdata = _pending_cfg_wizard.pop((bot_num, user_id), None)
                if not wdata or wdata.get("bot_num") != t_bot:
                    bot.answer_callback_query(call.id, "انتهت صلاحية الجلسة، أعد المحاولة.", show_alert=True)
                    return
                save_bot_config(
                    t_bot,
                    "custom",
                    wdata["admin_id"],
                    wdata["sham_cash"],
                    wdata["site_url"],
                    iso_val,
                )
                bot.answer_callback_query(call.id, f"✅ تم حفظ إعدادات بوت {t_bot} فوراً!")
                safe_edit(bot, call.message.chat.id, call.message.message_id, bot_detail_text(t_bot), bot_detail_markup(t_bot))
                return

        if data == "menu_main" or data == "cancel_action":
            bot.answer_callback_query(call.id)
            user = get_user(scope_id, user_id)
            safe_edit(bot, call.message.chat.id, call.message.message_id, welcome_text(user), main_menu_markup())

        elif data == "menu_profile":
            bot.answer_callback_query(call.id)
            user = get_user(scope_id, user_id)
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
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, back_markup())

        elif data == "menu_game":
            bot.answer_callback_query(call.id)
            user = get_user(scope_id, user_id)
            if user["game_status"] == "active":
                text = format_game_card(cfg["site_url"], user["game_username"], user["game_password"], user["pending_rename"])
                safe_edit(
                    bot,
                    call.message.chat.id,
                    call.message.message_id,
                    text,
                    active_game_markup(has_pending_rename=bool(user["pending_rename"])),
                )
            elif user["game_status"] == "pending":
                text = (
                    f"🎮 <b>حساب Fastichancy الخاص بك</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"▫️ <b>الاسم المطلوب:</b> <code>{html.escape(user['game_username'])}</code>\n"
                    f"▫️ <b>الحالة:</b> ⏳ طلبك قيد المراجعة والتفعيل من الإدارة."
                )
                safe_edit(bot, call.message.chat.id, call.message.message_id, text, back_markup())
            else:
                avail = get_stock_count(scope_id, use_cache=True)
                if avail > 0:
                    kb = types.InlineKeyboardMarkup(row_width=1)
                    kb.add(
                        types.InlineKeyboardButton("⚡ استلام حساب جاهز فوراً", callback_data="claim_stock_account"),
                        types.InlineKeyboardButton("✏️ اختيار اسم مخصص (بموافقة الإدارة)", callback_data="request_custom_account"),
                        types.InlineKeyboardButton("🔙 القائمة الرئيسية", callback_data="menu_main"),
                    )
                    text = (
                        f"🎮 <b>إنشاء حساب Fastichancy</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"اختر الطريقة التي تناسبك:\n\n"
                        f"1️⃣ <b>استلام حساب جاهز فوراً:</b> يصلك الآن خلال ثانية واحدة.\n"
                        f"2️⃣ <b>اختيار اسم مخصص:</b> تكتب الاسم الذي تحبه ويتم تجهيزه لك."
                    )
                    safe_edit(bot, call.message.chat.id, call.message.message_id, text, kb)
                else:
                    text = (
                        f"🎮 <b>إنشاء حساب Fastichancy جديد</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"أرسل الآن <b>اسم المستخدم</b> الذي ترغب به لحساب اللعبة.\n"
                        f"📌 الشروط: أحرف إنجليزية وأرقام أو (<code>_</code>) فقط، من 4 إلى 20 خانة."
                    )
                    safe_edit(bot, call.message.chat.id, call.message.message_id, text, cancel_markup())
                    bot.register_next_step_handler(call.message, process_game_username)

        elif data == "request_custom_account":
            user = get_user(scope_id, user_id)
            if user["game_status"] != "none":
                bot.answer_callback_query(call.id, "لديك حساب بالفعل أو طلب قيد المراجعة.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            text = (
                f"✏️ <b>اختيار اسم حساب مخصص</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"أرسل الآن <b>اسم المستخدم</b> الذي تحبه لحساب اللعبة.\n"
                f"📌 الشروط: أحرف إنجليزية وأرقام أو (<code>_</code>) فقط، من 4 إلى 20 خانة."
            )
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, cancel_markup())
            bot.register_next_step_handler(call.message, process_game_username)

        elif data == "request_rename_account":
            user = get_user(scope_id, user_id)
            if user["game_status"] != "active":
                bot.answer_callback_query(call.id, "يجب أن يكون لديك حساب مفعل أولاً.", show_alert=True)
                return
            if user["pending_rename"]:
                bot.answer_callback_query(call.id, "لديك طلب تغيير اسم قيد المراجعة بالفعل.", show_alert=True)
                return
            bot.answer_callback_query(call.id)
            text = (
                f"🔄 <b>طلب تغيير اسم حساب Fastichancy</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 حسابك الحالي: <code>{html.escape(user['game_username'])}</code>\n\n"
                f"✏️ أرسل الآن <b>الاسم الجديد</b> المطلوب:\n"
                f"📌 الشروط: أحرف إنجليزية وأرقام أو (<code>_</code>) فقط، من 4 إلى 20 خانة."
            )
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, cancel_markup())
            bot.register_next_step_handler(call.message, process_rename_username)

        elif data == "claim_stock_account":
            status, g_user, g_pass, remaining = claim_stock_for_user(scope_id, user_id)
            if status == "ok":
                bot.answer_callback_query(call.id, "✅ تم تسليم حسابك بنجاح!")
                safe_edit(
                    bot,
                    call.message.chat.id,
                    call.message.message_id,
                    format_game_card(cfg["site_url"], g_user, g_pass),
                    active_game_markup(has_pending_rename=False),
                )
                warn = "\n⚠️ <b>تنبيه: المخزون منخفض، أضف حسابات جديدة بـ /addstock</b>" if remaining <= 3 else ""
                notify_admin_async(
                    bot.send_message,
                    cfg["admin_id"],
                    f"⚡ <b>تسليم حساب فوري (بوت {bot_num})</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"👤 اللاعب: {html.escape(call.from_user.first_name or '')} (<code>{user_id}</code>)\n"
                    f"🎮 الحساب: <code>{html.escape(g_user)}</code>\n"
                    f"📦 المتبقي بالمخزون: <code>{remaining}</code>{warn}",
                )
            elif status == "already_has":
                bot.answer_callback_query(call.id)
                user = get_user(scope_id, user_id)
                safe_edit(
                    bot,
                    call.message.chat.id,
                    call.message.message_id,
                    format_game_card(cfg["site_url"], user["game_username"], user["game_password"], user["pending_rename"]),
                    active_game_markup(has_pending_rename=bool(user["pending_rename"])),
                )
            else:
                bot.answer_callback_query(call.id)
                text = (
                    f"🎮 <b>إنشاء حساب Fastichancy جديد</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"أرسل الآن <b>اسم المستخدم</b> الذي ترغب به لحساب اللعبة ليتم تجهيزه لك:"
                )
                safe_edit(bot, call.message.chat.id, call.message.message_id, text, cancel_markup())
                bot.register_next_step_handler(call.message, process_game_username)
                notify_admin_async(
                    bot.send_message,
                    cfg["admin_id"],
                    f"⚠️ <b>تنبيه (بوت {bot_num}):</b> مخزون الحسابات الجاهزة فارغ! أرسل <code>/addstock</code>.",
                )

        elif data == "menu_deposit":
            bot.answer_callback_query(call.id)
            pay_txt = (
                "💳 <b>طريقة التعبئة المعتمدة (شام كاش فقط):</b>\n"
                f"<code>{html.escape(cfg['sham_cash'])}</code>\n"
                "<i>(اضغط على العنوان أعلاه لنسخه)</i>\n"
            )
            text = (
                f"➕ <b>طلب تعبئة رصيد (شام كاش)</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{pay_txt}\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💵 حوّل المبلغ ثم أرسل الآن <b>قيمة المبلغ</b> الذي حولته (أرقام فقط):"
            )
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, cancel_markup())
            bot.register_next_step_handler(call.message, process_deposit_amount)

        elif data == "menu_withdraw":
            user = get_user(scope_id, user_id)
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
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, cancel_markup())
            bot.register_next_step_handler(call.message, process_withdraw_amount)

        elif data == "menu_history":
            bot.answer_callback_query(call.id)
            rows = get_user_history(scope_id, user_id, limit=10)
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
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, back_markup())

        elif data == "menu_help":
            bot.answer_callback_query(call.id)
            text = (
                "ℹ️ <b>مساعدة وتعليمات البوت</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "1️⃣ احصل على حساب جاهز فوراً أو اطلب اسماً مخصصاً من زر <b>حساب Fastichancy</b>.\n"
                "2️⃣ لتعبئة الرصيد، حوّل عبر <b>شام كاش</b> للحساب الموضح، ثم أرسل المبلغ وصورة الإيصال أو رقم العملية من زر <b>تعبئة رصيد</b>.\n"
                "3️⃣ عند السحب عبر شام كاش يتم حجز المبلغ تلقائياً لحين تأكيد التحويل من الإدارة، وفي حال الرفض يعود الرصيد فوراً لحسابك."
            )
            safe_edit(bot, call.message.chat.id, call.message.message_id, text, back_markup())

        elif data.startswith("acc_pass_") or data.startswith("acc_reject_"):
            if not is_bot_admin(user_id, cfg):
                bot.answer_callback_query(call.id, "⛔ هذا الإجراء خاص بالأدمن فقط.", show_alert=True)
                return
            target_id = int(data.split("_")[-1])
            if data.startswith("acc_pass_"):
                u = get_user(scope_id, target_id)
                if not u or u["game_status"] != "pending":
                    bot.answer_callback_query(call.id, "تمت معالجة هذا الطلب مسبقاً.", show_alert=True)
                    return
                bot.answer_callback_query(call.id)
                req_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")
                msg = bot.send_message(
                    call.message.chat.id,
                    f"🔑 أرسل الآن <b>كلمة المرور</b> التي أنشأتها للحساب <code>{html.escape(u['game_username'])}</code>:",
                    reply_markup=admin_cancel_markup(),
                )
                bot.register_next_step_handler(
                    msg, process_admin_account_password, target_id, call.message.chat.id, call.message.message_id, req_html
                )
            else:
                if not reject_custom_game_account(scope_id, target_id):
                    bot.answer_callback_query(call.id, "تمت معالجة هذا الطلب مسبقاً.", show_alert=True)
                    return
                bot.answer_callback_query(call.id)
                base_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")
                safe_edit(bot, call.message.chat.id, call.message.message_id, base_html + "\n\n❌ <b>تم رفض الحساب</b>")
                notify_admin_async(
                    bot.send_message,
                    target_id,
                    "❌ عذراً، تم رفض طلب إنشاء الحساب من الإدارة. يمكنك اختيار اسم آخر أو استلام حساب جاهز من القائمة.",
                )

        elif data.startswith("ren_pass_") or data.startswith("ren_reject_"):
            if not is_bot_admin(user_id, cfg):
                bot.answer_callback_query(call.id, "⛔ هذا الإجراء خاص بالأدمن فقط.", show_alert=True)
                return
            target_id = int(data.split("_")[-1])
            if data.startswith("ren_pass_"):
                u = get_user(scope_id, target_id)
                if not u or u["game_status"] != "active" or not u["pending_rename"]:
                    bot.answer_callback_query(call.id, "تمت معالجة هذا الطلب مسبقاً.", show_alert=True)
                    return
                bot.answer_callback_query(call.id)
                req_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")
                msg = bot.send_message(
                    call.message.chat.id,
                    f"🔑 أرسل <b>كلمة المرور</b> للاسم الجديد <code>{html.escape(u['pending_rename'])}</code>\n"
                    f"<i>(أو أرسل نقطة <code>.</code> للإبقاء على كلمة المرور الحالية)</i>:",
                    reply_markup=admin_cancel_markup(),
                )
                bot.register_next_step_handler(
                    msg, process_admin_rename_password, target_id, call.message.chat.id, call.message.message_id, req_html
                )
            else:
                if not reject_rename_request(scope_id, target_id):
                    bot.answer_callback_query(call.id, "تمت معالجة هذا الطلب مسبقاً.", show_alert=True)
                    return
                bot.answer_callback_query(call.id)
                base_html = getattr(call.message, "html_text", None) or html.escape(call.message.text or "")
                safe_edit(bot, call.message.chat.id, call.message.message_id, base_html + "\n\n❌ <b>تم رفض تغيير الاسم</b>")
                notify_admin_async(
                    bot.send_message,
                    target_id,
                    "❌ تم رفض طلب تغيير اسم الحساب. حسابك الحالي لا يزال فعالاً كما هو.",
                )

        elif data.startswith("tx_approve_") or data.startswith("tx_reject_"):
            if not is_bot_admin(user_id, cfg):
                bot.answer_callback_query(call.id, "⛔ هذا الإجراء خاص بالأدمن فقط.", show_alert=True)
                return
            tx_id = int(data.split("_")[-1])
            handle_admin_tx_decision(call, tx_id, data.startswith("tx_approve_"))

    # ================= خطوات إدخال المستخدمين والأدمن =================
    def process_game_username(message):
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال اسم المستخدم كنص.", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_game_username)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
            return
        if not re.match(r"^[A-Za-z0-9_]{4,20}$", txt):
            msg = bot.send_message(
                message.chat.id,
                "⚠️ الاسم غير صالح. استخدم أحرفاً إنجليزية وأرقاماً أو <code>_</code> فقط (من 4 إلى 20 خانة):",
                reply_markup=cancel_markup(),
            )
            bot.register_next_step_handler(msg, process_game_username)
            return

        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        status = "pending"
        if API_ENABLED:
            res = api_client.create_account(txt)
            status = "active" if res.get("ok") else "pending"

        result = reserve_game_username(scope_id, message.from_user.id, txt, status)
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
                f"⏳ تم استلام طلب الاسم المخصص <code>{html.escape(txt)}</code> وإرساله للإدارة للتفعيل.",
                reply_markup=back_markup(),
            )
            admin_kb = types.InlineKeyboardMarkup()
            admin_kb.add(
                types.InlineKeyboardButton("✅ تفعيل وإدخال كلمة المرور", callback_data=f"acc_pass_{message.from_user.id}"),
                types.InlineKeyboardButton("❌ رفض", callback_data=f"acc_reject_{message.from_user.id}"),
            )
            notify_admin_async(
                bot.send_message,
                cfg["admin_id"],
                f"✏️ <b>طلب اسم مخصص (بوت {bot_num})</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
                f"🏷 الاسم المطلوب: <code>{html.escape(txt)}</code>",
                reply_markup=admin_kb,
            )

    def process_rename_username(message):
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال الاسم الجديد كنص.", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_rename_username)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
            return
        if not re.match(r"^[A-Za-z0-9_]{4,20}$", txt):
            msg = bot.send_message(
                message.chat.id,
                "⚠️ الاسم غير صالح. استخدم أحرفاً إنجليزية وأرقاماً أو <code>_</code> فقط (من 4 إلى 20 خانة):",
                reply_markup=cancel_markup(),
            )
            bot.register_next_step_handler(msg, process_rename_username)
            return

        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        user = get_user(scope_id, message.from_user.id)
        if user["game_username"] and txt.lower() == user["game_username"].lower():
            msg = bot.send_message(message.chat.id, "⚠️ هذا هو اسمك الحالي نفسه! أدخل اسماً مختلفاً:", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_rename_username)
            return

        res = reserve_rename_request(scope_id, message.from_user.id, txt)
        if res == "taken":
            msg = bot.send_message(message.chat.id, "⚠️ هذا الاسم محجوز مسبقاً. اختر اسماً آخر:", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_rename_username)
            return
        if res != "ok":
            bot.send_message(message.chat.id, "⚠️ تعذر تقديم الطلب حالياً.", reply_markup=back_markup())
            return

        bot.send_message(
            message.chat.id,
            f"⏳ تم إرسال طلب تغيير الاسم إلى <code>{html.escape(txt)}</code> للإدارة.\nحسابك الحالي يعمل بشكل طبيعي لحين الموافقة.",
            reply_markup=back_markup(),
        )
        admin_kb = types.InlineKeyboardMarkup()
        admin_kb.add(
            types.InlineKeyboardButton("✅ موافقة وتحديث كلمة المرور", callback_data=f"ren_pass_{message.from_user.id}"),
            types.InlineKeyboardButton("❌ رفض التغيير", callback_data=f"ren_reject_{message.from_user.id}"),
        )
        notify_admin_async(
            bot.send_message,
            cfg["admin_id"],
            f"🔄 <b>طلب تغيير اسم (بوت {bot_num})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 اللاعب: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
            f"▫️ الاسم الحالي: <code>{html.escape(user['game_username'] or '')}</code>\n"
            f"▫️ الاسم الجديد المطلوب: <code>{html.escape(txt)}</code>",
            reply_markup=admin_kb,
        )

    def process_admin_account_password(message, target_id: int, req_chat_id: int, req_msg_id: int, req_html: str):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال كلمة المرور كنص.", reply_markup=admin_cancel_markup())
            bot.register_next_step_handler(msg, process_admin_account_password, target_id, req_chat_id, req_msg_id, req_html)
            return
        pwd = message.text.strip()
        if _check_admin_slash_interrupt(message, pwd):
            return
        if len(pwd) < 3:
            msg = bot.send_message(message.chat.id, "⚠️ كلمة المرور قصيرة جداً. أرسل كلمة المرور الصحيحة:", reply_markup=admin_cancel_markup())
            bot.register_next_step_handler(msg, process_admin_account_password, target_id, req_chat_id, req_msg_id, req_html)
            return

        scope_id = get_scope_id(cfg)
        ok, g_name = activate_custom_game_account(scope_id, target_id, pwd)
        if not ok:
            bot.send_message(message.chat.id, "⚠️ تمت معالجة هذا الطلب مسبقاً.")
            return

        safe_edit(bot, req_chat_id, req_msg_id, req_html + "\n\n✅ <b>تم التفعيل وإرسال البيانات للاعب</b>")
        bot.send_message(message.chat.id, f"✅ تم تفعيل حساب <code>{html.escape(g_name)}</code> وإرسال بيانات الدخول للاعب.")
        notify_admin_async(
            bot.send_message,
            target_id,
            f"🎉 <b>مبروك! تم تجهيز وتفعيل حسابك المخصص:</b>\n\n{format_game_card(cfg['site_url'], g_name, pwd)}",
            reply_markup=active_game_markup(has_pending_rename=False),
        )

    def process_admin_rename_password(message, target_id: int, req_chat_id: int, req_msg_id: int, req_html: str):
        cfg = get_bot_cfg(bot_num)
        if not is_bot_admin(message.from_user.id, cfg):
            return
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إرسال كلمة المرور كنص أو (<code>.</code>).", reply_markup=admin_cancel_markup())
            bot.register_next_step_handler(msg, process_admin_rename_password, target_id, req_chat_id, req_msg_id, req_html)
            return
        pwd = message.text.strip()
        if _check_admin_slash_interrupt(message, pwd):
            return

        scope_id = get_scope_id(cfg)
        ok, new_name, final_pass = apply_rename_request(scope_id, target_id, pwd)
        if not ok:
            bot.send_message(message.chat.id, "⚠️ تمت معالجة هذا الطلب مسبقاً.")
            return

        safe_edit(bot, req_chat_id, req_msg_id, req_html + "\n\n✅ <b>تم تحديث الاسم وإرسال البيانات</b>")
        bot.send_message(message.chat.id, f"✅ تم تغيير اسم حساب اللاعب إلى <code>{html.escape(new_name)}</code> وإبلاغه.")
        notify_admin_async(
            bot.send_message,
            target_id,
            f"🎉 <b>تم تحديث اسم حسابك بنجاح!</b>\n\n{format_game_card(cfg['site_url'], new_name, final_pass)}",
            reply_markup=active_game_markup(has_pending_rename=False),
        )

    def process_deposit_amount(message):
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إدخال رقم صحيح للمبلغ.", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_deposit_amount)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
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
        if message.text and _check_admin_slash_interrupt(message, message.text.strip()):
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

        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        tx_id = create_deposit_tx(scope_id, bot_num, message.from_user.id, amount, details_text)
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
            f"➕ <b>طلب تعبئة شام كاش #{tx_id} (بوت {bot_num})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
            f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
            f"🧾 التفاصيل: <code>{html.escape(details_text)}</code>"
        )
        if photo_id:
            notify_admin_async(bot.send_photo, cfg["admin_id"], photo_id, caption=admin_caption, reply_markup=admin_kb)
        else:
            notify_admin_async(bot.send_message, cfg["admin_id"], admin_caption, reply_markup=admin_kb)

    def process_withdraw_amount(message):
        if not message.text:
            msg = bot.send_message(message.chat.id, "⚠️ يرجى إدخال رقم صحيح للمبلغ.", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_withdraw_amount)
            return
        txt = message.text.strip()
        if _check_admin_slash_interrupt(message, txt):
            return
        try:
            amount = float(txt)
            if not math.isfinite(amount) or amount <= 0:
                raise ValueError
        except ValueError:
            msg = bot.send_message(message.chat.id, "⚠️ المبلغ غير صحيح. أدخل رقماً أكبر من 0:", reply_markup=cancel_markup())
            bot.register_next_step_handler(msg, process_withdraw_amount)
            return

        cfg = get_bot_cfg(bot_num)
        user = get_user(get_scope_id(cfg), message.from_user.id)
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
        if _check_admin_slash_interrupt(message, txt):
            return

        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        tx_id = create_withdraw_tx(scope_id, bot_num, message.from_user.id, amount, txt)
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
            cfg["admin_id"],
            f"➖ <b>طلب سحب شام كاش #{tx_id} (بوت {bot_num})</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 المستخدم: {html.escape(message.from_user.first_name or '')} (<code>{message.from_user.id}</code>)\n"
            f"💵 المبلغ: <code>{amount:,.2f}</code>\n"
            f"📲 حساب شام كاش للاستلام: <code>{html.escape(txt)}</code>",
            reply_markup=admin_kb,
        )

    def handle_admin_tx_decision(call, tx_id: int, approve: bool):
        cfg = get_bot_cfg(bot_num)
        scope_id = get_scope_id(cfg)
        tx = decide_transaction(scope_id, tx_id, approve)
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
                safe_edit(bot, call.message.chat.id, call.message.message_id, base_html + suffix)
        except telebot.apihelper.ApiTelegramException as e:
            if "message is not modified" not in str(e).lower():
                raise

        notify_admin_async(bot.send_message, tx["user_id"], msg_user)


# ================= تحميل وتشغيل البوتات الـ 5 معاً =================
def load_bot_instances():
    token_slots = [
        (1, os.environ.get("BOT_TOKEN_1", "").strip() or os.environ.get("FASTICHANCY_BOT_TOKEN", "").strip() or os.environ.get("STUDY_BOT_TOKEN", "").strip()),
        (2, os.environ.get("BOT_TOKEN_2", "").strip()),
        (3, os.environ.get("BOT_TOKEN_3", "").strip()),
        (4, os.environ.get("BOT_TOKEN_4", "").strip()),
        (5, os.environ.get("BOT_TOKEN_5", "").strip()),
    ]
    seen_tokens = set()
    instances = []
    for bot_num, token in token_slots:
        if not token or token in seen_tokens:
            continue
        seen_tokens.add(token)
        b_obj = telebot.TeleBot(token, parse_mode="HTML", num_threads=12, threaded=True)
        try:
            me = b_obj.get_me()
            _bot_usernames[bot_num] = f"@{me.username}" if me.username else f"Bot#{bot_num}"
        except Exception as e:
            print(f"[Bot {bot_num}] get_me warning: {e}", flush=True)
            _bot_usernames[bot_num] = f"Bot#{bot_num}"
        instances.append((bot_num, b_obj))
    return instances


def run_bot_polling(bot_num: int, bot_obj: telebot.TeleBot):
    while True:
        try:
            print(f"[Bot {bot_num}] ({_bot_usernames.get(bot_num)}) polling started...", flush=True)
            bot_obj.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
        except Exception as e:
            print(f"[Bot {bot_num}] Polling error: {e} — restarting in 5s...", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    active_bots = load_bot_instances()
    if not active_bots:
        raise ValueError("يرجى إضافة توكن واحد على الأقل (BOT_TOKEN_1 إلى BOT_TOKEN_5 أو STUDY_BOT_TOKEN).")

    threads = []
    for b_num, b_obj in active_bots:
        register_bot_handlers(b_num, b_obj)
        t = threading.Thread(target=run_bot_polling, args=(b_num, b_obj), daemon=True)
        t.start()
        threads.append(t)

    print(f"Started {len(active_bots)} Fastichancy bots concurrently!", flush=True)
    for t in threads:
        t.join()
