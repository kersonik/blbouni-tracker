"""Security, authentication, schema migration, and logging helpers for Blbouni web."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import bcrypt
import httpx
from dotenv import dotenv_values, load_dotenv
from fastapi import Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

ENV_PATH = os.getenv("BLBOUNI_ENV_PATH", "/var/www/blbouni/.env")
DEFAULT_DB_PATH = "/var/www/blbouni/data/coc.db"
DEFAULT_SECRET_KEY = "blbouni_secret_key_8f7b2c9e1a4d"

load_dotenv(ENV_PATH, override=False)

OWNER_COOKIE_NAME = "blbouni_owner_session"
OWNER_SESSION_MAX_AGE = 86400 * 7
OWNER_SESSION_SALT = "blbouni-owner-session"

ERROR_WEBHOOK_COOLDOWN_SECONDS = 600
FAILED_LOGIN_WINDOW_SECONDS = 900

# Unambiguous alphanumeric alphabet (excludes 0/O, 1/l/I)
_PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"

_failed_login_lock = threading.Lock()
_failed_logins: dict[str, list[float]] = {}

_webhook_lock = threading.Lock()
_webhook_last_sent: dict[tuple[str, str], float] = {}


def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_env_value(
    key: str,
    default: Optional[str] = None,
    env_path: str = ENV_PATH,
) -> Optional[str]:
    """Read a config value dynamically from .env first, falling back to process env."""
    path = Path(env_path)
    if path.is_file():
        values = dotenv_values(path)
        val = values.get(key)
        if val is not None and val != "":
            return str(val)
    env_val = os.getenv(key)
    if env_val is not None and env_val != "":
        return env_val
    return default


def _get_secret_key() -> str:
    return get_env_value("SECRET_KEY", DEFAULT_SECRET_KEY) or DEFAULT_SECRET_KEY


def _get_owner_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(_get_secret_key(), salt=OWNER_SESSION_SALT)


def generate_owner_password(length: int = 20) -> str:
    """Generate a cryptographically random unambiguous password."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


def hash_password(password: str) -> str:
    """Hash a password with salted bcrypt ($2b$)."""
    if not isinstance(password, str):
        raise ValueError("Password must be a string.")
    pw_bytes = password.encode("utf-8")[:72]
    return bcrypt.hashpw(pw_bytes, bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a $2b$/$2a$/$2y$ bcrypt hash safely."""
    if not isinstance(password, str) or not isinstance(password_hash, str):
        return False
    clean_hash = password_hash.strip()
    if not password or not clean_hash:
        return False
    if not clean_hash.startswith(("$2b$", "$2a$", "$2y$")):
        return False
    try:
        pw_bytes = password.encode("utf-8")[:72]
        return bool(bcrypt.checkpw(pw_bytes, clean_hash.encode("utf-8")))
    except Exception:
        return False


def ensure_owner_password_hash(env_path: str = ENV_PATH) -> Optional[str]:
    """Ensure OWNER_PASSWORD_HASH (or OWNER_PASSWORD) exists in .env; return generated plaintext if created."""
    path = Path(env_path)
    existing_values = dotenv_values(path) if path.is_file() else {}
    if existing_values.get("OWNER_PASSWORD_HASH") or existing_values.get("OWNER_PASSWORD"):
        return None

    plaintext = generate_owner_password(20)
    pw_hash = hash_password(plaintext)

    existing_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    separator = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{separator}OWNER_PASSWORD_HASH={pw_hash}\n")

    os.environ.setdefault("OWNER_PASSWORD_HASH", pw_hash)
    return plaintext


def _ensure_columns(
    conn: sqlite3.Connection,
    table_name: str,
    columns: tuple[tuple[str, str], ...],
) -> None:
    """Safely add missing columns to an existing SQLite table."""
    cols_info = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    if not cols_info:
        return
    existing_cols = {
        row["name"] if isinstance(row, sqlite3.Row) else row[1]
        for row in cols_info
    }
    for col_name, col_type in columns:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}")


def ensure_security_schema(conn: sqlite3.Connection) -> None:
    """Safely create security/tracking tables and missing columns without modifying existing data."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'leader',
            is_active INTEGER DEFAULT 1,
            created_at TEXT,
            last_login_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS error_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            level TEXT,
            message TEXT,
            traceback TEXT,
            path TEXT,
            ip_address TEXT,
            created_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_user TEXT NOT NULL,
            table_name TEXT NOT NULL,
            record_id TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            reason TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS missed_attacks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            event_id INTEGER NOT NULL,
            clan_tag TEXT NOT NULL,
            player_tag TEXT NOT NULL,
            player_name TEXT,
            opponent_name TEXT,
            cwl_round INTEGER,
            attacks_used INTEGER NOT NULL,
            attacks_required INTEGER NOT NULL,
            attacks_missed INTEGER NOT NULL,
            war_opt_in TEXT,
            war_end_time TEXT NOT NULL,
            is_excused INTEGER DEFAULT 0,
            excuse_reason TEXT,
            excused_by TEXT,
            excused_at TEXT,
            UNIQUE(event_type, event_id, player_tag)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_missed_player ON missed_attacks(player_tag)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_missed_end ON missed_attacks(war_end_time)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS membership_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clan_tag TEXT NOT NULL,
            player_tag TEXT NOT NULL,
            player_name TEXT,
            event_type TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_events_player ON membership_events(player_tag)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_events_created ON membership_events(created_at)")

    _ensure_columns(
        conn,
        "audit_logs",
        (
            ("username", "TEXT"),
            ("ip_address", "TEXT"),
            ("user_agent", "TEXT"),
        ),
    )
    _ensure_columns(
        conn,
        "players",
        (
            ("role", "TEXT"),
            ("town_hall", "INTEGER"),
        ),
    )
    _ensure_columns(
        conn,
        "rw_events",
        (
            ("expected_members_count", "INTEGER"),
        ),
    )

    conn.commit()


def get_client_ip(request: Optional[Request]) -> str:
    """Extract the client's real IP address from proxy headers or socket info."""
    if request is None:
        return "unknown"
    headers = getattr(request, "headers", None)
    if headers:
        xff = headers.get("x-forwarded-for")
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
        x_real_ip = headers.get("x-real-ip")
        if x_real_ip and x_real_ip.strip():
            return x_real_ip.strip()
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client else None
    if host:
        return str(host)
    return "unknown"


def create_owner_session_token(username: str = "owner") -> str:
    """Create a signed timed token for the /owner session cookie."""
    serializer = _get_owner_serializer()
    return serializer.dumps({"sub": username, "username": username, "role": "owner"})


def verify_owner_session_token(token: Optional[str]) -> Optional[dict]:
    """Verify and decode a signed /owner session token, returning None if invalid or expired."""
    if not token or not isinstance(token, str):
        return None
    serializer = _get_owner_serializer()
    try:
        data = serializer.loads(token, max_age=OWNER_SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired, Exception):
        return None
    if not isinstance(data, dict) or data.get("role") != "owner":
        return None
    if not (data.get("username") or data.get("sub")):
        return None
    return data


def get_owner_user(request: Optional[Request]) -> Optional[str]:
    """Return the authenticated owner username from the request cookie, or None."""
    if request is None:
        return None
    cookies = getattr(request, "cookies", None)
    if not cookies:
        return None
    token = cookies.get(OWNER_COOKIE_NAME)
    data = verify_owner_session_token(token)
    if not data:
        return None
    return str(data.get("username") or data.get("sub"))


def set_owner_cookie(response: Response, token: str) -> None:
    """Attach the signed /owner session cookie to the response."""
    response.set_cookie(
        key=OWNER_COOKIE_NAME,
        value=token,
        max_age=OWNER_SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_owner_cookie(response: Response) -> None:
    """Clear the signed /owner session cookie from the response."""
    response.delete_cookie(
        key=OWNER_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
    )


def verify_owner_password(password: str) -> bool:
    """Verify owner password dynamically against OWNER_PASSWORD_HASH or fallback OWNER_PASSWORD in .env."""
    if not isinstance(password, str) or not password:
        return False

    owner_hash = get_env_value("OWNER_PASSWORD_HASH")
    if owner_hash:
        return verify_password(password, owner_hash)

    owner_plain = get_env_value("OWNER_PASSWORD")
    if owner_plain:
        return hmac.compare_digest(password.encode("utf-8"), owner_plain.encode("utf-8"))

    return False


def _record_failed_attempt_and_compute_delay(
    ip_address: str = "unknown",
    base_delay: float = 1.0,
    max_delay: float = 5.0,
    window_seconds: int = FAILED_LOGIN_WINDOW_SECONDS,
) -> float:
    """Record a failed login attempt for an IP and return the backoff delay (>= 1.0s)."""
    key = ip_address or "unknown"
    now = time.monotonic()
    cutoff = now - window_seconds

    with _failed_login_lock:
        timestamps = [ts for ts in _failed_logins.get(key, []) if ts >= cutoff]
        timestamps.append(now)
        _failed_logins[key] = timestamps
        attempts = len(timestamps)

        if len(_failed_logins) > 2048:
            stale_keys = [
                k for k, vals in _failed_logins.items()
                if not vals or vals[-1] < cutoff
            ]
            for k in stale_keys:
                _failed_logins.pop(k, None)

    computed = max(1.0, float(base_delay) + 0.5 * max(0, attempts - 1))
    return min(float(max_delay), computed)


def get_failed_login_count(
    ip_address: str = "unknown",
    window_seconds: int = FAILED_LOGIN_WINDOW_SECONDS,
) -> int:
    """Return recent failed login count for an IP within the tracking window."""
    key = ip_address or "unknown"
    cutoff = time.monotonic() - window_seconds
    with _failed_login_lock:
        timestamps = [ts for ts in _failed_logins.get(key, []) if ts >= cutoff]
        if timestamps:
            _failed_logins[key] = timestamps
        else:
            _failed_logins.pop(key, None)
        return len(timestamps)


def clear_failed_logins(ip_address: str = "unknown") -> None:
    """Reset failed login tracking for an IP after a successful login."""
    key = ip_address or "unknown"
    with _failed_login_lock:
        _failed_logins.pop(key, None)


def record_failed_login_delay(
    ip_address: str = "unknown",
    base_delay: float = 1.0,
    max_delay: float = 5.0,
) -> float:
    """Synchronously record a failed login and sleep >= 1.0s for brute-force mitigation."""
    delay = _record_failed_attempt_and_compute_delay(
        ip_address=ip_address,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    time.sleep(delay)
    return delay


async def async_record_failed_login_delay(
    ip_address: str = "unknown",
    base_delay: float = 1.0,
    max_delay: float = 5.0,
) -> float:
    """Asynchronously record a failed login and await >= 1.0s for brute-force mitigation."""
    delay = _record_failed_attempt_and_compute_delay(
        ip_address=ip_address,
        base_delay=base_delay,
        max_delay=max_delay,
    )
    await asyncio.sleep(delay)
    return delay


def log_audit_entry(
    conn: sqlite3.Connection,
    admin_user: str,
    table_name: str,
    record_id: str,
    old_value: Any = None,
    new_value: Any = None,
    reason: Optional[str] = None,
    username: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> None:
    """Insert a structured audit log entry including username, IP address, and user-agent."""
    effective_admin = admin_user or "Vedení"
    effective_username = username if username is not None else effective_admin
    ts = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO audit_logs (
            admin_user, table_name, record_id, old_value, new_value,
            reason, created_at, username, ip_address, user_agent
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            effective_admin,
            table_name,
            str(record_id),
            str(old_value) if old_value is not None else None,
            str(new_value) if new_value is not None else None,
            reason or "",
            ts,
            effective_username,
            ip_address,
            user_agent,
        ),
    )


def send_discord_error_webhook(
    source: str,
    level: str,
    message: str,
    tb: Optional[str] = None,
    path: Optional[str] = None,
    ip_address: Optional[str] = None,
    webhook_url: Optional[str] = None,
) -> bool:
    """Send a rate-limited (max 1x/10min per source+msg[:120]) error notification to Discord."""
    url = webhook_url or get_env_value("ERROR_WEBHOOK_URL")
    if not url:
        return False

    sig = (str(source or ""), str(message or "")[:120])
    now = time.monotonic()

    with _webhook_lock:
        last = _webhook_last_sent.get(sig)
        if last is not None and (now - last) < ERROR_WEBHOOK_COOLDOWN_SECONDS:
            return False
        _webhook_last_sent[sig] = now
        if len(_webhook_last_sent) > 1024:
            cutoff = now - ERROR_WEBHOOK_COOLDOWN_SECONDS
            for k in [k for k, t in _webhook_last_sent.items() if t < cutoff]:
                _webhook_last_sent.pop(k, None)

    lvl = str(level or "ERROR").upper()
    color = 0xEF4444 if lvl in {"ERROR", "CRITICAL", "FATAL"} else 0xF59E0B
    desc_parts = [str(message or "")[:1800]]
    if tb:
        tb_snippet = str(tb).strip()
        if len(tb_snippet) > 1500:
            tb_snippet = tb_snippet[-1500:]
        desc_parts.append(f"```\n{tb_snippet}\n```")

    fields = []
    if path:
        fields.append({"name": "Path", "value": str(path)[:1024], "inline": True})
    if ip_address:
        fields.append({"name": "IP", "value": str(ip_address)[:256], "inline": True})

    payload = {
        "embeds": [
            {
                "title": f"[{lvl}] {source or 'app'}"[:256],
                "description": "\n".join(desc_parts)[:4000],
                "color": color,
                "fields": fields,
                "timestamp": _utc_now_iso(),
            }
        ]
    }

    try:
        resp = httpx.post(url, json=payload, timeout=5.0)
        return 200 <= resp.status_code < 300
    except Exception:
        return False


def log_error_entry(
    conn: Optional[sqlite3.Connection],
    source: str,
    level: str,
    message: str,
    tb: Optional[str] = None,
    path: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> None:
    """Persist an error entry into error_logs and trigger rate-limited Discord webhook if configured."""
    ts = _utc_now_iso()
    own_conn = None
    try:
        target_conn = conn
        if target_conn is None:
            db_path = get_env_value("DB_PATH", DEFAULT_DB_PATH) or DEFAULT_DB_PATH
            own_conn = sqlite3.connect(db_path, timeout=10.0)
            target_conn = own_conn

        target_conn.execute(
            """
            INSERT INTO error_logs (source, level, message, traceback, path, ip_address, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(source or "web"),
                str(level or "ERROR").upper(),
                str(message or ""),
                str(tb) if tb is not None else None,
                str(path) if path is not None else None,
                str(ip_address) if ip_address is not None else None,
                ts,
            ),
        )
        target_conn.commit()
    except Exception:
        pass
    finally:
        if own_conn is not None:
            try:
                own_conn.close()
            except Exception:
                pass

    send_discord_error_webhook(
        source=source,
        level=level,
        message=message,
        tb=tb,
        path=path,
        ip_address=ip_address,
    )
