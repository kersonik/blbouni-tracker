"""Owner diagnostics, log viewer, force-sync, and /admin user management routes."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

try:
    from web.security import (
        async_record_failed_login_delay,
        clear_failed_logins,
        clear_owner_cookie,
        create_owner_session_token,
        get_client_ip,
        get_owner_user,
        hash_password,
        log_audit_entry,
        log_error_entry,
        set_owner_cookie,
        verify_owner_password,
    )
except ImportError:
    from security import (
        async_record_failed_login_delay,
        clear_failed_logins,
        clear_owner_cookie,
        create_owner_session_token,
        get_client_ip,
        get_owner_user,
        hash_password,
        log_audit_entry,
        log_error_entry,
        set_owner_cookie,
        verify_owner_password,
    )

SYNC_PYTHON = "/var/www/blbouni/venv/bin/python"
SYNC_SCRIPT = "/var/www/blbouni/worker/sync.py"
SYNC_TIMEOUT_SECONDS = 120
MIN_ADMIN_PASSWORD_LENGTH = 6
ALLOWED_ADMIN_ROLES = {"leader", "co-leader", "coleader", "elder", "admin", "member"}
VALID_TABS = {"errors", "audit", "sync", "users"}


def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted as YYYY-MM-DDTHH:MM:SSZ."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_next_url(next_url: Optional[str], default: str = "/owner/logs") -> str:
    """Ensure redirect target is a safe relative path starting with a single '/'."""
    if not next_url:
        return default
    cleaned = str(next_url).strip()
    if (
        not cleaned.startswith("/")
        or cleaned.startswith("//")
        or cleaned.startswith("/\\")
        or "\r" in cleaned
        or "\n" in cleaned
    ):
        return default
    return cleaned


def _normalize_tag(tag: Optional[str]) -> str:
    """Normalize a Clash of Clans clan tag to #UPPERCASE."""
    if not tag:
        return ""
    clean = str(tag).strip().lstrip("#").upper()
    return f"#{clean}" if clean else ""


def _parse_utc_timestamp(ts: Optional[str]) -> Optional[datetime]:
    """Parse an ISO UTC timestamp string into an aware UTC datetime."""
    if not ts:
        return None
    try:
        raw = str(ts).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _compute_db_size_mb(db_path: str) -> float:
    """Return total size in MB of the SQLite database file and its WAL file."""
    total_bytes = 0
    for candidate in (Path(db_path), Path(f"{db_path}-wal")):
        try:
            if candidate.is_file():
                total_bytes += candidate.stat().st_size
        except OSError:
            continue
    return round(total_bytes / (1024 * 1024), 2)


def _normalize_active_tab(
    tab: Optional[str],
    sync_clan: str,
    sync_scope: str,
    sync_status: str,
) -> str:
    """Resolve the active tab name for owner_logs.html."""
    if tab:
        cleaned = tab.strip().lower()
        if cleaned.startswith("tab-"):
            cleaned = cleaned[4:]
        if cleaned in VALID_TABS:
            return cleaned
    if sync_clan or sync_scope or sync_status:
        return "sync"
    return "errors"


def require_owner(request: Request) -> Optional[RedirectResponse]:
    """Enforce owner cookie auth; admin_users sessions are strictly excluded."""
    if not get_owner_user(request):
        return RedirectResponse(url="/owner/login?next=/owner/logs", status_code=303)
    return None


def create_owner_router(
    get_db: Callable[[], Any],
    render: Callable[..., Any],
    get_all_clans: Callable[[sqlite3.Connection], list],
    db_path: str,
) -> APIRouter:
    """Create the FastAPI APIRouter for /owner diagnostics, sync, and user management."""
    router = APIRouter()

    @router.get("/owner")
    @router.head("/owner")
    def owner_root(request: Request):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check
        return RedirectResponse(url="/owner/logs", status_code=303)

    @router.get("/owner/login")
    @router.head("/owner/login")
    def owner_login_page(
        request: Request,
        next: Optional[str] = "/owner/logs",
        error: Optional[str] = None,
    ):
        safe_next = _safe_next_url(next, default="/owner/logs")
        if get_owner_user(request):
            return RedirectResponse(url=safe_next, status_code=303)
        return render(
            request,
            "owner_login.html",
            {"next": safe_next, "error": error},
        )

    @router.post("/owner/login")
    async def owner_login_submit(request: Request):
        form = await request.form()
        password = str(form.get("password") or "")
        safe_next = _safe_next_url(str(form.get("next") or ""), default="/owner/logs")
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")

        if verify_owner_password(password):
            clear_failed_logins(ip)
            token = create_owner_session_token("owner")
            with get_db() as conn:
                log_audit_entry(
                    conn,
                    "owner",
                    "auth_owner",
                    "login",
                    reason="Úspěšné přihlášení majitele",
                    username="owner",
                    ip_address=ip,
                    user_agent=ua,
                )
                conn.commit()
            resp = RedirectResponse(url=safe_next, status_code=303)
            set_owner_cookie(resp, token)
            return resp

        await async_record_failed_login_delay(ip)
        with get_db() as conn:
            log_audit_entry(
                conn,
                "owner",
                "auth_owner",
                "login_failed",
                reason="Neúspěšný pokus o přihlášení majitele",
                username="owner",
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()
        return render(
            request,
            "owner_login.html",
            {"next": safe_next, "error": "Nesprávné heslo majitele."},
            status_code=401,
        )

    @router.get("/owner/logout")
    @router.post("/owner/logout")
    def owner_logout(request: Request):
        owner_user = get_owner_user(request)
        if owner_user:
            ip = get_client_ip(request)
            ua = request.headers.get("user-agent", "")
            with get_db() as conn:
                log_audit_entry(
                    conn,
                    owner_user,
                    "auth_owner",
                    "logout",
                    reason="Odhlášení majitele",
                    username=owner_user,
                    ip_address=ip,
                    user_agent=ua,
                )
                conn.commit()
        resp = RedirectResponse(url="/owner/login", status_code=303)
        clear_owner_cookie(resp)
        return resp

    @router.get("/owner/logs")
    @router.head("/owner/logs")
    def owner_logs_page(
        request: Request,
        sync_clan: Optional[str] = None,
        sync_scope: Optional[str] = None,
        sync_status: Optional[str] = None,
        tab: Optional[str] = None,
    ):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check

        norm_clan = _normalize_tag(sync_clan)
        clean_scope = (sync_scope or "").strip()
        clean_status = (sync_status or "").strip()
        active_tab = _normalize_active_tab(tab, norm_clan, clean_scope, clean_status)

        now_utc = datetime.now(timezone.utc)
        cutoff_24h = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")

        with get_db() as conn:
            last_ok_row = conn.execute(
                "SELECT created_at FROM sync_logs WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_sync_at = last_ok_row["created_at"] if last_ok_row else None
            last_sync_dt = _parse_utc_timestamp(last_sync_at)
            if last_sync_dt is not None:
                last_sync_age_min = max(0, int((now_utc - last_sync_dt).total_seconds() // 60))
            else:
                last_sync_age_min = None

            errors_24h_row = conn.execute(
                "SELECT COUNT(*) FROM error_logs WHERE created_at >= ?",
                (cutoff_24h,),
            ).fetchone()
            errors_24h = int(errors_24h_row[0]) if errors_24h_row else 0

            health = {
                "last_sync_at": last_sync_at,
                "last_sync_age_min": last_sync_age_min,
                "last_sync_ok": bool(last_sync_age_min is not None and last_sync_age_min <= 35),
                "errors_24h": errors_24h,
                "db_size_mb": _compute_db_size_mb(db_path),
            }

            error_logs = conn.execute(
                "SELECT * FROM error_logs ORDER BY id DESC LIMIT 100"
            ).fetchall()
            audit_logs = conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT 200"
            ).fetchall()

            sync_where: list[str] = []
            sync_params: list[str] = []
            if norm_clan:
                sync_where.append("sl.clan_tag = ?")
                sync_params.append(norm_clan)
            if clean_scope:
                sync_where.append("sl.scope = ?")
                sync_params.append(clean_scope)
            if clean_status:
                sync_where.append("sl.status = ?")
                sync_params.append(clean_status)

            sync_sql = """
                SELECT sl.*, c.name AS clan_name
                FROM sync_logs sl
                LEFT JOIN clans c ON sl.clan_tag = c.tag
            """
            if sync_where:
                sync_sql += " WHERE " + " AND ".join(sync_where)
            sync_sql += " ORDER BY sl.id DESC LIMIT 200"
            sync_logs = conn.execute(sync_sql, sync_params).fetchall()

            admin_users = conn.execute(
                """
                SELECT id, username, role, is_active, created_at, last_login_at
                FROM admin_users
                ORDER BY id ASC
                """
            ).fetchall()
            clans = get_all_clans(conn)

        return render(
            request,
            "owner_logs.html",
            {
                "health": health,
                "error_logs": error_logs,
                "audit_logs": audit_logs,
                "sync_logs": sync_logs,
                "admin_users": admin_users,
                "clans": clans,
                "sync_clan": norm_clan or None,
                "sync_scope": clean_scope or None,
                "sync_status": clean_status or None,
                "active_tab": active_tab,
            },
        )

    @router.post("/owner/force-sync")
    async def owner_force_sync(request: Request):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check

        owner_user = get_owner_user(request) or "owner"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")

        rc: Optional[int] = None
        err_msg = ""
        err_tb = ""
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [SYNC_PYTHON, SYNC_SCRIPT, "--once"],
                capture_output=True,
                text=True,
                timeout=SYNC_TIMEOUT_SECONDS,
            )
            rc = proc.returncode
            if rc != 0:
                stderr_tail = (proc.stderr or "").strip()[-1500:]
                stdout_tail = (proc.stdout or "").strip()[-1000:]
                err_msg = f"Ruční synchronizace selhala (exit code {rc})."
                err_tb = "\n".join(part for part in (stderr_tail, stdout_tail) if part)
        except Exception as exc:
            err_msg = f"Ruční synchronizace selhala výjimkou: {exc}"
            err_tb = traceback.format_exc()

        with get_db() as conn:
            if rc == 0:
                log_audit_entry(
                    conn,
                    "owner",
                    "system",
                    "force_sync",
                    new_value="returncode=0",
                    reason="Ruční spuštění synchronizace proběhlo úspěšně",
                    username=owner_user,
                    ip_address=ip,
                    user_agent=ua,
                )
                conn.commit()
                return RedirectResponse(url="/owner/logs?success=sync_ok#tab-sync", status_code=303)

            log_audit_entry(
                conn,
                "owner",
                "system",
                "force_sync",
                new_value=f"returncode={rc}" if rc is not None else "exception",
                reason="Ruční spuštění synchronizace selhalo",
                username=owner_user,
                ip_address=ip,
                user_agent=ua,
            )
            log_error_entry(
                conn,
                source="web",
                level="ERROR",
                message=err_msg,
                tb=err_tb or None,
                path="/owner/force-sync",
                ip_address=ip,
            )
            conn.commit()
        return RedirectResponse(url="/owner/logs?error=sync_failed#tab-sync", status_code=303)

    @router.post("/owner/users/add")
    async def owner_users_add(request: Request):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check

        owner_user = get_owner_user(request) or "owner"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")

        form = await request.form()
        username = str(form.get("username") or "").strip()
        password = str(form.get("password") or "")
        raw_role = str(form.get("role") or "leader").strip().lower()
        role = raw_role if raw_role in ALLOWED_ADMIN_ROLES else "leader"

        if not username or not password.strip():
            return RedirectResponse(url="/owner/logs?error=missing_data#tab-users", status_code=303)
        if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
            return RedirectResponse(url="/owner/logs?error=weak_password#tab-users", status_code=303)

        pw_hash = hash_password(password)
        now_iso = _utc_now_iso()

        with get_db() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO admin_users (username, password_hash, role, is_active, created_at)
                    VALUES (?, ?, ?, 1, ?)
                    """,
                    (username, pw_hash, role, now_iso),
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                return RedirectResponse(url="/owner/logs?error=user_exists#tab-users", status_code=303)

            new_id = cur.lastrowid
            log_audit_entry(
                conn,
                "owner",
                "admin_users",
                str(new_id),
                new_value=f"username={username}, role={role}, is_active=1",
                reason=f"Vytvořen /admin účet {username}",
                username=owner_user,
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()

        return RedirectResponse(url="/owner/logs?success=user_added#tab-users", status_code=303)

    @router.post("/owner/users/{user_id}/password")
    async def owner_users_password(request: Request, user_id: int):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check

        owner_user = get_owner_user(request) or "owner"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")

        form = await request.form()
        new_password = str(form.get("new_password") or form.get("password") or "")
        if not new_password.strip():
            return RedirectResponse(url="/owner/logs?error=missing_data#tab-users", status_code=303)
        if len(new_password) < MIN_ADMIN_PASSWORD_LENGTH:
            return RedirectResponse(url="/owner/logs?error=weak_password#tab-users", status_code=303)

        pw_hash = hash_password(new_password)

        with get_db() as conn:
            user = conn.execute(
                "SELECT id, username FROM admin_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not user:
                return RedirectResponse(url="/owner/logs?error=user_not_found#tab-users", status_code=303)

            conn.execute(
                "UPDATE admin_users SET password_hash = ? WHERE id = ?",
                (pw_hash, user_id),
            )
            log_audit_entry(
                conn,
                "owner",
                "admin_users",
                str(user_id),
                new_value="password_updated",
                reason=f"Změna hesla /admin účtu {user['username']}",
                username=owner_user,
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()

        return RedirectResponse(url="/owner/logs?success=password_updated#tab-users", status_code=303)

    @router.post("/owner/users/{user_id}/toggle")
    def owner_users_toggle(request: Request, user_id: int):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check

        owner_user = get_owner_user(request) or "owner"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")

        with get_db() as conn:
            user = conn.execute(
                "SELECT id, username, is_active FROM admin_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not user:
                return RedirectResponse(url="/owner/logs?error=user_not_found#tab-users", status_code=303)

            old_active = 1 if user["is_active"] else 0
            new_active = 0 if old_active else 1
            conn.execute(
                "UPDATE admin_users SET is_active = ? WHERE id = ?",
                (new_active, user_id),
            )
            log_audit_entry(
                conn,
                "owner",
                "admin_users",
                str(user_id),
                old_value=f"is_active={old_active}",
                new_value=f"is_active={new_active}",
                reason=f"{'Aktivace' if new_active else 'Deaktivace'} /admin účtu {user['username']}",
                username=owner_user,
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()

        return RedirectResponse(url="/owner/logs?success=user_toggled#tab-users", status_code=303)

    @router.post("/owner/users/{user_id}/delete")
    def owner_users_delete(request: Request, user_id: int):
        auth_check = require_owner(request)
        if auth_check:
            return auth_check

        owner_user = get_owner_user(request) or "owner"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")

        with get_db() as conn:
            user = conn.execute(
                "SELECT id, username, role FROM admin_users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not user:
                return RedirectResponse(url="/owner/logs?error=user_not_found#tab-users", status_code=303)

            conn.execute("DELETE FROM admin_users WHERE id = ?", (user_id,))
            log_audit_entry(
                conn,
                "owner",
                "admin_users",
                str(user_id),
                old_value=f"username={user['username']}, role={user['role']}",
                new_value="deleted",
                reason=f"Smazán /admin účet {user['username']}",
                username=owner_user,
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()

        return RedirectResponse(url="/owner/logs?success=user_deleted#tab-users", status_code=303)

    return router
