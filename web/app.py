import csv
import io
import os
import re
import sqlite3
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from web.owner import create_owner_router
from web.security import (
    async_record_failed_login_delay,
    clear_failed_logins,
    ensure_owner_password_hash,
    ensure_security_schema,
    get_client_ip,
    log_audit_entry,
    log_error_entry,
    verify_password,
)

# Načtení proměnných prostředí
load_dotenv("/var/www/blbouni/.env")
DB_PATH = os.getenv("DB_PATH", "/var/www/blbouni/data/coc.db")
SECRET_KEY = os.getenv("SECRET_KEY", "blbouni_secret_key_8f7b2c9e1a4d")

app = FastAPI(title="BLBOUNI Clash of Clans", docs_url=None, redoc_url=None)

# Správa session pro zabezpečenou administraci
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    session_cookie="blbouni_admin_session",
    max_age=86400 * 7,
    same_site="lax",
    https_only=False,
)

# Zajištění existence složky web/static
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


# --- Pomocné funkce a filtry ---

def clean_tag(tag: Optional[str]) -> str:
    """Odstraní znak # z tagu pro bezpečné použití v URL."""
    if not tag:
        return ""
    return tag.lstrip("#")


def normalize_tag(tag: Optional[str]) -> str:
    """Normalizuje tag na formát #UPPERCASE."""
    if not tag:
        return ""
    clean = tag.strip().lstrip("#").upper()
    return f"#{clean}" if clean else ""


def to_compact_date(s: Optional[str]) -> Optional[str]:
    """Převede libovolný textový datum na formát YYYYMMDD pro snadné porovnávání."""
    if not s:
        return None
    s = s.strip()
    digits = "".join(c for c in s if c.isdigit())
    if len(digits) >= 8:
        return digits[:8]
    return digits if digits else None


def _compact_ts_key(s: Optional[str]) -> str:
    """Normalizuje ISO nebo Supercell časové razítko na 14místný klíč YYYYMMDDHHMMSS pro spolehlivé řazení."""
    if not s:
        return "00000000000000"
    digits = "".join(c for c in str(s) if c.isdigit())
    return digits[:14].ljust(14, "0")


def format_date_cz(s: Optional[str], with_time: bool = True) -> str:
    """Formátuje ISO nebo Supercell datum do českého formátu."""
    if not s:
        return "-"
    try:
        s = str(s).strip()
        if "T" in s and "-" not in s[:10]:
            # Supercell formát: 20261123T202032.000Z
            clean = s.split(".")[0].replace("Z", "")
            dt = datetime.strptime(clean, "%Y%m%dT%H%M%S")
        elif "T" in s:
            # ISO formát: 2026-11-24T15:54:05Z
            clean = s.split(".")[0].replace("Z", "")
            dt = datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S")
        elif "-" in s:
            if len(s) == 7:  # YYYY-MM
                return s
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        else:
            return s

        if with_time:
            return dt.strftime("%d. %m. %Y %H:%M")
        return dt.strftime("%d. %m. %Y")
    except Exception:
        return str(s)


def is_cg_season_ended(season_str: Optional[str]) -> bool:
    """Ověří, zda daná sezóna Clan Games (formát YYYY-MM) již skončila (sladěno s workerem na 28. den 08:15 UTC)."""
    if not season_str:
        return True
    try:
        now_utc = datetime.now(timezone.utc)
        parts = season_str.split("-")
        year, month = int(parts[0]), int(parts[1])
        end_dt = datetime(year, month, 28, 8, 15, 0, tzinfo=timezone.utc)
        return now_utc >= end_dt
    except Exception:
        return True


def get_active_cg_season() -> Optional[str]:
    """Vrátí identifikátor sezóny Clan Games (YYYY-MM), pokud právě probíhá a ještě neskončila."""
    now_utc = datetime.now(timezone.utc)
    season = now_utc.strftime("%Y-%m")
    if not is_cg_season_ended(season):
        try:
            start_dt = now_utc.replace(day=22, hour=8, minute=0, second=0, microsecond=0)
            if now_utc >= start_dt:
                return season
        except ValueError:
            pass
    return None


def format_number(val: Optional[int | float]) -> str:
    """Formátuje číslo s mezerou jako oddělovačem tisíců (český standard)."""
    if val is None:
        return "0"
    try:
        return f"{int(val):,}".replace(",", " ")
    except (ValueError, TypeError):
        return str(val)


def format_percent(val: Optional[float], decimals: int = 1) -> str:
    """Formátuje desetinné číslo jako procento s jedním desetinným místem."""
    if val is None:
        return "-"
    try:
        return f"{float(val):.{decimals}f} %"
    except (ValueError, TypeError):
        return "-"


# Oficiální odznaky klanů z CoC CDN
CLAN_BADGES = {
    "#208JPY02U": "https://api-assets.clashofclans.com/badges/512/dkVSMg8m9hgPQPBDjg8maSyeAfb2-E1FMPC6JASKuds.png",
    "#2GUC8CRC8": "https://api-assets.clashofclans.com/badges/512/Si54izsut9_JhuL9UPeru-8mwxZvosFRr0aFu9nwCFw.png",
    "#2YVQ9J2Y2": "https://api-assets.clashofclans.com/badges/512/CA8ZWoWZJHELBBqCiwgITL7uJreCcSB_HZvyZkkN0Go.png",
}


def get_clan_badge_url(tag: Optional[str]) -> str:
    """Vrátí URL oficiálního odznaku klanu z CoC API CDN."""
    if not tag:
        return CLAN_BADGES["#208JPY02U"]
    norm = normalize_tag(tag)
    return CLAN_BADGES.get(norm, CLAN_BADGES["#208JPY02U"])


def clan_badge_classes(clan_name: Optional[str]) -> str:
    """Vrátí Tailwind třídy pro vizuální odlišení klanů."""
    name = (clan_name or "").upper()
    if "BÉČKO" in name or "BECKO" in name:
        return "bg-sky-950/70 text-sky-300 border-sky-500/40"
    elif "C -" in name or "C-" in name:
        return "bg-purple-950/70 text-purple-300 border-purple-500/40"
    else:
        # Hlavní klan BLBOUNI
        return "bg-amber-950/70 text-amber-300 border-amber-500/40"


_COC_ROLE_LABELS = {
    "leader": "Leader",
    "coleader": "Co-Leader",
    "co-leader": "Co-Leader",
    "co_leader": "Co-Leader",
    "admin": "Elder",
    "elder": "Elder",
    "member": "Member",
}


def format_coc_role(role: Optional[str]) -> str:
    """Převede CoC roli na čistý anglický název (Leader, Co-Leader, Elder, Member)."""
    if not role:
        return "-"
    raw = str(role).strip()
    if not raw or raw in {"—", "-"}:
        return "-"
    key = raw.lower().replace(" ", "")
    return _COC_ROLE_LABELS.get(key, raw)


def format_membership_detail(val: Optional[str]) -> Optional[str]:
    """Normalizuje zobrazení role v detailech událostí členství (např. role: coLeader -> role: Co-Leader)."""
    if val is None:
        return None
    text = str(val).strip()
    if not text:
        return None
    key = text.lower().replace(" ", "")
    if key in _COC_ROLE_LABELS:
        return _COC_ROLE_LABELS[key]

    def _replace_role(match: re.Match) -> str:
        return f"{match.group(1)}{format_coc_role(match.group(2))}"

    return re.sub(
        r"(role:\s*)(leader|co[-_]?leader|coleader|admin|elder|member)\b",
        _replace_role,
        text,
        flags=re.IGNORECASE,
    )


# Registrace filtrů do Jinja2
templates.env.filters["clean_tag"] = clean_tag
templates.env.filters["normalize_tag"] = normalize_tag
templates.env.filters["date_cz"] = format_date_cz
templates.env.filters["date_short"] = lambda s: format_date_cz(s, with_time=False)
templates.env.filters["num_cz"] = format_number
templates.env.filters["pct_cz"] = format_percent
templates.env.filters["clan_badge"] = clan_badge_classes
templates.env.filters["clan_badge_url"] = get_clan_badge_url
templates.env.filters["coc_role"] = format_coc_role
templates.env.filters["membership_detail"] = format_membership_detail
templates.env.filters["is_cg_season_ended"] = is_cg_season_ended

templates.env.globals["CLAN_BADGES"] = CLAN_BADGES
templates.env.globals["get_clan_badge"] = get_clan_badge_url
templates.env.globals["is_cg_season_ended"] = is_cg_season_ended


# --- Databázový kontext ---

@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
    finally:
        conn.close()


def get_last_sync_info() -> Optional[dict]:
    """Získá informaci o posledním úspěšném běhu synchronizace."""
    try:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM sync_logs WHERE status = 'ok' ORDER BY id DESC LIMIT 1").fetchone()
            if not row or not row["created_at"]:
                return None
            raw = str(row["created_at"]).rstrip("Z")
            dt_utc = datetime.fromisoformat(raw).replace(tzinfo=timezone.utc)
            dt_local = dt_utc.astimezone()
            now_local = datetime.now().astimezone()
            diff_mins = max(0, int((now_local - dt_local).total_seconds() // 60))
            if diff_mins < 1:
                ago = "právě teď"
            elif diff_mins < 60:
                ago = f"před {diff_mins} min"
            elif diff_mins < 1440:
                ago = f"před {diff_mins // 60} h"
            else:
                ago = dt_local.strftime("%d. %m.")
            return {
                "time_str": dt_local.strftime("%H:%M"),
                "full_str": dt_local.strftime("%d. %m. %Y %H:%M"),
                "ago_str": ago,
                "scope": row["scope"],
                "message": row["message"],
                "clan_tag": row["clan_tag"],
            }
    except Exception:
        return None


def render(request: Request, template_name: str, context: Optional[dict] = None, status_code: int = 200):
    """Pomocná funkce pro bezpečné vykreslení šablon kompatibilní s novou verzí Starlette."""
    ctx = dict(context) if context else {}
    if "last_sync_info" not in ctx:
        ctx["last_sync_info"] = get_last_sync_info()
    if "current_admin_user" not in ctx:
        try:
            ctx["current_admin_user"] = request.session.get("admin_user")
        except Exception:
            ctx["current_admin_user"] = None
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=ctx,
        status_code=status_code,
    )


def clan_order_sql(alias: str = "c") -> str:
    """Vrací SQL výraz pro závazné pořadí klanů: 1. BLBOUNI, 2. BÉČKO BLBOUNI, 3. C - BLBOUNI."""
    prefix = f"{alias}." if alias else ""
    return (
        f"CASE WHEN {prefix}tag = '#208JPY02U' OR {prefix}name = 'BLBOUNI' THEN 0 "
        f"WHEN {prefix}tag = '#2YVQ9J2Y2' THEN 1 "
        f"WHEN {prefix}tag = '#2GUC8CRC8' THEN 2 "
        f"ELSE 3 END, {prefix}name ASC"
    )


def _player_clan_rank_sql(col: str = "p.current_clan_tag") -> str:
    """Vrací SQL CASE výraz pro pořadí klanů u seznamu hráčů."""
    return (
        f"CASE WHEN {col} = '#208JPY02U' THEN 0 "
        f"WHEN {col} = '#2YVQ9J2Y2' THEN 1 "
        f"WHEN {col} = '#2GUC8CRC8' THEN 2 "
        f"ELSE 3 END"
    )


def get_all_clans(conn):
    # Hlavní klan BLBOUNI (#208JPY02U) musí být vždy první, poté BÉČKO BLBOUNI (#2YVQ9J2Y2) a C - BLBOUNI (#2GUC8CRC8)
    return conn.execute(f"""
        SELECT * FROM clans 
        ORDER BY {clan_order_sql("")}
    """).fetchall()


app.include_router(create_owner_router(get_db, render, get_all_clans, DB_PATH))


@app.on_event("startup")
def startup_security_init():
    """Inicializuje bezpečnostní schéma databáze a hash hesla vlastníka při startu."""
    ensure_owner_password_hash()
    with get_db() as conn:
        ensure_security_schema(conn)


# --- Administrační pomocné funkce ---

def _safe_next_url(next_url: Optional[str], default: str = "/admin") -> str:
    """Ověří, že cílová URL pro přesměrování je bezpečná lokální cesta."""
    if not next_url or not isinstance(next_url, str):
        return default
    candidate = next_url.strip()
    if not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return default
    return candidate


def is_admin_authenticated(request: Request) -> bool:
    """Zkontroluje, zda má aktuální session platné a aktivní přihlášení administrátora."""
    try:
        is_admin = bool(request.session.get("is_admin"))
        admin_user = request.session.get("admin_user")
    except Exception:
        return False

    if not is_admin:
        return False
    if not admin_user or not isinstance(admin_user, str):
        try:
            request.session.clear()
        except Exception:
            pass
        return False

    try:
        with get_db() as conn:
            row = conn.execute(
                "SELECT username, role, is_active FROM admin_users WHERE username = ? COLLATE NOCASE",
                (admin_user.strip(),),
            ).fetchone()
        if not row or int(row["is_active"] or 0) != 1:
            request.session.clear()
            return False
        return True
    except Exception:
        return False


def require_admin(request: Request) -> Optional[RedirectResponse]:
    """Pokud uživatel není přihlášen jako admin, přesměruje ho na /admin/login."""
    if not is_admin_authenticated(request):
        next_path = request.url.path
        if request.url.query:
            next_path += f"?{request.url.query}"
        encoded_next = quote(next_path, safe="/")
        return RedirectResponse(url=f"/admin/login?next={encoded_next}", status_code=303)
    return None


def log_audit(
    conn,
    admin_user: str,
    table_name: str,
    record_id: str,
    old_value: Optional[str] = None,
    new_value: Optional[str] = None,
    reason: Optional[str] = None,
    username: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    request: Optional[Request] = None,
):
    """Zaznamená provedenou administrátorskou operaci do tabulky audit_logs."""
    if request is not None:
        if username is None:
            try:
                username = request.session.get("admin_user")
            except Exception:
                username = None
        if ip_address is None:
            ip_address = get_client_ip(request)
        if user_agent is None:
            user_agent = request.headers.get("user-agent", "")

    effective_admin = admin_user or username or "Vedení"
    log_audit_entry(
        conn,
        admin_user=effective_admin,
        table_name=table_name,
        record_id=str(record_id),
        old_value=old_value,
        new_value=new_value,
        reason=reason,
        username=username if username is not None else effective_admin,
        ip_address=ip_address,
        user_agent=user_agent,
    )


def parse_cg_discord_text(text: str) -> dict:
    """
    Vyparsuje výsledky Clan Games z Discord exportu (primárně formát bota ClashPerk).
    Vrací slovník s klíči:
      - clan_tag: Optional[str] (detekovaný z textu (#TAG))
      - season: Optional[str] (detekovaná ze záhlaví YYYY-MM)
      - clan_total_points: Optional[int] (z patičky nebo součet)
      - target_points: Optional[int] (z patičky)
      - players: list[tuple[str, int]] (seznam dvojic jméno_hráče, body)
    """
    result = {
        "clan_tag": None,
        "season": None,
        "clan_total_points": None,
        "target_points": None,
        "players": [],
    }

    raw_text = text.strip()
    if not raw_text:
        return result

    # 1. Volitelná hlavička: tag klanu v závorce (#TAG)
    tag_match = re.search(r"\((#[0289PYLQGRJCUV]+)\)", raw_text, re.IGNORECASE)
    if tag_match:
        result["clan_tag"] = tag_match.group(1).upper()

    # 2. Volitelná hlavička: sezóna v nadpisu Clan Games Scoreboard (YYYY-MM) nebo (YYYY-MM)
    season_match = re.search(r"Clan Games Scoreboard[^\n]*\((\d{4}-\d{2})\)", raw_text, re.IGNORECASE)
    if not season_match:
        season_match = re.search(r"\((\d{4}-\d{2})\)", raw_text)
    if not season_match:
        season_match = re.search(r"\b(\d{4}-\d{2})\b", raw_text)
    if season_match:
        result["season"] = season_match.group(1)

    # 3. Patička s celkovým skóre a cílem: (\d+)\s*-+\s*(\d+) (např. 32300 -------------- 50000 (Tier 6))
    for line in raw_text.splitlines():
        clean_line = line.strip()
        lower_line = clean_line.lower()
        if "scoreboard" in lower_line or "clan" in lower_line or "# points" in lower_line:
            continue
        fm = re.search(r"(\d+)\s*-{2,}\s*(\d+)", clean_line)
        if not fm:
            fm = re.search(r"^\s*(\d+)\s*-+\s*(\d+)", clean_line)
            if fm and len(fm.group(1)) == 4 and len(fm.group(2)) == 2:
                # Jedná se o datum YYYY-MM, nikoliv o patičku
                fm = None
        if fm:
            result["clan_total_points"] = int(fm.group(1))
            result["target_points"] = int(fm.group(2))
            break

    # 4. Řádky hráčů (hlavičku # POINTS NAME ignorovat):
    # Regex pro každý datový řádek: ^\s*\d+\s+(\d+)\s+(.+?)\s*$
    player_pattern = re.compile(r"^\s*\d+\s+(\d+)\s+(.+?)\s*$")
    header_pattern = re.compile(r"^\s*#\s*POINTS\s*NAME\s*$", re.IGNORECASE)

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Ignorovat hlavičku '# POINTS NAME'
        if header_pattern.match(line) or re.match(r"^#\s*POINTS\s*NAME", line, re.IGNORECASE):
            continue
        # Ignorovat řádek s patičkou
        if re.search(r"\d+\s*-{2,}\s*\d+", line) or (result["clan_total_points"] and str(result["clan_total_points"]) in line and "tier" in line.lower()):
            continue
        # Ignorovat řádek se záhlavím Scoreboard
        if "scoreboard" in line.lower():
            continue
        # Ignorovat řádek klanu pokud obsahuje pouze název a tag
        if result["clan_tag"] and result["clan_tag"] in line and not player_pattern.match(line):
            continue

        m = player_pattern.match(line)
        if m:
            pts = int(m.group(1))
            # Zachovat mezery i speciální znaky jako BLB_Abtík_. nebo Dozert cz
            pname = m.group(2).strip().strip("`*")
            if pname:
                result["players"].append((pname, pts))

    # Fallback pro alternativní textové formáty, pokud ClashPerk formát nenašel žádné hráče
    if not result["players"]:
        for raw_line in raw_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            lower = line.lower()
            if any(lower.startswith(kw) for kw in ["clan games", "výsledky", "vysledky", "sezóna", "sezona", "body", "top", "===", "---"]):
                continue

            tag_m = re.search(r"#[0289PYLQGRJCUV]+", line, re.IGNORECASE)
            ptag = tag_m.group(0).upper() if tag_m else None

            cleaned = re.sub(r"^(?:#|\d+[\.\)\-:]|\d+\s+)\s*", "", line)
            if ptag:
                cleaned = cleaned.replace(ptag, "").replace(ptag.lower(), "")

            pts_matches = list(re.finditer(r"(?:^|[^\w#])(\d{1,2}[\s,]?\d{3}|\d{1,5})(?:\s*(?:bod[ůy]|b|pts))?(?:$|[^\w#])", cleaned, re.IGNORECASE))
            if not pts_matches:
                continue
            chosen_match = pts_matches[-1]
            try:
                pts = int(chosen_match.group(1).replace(" ", "").replace(",", ""))
            except ValueError:
                continue

            name_part = cleaned[:chosen_match.start()] + " " + cleaned[chosen_match.end():]
            name = re.sub(r"[\(\)\[\]\{\}\<\>\"\'`]", "", name_part)
            name = re.sub(r"^[\s\-_:|\t/]+|[\s\-_:|\t/]+$", "", name).strip()
            if not name and ptag:
                name = ptag
            elif not name:
                name = "Neznámý hráč"

            result["players"].append((name, pts))

    # 5. Pokud patička chybí, spočítat celkové body jako součet všech naparsovaných hráčů
    if result["clan_total_points"] is None and result["players"]:
        result["clan_total_points"] = sum(p[1] for p in result["players"])

    return result


def match_player_in_db(conn, tag: Optional[str], name: str, clan_tag: Optional[str] = None) -> Optional[dict]:
    """Vyhledá hráče v databázi podle tagu nebo přesné shody LOWER(TRIM(name)) (preferuje hráče v daném klanu)."""
    # 1. Shoda podle tagu (pokud je předán)
    if tag:
        row = conn.execute("SELECT tag, name, current_clan_tag FROM players WHERE tag = ?", (tag,)).fetchone()
        if row:
            return dict(row)

    clean_name = name.strip()
    if not clean_name:
        return None

    # 2. Přesná shoda LOWER(TRIM(name)) v daném klanu
    if clan_tag:
        row = conn.execute(
            "SELECT tag, name, current_clan_tag FROM players WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND current_clan_tag = ?",
            (clean_name, clan_tag),
        ).fetchone()
        if row:
            return dict(row)

    # 3. Přesná shoda LOWER(TRIM(name)) mezi aktivními hráči
    row = conn.execute(
        "SELECT tag, name, current_clan_tag FROM players WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND is_active = 1 LIMIT 1",
        (clean_name,),
    ).fetchone()
    if row:
        return dict(row)

    # 4. Přesná shoda LOWER(TRIM(name)) napříč všemi hráči
    row = conn.execute(
        "SELECT tag, name, current_clan_tag FROM players WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY is_active DESC LIMIT 1",
        (clean_name,),
    ).fetchone()
    if row:
        return dict(row)

    return None


def resolve_period_range(
    period: Optional[str],
    from_date: Optional[str],
    to_date: Optional[str],
    default_period: str = "6m",
) -> tuple[str, str, str, Optional[str], Optional[str]]:
    """Vyhodnotí období (30d, 90d, 6m, all nebo custom Od/Do) a vrátí kompaktní rozsah YYYYMMDD."""
    clean_from = (from_date or "").strip()
    clean_to = (to_date or "").strip()
    if clean_from or clean_to:
        return (
            "custom",
            clean_from,
            clean_to,
            to_compact_date(clean_from),
            to_compact_date(clean_to),
        )

    clean_period = (period or "").strip().lower()
    if clean_period not in {"30d", "90d", "6m", "all"}:
        clean_period = default_period if default_period in {"30d", "90d", "6m", "all"} else "6m"

    now_utc = datetime.now(timezone.utc)
    if clean_period == "30d":
        start_compact = (now_utc - timedelta(days=30)).strftime("%Y%m%d")
    elif clean_period == "90d":
        start_compact = (now_utc - timedelta(days=90)).strftime("%Y%m%d")
    elif clean_period == "6m":
        start_compact = (now_utc - timedelta(days=183)).strftime("%Y%m%d")
    else:
        start_compact = None

    return (clean_period, "", "", start_compact, None)


def _period_label_cz(effective_period: str, date_from: str = "", date_to: str = "") -> str:
    """Vrátí lidsky čitelný český popisek zvoleného období."""
    labels = {
        "30d": "Posledních 30 dní",
        "90d": "Posledních 90 dní",
        "6m": "Posledních 6 měsíců",
        "all": "Celkem",
    }
    if effective_period in labels:
        return labels[effective_period]
    if date_from and date_to:
        return f"{date_from} až {date_to}"
    if date_from:
        return f"od {date_from}"
    if date_to:
        return f"do {date_to}"
    return "Vlastní období"


# Konfigurovatelné váhy kategorií pro výpočet celkové spolehlivosti
RELIABILITY_WEIGHTS: dict[str, float] = {
    "cw": 0.35,   # Clan Wars
    "cwl": 0.30,  # Clan War Leagues
    "cg": 0.20,   # Clan Games
    "rw": 0.15,   # Raid Weekend
}
CG_MIN_POINTS_TARGET = 2000
RW_WEEKEND_ATTACKS_TARGET = 6


def compute_category_reliability(
    *,
    cw_attacks_used: int = 0,
    cw_attacks_possible: int = 0,
    cwl_attacks_done: int = 0,
    cwl_rounds_deployed: int = 0,
    cg_pct: Optional[float] = None,
    cg_points_total: int = 0,
    cg_seasons_count: int = 0,
    rw_attacks_used: int = 0,
    rw_weekends_count: int = 0,
) -> dict[str, Optional[float]]:
    """Spočítá spolehlivost (0-100 % nebo None) zvlášť pro každou ze 4 kategorií."""
    # 1. Clan Wars (CW): poměrově (odehrané / přidělené * 100), 0 přidělených -> None
    cw_pct = (
        round((cw_attacks_used / cw_attacks_possible) * 100.0, 1)
        if cw_attacks_possible > 0
        else None
    )

    # 2. Clan War Leagues (CWL): poměrově (odehrané / dny v sestavě * 100), 0 dní -> None
    cwl_pct = (
        round((cwl_attacks_done / cwl_rounds_deployed) * 100.0, 1)
        if cwl_rounds_deployed > 0
        else None
    )

    # 3. Clan Games (CG): min. 2000 bodů = 100 %, 0 bodů -> None
    if cg_pct is not None:
        resolved_cg_pct = round(min(100.0, max(0.0, float(cg_pct))), 1)
    elif cg_points_total > 0:
        seasons = max(1, cg_seasons_count)
        resolved_cg_pct = round(
            min(100.0, (cg_points_total / (seasons * CG_MIN_POINTS_TARGET)) * 100.0),
            1,
        )
    else:
        resolved_cg_pct = None

    # 4. Raid Weekend (RW): 0 útoků -> None; > 0 útoků -> min(100, útoky / (aktivní víkendy * 6) * 100)
    if rw_attacks_used > 0 and rw_weekends_count > 0:
        rw_pct = round(
            min(100.0, (rw_attacks_used / (rw_weekends_count * RW_WEEKEND_ATTACKS_TARGET)) * 100.0),
            1,
        )
    else:
        rw_pct = None

    return {
        "cw_pct": cw_pct,
        "cwl_pct": cwl_pct,
        "cg_pct": resolved_cg_pct,
        "rw_pct": rw_pct,
    }


def compute_overall_reliability(
    cw_pct: Optional[float],
    cwl_pct: Optional[float],
    cg_pct: Optional[float],
    rw_pct: Optional[float],
) -> dict:
    """Spočítá celkovou spolehlivost jako vážený průměr pouze z kategorií, které nejsou None."""
    categories = {
        "cw": cw_pct,
        "cwl": cwl_pct,
        "cg": cg_pct,
        "rw": rw_pct,
    }
    weighted_sum = 0.0
    weight_total = 0.0
    active_count = 0
    total_categories = len(RELIABILITY_WEIGHTS)

    for key, weight in RELIABILITY_WEIGHTS.items():
        val = categories.get(key)
        if val is not None:
            weighted_sum += val * weight
            weight_total += weight
            active_count += 1

    if active_count == 0 or weight_total <= 0:
        score = None
        label, tier = "-", "none"
    else:
        score = round(weighted_sum / weight_total, 1)
        if score >= 90:
            label, tier = "Výborná", "high"
        elif score >= 75:
            label, tier = "Dobrá", "medium"
        elif score >= 55:
            label, tier = "Kolísavá", "warn"
        else:
            label, tier = "Nízká", "low"

    return {
        "reliability_score": score,
        "reliability_label": label,
        "reliability_tier": tier,
        "reliability_categories_active": active_count,
        "reliability_categories_total": total_categories,
    }


def _finalize_balance_metrics(
    cw_wars_deployed: int,
    cw_mand_wars: int,
    cw_attacks_used: int,
    cw_attacks_possible: int,
    cw_vol_attacks: int,
    cwl_rounds_deployed: int,
    cwl_attacks_done: int,
    unexcused_events: int,
    unexcused_attacks: int,
    excused_events: int,
    excused_attacks: int,
    cg_points_total: int,
    cg_seasons_count: int,
    rw_weekends_count: int,
    rw_attacks_used: int,
    rw_attack_limit: int,
    rw_capital_gold: int,
    cg_pct: Optional[float] = None,
) -> dict:
    """Sestaví jednotný slovník bilance včetně procent jednotlivých kategorií a vážené spolehlivosti."""
    cg_avg_points = round(cg_points_total / cg_seasons_count) if cg_seasons_count > 0 else 0
    rw_avg_gold = round(rw_capital_gold / rw_weekends_count) if rw_weekends_count > 0 else 0

    cat_rel = compute_category_reliability(
        cw_attacks_used=cw_attacks_used,
        cw_attacks_possible=cw_attacks_possible,
        cwl_attacks_done=cwl_attacks_done,
        cwl_rounds_deployed=cwl_rounds_deployed,
        cg_pct=cg_pct,
        cg_points_total=cg_points_total,
        cg_seasons_count=cg_seasons_count,
        rw_attacks_used=rw_attacks_used,
        rw_weekends_count=rw_weekends_count,
    )
    overall_rel = compute_overall_reliability(
        cat_rel["cw_pct"],
        cat_rel["cwl_pct"],
        cat_rel["cg_pct"],
        cat_rel["rw_pct"],
    )

    return {
        "cw_wars_deployed": cw_wars_deployed,
        "cw_mand_wars": cw_mand_wars,
        "cw_attacks_used": cw_attacks_used,
        "cw_attacks_possible": cw_attacks_possible,
        "cw_vol_attacks": cw_vol_attacks,
        "cw_pct": cat_rel["cw_pct"],
        "cw_stars": None,
        "cwl_rounds_deployed": cwl_rounds_deployed,
        "cwl_attacks_done": cwl_attacks_done,
        "cwl_pct": cat_rel["cwl_pct"],
        "cwl_stars": None,
        "unexcused_events": unexcused_events,
        "unexcused_attacks": unexcused_attacks,
        "excused_events": excused_events,
        "excused_attacks": excused_attacks,
        "cg_points_total": cg_points_total,
        "cg_seasons_count": cg_seasons_count,
        "cg_avg_points": cg_avg_points,
        "cg_pct": cat_rel["cg_pct"],
        "rw_weekends_count": rw_weekends_count,
        "rw_attacks_used": rw_attacks_used,
        "rw_attack_limit": rw_attack_limit,
        "rw_capital_gold": rw_capital_gold,
        "rw_avg_gold": rw_avg_gold,
        "rw_pct": cat_rel["rw_pct"],
        **overall_rel,
    }


def compute_player_balance(
    conn: sqlite3.Connection,
    player_tag: str,
    start_compact: Optional[str],
    end_compact: Optional[str],
    clan_tag: Optional[str] = None,
) -> dict:
    """Spočítá agregovanou bilanci hráče napříč CW, CWL, absencemi, CG a RW pro dané období."""
    active_cg = get_active_cg_season()
    cw_date_expr = "COALESCE(substr(replace(ce.start_time, '-', ''), 1, 8), substr(replace(ce.preparation_start, '-', ''), 1, 8), substr(replace(ce.created_at, '-', ''), 1, 8))"
    cw_sql = """
        SELECT
            COALESCE(SUM(CASE WHEN cp.deployed = 1 THEN 1 ELSE 0 END), 0) AS cw_wars_deployed,
            COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN 1 ELSE 0 END), 0) AS cw_mand_wars,
            COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN cp.attacks_used ELSE 0 END), 0) AS cw_attacks_used,
            COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN 2 ELSE 0 END), 0) AS cw_attacks_possible,
            COALESCE(SUM(CASE WHEN cp.deployed = 1 AND cp.is_mandatory = 0 THEN cp.attacks_used ELSE 0 END), 0) AS cw_vol_attacks
        FROM cw_participants cp
        JOIN cw_events ce ON cp.cw_event_id = ce.id
        WHERE cp.player_tag = ? AND ce.state = 'warEnded'
    """
    cw_params: list = [player_tag]
    if clan_tag:
        cw_sql += " AND ce.clan_tag = ?"
        cw_params.append(clan_tag)
    if start_compact:
        cw_sql += f" AND {cw_date_expr} >= ?"
        cw_params.append(start_compact)
    if end_compact:
        cw_sql += f" AND {cw_date_expr} <= ?"
        cw_params.append(end_compact)
    cw_row = conn.execute(cw_sql, cw_params).fetchone()

    cwl_date_expr = "COALESCE(substr(replace(cb.start_time, '-', ''), 1, 8), replace(ce.season, '-', '') || '01')"
    cwl_sql = """
        SELECT
            COALESCE(SUM(CASE WHEN cp.deployed = 1 THEN 1 ELSE 0 END), 0) AS cwl_rounds_deployed,
            COALESCE(SUM(CASE WHEN cp.deployed = 1 AND cp.attack_done = 1 THEN 1 ELSE 0 END), 0) AS cwl_attacks_done
        FROM cwl_participants cp
        JOIN cwl_battles cb ON cp.battle_id = cb.id
        JOIN cwl_events ce ON cb.cwl_event_id = ce.id
        WHERE cp.player_tag = ? AND cb.state = 'warEnded'
    """
    cwl_params: list = [player_tag]
    if clan_tag:
        cwl_sql += " AND ce.clan_tag = ?"
        cwl_params.append(clan_tag)
    if start_compact:
        cwl_sql += f" AND {cwl_date_expr} >= ?"
        cwl_params.append(start_compact)
    if end_compact:
        cwl_sql += f" AND {cwl_date_expr} <= ?"
        cwl_params.append(end_compact)
    cwl_row = conn.execute(cwl_sql, cwl_params).fetchone()

    ma_date_expr = "substr(replace(ma.war_end_time, '-', ''), 1, 8)"
    ma_sql = """
        SELECT
            COALESCE(SUM(CASE WHEN ma.is_excused = 0 THEN 1 ELSE 0 END), 0) AS unexcused_events,
            COALESCE(SUM(CASE WHEN ma.is_excused = 0 THEN ma.attacks_missed ELSE 0 END), 0) AS unexcused_attacks,
            COALESCE(SUM(CASE WHEN ma.is_excused = 1 THEN 1 ELSE 0 END), 0) AS excused_events,
            COALESCE(SUM(CASE WHEN ma.is_excused = 1 THEN ma.attacks_missed ELSE 0 END), 0) AS excused_attacks
        FROM missed_attacks ma
        WHERE ma.player_tag = ?
    """
    ma_params: list = [player_tag]
    if clan_tag:
        ma_sql += " AND ma.clan_tag = ?"
        ma_params.append(clan_tag)
    if start_compact:
        ma_sql += f" AND {ma_date_expr} >= ?"
        ma_params.append(start_compact)
    if end_compact:
        ma_sql += f" AND {ma_date_expr} <= ?"
        ma_params.append(end_compact)
    ma_row = conn.execute(ma_sql, ma_params).fetchone()

    cg_sql = f"""
        SELECT
            COALESCE(SUM(cr.points), 0) AS cg_points_total,
            COUNT(CASE WHEN cr.points > 0 THEN 1 END) AS cg_seasons_count,
            AVG(CASE WHEN cr.points > 0 THEN MIN(100.0, (cr.points * 100.0) / {CG_MIN_POINTS_TARGET}) END) AS cg_pct
        FROM cg_results cr
        JOIN cg_events ce ON cr.cg_event_id = ce.id
        WHERE cr.player_tag = ?
    """
    cg_params: list = [player_tag]
    if active_cg:
        cg_sql += " AND ce.season != ?"
        cg_params.append(active_cg)
    if clan_tag:
        cg_sql += " AND ce.clan_tag = ?"
        cg_params.append(clan_tag)
    if start_compact:
        cg_sql += " AND substr(replace(ce.season, '-', ''), 1, 6) >= substr(?, 1, 6)"
        cg_params.append(start_compact)
    if end_compact:
        cg_sql += " AND substr(replace(ce.season, '-', ''), 1, 6) <= substr(?, 1, 6)"
        cg_params.append(end_compact)
    cg_row = conn.execute(cg_sql, cg_params).fetchone()

    rw_date_expr = "substr(replace(re.start_time, '-', ''), 1, 8)"
    rw_sql = """
        SELECT
            COUNT(CASE WHEN rr.attacks_used > 0 THEN 1 END) AS rw_weekends_count,
            COALESCE(SUM(rr.attacks_used), 0) AS rw_attacks_used,
            COALESCE(SUM(CASE WHEN rr.attacks_used > 0 THEN rr.attack_limit ELSE 0 END), 0) AS rw_attack_limit,
            COALESCE(SUM(rr.capital_gold), 0) AS rw_capital_gold
        FROM rw_results rr
        JOIN rw_events re ON rr.rw_event_id = re.id
        WHERE rr.player_tag = ? AND re.state = 'ended'
    """
    rw_params: list = [player_tag]
    if clan_tag:
        rw_sql += " AND re.clan_tag = ?"
        rw_params.append(clan_tag)
    if start_compact:
        rw_sql += f" AND {rw_date_expr} >= ?"
        rw_params.append(start_compact)
    if end_compact:
        rw_sql += f" AND {rw_date_expr} <= ?"
        rw_params.append(end_compact)
    rw_row = conn.execute(rw_sql, rw_params).fetchone()

    return _finalize_balance_metrics(
        cw_wars_deployed=int(cw_row["cw_wars_deployed"] or 0),
        cw_mand_wars=int(cw_row["cw_mand_wars"] or 0),
        cw_attacks_used=int(cw_row["cw_attacks_used"] or 0),
        cw_attacks_possible=int(cw_row["cw_attacks_possible"] or 0),
        cw_vol_attacks=int(cw_row["cw_vol_attacks"] or 0),
        cwl_rounds_deployed=int(cwl_row["cwl_rounds_deployed"] or 0),
        cwl_attacks_done=int(cwl_row["cwl_attacks_done"] or 0),
        unexcused_events=int(ma_row["unexcused_events"] or 0),
        unexcused_attacks=int(ma_row["unexcused_attacks"] or 0),
        excused_events=int(ma_row["excused_events"] or 0),
        excused_attacks=int(ma_row["excused_attacks"] or 0),
        cg_points_total=int(cg_row["cg_points_total"] or 0),
        cg_seasons_count=int(cg_row["cg_seasons_count"] or 0),
        cg_pct=float(cg_row["cg_pct"]) if cg_row["cg_pct"] is not None else None,
        rw_weekends_count=int(rw_row["rw_weekends_count"] or 0),
        rw_attacks_used=int(rw_row["rw_attacks_used"] or 0),
        rw_attack_limit=int(rw_row["rw_attack_limit"] or 0),
        rw_capital_gold=int(rw_row["rw_capital_gold"] or 0),
    )


def get_player_attack_history(
    conn: sqlite3.Connection,
    player_tag: str,
    event_scope: str = "all",
    start_compact: Optional[str] = None,
    end_compact: Optional[str] = None,
    clan_tag: Optional[str] = None,
) -> list[dict]:
    """Vrátí chronologickou historii útoků hráče z ukončených CW a CWL kol (nejnovější nahoře)."""
    scope = (event_scope or "all").strip().lower()
    if scope not in ("all", "cw", "cwl"):
        scope = "all"

    items: list[dict] = []

    if scope in ("all", "cw"):
        cw_date_expr = "COALESCE(substr(replace(ce.start_time, '-', ''), 1, 8), substr(replace(ce.preparation_start, '-', ''), 1, 8), substr(replace(ce.created_at, '-', ''), 1, 8))"
        cw_sql = """
            SELECT
                ce.id AS event_id,
                ce.clan_tag,
                c.name AS clan_name,
                ce.opponent_name,
                ce.start_time,
                ce.end_time,
                ce.created_at,
                cp.war_preference,
                cp.pref_verified,
                cp.is_mandatory,
                cp.attacks_used,
                cp.note,
                ma.is_excused,
                ma.excuse_reason
            FROM cw_participants cp
            JOIN cw_events ce ON cp.cw_event_id = ce.id
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            LEFT JOIN missed_attacks ma ON ma.event_type = 'CW' AND ma.event_id = ce.id AND ma.player_tag = cp.player_tag
            WHERE cp.player_tag = ? AND cp.deployed = 1 AND ce.state = 'warEnded'
        """
        cw_params: list = [player_tag]
        if clan_tag:
            cw_sql += " AND ce.clan_tag = ?"
            cw_params.append(clan_tag)
        if start_compact:
            cw_sql += f" AND {cw_date_expr} >= ?"
            cw_params.append(start_compact)
        if end_compact:
            cw_sql += f" AND {cw_date_expr} <= ?"
            cw_params.append(end_compact)

        for r in conn.execute(cw_sql, cw_params).fetchall():
            used = int(r["attacks_used"] or 0)
            is_mand = bool(r["is_mandatory"])
            req = 2 if is_mand else 0
            missed = max(0, 2 - used) if is_mand else 0
            date_raw = r["end_time"] or r["start_time"] or r["created_at"]
            items.append({
                "event_type": "CW",
                "event_id": r["event_id"],
                "detail_url": f"/cw/{r['event_id']}",
                "date_display": format_date_cz(date_raw, with_time=False),
                "sort_key": _compact_ts_key(date_raw),
                "clan_tag": r["clan_tag"],
                "clan_name": r["clan_name"] or r["clan_tag"] or "-",
                "opponent_name": r["opponent_name"] or "Neznámý soupeř",
                "cwl_round": None,
                "cwl_season": None,
                "attacks_used": used,
                "attacks_required": req,
                "attacks_missed": missed,
                "is_mandatory": is_mand,
                "is_voluntary": not is_mand,
                "war_preference": r["war_preference"],
                "pref_verified": bool(r["pref_verified"]),
                "is_excused": bool(r["is_excused"]) if r["is_excused"] is not None else False,
                "excuse_reason": r["excuse_reason"],
                "note": r["note"],
            })

    if scope in ("all", "cwl"):
        cwl_date_expr = "COALESCE(substr(replace(cb.start_time, '-', ''), 1, 8), replace(ce.season, '-', '') || '01')"
        cwl_sql = """
            SELECT
                ce.id AS event_id,
                ce.season,
                ce.clan_tag,
                c.name AS clan_name,
                cb.id AS battle_id,
                cb.round_number,
                cb.opponent_name,
                cb.start_time,
                cb.end_time,
                cp.attack_done,
                cp.note,
                ma.is_excused,
                ma.excuse_reason
            FROM cwl_participants cp
            JOIN cwl_battles cb ON cp.battle_id = cb.id
            JOIN cwl_events ce ON cb.cwl_event_id = ce.id
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            LEFT JOIN missed_attacks ma ON ma.event_type = 'CWL' AND ma.event_id = cb.id AND ma.player_tag = cp.player_tag
            WHERE cp.player_tag = ? AND cp.deployed = 1 AND cb.state = 'warEnded'
        """
        cwl_params: list = [player_tag]
        if clan_tag:
            cwl_sql += " AND ce.clan_tag = ?"
            cwl_params.append(clan_tag)
        if start_compact:
            cwl_sql += f" AND {cwl_date_expr} >= ?"
            cwl_params.append(start_compact)
        if end_compact:
            cwl_sql += f" AND {cwl_date_expr} <= ?"
            cwl_params.append(end_compact)

        for r in conn.execute(cwl_sql, cwl_params).fetchall():
            used = 1 if r["attack_done"] else 0
            missed = 0 if used else 1
            date_raw = r["end_time"] or r["start_time"] or r["season"]
            items.append({
                "event_type": "CWL",
                "event_id": r["event_id"],
                "detail_url": f"/cwl/{r['event_id']}",
                "date_display": format_date_cz(date_raw, with_time=False),
                "sort_key": _compact_ts_key(r["end_time"] or r["start_time"]) if (r["end_time"] or r["start_time"]) else _compact_ts_key(r["season"]),
                "clan_tag": r["clan_tag"],
                "clan_name": r["clan_name"] or r["clan_tag"] or "-",
                "opponent_name": r["opponent_name"] or "Neznámý soupeř",
                "cwl_round": int(r["round_number"]) if r["round_number"] is not None else None,
                "cwl_season": r["season"],
                "attacks_used": used,
                "attacks_required": 1,
                "attacks_missed": missed,
                "is_mandatory": True,
                "is_voluntary": False,
                "war_preference": None,
                "pref_verified": True,
                "is_excused": bool(r["is_excused"]) if r["is_excused"] is not None else False,
                "excuse_reason": r["excuse_reason"],
                "note": r["note"],
            })

    items.sort(key=lambda x: (x["sort_key"], x["cwl_round"] or 0), reverse=True)
    return items


def build_player_discord_summary(player, balance: dict, period_label: str) -> str:
    """Sestaví čistý Discord Markdown souhrn bilance hráče bez emoji."""
    cw_pct_str = format_percent(balance["cw_pct"]) if balance["cw_pct"] is not None else "-"
    cwl_pct_str = format_percent(balance["cwl_pct"]) if balance["cwl_pct"] is not None else "-"
    cg_pct_str = format_percent(balance["cg_pct"]) if balance["cg_pct"] is not None else "-"
    rw_pct_str = format_percent(balance["rw_pct"]) if balance["rw_pct"] is not None else "-"
    rel_str = (
        f"{balance['reliability_label']} ({format_percent(balance['reliability_score'])}, {balance['reliability_categories_active']}/{balance['reliability_categories_total']})"
        if balance["reliability_score"] is not None
        else "-"
    )
    clan_label = player["clan_name"] or "Bez klanu"
    return (
        f"**{player['name']}** ({player['tag']}) | {clan_label} | Období: {period_label}\n"
        f"- Clan Wars (CW): {balance['cw_attacks_used']}/{balance['cw_attacks_possible']} Attacks ({cw_pct_str}), dobrovolné: {balance['cw_vol_attacks']}\n"
        f"- War League (CWL): {balance['cwl_attacks_done']}/{balance['cwl_rounds_deployed']} Attacks ({cwl_pct_str})\n"
        f"- Absence: Neomluveno {balance['unexcused_attacks']} ({balance['unexcused_events']} akcí) | Omluveno {balance['excused_attacks']} ({balance['excused_events']} akcí)\n"
        f"- Clan Games: {format_number(balance['cg_points_total'])} b. ({cg_pct_str}, průměr {format_number(balance['cg_avg_points'])} b. / {balance['cg_seasons_count']} sez.)\n"
        f"- Raid Weekend: {format_number(balance['rw_capital_gold'])} Loot ({balance['rw_attacks_used']}/{balance['rw_attack_limit']} Attacks, {rw_pct_str})\n"
        f"- Spolehlivost: {rel_str}"
    )


def compute_clan_balance(
    conn: sqlite3.Connection,
    clan_tag: str,
    start_compact: Optional[str],
    end_compact: Optional[str],
    include_archived: bool = False,
) -> tuple[list[dict], dict]:
    """Spočítá bilanci členů klanu i souhrnný součet klanu pro zvolené období."""
    active_cg = get_active_cg_season()
    if include_archived:
        players = conn.execute(
            """
            SELECT DISTINCT p.*
            FROM players p
            WHERE p.current_clan_tag = ?
               OR p.tag IN (
                    SELECT cp.player_tag FROM cw_participants cp JOIN cw_events ce ON cp.cw_event_id = ce.id WHERE ce.clan_tag = ?
                    UNION
                    SELECT cp.player_tag FROM cwl_participants cp JOIN cwl_battles cb ON cp.battle_id = cb.id JOIN cwl_events ce ON cb.cwl_event_id = ce.id WHERE ce.clan_tag = ?
                    UNION
                    SELECT cr.player_tag FROM cg_results cr JOIN cg_events ce ON cr.cg_event_id = ce.id WHERE ce.clan_tag = ?
                    UNION
                    SELECT rr.player_tag FROM rw_results rr JOIN rw_events re ON rr.rw_event_id = re.id WHERE re.clan_tag = ?
                    UNION
                    SELECT ma.player_tag FROM missed_attacks ma WHERE ma.clan_tag = ?
               )
            ORDER BY p.is_active DESC, p.name COLLATE NOCASE ASC
            """,
            (clan_tag, clan_tag, clan_tag, clan_tag, clan_tag, clan_tag),
        ).fetchall()
    else:
        players = conn.execute(
            """
            SELECT p.*
            FROM players p
            WHERE p.current_clan_tag = ? AND p.is_active = 1
            ORDER BY p.name COLLATE NOCASE ASC
            """,
            (clan_tag,),
        ).fetchall()

    cw_date_expr = "COALESCE(substr(replace(ce.start_time, '-', ''), 1, 8), substr(replace(ce.preparation_start, '-', ''), 1, 8), substr(replace(ce.created_at, '-', ''), 1, 8))"
    cw_sql = f"""
        SELECT
            cp.player_tag,
            COALESCE(SUM(CASE WHEN cp.deployed = 1 THEN 1 ELSE 0 END), 0) AS cw_wars_deployed,
            COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN 1 ELSE 0 END), 0) AS cw_mand_wars,
            COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN cp.attacks_used ELSE 0 END), 0) AS cw_attacks_used,
            COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN 2 ELSE 0 END), 0) AS cw_attacks_possible,
            COALESCE(SUM(CASE WHEN cp.deployed = 1 AND cp.is_mandatory = 0 THEN cp.attacks_used ELSE 0 END), 0) AS cw_vol_attacks
        FROM cw_participants cp
        JOIN cw_events ce ON cp.cw_event_id = ce.id
        WHERE ce.clan_tag = ? AND ce.state = 'warEnded'
    """
    cw_params: list = [clan_tag]
    if start_compact:
        cw_sql += f" AND {cw_date_expr} >= ?"
        cw_params.append(start_compact)
    if end_compact:
        cw_sql += f" AND {cw_date_expr} <= ?"
        cw_params.append(end_compact)
    cw_sql += " GROUP BY cp.player_tag"
    cw_map = {r["player_tag"]: r for r in conn.execute(cw_sql, cw_params).fetchall()}

    cwl_date_expr = "COALESCE(substr(replace(cb.start_time, '-', ''), 1, 8), replace(ce.season, '-', '') || '01')"
    cwl_sql = """
        SELECT
            cp.player_tag,
            COALESCE(SUM(CASE WHEN cp.deployed = 1 THEN 1 ELSE 0 END), 0) AS cwl_rounds_deployed,
            COALESCE(SUM(CASE WHEN cp.deployed = 1 AND cp.attack_done = 1 THEN 1 ELSE 0 END), 0) AS cwl_attacks_done
        FROM cwl_participants cp
        JOIN cwl_battles cb ON cp.battle_id = cb.id
        JOIN cwl_events ce ON cb.cwl_event_id = ce.id
        WHERE ce.clan_tag = ? AND cb.state = 'warEnded'
    """
    cwl_params: list = [clan_tag]
    if start_compact:
        cwl_sql += f" AND {cwl_date_expr} >= ?"
        cwl_params.append(start_compact)
    if end_compact:
        cwl_sql += f" AND {cwl_date_expr} <= ?"
        cwl_params.append(end_compact)
    cwl_sql += " GROUP BY cp.player_tag"
    cwl_map = {r["player_tag"]: r for r in conn.execute(cwl_sql, cwl_params).fetchall()}

    ma_date_expr = "substr(replace(ma.war_end_time, '-', ''), 1, 8)"
    ma_sql = """
        SELECT
            ma.player_tag,
            COALESCE(SUM(CASE WHEN ma.is_excused = 0 THEN 1 ELSE 0 END), 0) AS unexcused_events,
            COALESCE(SUM(CASE WHEN ma.is_excused = 0 THEN ma.attacks_missed ELSE 0 END), 0) AS unexcused_attacks,
            COALESCE(SUM(CASE WHEN ma.is_excused = 1 THEN 1 ELSE 0 END), 0) AS excused_events,
            COALESCE(SUM(CASE WHEN ma.is_excused = 1 THEN ma.attacks_missed ELSE 0 END), 0) AS excused_attacks
        FROM missed_attacks ma
        WHERE ma.clan_tag = ?
    """
    ma_params: list = [clan_tag]
    if start_compact:
        ma_sql += f" AND {ma_date_expr} >= ?"
        ma_params.append(start_compact)
    if end_compact:
        ma_sql += f" AND {ma_date_expr} <= ?"
        ma_params.append(end_compact)
    ma_sql += " GROUP BY ma.player_tag"
    ma_map = {r["player_tag"]: r for r in conn.execute(ma_sql, ma_params).fetchall()}

    cg_sql = f"""
        SELECT
            cr.player_tag,
            COALESCE(SUM(cr.points), 0) AS cg_points_total,
            COUNT(CASE WHEN cr.points > 0 THEN 1 END) AS cg_seasons_count,
            AVG(CASE WHEN cr.points > 0 THEN MIN(100.0, (cr.points * 100.0) / {CG_MIN_POINTS_TARGET}) END) AS cg_pct
        FROM cg_results cr
        JOIN cg_events ce ON cr.cg_event_id = ce.id
        WHERE ce.clan_tag = ?
    """
    cg_params: list = [clan_tag]
    if active_cg:
        cg_sql += " AND ce.season != ?"
        cg_params.append(active_cg)
    if start_compact:
        cg_sql += " AND substr(replace(ce.season, '-', ''), 1, 6) >= substr(?, 1, 6)"
        cg_params.append(start_compact)
    if end_compact:
        cg_sql += " AND substr(replace(ce.season, '-', ''), 1, 6) <= substr(?, 1, 6)"
        cg_params.append(end_compact)
    cg_sql += " GROUP BY cr.player_tag"
    cg_map = {r["player_tag"]: r for r in conn.execute(cg_sql, cg_params).fetchall()}

    rw_date_expr = "substr(replace(re.start_time, '-', ''), 1, 8)"
    rw_sql = """
        SELECT
            rr.player_tag,
            COUNT(CASE WHEN rr.attacks_used > 0 THEN 1 END) AS rw_weekends_count,
            COALESCE(SUM(rr.attacks_used), 0) AS rw_attacks_used,
            COALESCE(SUM(CASE WHEN rr.attacks_used > 0 THEN rr.attack_limit ELSE 0 END), 0) AS rw_attack_limit,
            COALESCE(SUM(rr.capital_gold), 0) AS rw_capital_gold
        FROM rw_results rr
        JOIN rw_events re ON rr.rw_event_id = re.id
        WHERE re.clan_tag = ? AND re.state = 'ended'
    """
    rw_params: list = [clan_tag]
    if start_compact:
        rw_sql += f" AND {rw_date_expr} >= ?"
        rw_params.append(start_compact)
    if end_compact:
        rw_sql += f" AND {rw_date_expr} <= ?"
        rw_params.append(end_compact)
    rw_sql += " GROUP BY rr.player_tag"
    rw_map = {r["player_tag"]: r for r in conn.execute(rw_sql, rw_params).fetchall()}

    members_balance: list[dict] = []
    sum_cw_used = sum_cw_possible = 0
    sum_cwl_done = sum_cwl_deployed = 0
    sum_unexcused = sum_excused = 0
    sum_cg_points = 0
    sum_rw_gold = sum_rw_used = sum_rw_limit = 0

    for p in players:
        ptag = p["tag"]
        cw = cw_map.get(ptag)
        cwl = cwl_map.get(ptag)
        ma = ma_map.get(ptag)
        cg = cg_map.get(ptag)
        rw = rw_map.get(ptag)

        metrics = _finalize_balance_metrics(
            cw_wars_deployed=int(cw["cw_wars_deployed"] or 0) if cw else 0,
            cw_mand_wars=int(cw["cw_mand_wars"] or 0) if cw else 0,
            cw_attacks_used=int(cw["cw_attacks_used"] or 0) if cw else 0,
            cw_attacks_possible=int(cw["cw_attacks_possible"] or 0) if cw else 0,
            cw_vol_attacks=int(cw["cw_vol_attacks"] or 0) if cw else 0,
            cwl_rounds_deployed=int(cwl["cwl_rounds_deployed"] or 0) if cwl else 0,
            cwl_attacks_done=int(cwl["cwl_attacks_done"] or 0) if cwl else 0,
            unexcused_events=int(ma["unexcused_events"] or 0) if ma else 0,
            unexcused_attacks=int(ma["unexcused_attacks"] or 0) if ma else 0,
            excused_events=int(ma["excused_events"] or 0) if ma else 0,
            excused_attacks=int(ma["excused_attacks"] or 0) if ma else 0,
            cg_points_total=int(cg["cg_points_total"] or 0) if cg else 0,
            cg_seasons_count=int(cg["cg_seasons_count"] or 0) if cg else 0,
            cg_pct=float(cg["cg_pct"]) if (cg and cg["cg_pct"] is not None) else None,
            rw_weekends_count=int(rw["rw_weekends_count"] or 0) if rw else 0,
            rw_attacks_used=int(rw["rw_attacks_used"] or 0) if rw else 0,
            rw_attack_limit=int(rw["rw_attack_limit"] or 0) if rw else 0,
            rw_capital_gold=int(rw["rw_capital_gold"] or 0) if rw else 0,
        )
        members_balance.append({
            "tag": ptag,
            "clean_tag": clean_tag(ptag),
            "name": p["name"],
            "is_active": bool(p["is_active"]),
            "current_clan_tag": p["current_clan_tag"],
            "town_hall": p["town_hall"],
            "role": p["role"],
            "role_label": format_coc_role(p["role"]),
            **metrics,
        })

        sum_cw_used += metrics["cw_attacks_used"]
        sum_cw_possible += metrics["cw_attacks_possible"]
        sum_cwl_done += metrics["cwl_attacks_done"]
        sum_cwl_deployed += metrics["cwl_rounds_deployed"]
        sum_unexcused += metrics["unexcused_attacks"]
        sum_excused += metrics["excused_attacks"]
        sum_cg_points += metrics["cg_points_total"]
        sum_rw_gold += metrics["rw_capital_gold"]
        sum_rw_used += metrics["rw_attacks_used"]
        sum_rw_limit += metrics["rw_attack_limit"]

    clan_summary = {
        "members_count": len(members_balance),
        "cw_attacks_used": sum_cw_used,
        "cw_attacks_possible": sum_cw_possible,
        "cw_pct": round((sum_cw_used / sum_cw_possible) * 100, 1) if sum_cw_possible > 0 else None,
        "cwl_attacks_done": sum_cwl_done,
        "cwl_rounds_deployed": sum_cwl_deployed,
        "cwl_pct": round((sum_cwl_done / sum_cwl_deployed) * 100, 1) if sum_cwl_deployed > 0 else None,
        "unexcused_attacks": sum_unexcused,
        "excused_attacks": sum_excused,
        "cg_points_total": sum_cg_points,
        "rw_capital_gold": sum_rw_gold,
        "rw_attacks_used": sum_rw_used,
        "rw_attack_limit": sum_rw_limit,
    }
    return members_balance, clan_summary



# --- Routy aplikace ---

@app.get("/")
@app.head("/")
def page_index(request: Request):
    """1. Hlavní stránka (Přehled)"""
    with get_db() as conn:
        # Přehled klanů s počtem aktivních a celkových členů a nejnovějšími KPI
        clans_raw = conn.execute(f"""
            SELECT 
                c.*,
                (SELECT COUNT(*) FROM players WHERE current_clan_tag = c.tag AND is_active = 1) AS active_members,
                (SELECT COUNT(*) FROM players WHERE current_clan_tag = c.tag) AS total_members,
                (SELECT capital_total_loot FROM rw_events WHERE clan_tag = c.tag ORDER BY start_time DESC LIMIT 1) AS latest_rw_loot,
                (SELECT state FROM cw_events WHERE clan_tag = c.tag ORDER BY created_at DESC LIMIT 1) AS latest_cw_state,
                (SELECT opponent_name FROM cw_events WHERE clan_tag = c.tag ORDER BY created_at DESC LIMIT 1) AS latest_cw_opponent,
                (SELECT clan_total_points FROM cg_events WHERE clan_tag = c.tag ORDER BY season DESC LIMIT 1) AS latest_cg_points
            FROM clans c
            ORDER BY {clan_order_sql("c")}
        """).fetchall()
        clans = [dict(c, badge_url=get_clan_badge_url(c["tag"])) for c in clans_raw]

        # Souhrnné statistiky klanové rodiny
        global_stats = conn.execute("""
            SELECT 
                (SELECT COUNT(*) FROM players WHERE is_active = 1) AS total_active_players,
                (SELECT COUNT(*) FROM cw_events) AS total_cw,
                (SELECT COUNT(*) FROM rw_events) AS total_rw,
                (SELECT COUNT(*) FROM cwl_events) AS total_cwl,
                (SELECT COUNT(*) FROM cg_events) AS total_cg
        """).fetchone()

        # Poslední CW války (max 5)
        recent_cw = conn.execute(f"""
            SELECT 
                ce.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cw_participants WHERE cw_event_id = ce.id AND deployed = 1) AS deployed_count,
                (SELECT SUM(attacks_used) FROM cw_participants WHERE cw_event_id = ce.id AND is_mandatory = 1) AS mand_attacks_used,
                (SELECT SUM(2) FROM cw_participants WHERE cw_event_id = ce.id AND is_mandatory = 1) AS mand_attacks_total
            FROM cw_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            ORDER BY ce.created_at DESC, {clan_order_sql("c")}
            LIMIT 5
        """).fetchall()

        # Poslední CWL sezóny (max 4)
        recent_cwl = conn.execute(f"""
            SELECT 
                ce.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cwl_battles WHERE cwl_event_id = ce.id) AS battles_count
            FROM cwl_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            ORDER BY ce.season DESC, {clan_order_sql("c")}, ce.created_at DESC
            LIMIT 4
        """).fetchall()

        # Poslední Clan Games (max 4)
        recent_cg = conn.execute(f"""
            SELECT 
                cg.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cg_results WHERE cg_event_id = cg.id) AS players_count
            FROM cg_events cg
            LEFT JOIN clans c ON cg.clan_tag = c.tag
            ORDER BY cg.season DESC, {clan_order_sql("c")}, cg.created_at DESC
            LIMIT 4
        """).fetchall()

        # Poslední Raid Weekendy (max 5)
        recent_rw = conn.execute(f"""
            SELECT 
                re.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM rw_results WHERE rw_event_id = re.id) AS participants_count
            FROM rw_events re
            LEFT JOIN clans c ON re.clan_tag = c.tag
            ORDER BY re.start_time DESC, {clan_order_sql("c")}
            LIMIT 5
        """).fetchall()

        # Poslední neodehrané útoky (max 6)
        recent_absences = conn.execute("""
            SELECT ma.*, c.name AS clan_name
            FROM missed_attacks ma
            LEFT JOIN clans c ON ma.clan_tag = c.tag
            ORDER BY replace(replace(ma.war_end_time, '-', ''), ':', '') DESC, ma.id DESC
            LIMIT 6
        """).fetchall()

        # Poslední příchody / odchody / změny rolí (max 6)
        recent_membership_rows = conn.execute("""
            SELECT me.*, c.name AS clan_name
            FROM membership_events me
            LEFT JOIN clans c ON me.clan_tag = c.tag
            ORDER BY replace(replace(me.created_at, '-', ''), ':', '') DESC, me.id DESC
            LIMIT 6
        """).fetchall()
        recent_membership = [
            {
                **dict(m),
                "old_value": format_membership_detail(m["old_value"]),
                "new_value": format_membership_detail(m["new_value"]),
            }
            for m in recent_membership_rows
        ]

    return render(request, "index.html", {
        "clans": clans,
        "global_stats": global_stats,
        "recent_cw": recent_cw,
        "recent_cwl": recent_cwl,
        "recent_cg": recent_cg,
        "recent_rw": recent_rw,
        "recent_absences": recent_absences,
        "recent_membership": recent_membership,
    })


def compute_players_reliability_map(conn: sqlite3.Connection) -> dict[str, dict]:
    """Hromadně spočítá spolehlivost po kategoriích i vážený průměr pro všechny hráče (pouze ukončené eventy)."""
    active_cg = get_active_cg_season()
    cw_map = {
        r["player_tag"]: (int(r["u"] or 0), int(r["p"] or 0))
        for r in conn.execute(
            """
            SELECT cp.player_tag,
                   COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN cp.attacks_used ELSE 0 END), 0) AS u,
                   COALESCE(SUM(CASE WHEN cp.is_mandatory = 1 THEN 2 ELSE 0 END), 0) AS p
            FROM cw_participants cp
            JOIN cw_events ce ON cp.cw_event_id = ce.id
            WHERE ce.state = 'warEnded'
            GROUP BY cp.player_tag
            """
        ).fetchall()
    }
    cwl_map = {
        r["player_tag"]: (int(r["d"] or 0), int(r["c"] or 0))
        for r in conn.execute(
            """
            SELECT cp.player_tag,
                   COALESCE(SUM(CASE WHEN cp.deployed = 1 AND cp.attack_done = 1 THEN 1 ELSE 0 END), 0) AS d,
                   COALESCE(SUM(CASE WHEN cp.deployed = 1 THEN 1 ELSE 0 END), 0) AS c
            FROM cwl_participants cp
            JOIN cwl_battles cb ON cp.battle_id = cb.id
            WHERE cb.state = 'warEnded'
            GROUP BY cp.player_tag
            """
        ).fetchall()
    }
    cg_sql = f"""
        SELECT cr.player_tag,
               AVG(CASE WHEN cr.points > 0 THEN MIN(100.0, (cr.points * 100.0) / {CG_MIN_POINTS_TARGET}) END) AS cg_pct
        FROM cg_results cr
        JOIN cg_events ce ON cr.cg_event_id = ce.id
    """
    cg_params: list = []
    if active_cg:
        cg_sql += " WHERE ce.season != ?"
        cg_params.append(active_cg)
    cg_sql += " GROUP BY cr.player_tag"
    cg_map = {
        r["player_tag"]: (float(r["cg_pct"]) if r["cg_pct"] is not None else None)
        for r in conn.execute(cg_sql, cg_params).fetchall()
    }
    rw_map = {
        r["player_tag"]: (int(r["u"] or 0), int(r["w"] or 0))
        for r in conn.execute(
            """
            SELECT rr.player_tag,
                   COALESCE(SUM(rr.attacks_used), 0) AS u,
                   COUNT(CASE WHEN rr.attacks_used > 0 THEN 1 END) AS w
            FROM rw_results rr
            JOIN rw_events re ON rr.rw_event_id = re.id
            WHERE re.state = 'ended'
            GROUP BY rr.player_tag
            """
        ).fetchall()
    }

    all_tags = set(cw_map) | set(cwl_map) | set(cg_map) | set(rw_map)
    result: dict[str, dict] = {}
    for tag in all_tags:
        cw_u, cw_p = cw_map.get(tag, (0, 0))
        cwl_d, cwl_c = cwl_map.get(tag, (0, 0))
        cg_pct_raw = cg_map.get(tag)
        rw_u, rw_w = rw_map.get(tag, (0, 0))

        cat_rel = compute_category_reliability(
            cw_attacks_used=cw_u,
            cw_attacks_possible=cw_p,
            cwl_attacks_done=cwl_d,
            cwl_rounds_deployed=cwl_c,
            cg_pct=cg_pct_raw,
            rw_attacks_used=rw_u,
            rw_weekends_count=rw_w,
        )
        overall_rel = compute_overall_reliability(
            cat_rel["cw_pct"],
            cat_rel["cwl_pct"],
            cat_rel["cg_pct"],
            cat_rel["rw_pct"],
        )
        result[tag] = {**cat_rel, **overall_rel}
    return result


@app.get("/players")
@app.head("/players")
def page_players(request: Request, status: str = "active", clan: Optional[str] = None):
    """2. Seznam hráčů s přepínačem Aktivní / Archivovaní / Všichni a filtrem klanu."""
    normalized_clan = normalize_tag(clan) if clan else None

    with get_db() as conn:
        clans = get_all_clans(conn)

        query = """
            SELECT 
                p.*,
                c.name AS clan_name
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            WHERE 1=1
        """
        params = []

        if status == "active":
            query += " AND p.is_active = 1"
        elif status == "archived":
            query += " AND p.is_active = 0"
        # 'all' neomezuje is_active

        if normalized_clan:
            query += " AND p.current_clan_tag = ?"
            params.append(normalized_clan)

        query += " ORDER BY p.is_active DESC, p.name COLLATE NOCASE ASC"

        raw_players = conn.execute(query, params).fetchall()
        rel_map = compute_players_reliability_map(conn)
        default_rel = {
            "cw_pct": None,
            "cwl_pct": None,
            "cg_pct": None,
            "rw_pct": None,
            "reliability_score": None,
            "reliability_label": "-",
            "reliability_tier": "none",
            "reliability_categories_active": 0,
            "reliability_categories_total": len(RELIABILITY_WEIGHTS),
        }
        players = [
            {**dict(p), **rel_map.get(p["tag"], default_rel)}
            for p in raw_players
        ]

    return render(request, "players.html", {
        "players": players,
        "clans": clans,
        "current_status": status,
        "current_clan": normalized_clan,
        "total_count": len(players),
    })


@app.get("/api/players/search")
def api_players_search(q: str = ""):
    """Rychlé JSON vyhledávání hráčů pro příkazovou řádku v hlavičce."""
    raw_q = (q or "").strip()
    lower_q = raw_q.lower()
    if lower_q.startswith("bilance "):
        mode = "bilance"
        term = raw_q[8:].strip()
    elif lower_q.startswith("absence "):
        mode = "historie"
        term = raw_q[8:].strip()
    elif lower_q.startswith("historie "):
        mode = "historie"
        term = raw_q[9:].strip()
    else:
        mode = "profile"
        term = raw_q

    if len(term) < 1:
        return {"results": [], "mode": mode, "query": term}

    clean_term = term.lstrip("#")
    like_name = f"%{term}%"
    like_tag = f"%{clean_term}%"
    prefix_name = f"{term}%"
    prefix_tag = f"{clean_term}%"

    with get_db() as conn:
        rows = conn.execute(
            f"""
            SELECT p.tag, p.name, p.current_clan_tag, c.name AS clan_name,
                   p.is_active, p.role, p.town_hall
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            WHERE p.name LIKE ? COLLATE NOCASE
               OR replace(p.tag, '#', '') LIKE ? COLLATE NOCASE
            ORDER BY
                CASE
                    WHEN p.name LIKE ? COLLATE NOCASE OR replace(p.tag, '#', '') LIKE ? COLLATE NOCASE THEN 0
                    ELSE 1
                END,
                p.is_active DESC,
                {_player_clan_rank_sql("p.current_clan_tag")},
                p.name COLLATE NOCASE ASC
            LIMIT 15
            """,
            (like_name, like_tag, prefix_name, prefix_tag),
        ).fetchall()

    return {
        "mode": mode,
        "query": term,
        "results": [
            {
                "tag": r["tag"],
                "clean_tag": clean_tag(r["tag"]),
                "name": r["name"],
                "clan_tag": r["current_clan_tag"],
                "clan_name": r["clan_name"],
                "is_active": bool(r["is_active"]),
                "role": format_coc_role(r["role"]),
                "town_hall": r["town_hall"],
            }
            for r in rows
        ],
    }


@app.get("/api/players/{tag}/attack-history")
def api_player_attack_history(
    tag: str,
    scope: str = "all",
    period: Optional[str] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    clan: Optional[str] = None,
):
    """JSON endpoint pro rozbalovací historii útoků hráče z ukončených CW a CWL kol."""
    normalized_tag = normalize_tag(tag)
    normalized_clan = normalize_tag(clan) if clan else None
    _, _, _, start_compact, end_compact = resolve_period_range(
        period, from_date, to_date, default_period="all"
    )
    with get_db() as conn:
        items = get_player_attack_history(
            conn,
            normalized_tag,
            event_scope=scope,
            start_compact=start_compact,
            end_compact=end_compact,
            clan_tag=normalized_clan,
        )
    return {
        "player_tag": normalized_tag,
        "scope": scope,
        "items": items,
    }


@app.get("/api/cw/{war_id}/attack-summary")
def api_cw_attack_summary(war_id: int):
    """JSON souhrn odehraných a zapomenutých útoků pro ukončenou Clan War."""
    with get_db() as conn:
        war = conn.execute(
            """
            SELECT ce.id, ce.state, ce.opponent_name, ce.start_time, ce.end_time, ce.created_at,
                   c.name AS clan_name
            FROM cw_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE ce.id = ?
            """,
            (war_id,),
        ).fetchone()
        if not war:
            raise HTTPException(status_code=404, detail="Válka nenalezena.")
        if war["state"] != "warEnded":
            return {"war_id": war_id, "ended": False, "items": []}

        rows = conn.execute(
            """
            SELECT
                cp.player_tag,
                p.name AS player_name,
                cp.is_mandatory,
                cp.attacks_used,
                cp.war_preference,
                cp.pref_verified,
                ma.is_excused,
                ma.excuse_reason
            FROM cw_participants cp
            JOIN players p ON cp.player_tag = p.tag
            LEFT JOIN missed_attacks ma ON ma.event_type = 'CW' AND ma.event_id = cp.cw_event_id AND ma.player_tag = cp.player_tag
            WHERE cp.cw_event_id = ? AND cp.deployed = 1
            ORDER BY (CASE WHEN cp.is_mandatory = 1 AND cp.attacks_used < 2 THEN 0 ELSE 1 END) ASC,
                     cp.is_mandatory DESC, cp.attacks_used DESC, p.name COLLATE NOCASE ASC
            """,
            (war_id,),
        ).fetchall()

        items = []
        for r in rows:
            used = int(r["attacks_used"] or 0)
            is_mand = bool(r["is_mandatory"])
            missed = max(0, 2 - used) if is_mand else 0
            items.append({
                "player_tag": r["player_tag"],
                "clean_tag": clean_tag(r["player_tag"]),
                "player_name": r["player_name"],
                "attacks_used": used,
                "attacks_required": 2 if is_mand else 0,
                "attacks_missed": missed,
                "is_mandatory": is_mand,
                "is_voluntary": not is_mand,
                "war_preference": r["war_preference"],
                "is_excused": bool(r["is_excused"]) if r["is_excused"] is not None else False,
                "excuse_reason": r["excuse_reason"],
            })

        return {
            "war_id": war_id,
            "ended": True,
            "date_display": format_date_cz(war["end_time"] or war["start_time"] or war["created_at"], with_time=False),
            "clan_name": war["clan_name"],
            "opponent_name": war["opponent_name"] or "Neznámý soupeř",
            "items": items,
        }


@app.get("/clans/{tag}")
@app.head("/clans/{tag}")
def page_clan_detail(
    request: Request,
    tag: str,
    period: Optional[str] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    archived: int = 0,
):
    """Detail klanu s přehledem a tabulkou bilance členů."""
    normalized_tag = normalize_tag(tag)
    effective_period, date_from, date_to, start_compact, end_compact = resolve_period_range(
        period, from_date, to_date, default_period="6m"
    )
    include_archived = bool(archived)

    with get_db() as conn:
        clans = get_all_clans(conn)
        clan = conn.execute("SELECT * FROM clans WHERE tag = ?", (normalized_tag,)).fetchone()
        if not clan:
            raise HTTPException(status_code=404, detail=f"Klan s tagem {normalized_tag} nebyl nalezen.")

        active_members = conn.execute(
            "SELECT COUNT(*) FROM players WHERE current_clan_tag = ? AND is_active = 1",
            (normalized_tag,),
        ).fetchone()[0]

        members_balance, clan_summary = compute_clan_balance(
            conn, normalized_tag, start_compact, end_compact, include_archived=include_archived
        )

    return render(request, "clan_detail.html", {
        "clan": clan,
        "clans": clans,
        "badge_url": get_clan_badge_url(clan["tag"]),
        "active_members": active_members,
        "members_balance": members_balance,
        "clan_summary": clan_summary,
        "current_period": effective_period,
        "date_from": date_from,
        "date_to": date_to,
        "include_archived": include_archived,
    })


@app.get("/clans/{tag}/export.csv")
def export_clan_balance_csv(
    tag: str,
    period: Optional[str] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    archived: int = 0,
):
    """Export bilance členů klanu do UTF-8 CSV se středníkem pro Excel."""
    normalized_tag = normalize_tag(tag)
    effective_period, _, _, start_compact, end_compact = resolve_period_range(
        period, from_date, to_date, default_period="6m"
    )
    include_archived = bool(archived)

    with get_db() as conn:
        clan = conn.execute("SELECT * FROM clans WHERE tag = ?", (normalized_tag,)).fetchone()
        if not clan:
            raise HTTPException(status_code=404, detail=f"Klan s tagem {normalized_tag} nebyl nalezen.")

        members_balance, _ = compute_clan_balance(
            conn, normalized_tag, start_compact, end_compact, include_archived=include_archived
        )

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow([
        "Jméno",
        "Tag",
        "Status",
        "Role",
        "Town Hall",
        "CW Útoky",
        "CW %",
        "CWL Útoky",
        "CWL %",
        "Neomluveno",
        "Omluveno",
        "Clan Games Body",
        "Raid Weekend Gold",
        "RW Útoky",
        "Spolehlivost",
    ])

    for m in members_balance:
        cw_pct_str = f"{m['cw_pct']:.1f} %" if m["cw_pct"] is not None else "-"
        cwl_pct_str = f"{m['cwl_pct']:.1f} %" if m["cwl_pct"] is not None else "-"
        rel_str = (
            f"{m['reliability_label']} ({m['reliability_score']:.1f} %, {m['reliability_categories_active']}/{m['reliability_categories_total']})"
            if m["reliability_score"] is not None
            else "-"
        )
        writer.writerow([
            m["name"],
            m["tag"],
            "Momentální" if m["is_active"] else "Bývalý",
            m["role_label"],
            m["town_hall"] if m["town_hall"] is not None else "-",
            f"{m['cw_attacks_used']}/{m['cw_attacks_possible']}",
            cw_pct_str,
            f"{m['cwl_attacks_done']}/{m['cwl_rounds_deployed']}",
            cwl_pct_str,
            m["unexcused_attacks"],
            m["excused_attacks"],
            m["cg_points_total"],
            m["rw_capital_gold"],
            f"{m['rw_attacks_used']}/{m['rw_attack_limit']}",
            rel_str,
        ])

    filename = f"bilance_{clean_tag(clan['tag'])}_{effective_period}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/players/{tag}")
def page_player_detail(
    request: Request,
    tag: str,
    period: Optional[str] = None,
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    tab: str = "cw",
):
    """3. Profil hráče se souhrnnými kartami, bilancí období, historií a záložkami CW, CWL, CG, RW."""
    normalized_tag = normalize_tag(tag)
    effective_period, date_from, date_to, compact_from, compact_to = resolve_period_range(
        period, from_date, to_date, default_period="6m"
    )

    with get_db() as conn:
        player = conn.execute("""
            SELECT 
                p.*,
                c.name AS clan_name
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            WHERE p.tag = ?
        """, (normalized_tag,)).fetchone()

        if not player:
            raise HTTPException(status_code=404, detail=f"Hráč s tagem {normalized_tag} nebyl nalezen.")

        # Poznámky vedení
        notes = conn.execute("""
            SELECT * FROM player_notes 
            WHERE player_tag = ? 
            ORDER BY created_at DESC
        """, (normalized_tag,)).fetchall()

        # --- CW Války hráče ---
        cw_query = """
            SELECT 
                cp.*,
                ce.id AS event_id,
                ce.clan_tag,
                c.name AS clan_name,
                ce.opponent_name,
                ce.opponent_tag,
                ce.state AS war_state,
                ce.team_size,
                ce.start_time,
                ce.end_time,
                ce.preparation_start,
                ce.pref_locked
            FROM cw_participants cp
            JOIN cw_events ce ON cp.cw_event_id = ce.id
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE cp.player_tag = ?
        """
        cw_params = [normalized_tag]

        if compact_from:
            cw_query += " AND COALESCE(substr(replace(ce.start_time, '-', ''), 1, 8), substr(replace(ce.preparation_start, '-', ''), 1, 8), substr(replace(ce.created_at, '-', ''), 1, 8)) >= ?"
            cw_params.append(compact_from)
        if compact_to:
            cw_query += " AND COALESCE(substr(replace(ce.start_time, '-', ''), 1, 8), substr(replace(ce.preparation_start, '-', ''), 1, 8), substr(replace(ce.created_at, '-', ''), 1, 8)) <= ?"
            cw_params.append(compact_to)

        cw_query += " ORDER BY COALESCE(ce.start_time, ce.created_at) DESC"
        cw_history = conn.execute(cw_query, cw_params).fetchall()

        ended_cw = [r for r in cw_history if r["war_state"] == "warEnded"]
        cw_mand_attacks_used = sum(r["attacks_used"] for r in ended_cw if r["is_mandatory"] == 1)
        cw_mand_attacks_possible = sum(2 for r in ended_cw if r["is_mandatory"] == 1)
        cw_mand_wars_count = sum(1 for r in ended_cw if r["is_mandatory"] == 1)
        cw_pct = (cw_mand_attacks_used / cw_mand_attacks_possible * 100) if cw_mand_attacks_possible > 0 else None

        cw_vol_wars = [r for r in ended_cw if r["deployed"] == 1 and r["is_mandatory"] == 0]
        cw_vol_attacks_used = sum(r["attacks_used"] for r in cw_vol_wars)
        cw_vol_wars_count = len(cw_vol_wars)

        # --- CWL Války hráče ---
        cwl_query = """
            SELECT 
                cp.*,
                cb.id AS battle_id,
                cb.round_number,
                cb.state AS battle_state,
                cb.opponent_name,
                cb.opponent_tag,
                cb.start_time,
                cb.end_time,
                ce.id AS event_id,
                ce.season,
                ce.clan_tag,
                c.name AS clan_name
            FROM cwl_participants cp
            JOIN cwl_battles cb ON cp.battle_id = cb.id
            JOIN cwl_events ce ON cb.cwl_event_id = ce.id
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE cp.player_tag = ?
        """
        cwl_params = [normalized_tag]

        if compact_from:
            cwl_query += " AND COALESCE(substr(replace(cb.start_time, '-', ''), 1, 8), replace(ce.season, '-', '') || '01') >= ?"
            cwl_params.append(compact_from)
        if compact_to:
            cwl_query += " AND COALESCE(substr(replace(cb.start_time, '-', ''), 1, 8), replace(ce.season, '-', '') || '31') <= ?"
            cwl_params.append(compact_to)

        cwl_query += " ORDER BY ce.season DESC, cb.round_number DESC"
        cwl_history = conn.execute(cwl_query, cwl_params).fetchall()

        ended_cwl = [r for r in cwl_history if r["battle_state"] == "warEnded"]
        cwl_deployed_count = sum(1 for r in ended_cwl if r["deployed"] == 1)
        cwl_attacks_done = sum(1 for r in ended_cwl if r["deployed"] == 1 and r["attack_done"] == 1)
        cwl_pct = (cwl_attacks_done / cwl_deployed_count * 100) if cwl_deployed_count > 0 else None

        # --- Clan Games hráče ---
        cg_query = """
            SELECT 
                cr.*,
                ce.id AS event_id,
                ce.season,
                ce.clan_tag,
                ce.target_points,
                c.name AS clan_name
            FROM cg_results cr
            JOIN cg_events ce ON cr.cg_event_id = ce.id
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE cr.player_tag = ?
        """
        cg_params = [normalized_tag]

        if compact_from:
            cg_query += " AND substr(replace(ce.season, '-', ''), 1, 6) >= substr(?, 1, 6)"
            cg_params.append(compact_from)
        if compact_to:
            cg_query += " AND substr(replace(ce.season, '-', ''), 1, 6) <= substr(?, 1, 6)"
            cg_params.append(compact_to)

        cg_query += " ORDER BY ce.season DESC"
        cg_history = conn.execute(cg_query, cg_params).fetchall()

        ended_cg = [r for r in cg_history if is_cg_season_ended(r["season"])]
        cg_points_total = sum(r["points"] for r in ended_cg)
        cg_seasons_count = len(ended_cg)

        # --- Raid Weekendy hráče ---
        rw_query = """
            SELECT 
                rr.*,
                re.id AS event_id,
                re.start_time,
                re.end_time,
                re.state AS event_state,
                re.capital_total_loot,
                re.clan_tag,
                c.name AS clan_name
            FROM rw_results rr
            JOIN rw_events re ON rr.rw_event_id = re.id
            LEFT JOIN clans c ON re.clan_tag = c.tag
            WHERE rr.player_tag = ?
        """
        rw_params = [normalized_tag]

        if compact_from:
            rw_query += " AND substr(replace(re.start_time, '-', ''), 1, 8) >= ?"
            rw_params.append(compact_from)
        if compact_to:
            rw_query += " AND substr(replace(re.start_time, '-', ''), 1, 8) <= ?"
            rw_params.append(compact_to)

        rw_query += " ORDER BY re.start_time DESC"
        rw_history = conn.execute(rw_query, rw_params).fetchall()

        ended_rw = [r for r in rw_history if r["event_state"] == "ended"]
        rw_capital_gold_total = sum(r["capital_gold"] for r in ended_rw)
        rw_attacks_used_total = sum(r["attacks_used"] for r in ended_rw)
        rw_attack_limit_total = sum(r["attack_limit"] for r in ended_rw)
        rw_weekends_count = len(ended_rw)
        rw_pct = (rw_attacks_used_total / rw_attack_limit_total * 100) if rw_attack_limit_total > 0 else None
        rw_avg_gold = round(rw_capital_gold_total / rw_weekends_count) if rw_weekends_count > 0 else 0
        rw_avg_per_attack = round(rw_capital_gold_total / rw_attacks_used_total) if rw_attacks_used_total > 0 else 0

        # --- Celková bilance období & Discord souhrn ---
        balance = compute_player_balance(conn, normalized_tag, compact_from, compact_to)
        rw_attack_limit_total = balance["rw_attack_limit"]
        rw_pct = balance["rw_pct"]
        cw_attack_history = get_player_attack_history(
            conn, normalized_tag, event_scope="cw", start_compact=compact_from, end_compact=compact_to
        )
        cwl_attack_history = get_player_attack_history(
            conn, normalized_tag, event_scope="cwl", start_compact=compact_from, end_compact=compact_to
        )
        discord_summary = build_player_discord_summary(
            player, balance, _period_label_cz(effective_period, date_from, date_to)
        )

        # --- Časová osa aktivity & absencí hráče (kompletní pro klientské filtry a stránkování po 50) ---
        mem_rows = conn.execute(
            """
            SELECT me.*, c.name AS clan_name
            FROM membership_events me
            LEFT JOIN clans c ON me.clan_tag = c.tag
            WHERE me.player_tag = ?
            """,
            (normalized_tag,),
        ).fetchall()

        ma_rows = conn.execute(
            """
            SELECT ma.*, c.name AS clan_name
            FROM missed_attacks ma
            LEFT JOIN clans c ON ma.clan_tag = c.tag
            WHERE ma.player_tag = ?
            """,
            (normalized_tag,),
        ).fetchall()

        timeline_events = []
        for me in mem_rows:
            ev_type = me["event_type"]
            category = "role_change" if ev_type == "role_change" else "join_leave"
            timeline_events.append({
                "category": category,
                "type": ev_type,
                "created_at": me["created_at"],
                "clan_name": me["clan_name"],
                "clan_tag": me["clan_tag"],
                "old_value": format_membership_detail(me["old_value"]),
                "new_value": format_membership_detail(me["new_value"]),
            })

        for ma in ma_rows:
            timeline_events.append({
                "category": "missed_attack",
                "type": "missed_attack",
                "created_at": ma["war_end_time"],
                "clan_name": ma["clan_name"],
                "clan_tag": ma["clan_tag"],
                "old_value": None,
                "new_value": None,
                "event_type": ma["event_type"],
                "cwl_round": ma["cwl_round"],
                "opponent_name": ma["opponent_name"],
                "attacks_missed": ma["attacks_missed"],
                "attacks_required": ma["attacks_required"],
                "is_excused": ma["is_excused"],
                "excuse_reason": ma["excuse_reason"],
                "excused_by": ma["excused_by"],
            })

        timeline_events.sort(key=lambda ev: _compact_ts_key(ev.get("created_at")), reverse=True)
        timeline_counts = {
            "all": len(timeline_events),
            "join_leave": sum(1 for ev in timeline_events if ev["category"] == "join_leave"),
            "missed_attack": sum(1 for ev in timeline_events if ev["category"] == "missed_attack"),
            "role_change": sum(1 for ev in timeline_events if ev["category"] == "role_change"),
        }

    return render(request, "player_detail.html", {
        "player": player,
        "notes": notes,
        "current_period": effective_period,
        "date_from": date_from,
        "date_to": date_to,
        "active_tab": tab,
        "balance": balance,
        "discord_summary": discord_summary,
        "timeline_events": timeline_events,
        "timeline_counts": timeline_counts,
        "cw_attack_history": cw_attack_history,
        "cwl_attack_history": cwl_attack_history,
        # CW souhrn & tabulka
        "cw_history": cw_history,
        "cw_mand_attacks_used": cw_mand_attacks_used,
        "cw_mand_attacks_possible": cw_mand_attacks_possible,
        "cw_mand_wars_count": cw_mand_wars_count,
        "cw_pct": cw_pct,
        "cw_vol_wars_count": cw_vol_wars_count,
        "cw_vol_attacks_used": cw_vol_attacks_used,
        # CWL souhrn & tabulka
        "cwl_history": cwl_history,
        "cwl_deployed_count": cwl_deployed_count,
        "cwl_attacks_done": cwl_attacks_done,
        "cwl_pct": cwl_pct,
        # CG souhrn & tabulka
        "cg_history": cg_history,
        "cg_points_total": cg_points_total,
        "cg_seasons_count": cg_seasons_count,
        # RW souhrn & tabulka
        "rw_history": rw_history,
        "rw_capital_gold_total": rw_capital_gold_total,
        "rw_attacks_used_total": rw_attacks_used_total,
        "rw_attack_limit_total": rw_attack_limit_total,
        "rw_weekends_count": rw_weekends_count,
        "rw_pct": rw_pct,
        "rw_avg_gold": rw_avg_gold,
        "rw_avg_per_attack": rw_avg_per_attack,
    })


@app.get("/cw")
@app.head("/cw")
def page_cw_list(request: Request, clan: Optional[str] = None, state: Optional[str] = None):
    """4. Seznam válek (CW) s filtrem klanu a stavu války."""
    normalized_clan = normalize_tag(clan) if clan else None

    with get_db() as conn:
        clans = get_all_clans(conn)

        query = """
            SELECT 
                ce.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cw_participants WHERE cw_event_id = ce.id AND deployed = 1) AS deployed_count,
                (SELECT SUM(attacks_used) FROM cw_participants WHERE cw_event_id = ce.id AND is_mandatory = 1) AS mand_attacks_used,
                (SELECT SUM(2) FROM cw_participants WHERE cw_event_id = ce.id AND is_mandatory = 1) AS mand_attacks_possible,
                (SELECT SUM(attacks_used) FROM cw_participants WHERE cw_event_id = ce.id AND deployed = 1 AND is_mandatory = 0) AS vol_attacks_used
            FROM cw_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE 1=1
        """
        params = []

        if normalized_clan:
            query += " AND ce.clan_tag = ?"
            params.append(normalized_clan)

        if state:
            query += " AND ce.state = ?"
            params.append(state)

        query += f" ORDER BY COALESCE(ce.start_time, ce.created_at) DESC, {clan_order_sql('c')}"
        wars = conn.execute(query, params).fetchall()

        blbouni_cw_count = conn.execute(
            "SELECT COUNT(*) FROM cw_events WHERE clan_tag = '#208JPY02U'"
        ).fetchone()[0]

    return render(request, "cw_list.html", {
        "wars": wars,
        "clans": clans,
        "current_clan": normalized_clan,
        "current_state": state or "",
        "blbouni_cw_count": blbouni_cw_count,
    })


@app.get("/cw/{war_id}")
def page_cw_detail(request: Request, war_id: int):
    """4. Detail války (CW) a detail sestavy účastníků."""
    with get_db() as conn:
        war = conn.execute("""
            SELECT 
                ce.*,
                c.name AS clan_name
            FROM cw_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE ce.id = ?
        """, (war_id,)).fetchone()

        if not war:
            raise HTTPException(status_code=404, detail=f"Clan War s ID {war_id} nebyl nalezen.")

        participants = conn.execute("""
            SELECT 
                cp.*,
                p.name AS player_name,
                p.is_active,
                p.current_clan_tag,
                c.name AS player_clan_name
            FROM cw_participants cp
            JOIN players p ON cp.player_tag = p.tag
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            WHERE cp.cw_event_id = ?
            ORDER BY cp.deployed DESC, cp.is_mandatory DESC, p.name COLLATE NOCASE ASC
        """, (war_id,)).fetchall()

        # Statistiky sestavy
        is_ongoing = (war["state"] != "warEnded")
        deployed_count = sum(1 for p in participants if p["deployed"] == 1)
        mand_possible = sum(2 for p in participants if p["is_mandatory"] == 1)
        mand_used = sum(p["attacks_used"] for p in participants if p["is_mandatory"] == 1)
        mand_pct = (mand_used / mand_possible * 100) if (mand_possible > 0 and not is_ongoing) else None
        vol_attacks = sum(p["attacks_used"] for p in participants if p["deployed"] == 1 and p["is_mandatory"] == 0)
        missing_mand_attacks = sum((2 - p["attacks_used"]) for p in participants if p["is_mandatory"] == 1)

    return render(request, "cw_detail.html", {
        "war": war,
        "is_ongoing": is_ongoing,
        "participants": participants,
        "deployed_count": deployed_count,
        "mand_possible": mand_possible,
        "mand_used": mand_used,
        "mand_pct": mand_pct,
        "vol_attacks": vol_attacks,
        "missing_mand_attacks": missing_mand_attacks,
    })


@app.get("/cwl")
@app.head("/cwl")
def page_cwl_list(request: Request, clan: Optional[str] = None):
    """5. Seznam CWL sezón."""
    normalized_clan = normalize_tag(clan) if clan else None

    with get_db() as conn:
        clans = get_all_clans(conn)

        query = """
            SELECT 
                ce.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cwl_battles WHERE cwl_event_id = ce.id) AS battles_count
            FROM cwl_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE 1=1
        """
        params = []
        if normalized_clan:
            query += " AND ce.clan_tag = ?"
            params.append(normalized_clan)

        query += f" ORDER BY ce.season DESC, {clan_order_sql('c')}, ce.created_at DESC"
        seasons = conn.execute(query, params).fetchall()

    return render(request, "cwl_list.html", {
        "seasons": seasons,
        "clans": clans,
        "current_clan": normalized_clan,
    })


@app.get("/cwl/{cwl_id}")
def page_cwl_detail(request: Request, cwl_id: int):
    """5. Detail CWL sezóny a kol."""
    with get_db() as conn:
        event = conn.execute("""
            SELECT 
                ce.*,
                c.name AS clan_name
            FROM cwl_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE ce.id = ?
        """, (cwl_id,)).fetchone()

        if not event:
            raise HTTPException(status_code=404, detail=f"War League (CWL) s ID {cwl_id} nebyla nalezena.")

        battles = conn.execute("""
            SELECT * FROM cwl_battles 
            WHERE cwl_event_id = ?
            ORDER BY round_number ASC
        """, (cwl_id,)).fetchall()

        # Účastníci pro všechna kola
        participants = conn.execute("""
            SELECT 
                cp.*,
                cb.round_number,
                cb.opponent_name,
                cb.state AS battle_state,
                cb.end_time AS battle_end_time,
                p.name AS player_name
            FROM cwl_participants cp
            JOIN cwl_battles cb ON cp.battle_id = cb.id
            JOIN players p ON cp.player_tag = p.tag
            WHERE cb.cwl_event_id = ?
            ORDER BY cb.round_number ASC, cp.deployed DESC, p.name COLLATE NOCASE ASC
        """, (cwl_id,)).fetchall()

    return render(request, "cwl_detail.html", {
        "event": event,
        "battles": battles,
        "participants": participants,
    })


@app.get("/cg")
@app.head("/cg")
def page_cg_list(request: Request, clan: Optional[str] = None):
    """6. Seznam Clan Games sezón."""
    normalized_clan = normalize_tag(clan) if clan else None

    with get_db() as conn:
        clans = get_all_clans(conn)

        query = """
            SELECT 
                cg.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cg_results WHERE cg_event_id = cg.id) AS players_count
            FROM cg_events cg
            LEFT JOIN clans c ON cg.clan_tag = c.tag
            WHERE 1=1
        """
        params = []
        if normalized_clan:
            query += " AND cg.clan_tag = ?"
            params.append(normalized_clan)

        query += f" ORDER BY cg.season DESC, {clan_order_sql('c')}, cg.created_at DESC"
        events = conn.execute(query, params).fetchall()

    return render(request, "cg_list.html", {
        "events": events,
        "clans": clans,
        "current_clan": normalized_clan,
    })


@app.get("/cg/{cg_id}")
def page_cg_detail(request: Request, cg_id: int):
    """6. Detail Clan Games sezóny s žebříčkem hráčů."""
    with get_db() as conn:
        event = conn.execute("""
            SELECT 
                cg.*,
                c.name AS clan_name
            FROM cg_events cg
            LEFT JOIN clans c ON cg.clan_tag = c.tag
            WHERE cg.id = ?
        """, (cg_id,)).fetchone()

        if not event:
            raise HTTPException(status_code=404, detail=f"Clan Games s ID {cg_id} nebyly nalezeny.")

        results = conn.execute("""
            SELECT 
                cr.*,
                p.name AS player_name,
                p.current_clan_tag
            FROM cg_results cr
            JOIN players p ON cr.player_tag = p.tag
            WHERE cr.cg_event_id = ?
            ORDER BY cr.points DESC, p.name COLLATE NOCASE ASC
        """, (cg_id,)).fetchall()

        pct = (event["clan_total_points"] / event["target_points"] * 100) if event["target_points"] else 0
        is_ongoing = not is_cg_season_ended(event["season"])
        individual_cap = 10000 if any((r["points"] or 0) > 4000 for r in results) else 4000

    return render(request, "cg_detail.html", {
        "event": event,
        "is_ongoing": is_ongoing,
        "results": results,
        "completion_pct": pct,
        "individual_cap": individual_cap,
    })


@app.get("/rw")
@app.head("/rw")
def page_rw_list(request: Request, clan: Optional[str] = None):
    """7. Seznam Raid Weekendů."""
    normalized_clan = normalize_tag(clan) if clan else None

    with get_db() as conn:
        clans = get_all_clans(conn)

        query = """
            SELECT 
                re.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM rw_results WHERE rw_event_id = re.id) AS participants_count,
                (SELECT SUM(attacks_used) FROM rw_results WHERE rw_event_id = re.id) AS total_attacks_used
            FROM rw_events re
            LEFT JOIN clans c ON re.clan_tag = c.tag
            WHERE 1=1
        """
        params = []
        if normalized_clan:
            query += " AND re.clan_tag = ?"
            params.append(normalized_clan)

        query += f" ORDER BY re.start_time DESC, {clan_order_sql('c')}"
        weekends = conn.execute(query, params).fetchall()

    return render(request, "rw_list.html", {
        "weekends": weekends,
        "clans": clans,
        "current_clan": normalized_clan,
    })


@app.get("/rw/{rw_id}")
def page_rw_detail(request: Request, rw_id: int):
    """7. Detail Raid Weekendu s žebříčkem hráčů."""
    with get_db() as conn:
        weekend = conn.execute("""
            SELECT 
                re.*,
                c.name AS clan_name
            FROM rw_events re
            LEFT JOIN clans c ON re.clan_tag = c.tag
            WHERE re.id = ?
        """, (rw_id,)).fetchone()

        if not weekend:
            raise HTTPException(status_code=404, detail=f"Raid Weekend s ID {rw_id} nebyl nalezen.")

        raw_results = conn.execute("""
            SELECT 
                rr.*,
                p.name AS player_name,
                p.current_clan_tag
            FROM rw_results rr
            JOIN players p ON rr.player_tag = p.tag
            WHERE rr.rw_event_id = ?
            ORDER BY rr.capital_gold DESC, rr.attacks_used DESC, p.name COLLATE NOCASE ASC
        """, (rw_id,)).fetchall()

        clan_members = conn.execute("""
            SELECT tag, name
            FROM players
            WHERE current_clan_tag = ? AND is_active = 1
            ORDER BY name COLLATE NOCASE ASC
        """, (weekend["clan_tag"],)).fetchall()

        results = [dict(r) for r in raw_results]
        if results:
            seen_tags = {r["player_tag"] for r in results}
            for m in clan_members:
                if m["tag"] not in seen_tags:
                    results.append({
                        "id": None,
                        "rw_event_id": rw_id,
                        "player_tag": m["tag"],
                        "player_name": m["name"],
                        "current_clan_tag": weekend["clan_tag"],
                        "attacks_used": 0,
                        "attack_limit": 6,
                        "capital_gold": 0,
                        "manual_override": 0,
                        "note": None,
                    })

        participants_count = sum(1 for r in results if (r["attacks_used"] or 0) > 0 or (r["capital_gold"] or 0) > 0)
        total_gold = sum(r["capital_gold"] for r in results)
        total_attacks = sum(r["attacks_used"] for r in results)
        expected_members = (
            weekend["expected_members_count"]
            if ("expected_members_count" in weekend.keys() and weekend["expected_members_count"])
            else len(clan_members)
        )
        total_attack_limit = (expected_members * 6) if expected_members else sum(r["attack_limit"] for r in results)
        avg_gold_per_attack = round(total_gold / total_attacks) if total_attacks > 0 else 0

        is_ongoing = (weekend["state"] != "ended")

    return render(request, "rw_detail.html", {
        "weekend": weekend,
        "is_ongoing": is_ongoing,
        "results": results,
        "participants_count": participants_count,
        "clan_members_count": len(clan_members),
        "total_gold": total_gold,
        "total_attacks": total_attacks,
        "total_attack_limit": total_attack_limit,
        "avg_gold_per_attack": avg_gold_per_attack,
    })


@app.get("/stats")
@app.head("/stats")
def page_stats(
    request: Request,
    clan: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
):
    """8. Srovnávací statistiky všech aktivních hráčů s filtrem klanu a období."""
    # Podpora pro query parametry 'from' a 'to'
    if not from_date and "from" in request.query_params:
        from_date = request.query_params.get("from")
    if not to_date and "to" in request.query_params:
        to_date = request.query_params.get("to")

    normalized_clan = normalize_tag(clan) if clan else None
    compact_from = to_compact_date(from_date)
    compact_to = to_compact_date(to_date)

    with get_db() as conn:
        clans = get_all_clans(conn)

        # CTE dotaz pro výkonné a přesné spojení metrik bez kartézského součinu - výhradně z již ukončených eventů
        active_cg = get_active_cg_season()

        cw_date_clauses = ["ce.state = 'warEnded'"]
        cw_params = []
        if compact_from:
            cw_date_clauses.append("COALESCE(substr(ce.start_time, 1, 8), substr(ce.preparation_start, 1, 8), replace(substr(ce.created_at, 1, 10), '-', '')) >= ?")
            cw_params.append(compact_from)
        if compact_to:
            cw_date_clauses.append("COALESCE(substr(ce.start_time, 1, 8), substr(ce.preparation_start, 1, 8), replace(substr(ce.created_at, 1, 10), '-', '')) <= ?")
            cw_params.append(compact_to)
        cw_where = ("WHERE " + " AND ".join(cw_date_clauses)) if cw_date_clauses else ""

        cwl_date_clauses = ["cb.state = 'warEnded'"]
        cwl_params = []
        if compact_from:
            cwl_date_clauses.append("COALESCE(substr(cb.start_time, 1, 8), replace(ce.season, '-', '') || '01') >= ?")
            cwl_params.append(compact_from)
        if compact_to:
            cwl_date_clauses.append("COALESCE(substr(cb.start_time, 1, 8), replace(ce.season, '-', '') || '31') <= ?")
            cwl_params.append(compact_to)
        cwl_where = ("WHERE " + " AND ".join(cwl_date_clauses)) if cwl_date_clauses else ""

        cg_date_clauses = []
        cg_params = []
        if active_cg:
            cg_date_clauses.append("ce.season != ?")
            cg_params.append(active_cg)
        if compact_from:
            cg_date_clauses.append("(replace(ce.season, '-', '') || '01') >= ?")
            cg_params.append(compact_from)
        if compact_to:
            cg_date_clauses.append("(replace(ce.season, '-', '') || '31') <= ?")
            cg_params.append(compact_to)
        cg_where = ("WHERE " + " AND ".join(cg_date_clauses)) if cg_date_clauses else ""

        rw_date_clauses = ["re.state = 'ended'"]
        rw_params = []
        if compact_from:
            rw_date_clauses.append("substr(re.start_time, 1, 8) >= ?")
            rw_params.append(compact_from)
        if compact_to:
            rw_date_clauses.append("substr(re.start_time, 1, 8) <= ?")
            rw_params.append(compact_to)
        rw_where = ("WHERE " + " AND ".join(rw_date_clauses)) if rw_date_clauses else ""

        query = f"""
            WITH cw_stats AS (
                SELECT 
                    cp.player_tag,
                    SUM(CASE WHEN cp.is_mandatory = 1 THEN cp.attacks_used ELSE 0 END) AS cw_mand_used,
                    SUM(CASE WHEN cp.is_mandatory = 1 THEN 2 ELSE 0 END) AS cw_mand_possible,
                    SUM(CASE WHEN cp.deployed = 1 AND cp.is_mandatory = 0 THEN cp.attacks_used ELSE 0 END) AS cw_vol_used
                FROM cw_participants cp
                JOIN cw_events ce ON cp.cw_event_id = ce.id
                {cw_where}
                GROUP BY cp.player_tag
            ),
            cwl_stats AS (
                SELECT 
                    cp.player_tag,
                    SUM(CASE WHEN cp.deployed = 1 THEN cp.attack_done ELSE 0 END) AS cwl_attacks_done,
                    SUM(CASE WHEN cp.deployed = 1 THEN 1 ELSE 0 END) AS cwl_deployed_count
                FROM cwl_participants cp
                JOIN cwl_battles cb ON cp.battle_id = cb.id
                JOIN cwl_events ce ON cb.cwl_event_id = ce.id
                {cwl_where}
                GROUP BY cp.player_tag
            ),
            cg_stats AS (
                SELECT 
                    cr.player_tag,
                    SUM(cr.points) AS cg_total_points,
                    COUNT(CASE WHEN cr.points > 0 THEN 1 END) AS cg_seasons_count,
                    AVG(CASE WHEN cr.points > 0 THEN MIN(100.0, (cr.points * 100.0) / {CG_MIN_POINTS_TARGET}) END) AS cg_pct_raw
                FROM cg_results cr
                JOIN cg_events ce ON cr.cg_event_id = ce.id
                {cg_where}
                GROUP BY cr.player_tag
            ),
            rw_stats AS (
                SELECT 
                    rr.player_tag,
                    SUM(rr.attacks_used) AS rw_attacks_used,
                    SUM(CASE WHEN rr.attacks_used > 0 THEN rr.attack_limit ELSE 0 END) AS rw_attack_limit,
                    SUM(rr.capital_gold) AS rw_capital_gold,
                    COUNT(CASE WHEN rr.attacks_used > 0 THEN 1 END) AS rw_weekends_count
                FROM rw_results rr
                JOIN rw_events re ON rr.rw_event_id = re.id
                {rw_where}
                GROUP BY rr.player_tag
            )
            SELECT 
                p.tag,
                p.name,
                p.current_clan_tag,
                c.name AS clan_name,
                p.last_war_preference,
                p.cg_achievement_points,
                COALESCE(cw.cw_mand_used, 0) AS cw_mand_used,
                COALESCE(cw.cw_mand_possible, 0) AS cw_mand_possible,
                COALESCE(cw.cw_vol_used, 0) AS cw_vol_used,
                COALESCE(cwl.cwl_attacks_done, 0) AS cwl_attacks_done,
                COALESCE(cwl.cwl_deployed_count, 0) AS cwl_deployed_count,
                COALESCE(cg.cg_total_points, 0) AS cg_total_points,
                COALESCE(cg.cg_seasons_count, 0) AS cg_seasons_count,
                cg.cg_pct_raw AS cg_pct_raw,
                COALESCE(rw.rw_attacks_used, 0) AS rw_attacks_used,
                COALESCE(rw.rw_attack_limit, 0) AS rw_attack_limit,
                COALESCE(rw.rw_capital_gold, 0) AS rw_capital_gold,
                COALESCE(rw.rw_weekends_count, 0) AS rw_weekends_count
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            LEFT JOIN cw_stats cw ON p.tag = cw.player_tag
            LEFT JOIN cwl_stats cwl ON p.tag = cwl.player_tag
            LEFT JOIN cg_stats cg ON p.tag = cg.player_tag
            LEFT JOIN rw_stats rw ON p.tag = rw.player_tag
            WHERE p.is_active = 1
        """

        all_params = [*cw_params, *cwl_params, *cg_params, *rw_params]
        if normalized_clan:
            query += " AND p.current_clan_tag = ?"
            all_params.append(normalized_clan)

        query += " ORDER BY rw.rw_capital_gold DESC NULLS LAST, p.name COLLATE NOCASE ASC"

        raw_players = conn.execute(query, all_params).fetchall()

        # Doplnění vypočtených procent a vážené spolehlivosti
        processed_players = []
        for r in raw_players:
            d = dict(r)
            cat_rel = compute_category_reliability(
                cw_attacks_used=int(d["cw_mand_used"] or 0),
                cw_attacks_possible=int(d["cw_mand_possible"] or 0),
                cwl_attacks_done=int(d["cwl_attacks_done"] or 0),
                cwl_rounds_deployed=int(d["cwl_deployed_count"] or 0),
                cg_pct=float(d["cg_pct_raw"]) if d["cg_pct_raw"] is not None else None,
                cg_points_total=int(d["cg_total_points"] or 0),
                cg_seasons_count=int(d["cg_seasons_count"] or 0),
                rw_attacks_used=int(d["rw_attacks_used"] or 0),
                rw_weekends_count=int(d["rw_weekends_count"] or 0),
            )
            overall_rel = compute_overall_reliability(
                cat_rel["cw_pct"],
                cat_rel["cwl_pct"],
                cat_rel["cg_pct"],
                cat_rel["rw_pct"],
            )
            d.update(cat_rel)
            d.update(overall_rel)
            processed_players.append(d)

    return render(request, "stats.html", {
        "players": processed_players,
        "clans": clans,
        "current_clan": normalized_clan,
        "date_from": from_date or "",
        "date_to": to_date or "",
        "total_count": len(processed_players),
    })


@app.get("/absences")
@app.head("/absences")
def page_absences(
    request: Request,
    clan: Optional[str] = None,
    event_type: Optional[str] = None,
    excuse: str = "all",
    mem_clan: Optional[str] = None,
    mem_type: Optional[str] = None,
    page: int = 1,
    mem_page: int = 1,
):
    """Veřejný přehled neodehraných útoků (CW/CWL) a příchodů/odchodů členů."""
    per_page = 50
    normalized_clan = normalize_tag(clan) if clan else None
    normalized_type = event_type.strip().upper() if event_type and event_type.strip().upper() in ("CW", "CWL") else None
    excuse_val = (excuse or "all").strip().lower()
    if excuse_val not in ("all", "unexcused", "excused"):
        excuse_val = "all"

    normalized_mem_clan = normalize_tag(mem_clan) if mem_clan else None
    normalized_mem_type = (
        mem_type.strip().lower()
        if mem_type and mem_type.strip().lower() in ("join", "leave", "role_change")
        else None
    )

    now_utc = datetime.now(timezone.utc)
    cutoff_30d = (now_utc - timedelta(days=30)).strftime("%Y%m%d")
    cutoff_90d = (now_utc - timedelta(days=90)).strftime("%Y%m%d")

    with get_db() as conn:
        clans = get_all_clans(conn)

        kpi_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN is_excused = 0 THEN attacks_missed ELSE 0 END), 0) AS unexcused_30d,
                COUNT(DISTINCT CASE WHEN is_excused = 0 THEN player_tag END) AS players_unexcused_30d,
                COALESCE(SUM(CASE WHEN is_excused = 1 THEN attacks_missed ELSE 0 END), 0) AS excused_30d
            FROM missed_attacks
            WHERE substr(replace(war_end_time, '-', ''), 1, 8) >= ?
            """,
            (cutoff_30d,),
        ).fetchone()
        kpi = {
            "unexcused_30d": int(kpi_row["unexcused_30d"] or 0) if kpi_row else 0,
            "players_unexcused_30d": int(kpi_row["players_unexcused_30d"] or 0) if kpi_row else 0,
            "excused_30d": int(kpi_row["excused_30d"] or 0) if kpi_row else 0,
        }

        offenders_sql = f"""
            SELECT
                ma.player_tag,
                COALESCE(p.name, ma.player_name, ma.player_tag) AS player_name,
                c.name AS clan_name,
                COALESCE(SUM(ma.attacks_missed), 0) AS unexcused_attacks,
                COUNT(*) AS events_count
            FROM missed_attacks ma
            LEFT JOIN players p ON ma.player_tag = p.tag
            LEFT JOIN clans c ON COALESCE(p.current_clan_tag, ma.clan_tag) = c.tag
            WHERE ma.is_excused = 0
              AND substr(replace(ma.war_end_time, '-', ''), 1, 8) >= ?
            GROUP BY ma.player_tag
            ORDER BY unexcused_attacks DESC, events_count DESC, {clan_order_sql("c")}
            LIMIT 10
        """
        top_offenders_30d = conn.execute(offenders_sql, (cutoff_30d,)).fetchall()
        top_offenders_90d = conn.execute(offenders_sql, (cutoff_90d,)).fetchall()

        abs_where = " WHERE 1=1"
        abs_params = []
        if normalized_clan:
            abs_where += " AND ma.clan_tag = ?"
            abs_params.append(normalized_clan)
        if normalized_type:
            abs_where += " AND ma.event_type = ?"
            abs_params.append(normalized_type)
        if excuse_val == "unexcused":
            abs_where += " AND ma.is_excused = 0"
        elif excuse_val == "excused":
            abs_where += " AND ma.is_excused = 1"

        abs_total = int(conn.execute(f"SELECT COUNT(*) FROM missed_attacks ma{abs_where}", abs_params).fetchone()[0] or 0)
        abs_total_pages = max(1, (abs_total + per_page - 1) // per_page)
        abs_page = max(1, min(page, abs_total_pages))
        abs_offset = (abs_page - 1) * per_page

        abs_query = (
            "SELECT ma.*, c.name AS clan_name FROM missed_attacks ma LEFT JOIN clans c ON ma.clan_tag = c.tag"
            + abs_where
            + f" ORDER BY replace(replace(ma.war_end_time, '-', ''), ':', '') DESC, {clan_order_sql('c')}, ma.id DESC LIMIT ? OFFSET ?"
        )
        absences = conn.execute(abs_query, abs_params + [per_page, abs_offset]).fetchall()

        mem_where = " WHERE 1=1"
        mem_params = []
        if normalized_mem_clan:
            mem_where += " AND me.clan_tag = ?"
            mem_params.append(normalized_mem_clan)
        if normalized_mem_type:
            mem_where += " AND me.event_type = ?"
            mem_params.append(normalized_mem_type)

        mem_total = int(conn.execute(f"SELECT COUNT(*) FROM membership_events me{mem_where}", mem_params).fetchone()[0] or 0)
        mem_total_pages = max(1, (mem_total + per_page - 1) // per_page)
        mem_page_clamped = max(1, min(mem_page, mem_total_pages))
        mem_offset = (mem_page_clamped - 1) * per_page

        mem_query = (
            "SELECT me.*, c.name AS clan_name FROM membership_events me LEFT JOIN clans c ON me.clan_tag = c.tag"
            + mem_where
            + f" ORDER BY replace(replace(me.created_at, '-', ''), ':', '') DESC, {clan_order_sql('c')}, me.id DESC LIMIT ? OFFSET ?"
        )
        membership_rows = conn.execute(mem_query, mem_params + [per_page, mem_offset]).fetchall()
        membership_events = [
            {
                **dict(m),
                "old_value": format_membership_detail(m["old_value"]),
                "new_value": format_membership_detail(m["new_value"]),
            }
            for m in membership_rows
        ]

    return render(request, "absences.html", {
        "clans": clans,
        "kpi": kpi,
        "top_offenders_30d": top_offenders_30d,
        "top_offenders_90d": top_offenders_90d,
        "absences": absences,
        "membership_events": membership_events,
        "current_clan": normalized_clan,
        "current_type": normalized_type.lower() if normalized_type else None,
        "current_excuse": excuse_val,
        "current_mem_clan": normalized_mem_clan,
        "current_mem_type": normalized_mem_type,
        "abs_page": abs_page,
        "abs_total_pages": abs_total_pages,
        "abs_total": abs_total,
        "mem_page": mem_page_clamped,
        "mem_total_pages": mem_total_pages,
        "mem_total": mem_total,
    })


# --- Administrace (skrytý /admin portál pro vedení) ---

@app.get("/admin/login")
@app.head("/admin/login")
def admin_login_page(request: Request, next: Optional[str] = "/admin", error: Optional[str] = None):
    safe_next = _safe_next_url(next, "/admin")
    if is_admin_authenticated(request):
        return RedirectResponse(url=safe_next, status_code=303)
    return render(request, "admin_login.html", {"next": safe_next, "error": error, "username": ""})


@app.post("/admin/login")
async def admin_login_submit(request: Request):
    form = await request.form()
    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    next_url = _safe_next_url(form.get("next"), "/admin")

    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")

    user = None
    if username and password:
        with get_db() as conn:
            row = conn.execute(
                "SELECT id, username, password_hash, role, is_active FROM admin_users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
            if row and int(row["is_active"] or 0) == 1 and verify_password(password, row["password_hash"]):
                user = row

    if user:
        clear_failed_logins(ip)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with get_db() as conn:
            conn.execute(
                "UPDATE admin_users SET last_login_at = ? WHERE id = ?",
                (ts, user["id"]),
            )
            log_audit_entry(
                conn,
                admin_user=user["username"],
                table_name="auth_admin",
                record_id="login",
                old_value=None,
                new_value=None,
                reason="Úspěšné přihlášení do /admin",
                username=user["username"],
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()

        request.session["is_admin"] = True
        request.session["admin_user"] = user["username"]
        request.session["admin_role"] = user["role"] or "leader"
        return RedirectResponse(url=next_url, status_code=303)

    await async_record_failed_login_delay(ip)
    with get_db() as conn:
        log_audit_entry(
            conn,
            admin_user=username or "(prázdné)",
            table_name="auth_admin",
            record_id="login_failed",
            old_value=None,
            new_value=None,
            reason="Neúspěšný pokus o přihlášení do /admin",
            username=username or "(prázdné)",
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    return render(
        request,
        "admin_login.html",
        {
            "next": next_url,
            "error": "Nesprávné uživatelské jméno nebo heslo.",
            "username": username,
        },
        status_code=401,
    )


@app.get("/admin/logout")
@app.post("/admin/logout")
def admin_logout(request: Request):
    admin_user = request.session.get("admin_user")
    if request.session.get("is_admin") or admin_user:
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")
        effective_user = admin_user or "(neznámý)"
        with get_db() as conn:
            log_audit_entry(
                conn,
                admin_user=effective_user,
                table_name="auth_admin",
                record_id="logout",
                old_value=None,
                new_value=None,
                reason="Odhlášení z /admin",
                username=effective_user,
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()
    request.session.clear()
    return RedirectResponse(url="/admin/login", status_code=303)


@app.get("/admin")
def admin_dashboard(request: Request):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    with get_db() as conn:
        counts = {
            "notes": conn.execute("SELECT COUNT(*) FROM player_notes").fetchone()[0],
            "cw_overrides": conn.execute("SELECT COUNT(*) FROM cw_participants WHERE manual_override = 1").fetchone()[0],
            "cwl_overrides": conn.execute("SELECT COUNT(*) FROM cwl_participants WHERE manual_override = 1").fetchone()[0],
            "rw_overrides": conn.execute("SELECT COUNT(*) FROM rw_results WHERE manual_override = 1").fetchone()[0],
            "cg_unmatched": conn.execute("SELECT COUNT(*) FROM cg_unmatched WHERE resolved = 0").fetchone()[0],
        }

        recent_audits = conn.execute("""
            SELECT * FROM audit_logs 
            ORDER BY id DESC 
            LIMIT 40
        """).fetchall()

    return render(request, "admin_dashboard.html", {
        "counts": counts,
        "recent_audits": recent_audits,
        "active_tab": "dashboard",
    })


@app.get("/admin/notes")
def admin_notes_page(request: Request, success: Optional[str] = None):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    with get_db() as conn:
        notes = conn.execute("""
            SELECT pn.*, p.name AS player_name, c.name AS clan_name
            FROM player_notes pn
            JOIN players p ON pn.player_tag = p.tag
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            ORDER BY pn.created_at DESC
        """).fetchall()

        players = conn.execute(f"""
            SELECT p.tag, p.name, p.is_active, c.name AS clan_name
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            ORDER BY 
                p.is_active DESC,
                {_player_clan_rank_sql("p.current_clan_tag")},
                p.name COLLATE NOCASE ASC
        """).fetchall()

    return render(request, "admin_notes.html", {
        "notes": notes,
        "players": players,
        "success": success,
        "active_tab": "notes",
    })


@app.post("/admin/notes/add")
async def admin_notes_add(request: Request):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    player_tag = normalize_tag(form.get("player_tag", ""))
    current_user = request.session.get("admin_user") or "Vedení"
    raw_author = (form.get("author") or "").strip()
    author = current_user if (not raw_author or raw_author == "Vedení") else raw_author
    content = (form.get("content") or "").strip()

    if not player_tag or not content:
        return RedirectResponse(url="/admin/notes?error=missing_data", status_code=303)

    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO player_notes (player_tag, author, content, created_at) VALUES (?, ?, ?, ?)",
            (player_tag, author, content, ts),
        )
        note_id = cursor.lastrowid
        log_audit(
            conn,
            current_user,
            "player_notes",
            str(note_id),
            old_value=None,
            new_value=f"Hráč: {player_tag}, Autor: {author}, Obsah: {content}",
            reason="Přidána poznámka k hráči",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    return RedirectResponse(url="/admin/notes?success=created", status_code=303)


@app.post("/admin/notes/delete/{note_id}")
def admin_notes_delete(request: Request, note_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    with get_db() as conn:
        note = conn.execute("SELECT * FROM player_notes WHERE id = ?", (note_id,)).fetchone()
        if note:
            conn.execute("DELETE FROM player_notes WHERE id = ?", (note_id,))
            log_audit(
                conn,
                current_user,
                "player_notes",
                str(note_id),
                old_value=f"Hráč: {note['player_tag']}, Autor: {note['author']}, Obsah: {note['content']}",
                new_value=None,
                reason="Smazána poznámka k hráči",
                username=current_user,
                ip_address=ip,
                user_agent=ua,
            )
            conn.commit()

    return RedirectResponse(url="/admin/notes?success=deleted", status_code=303)


@app.get("/admin/overrides")
def admin_overrides_page(
    request: Request,
    event_type: str = "cw",
    event_id: Optional[int] = None,
    success: Optional[str] = None,
):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    event_type = event_type.lower()
    if event_type not in ("cw", "cwl", "rw"):
        event_type = "cw"

    with get_db() as conn:
        cw_events = []
        cwl_battles = []
        rw_events = []
        selected_event = None
        participants = []

        if event_type == "cw":
            cw_events = conn.execute("""
                SELECT ce.id, ce.clan_tag, ce.opponent_name, ce.state, ce.start_time, c.name AS clan_name
                FROM cw_events ce
                LEFT JOIN clans c ON ce.clan_tag = c.tag
                ORDER BY ce.id DESC
                LIMIT 25
            """).fetchall()

            chosen_id = event_id or (cw_events[0]["id"] if cw_events else None)
            if chosen_id:
                selected_event = conn.execute("""
                    SELECT ce.*, c.name AS clan_name
                    FROM cw_events ce
                    LEFT JOIN clans c ON ce.clan_tag = c.tag
                    WHERE ce.id = ?
                """, (chosen_id,)).fetchone()

                participants = conn.execute("""
                    SELECT cp.*, p.name AS player_name, p.current_clan_tag
                    FROM cw_participants cp
                    JOIN players p ON cp.player_tag = p.tag
                    WHERE cp.cw_event_id = ?
                    ORDER BY cp.deployed DESC, cp.manual_override DESC, p.name COLLATE NOCASE ASC
                """, (chosen_id,)).fetchall()

        elif event_type == "cwl":
            cwl_battles = conn.execute("""
                SELECT cb.id, cb.round_number, cb.state, cb.opponent_name, cb.start_time, ce.clan_tag, ce.season, c.name AS clan_name
                FROM cwl_battles cb
                JOIN cwl_events ce ON cb.cwl_event_id = ce.id
                LEFT JOIN clans c ON ce.clan_tag = c.tag
                ORDER BY cb.id DESC
                LIMIT 30
            """).fetchall()

            chosen_id = event_id or (cwl_battles[0]["id"] if cwl_battles else None)
            if chosen_id:
                selected_event = conn.execute("""
                    SELECT cb.*, ce.clan_tag, ce.season, c.name AS clan_name
                    FROM cwl_battles cb
                    JOIN cwl_events ce ON cb.cwl_event_id = ce.id
                    LEFT JOIN clans c ON ce.clan_tag = c.tag
                    WHERE cb.id = ?
                """, (chosen_id,)).fetchone()

                participants = conn.execute("""
                    SELECT cp.*, p.name AS player_name, p.current_clan_tag
                    FROM cwl_participants cp
                    JOIN players p ON cp.player_tag = p.tag
                    WHERE cp.battle_id = ?
                    ORDER BY cp.deployed DESC, cp.manual_override DESC, p.name COLLATE NOCASE ASC
                """, (chosen_id,)).fetchall()

        elif event_type == "rw":
            rw_events = conn.execute("""
                SELECT re.id, re.clan_tag, re.start_time, re.end_time, re.state, re.capital_total_loot, c.name AS clan_name
                FROM rw_events re
                LEFT JOIN clans c ON re.clan_tag = c.tag
                ORDER BY re.id DESC
                LIMIT 25
            """).fetchall()

            chosen_id = event_id or (rw_events[0]["id"] if rw_events else None)
            if chosen_id:
                selected_event = conn.execute("""
                    SELECT re.*, c.name AS clan_name
                    FROM rw_events re
                    LEFT JOIN clans c ON re.clan_tag = c.tag
                    WHERE re.id = ?
                """, (chosen_id,)).fetchone()

                participants = conn.execute("""
                    SELECT rr.*, p.name AS player_name, p.current_clan_tag
                    FROM rw_results rr
                    JOIN players p ON rr.player_tag = p.tag
                    WHERE rr.rw_event_id = ?
                    ORDER BY rr.manual_override DESC, rr.capital_gold DESC, p.name COLLATE NOCASE ASC
                """, (chosen_id,)).fetchall()

    return render(request, "admin_overrides.html", {
        "event_type": event_type,
        "cw_events": cw_events,
        "cwl_battles": cwl_battles,
        "rw_events": rw_events,
        "selected_event": selected_event,
        "participants": participants,
        "success": success,
        "active_tab": "overrides",
    })


def _sync_missed_attacks_cw(conn: sqlite3.Connection, cw_event_id: int) -> None:
    """Synchronizuje missed_attacks pro ukončenou CW po ručním admin override."""
    cw = conn.execute(
        "SELECT id, clan_tag, state, opponent_name, end_time, created_at FROM cw_events WHERE id = ?",
        (cw_event_id,),
    ).fetchone()
    if not cw or cw["state"] != "warEnded":
        return

    conn.execute(
        """
        DELETE FROM missed_attacks
        WHERE event_type = 'CW' AND event_id = ?
          AND player_tag NOT IN (
              SELECT player_tag FROM cw_participants
              WHERE cw_event_id = ? AND deployed = 1 AND is_mandatory = 1 AND attacks_used < 2
          )
        """,
        (cw_event_id, cw_event_id),
    )

    war_end_time = cw["end_time"] or cw["created_at"] or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        """
        SELECT p.player_tag, COALESCE(pl.name, p.player_tag) AS player_name,
               p.attacks_used, p.war_preference
        FROM cw_participants p
        LEFT JOIN players pl ON pl.tag = p.player_tag
        WHERE p.cw_event_id = ? AND p.deployed = 1 AND p.is_mandatory = 1 AND p.attacks_used < 2
        """,
        (cw_event_id,),
    ).fetchall()
    for r in rows:
        attacks_used = r["attacks_used"] or 0
        attacks_missed = max(0, 2 - attacks_used)
        conn.execute(
            """
            INSERT INTO missed_attacks (
                event_type, event_id, clan_tag, player_tag, player_name,
                opponent_name, cwl_round, attacks_used, attacks_required, attacks_missed,
                war_opt_in, war_end_time
            )
            VALUES ('CW', ?, ?, ?, ?, ?, NULL, ?, 2, ?, ?, ?)
            ON CONFLICT(event_type, event_id, player_tag) DO UPDATE SET
                attacks_used = excluded.attacks_used,
                attacks_missed = excluded.attacks_missed,
                player_name = excluded.player_name,
                opponent_name = excluded.opponent_name,
                war_opt_in = excluded.war_opt_in,
                war_end_time = excluded.war_end_time
            """,
            (
                cw_event_id, cw["clan_tag"], r["player_tag"], r["player_name"],
                cw["opponent_name"], attacks_used, attacks_missed, r["war_preference"], war_end_time,
            ),
        )


def _sync_missed_attacks_cwl(conn: sqlite3.Connection, battle_id: int) -> None:
    """Synchronizuje missed_attacks pro ukončené CWL kolo po ručním admin override."""
    battle = conn.execute(
        """
        SELECT b.id, b.round_number, b.state, b.opponent_name, b.end_time,
               e.clan_tag, e.created_at AS event_created_at
        FROM cwl_battles b
        JOIN cwl_events e ON e.id = b.cwl_event_id
        WHERE b.id = ?
        """,
        (battle_id,),
    ).fetchone()
    if not battle or battle["state"] != "warEnded":
        return

    conn.execute(
        """
        DELETE FROM missed_attacks
        WHERE event_type = 'CWL' AND event_id = ?
          AND player_tag NOT IN (
              SELECT player_tag FROM cwl_participants
              WHERE battle_id = ? AND deployed = 1 AND COALESCE(attack_done, 0) = 0
          )
        """,
        (battle_id, battle_id),
    )

    war_end_time = battle["end_time"] or battle["event_created_at"] or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        """
        SELECT p.player_tag, COALESCE(pl.name, p.player_tag) AS player_name,
               p.attack_done
        FROM cwl_participants p
        LEFT JOIN players pl ON pl.tag = p.player_tag
        WHERE p.battle_id = ? AND p.deployed = 1 AND COALESCE(p.attack_done, 0) = 0
        """,
        (battle_id,),
    ).fetchall()
    for r in rows:
        attacks_used = 1 if r["attack_done"] else 0
        attacks_missed = 0 if r["attack_done"] else 1
        conn.execute(
            """
            INSERT INTO missed_attacks (
                event_type, event_id, clan_tag, player_tag, player_name,
                opponent_name, cwl_round, attacks_used, attacks_required, attacks_missed,
                war_opt_in, war_end_time
            )
            VALUES ('CWL', ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, ?)
            ON CONFLICT(event_type, event_id, player_tag) DO UPDATE SET
                attacks_used = excluded.attacks_used,
                attacks_missed = excluded.attacks_missed,
                player_name = excluded.player_name,
                opponent_name = excluded.opponent_name,
                war_opt_in = excluded.war_opt_in,
                war_end_time = excluded.war_end_time
            """,
            (
                battle_id, battle["clan_tag"], r["player_tag"], r["player_name"],
                battle["opponent_name"], battle["round_number"], attacks_used, attacks_missed, war_end_time,
            ),
        )


@app.post("/admin/overrides/cw/{participant_id}")
async def admin_override_cw(request: Request, participant_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    event_id = form.get("event_id")
    is_mandatory = 1 if form.get("is_mandatory") == "1" else 0
    attacks_used = min(2, max(0, int(form.get("attacks_used", 0))))
    a1 = 1 if attacks_used >= 1 else 0
    a2 = 1 if attacks_used >= 2 else 0
    note = (form.get("note") or "").strip()
    reset_override = form.get("reset_override") == "1"
    manual_override = 0 if reset_override else 1

    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_db() as conn:
        old_row = conn.execute("SELECT * FROM cw_participants WHERE id = ?", (participant_id,)).fetchone()
        if not old_row:
            raise HTTPException(status_code=404, detail="Účastník CW nebyl nalezen.")

        conn.execute(
            """
            UPDATE cw_participants 
            SET is_mandatory = ?, attack_1_done = ?, attack_2_done = ?, attacks_used = ?, note = ?, manual_override = ?, updated_at = ?
            WHERE id = ?
            """,
            (is_mandatory, a1, a2, attacks_used, note if note else None, manual_override, ts, participant_id),
        )

        old_desc = f"povinnost={old_row['is_mandatory']}, attacks={old_row['attacks_used']}, pozn={old_row['note']}, override={old_row['manual_override']}"
        new_desc = f"povinnost={is_mandatory}, attacks={attacks_used}, pozn={note}, override={manual_override}"
        log_audit(
            conn,
            current_user,
            "cw_participants",
            str(participant_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Ruční úprava CW (hráč {old_row['player_tag']})",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        _sync_missed_attacks_cw(conn, old_row["cw_event_id"])
        conn.commit()

    redirect_url = f"/admin/overrides?event_type=cw&event_id={event_id}&success=updated"
    return RedirectResponse(url=redirect_url, status_code=303)


@app.post("/admin/overrides/cwl/{participant_id}")
async def admin_override_cwl(request: Request, participant_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    battle_id = form.get("battle_id")
    deployed = 1 if form.get("deployed") == "1" else 0
    attack_done = 1 if form.get("attack_done") == "1" else 0
    note = (form.get("note") or "").strip()
    reset_override = form.get("reset_override") == "1"
    manual_override = 0 if reset_override else 1

    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_db() as conn:
        old_row = conn.execute("SELECT * FROM cwl_participants WHERE id = ?", (participant_id,)).fetchone()
        if not old_row:
            raise HTTPException(status_code=404, detail="Účastník CWL nebyl nalezen.")

        conn.execute(
            """
            UPDATE cwl_participants 
            SET deployed = ?, attack_done = ?, note = ?, manual_override = ?, updated_at = ?
            WHERE id = ?
            """,
            (deployed, attack_done, note if note else None, manual_override, ts, participant_id),
        )

        old_desc = f"nasazen={old_row['deployed']}, attack={old_row['attack_done']}, pozn={old_row['note']}, override={old_row['manual_override']}"
        new_desc = f"nasazen={deployed}, attack={attack_done}, pozn={note}, override={manual_override}"
        log_audit(
            conn,
            current_user,
            "cwl_participants",
            str(participant_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Ruční úprava CWL (hráč {old_row['player_tag']})",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        _sync_missed_attacks_cwl(conn, old_row["battle_id"])
        conn.commit()

    redirect_url = f"/admin/overrides?event_type=cwl&event_id={battle_id}&success=updated"
    return RedirectResponse(url=redirect_url, status_code=303)


@app.post("/admin/overrides/rw/{result_id}")
async def admin_override_rw(request: Request, result_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    event_id = form.get("event_id")
    attacks_used = max(0, min(6, int(form.get("attacks_used", 0))))
    attack_limit = max(1, min(6, int(form.get("attack_limit", 6))))
    capital_gold = max(0, int(form.get("capital_gold", 0)))
    note = (form.get("note") or "").strip()
    reset_override = form.get("reset_override") == "1"
    manual_override = 0 if reset_override else 1

    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_db() as conn:
        old_row = conn.execute("SELECT * FROM rw_results WHERE id = ?", (result_id,)).fetchone()
        if not old_row:
            raise HTTPException(status_code=404, detail="Záznam RW nebyl nalezen.")

        conn.execute(
            """
            UPDATE rw_results 
            SET attacks_used = ?, attack_limit = ?, capital_gold = ?, note = ?, manual_override = ?, updated_at = ?
            WHERE id = ?
            """,
            (attacks_used, attack_limit, capital_gold, note if note else None, manual_override, ts, result_id),
        )

        old_desc = f"attacks={old_row['attacks_used']}/{old_row['attack_limit']}, capital_gold={old_row['capital_gold']}, pozn={old_row['note']}, override={old_row['manual_override']}"
        new_desc = f"attacks={attacks_used}/{attack_limit}, capital_gold={capital_gold}, pozn={note}, override={manual_override}"
        log_audit(
            conn,
            current_user,
            "rw_results",
            str(result_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Ruční úprava RW (hráč {old_row['player_tag']})",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    redirect_url = f"/admin/overrides?event_type=rw&event_id={event_id}&success=updated"
    return RedirectResponse(url=redirect_url, status_code=303)


@app.post("/admin/overrides/bulk/{event_type}")
async def admin_override_bulk(request: Request, event_type: str):
    """Hromadné asynchronní uložení ručních úprav účastníků CW, CWL nebo RW bez reloadu stránky."""
    if not is_admin_authenticated(request):
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": False, "error": "Vyžadováno přihlášení do administrace."}, status_code=401)

    etype = (event_type or "").strip().lower()
    if etype not in ("cw", "cwl", "rw"):
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": False, "error": "Neplatný typ události."}, status_code=400)

    try:
        payload = await request.json()
    except Exception:
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": False, "error": "Neplatný JSON požadavek."}, status_code=400)

    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        from fastapi.responses import JSONResponse
        return JSONResponse({"ok": False, "error": "Nebyly předány žádné změny k uložení."}, status_code=400)

    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    saved_ids: list[int] = []
    errors: list[dict] = []
    cw_events_to_sync: set[int] = set()
    cwl_battles_to_sync: set[int] = set()

    with get_db() as conn:
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                rec_id = int(item.get("id"))
            except (TypeError, ValueError):
                errors.append({"id": item.get("id"), "error": "Neplatné ID záznamu."})
                continue

            try:
                if etype == "cw":
                    old_row = conn.execute("SELECT * FROM cw_participants WHERE id = ?", (rec_id,)).fetchone()
                    if not old_row:
                        errors.append({"id": rec_id, "error": "Účastník CW nebyl nalezen."})
                        continue
                    is_mandatory = 1 if str(item.get("is_mandatory")) == "1" else 0
                    attacks_used = min(2, max(0, int(item.get("attacks_used", 0))))
                    a1 = 1 if attacks_used >= 1 else 0
                    a2 = 1 if attacks_used >= 2 else 0
                    note = str(item.get("note") or "").strip()

                    conn.execute(
                        """
                        UPDATE cw_participants
                        SET is_mandatory = ?, attack_1_done = ?, attack_2_done = ?, attacks_used = ?, note = ?, manual_override = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (is_mandatory, a1, a2, attacks_used, note if note else None, ts, rec_id),
                    )
                    log_audit(
                        conn,
                        current_user,
                        "cw_participants",
                        str(rec_id),
                        old_value=f"povinnost={old_row['is_mandatory']}, attacks={old_row['attacks_used']}, pozn={old_row['note']}, override={old_row['manual_override']}",
                        new_value=f"povinnost={is_mandatory}, attacks={attacks_used}, pozn={note}, override=1",
                        reason=f"Hromadná ruční úprava CW (hráč {old_row['player_tag']})",
                        username=current_user,
                        ip_address=ip,
                        user_agent=ua,
                    )
                    cw_events_to_sync.add(int(old_row["cw_event_id"]))
                    saved_ids.append(rec_id)

                elif etype == "cwl":
                    old_row = conn.execute("SELECT * FROM cwl_participants WHERE id = ?", (rec_id,)).fetchone()
                    if not old_row:
                        errors.append({"id": rec_id, "error": "Účastník CWL nebyl nalezen."})
                        continue
                    deployed = 1 if str(item.get("deployed")) == "1" else 0
                    attack_done = 1 if str(item.get("attack_done")) == "1" else 0
                    note = str(item.get("note") or "").strip()

                    conn.execute(
                        """
                        UPDATE cwl_participants
                        SET deployed = ?, attack_done = ?, note = ?, manual_override = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (deployed, attack_done, note if note else None, ts, rec_id),
                    )
                    log_audit(
                        conn,
                        current_user,
                        "cwl_participants",
                        str(rec_id),
                        old_value=f"nasazen={old_row['deployed']}, attack={old_row['attack_done']}, pozn={old_row['note']}, override={old_row['manual_override']}",
                        new_value=f"nasazen={deployed}, attack={attack_done}, pozn={note}, override=1",
                        reason=f"Hromadná ruční úprava CWL (hráč {old_row['player_tag']})",
                        username=current_user,
                        ip_address=ip,
                        user_agent=ua,
                    )
                    cwl_battles_to_sync.add(int(old_row["battle_id"]))
                    saved_ids.append(rec_id)

                elif etype == "rw":
                    old_row = conn.execute("SELECT * FROM rw_results WHERE id = ?", (rec_id,)).fetchone()
                    if not old_row:
                        errors.append({"id": rec_id, "error": "Záznam RW nebyl nalezen."})
                        continue
                    attacks_used = max(0, min(6, int(item.get("attacks_used", 0))))
                    attack_limit = max(1, min(6, int(item.get("attack_limit", 6))))
                    capital_gold = max(0, int(item.get("capital_gold", 0)))
                    note = str(item.get("note") or "").strip()

                    conn.execute(
                        """
                        UPDATE rw_results
                        SET attacks_used = ?, attack_limit = ?, capital_gold = ?, note = ?, manual_override = 1, updated_at = ?
                        WHERE id = ?
                        """,
                        (attacks_used, attack_limit, capital_gold, note if note else None, ts, rec_id),
                    )
                    log_audit(
                        conn,
                        current_user,
                        "rw_results",
                        str(rec_id),
                        old_value=f"attacks={old_row['attacks_used']}/{old_row['attack_limit']}, capital_gold={old_row['capital_gold']}, pozn={old_row['note']}, override={old_row['manual_override']}",
                        new_value=f"attacks={attacks_used}/{attack_limit}, capital_gold={capital_gold}, pozn={note}, override=1",
                        reason=f"Hromadná ruční úprava RW (hráč {old_row['player_tag']})",
                        username=current_user,
                        ip_address=ip,
                        user_agent=ua,
                    )
                    saved_ids.append(rec_id)
            except (TypeError, ValueError) as exc:
                errors.append({"id": rec_id, "error": f"Neplatná hodnota: {exc}"})

        for cw_ev_id in cw_events_to_sync:
            _sync_missed_attacks_cw(conn, cw_ev_id)
        for cwl_b_id in cwl_battles_to_sync:
            _sync_missed_attacks_cwl(conn, cwl_b_id)

        conn.commit()

    from fastapi.responses import JSONResponse
    return JSONResponse(
        {
            "ok": len(errors) == 0,
            "saved_count": len(saved_ids),
            "saved_ids": saved_ids,
            "errors": errors,
        },
        status_code=200 if saved_ids or not errors else 400,
    )


@app.get("/admin/cg-import")
def admin_cg_import_page(
    request: Request,
    success: Optional[str] = None,
    matched: Optional[int] = None,
    unmatched: Optional[int] = None,
):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    with get_db() as conn:
        clans = get_all_clans(conn)

        # Poslední importované Clan Games akce
        events = conn.execute(f"""
            SELECT ce.*, c.name AS clan_name,
                   (SELECT COUNT(*) FROM cg_results WHERE cg_event_id = ce.id) AS results_count,
                   (SELECT COUNT(*) FROM cg_unmatched WHERE cg_event_id = ce.id AND resolved = 0) AS unresolved_count
            FROM cg_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            ORDER BY ce.season DESC, {clan_order_sql("c")}, ce.id DESC
            LIMIT 15
        """).fetchall()

        # Nespárované záznamy
        unmatched_items = conn.execute("""
            SELECT cu.*, ce.clan_tag, ce.season, c.name AS clan_name
            FROM cg_unmatched cu
            JOIN cg_events ce ON cu.cg_event_id = ce.id
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            WHERE cu.resolved = 0
            ORDER BY cu.id DESC
        """).fetchall()

        # Seznam všech hráčů pro přiřazení
        players = conn.execute(f"""
            SELECT p.tag, p.name, p.current_clan_tag, c.name AS clan_name
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            ORDER BY 
                p.is_active DESC,
                {_player_clan_rank_sql("p.current_clan_tag")},
                p.name COLLATE NOCASE ASC
        """).fetchall()

    default_season = datetime.now(timezone.utc).strftime("%Y-%m")
    return render(request, "admin_cg_import.html", {
        "clans": clans,
        "events": events,
        "unmatched_items": unmatched_items,
        "players": players,
        "success": success,
        "matched": matched,
        "unmatched": unmatched,
        "default_season": default_season,
        "active_tab": "cg_import",
    })


@app.post("/admin/cg-import")
async def admin_cg_import_submit(request: Request):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    discord_text = (form.get("discord_text") or "").strip()
    if not discord_text:
        return RedirectResponse(url="/admin/cg-import?error=missing_data", status_code=303)

    # 1. Parsování textu zprávy (podpora ClashPerk i obecného formátu)
    parsed = parse_cg_discord_text(discord_text)

    # 2. Klan: tag v závorce v textu má přednost, fallback z formuláře
    clan_tag = parsed.get("clan_tag") or normalize_tag(form.get("clan_tag", ""))

    # 3. Sezóna: sezóna v textu má přednost, fallback z formuláře
    season = parsed.get("season") or (form.get("season") or "").strip()

    # 4. Cílové a celkové body
    target_points = parsed.get("target_points")
    if target_points is None:
        try:
            target_points = int(form.get("target_points", 50000))
        except (ValueError, TypeError):
            target_points = 50000

    clan_total_points = parsed.get("clan_total_points")
    if clan_total_points is None:
        clan_total_points = sum(pts for _, pts in parsed.get("players", []))

    if not clan_tag or not season:
        return RedirectResponse(url="/admin/cg-import?error=missing_data", status_code=303)

    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db() as conn:
        # Chování při opakovaném importu (Upsert) v cg_events
        conn.execute(
            """
            INSERT INTO cg_events (clan_tag, season, clan_total_points, target_points, raw_content, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(clan_tag, season) DO UPDATE SET
                clan_total_points = excluded.clan_total_points,
                target_points = excluded.target_points,
                raw_content = excluded.raw_content
            """,
            (clan_tag, season, clan_total_points, target_points, discord_text, ts),
        )

        cg_ev = conn.execute(
            "SELECT id FROM cg_events WHERE clan_tag = ? AND season = ?",
            (clan_tag, season),
        ).fetchone()
        cg_id = cg_ev["id"]

        matched_count = 0
        unmatched_count = 0

        for name, points in parsed.get("players", []):
            player = match_player_in_db(conn, None, name, clan_tag)
            if player:
                ptag = player["tag"]
                conn.execute(
                    """
                    INSERT INTO cg_results (cg_event_id, player_tag, points, source, updated_at)
                    VALUES (?, ?, ?, 'discord', ?)
                    ON CONFLICT(cg_event_id, player_tag) DO UPDATE SET
                        points = excluded.points,
                        source = 'discord',
                        updated_at = excluded.updated_at
                    WHERE cg_results.manual_override = 0
                    """,
                    (cg_id, ptag, points, ts),
                )
                matched_count += 1
            else:
                # Nespárovaný hráč - uložení do cg_unmatched (pokud už neexistuje)
                existing_unmatched = conn.execute(
                    "SELECT id, resolved FROM cg_unmatched WHERE cg_event_id = ? AND raw_name = ?",
                    (cg_id, name),
                ).fetchone()
                if existing_unmatched:
                    if existing_unmatched["resolved"] == 0:
                        conn.execute(
                            "UPDATE cg_unmatched SET points = ? WHERE id = ?",
                            (points, existing_unmatched["id"]),
                        )
                else:
                    conn.execute(
                        """
                        INSERT INTO cg_unmatched (cg_event_id, raw_name, points, resolved, created_at)
                        VALUES (?, ?, ?, 0, ?)
                        """,
                        (cg_id, name, points, ts),
                    )
                unmatched_count += 1

        # Pokud patička v textu chyběla, spočítáme celkové body klanu ze součtu
        if parsed.get("clan_total_points") is None:
            conn.execute(
                """
                UPDATE cg_events 
                SET clan_total_points = (SELECT COALESCE(SUM(points), 0) FROM cg_results WHERE cg_event_id = ?)
                WHERE id = ?
                """,
                (cg_id, cg_id),
            )

        current_user = request.session.get("admin_user") or "Vedení"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")
        log_audit(
            conn,
            current_user,
            "cg_events",
            str(cg_id),
            old_value=None,
            new_value=f"Sezóna: {season}, Klan: {clan_tag}, Body: {clan_total_points}/{target_points}, Spárováno: {matched_count}, Nespárováno: {unmatched_count}",
            reason="Import Clan Games z Discordu (ClashPerk)",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    return RedirectResponse(
        url=f"/admin/cg-import?success=imported&matched={matched_count}&unmatched={unmatched_count}",
        status_code=303,
    )


@app.post("/admin/cg-unmatched/resolve/{unmatched_id}")
async def admin_cg_unmatched_resolve(request: Request, unmatched_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    player_tag = normalize_tag(form.get("player_tag", ""))
    if not player_tag:
        return RedirectResponse(url="/admin/cg-import?error=missing_player", status_code=303)

    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db() as conn:
        item = conn.execute("SELECT * FROM cg_unmatched WHERE id = ?", (unmatched_id,)).fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="Nespárovaný záznam nebyl nalezen.")

        cg_id = item["cg_event_id"]
        points = item["points"]

        # Vložení nebo aktualizace cg_results s označením ručního přiřazení
        conn.execute(
            """
            INSERT INTO cg_results (cg_event_id, player_tag, points, source, note, manual_override, updated_at)
            VALUES (?, ?, ?, 'manual', 'Ručně spárováno z Discordu', 1, ?)
            ON CONFLICT(cg_event_id, player_tag) DO UPDATE SET
                points = excluded.points,
                source = 'manual',
                note = excluded.note,
                manual_override = 1,
                updated_at = excluded.updated_at
            """,
            (cg_id, player_tag, points, ts),
        )

        # Označení jako vyřešené
        conn.execute("UPDATE cg_unmatched SET resolved = 1 WHERE id = ?", (unmatched_id,))

        # Přepočet celkových bodů klanu
        conn.execute(
            """
            UPDATE cg_events 
            SET clan_total_points = (SELECT COALESCE(SUM(points), 0) FROM cg_results WHERE cg_event_id = ?)
            WHERE id = ?
            """,
            (cg_id, cg_id),
        )

        current_user = request.session.get("admin_user") or "Vedení"
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent", "")
        log_audit(
            conn,
            current_user,
            "cg_unmatched",
            str(unmatched_id),
            old_value=f"Text: {item['raw_name']}, Body: {points}",
            new_value=f"Přiřazeno k tagu {player_tag}",
            reason="Ruční spárování neznámého hráče z CG",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    return RedirectResponse(url="/admin/cg-import?success=resolved", status_code=303)


@app.get("/admin/absences")
@app.head("/admin/absences")
def admin_absences_page(
    request: Request,
    clan: Optional[str] = None,
    event_type: Optional[str] = None,
    excuse: Optional[str] = None,
    excuse_status: Optional[str] = None,
    success: Optional[str] = None,
):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    normalized_clan = normalize_tag(clan) if clan else None
    normalized_type = event_type.strip().upper() if event_type and event_type.strip().upper() in ("CW", "CWL") else None
    effective_excuse = (excuse_status or excuse or "unexcused").strip().lower()
    if effective_excuse not in ("unexcused", "all", "excused"):
        effective_excuse = "unexcused"

    with get_db() as conn:
        clans = get_all_clans(conn)
        query = """
            SELECT ma.*, c.name AS clan_name
            FROM missed_attacks ma
            LEFT JOIN clans c ON ma.clan_tag = c.tag
            WHERE 1=1
        """
        params = []
        if normalized_clan:
            query += " AND ma.clan_tag = ?"
            params.append(normalized_clan)
        if normalized_type:
            query += " AND ma.event_type = ?"
            params.append(normalized_type)
        if effective_excuse == "unexcused":
            query += " AND ma.is_excused = 0"
        elif effective_excuse == "excused":
            query += " AND ma.is_excused = 1"

        query += " ORDER BY ma.is_excused ASC, replace(replace(ma.war_end_time, '-', ''), ':', '') DESC, ma.id DESC LIMIT 300"
        absences = conn.execute(query, params).fetchall()

    return render(request, "admin_absences.html", {
        "absences": absences,
        "clans": clans,
        "current_clan": normalized_clan,
        "current_type": normalized_type,
        "current_excuse": effective_excuse,
        "current_excuse_status": effective_excuse,
        "success": success,
        "active_tab": "absences",
    })


@app.post("/admin/absences/{absence_id}/excuse")
async def admin_absence_excuse(request: Request, absence_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    excuse_reason = (form.get("excuse_reason") or "").strip() or "Omluveno vedením"
    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with get_db() as conn:
        old_row = conn.execute("SELECT * FROM missed_attacks WHERE id = ?", (absence_id,)).fetchone()
        if not old_row:
            raise HTTPException(status_code=404, detail="Záznam absence nebyl nalezen.")

        conn.execute(
            """
            UPDATE missed_attacks
            SET is_excused = 1, excuse_reason = ?, excused_by = ?, excused_at = ?
            WHERE id = ?
            """,
            (excuse_reason, current_user, ts, absence_id),
        )

        old_desc = f"is_excused={old_row['is_excused']}, důvod={old_row['excuse_reason']}"
        new_desc = f"is_excused=1, důvod={excuse_reason}"
        log_audit(
            conn,
            current_user,
            "missed_attacks",
            str(absence_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Omluvena absence ({old_row['event_type']} hráč {old_row['player_tag']})",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    params = ["success=excused"]
    for key in ("clan", "event_type", "excuse", "excuse_status"):
        val = (form.get(key) or "").strip()
        if val:
            params.append(f"{key}={quote(val, safe='')}")
    return RedirectResponse(url="/admin/absences?" + "&".join(params), status_code=303)


@app.post("/admin/absences/{absence_id}/unexcuse")
async def admin_absence_unexcuse(request: Request, absence_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    form = await request.form()
    current_user = request.session.get("admin_user") or "Vedení"
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")

    with get_db() as conn:
        old_row = conn.execute("SELECT * FROM missed_attacks WHERE id = ?", (absence_id,)).fetchone()
        if not old_row:
            raise HTTPException(status_code=404, detail="Záznam absence nebyl nalezen.")

        conn.execute(
            """
            UPDATE missed_attacks
            SET is_excused = 0, excuse_reason = NULL, excused_by = NULL, excused_at = NULL
            WHERE id = ?
            """,
            (absence_id,),
        )

        old_desc = f"is_excused={old_row['is_excused']}, důvod={old_row['excuse_reason']}, omluvil={old_row['excused_by']}"
        new_desc = "is_excused=0, důvod=None, omluvil=None"
        log_audit(
            conn,
            current_user,
            "missed_attacks",
            str(absence_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Zrušena omluvenka ({old_row['event_type']} hráč {old_row['player_tag']})",
            username=current_user,
            ip_address=ip,
            user_agent=ua,
        )
        conn.commit()

    params = ["success=unexcused"]
    for key in ("clan", "event_type", "excuse", "excuse_status"):
        val = (form.get(key) or "").strip()
        if val:
            params.append(f"{key}={quote(val, safe='')}")
    return RedirectResponse(url="/admin/absences?" + "&".join(params), status_code=303)


@app.get("/admin/sync-logs")
@app.head("/admin/sync-logs")
def admin_sync_logs_page(
    request: Request,
    clan: Optional[str] = None,
    scope: Optional[str] = None,
    status: Optional[str] = None,
):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    normalized_clan = normalize_tag(clan) if clan else None
    normalized_scope = scope.strip().lower() if scope and scope.strip() else None
    normalized_status = status.strip().lower() if status and status.strip() else None

    with get_db() as conn:
        clans = get_all_clans(conn)
        query = """
            SELECT sl.*, c.name AS clan_name
            FROM sync_logs sl
            LEFT JOIN clans c ON sl.clan_tag = c.tag
            WHERE 1=1
        """
        params = []
        if normalized_clan:
            query += " AND sl.clan_tag = ?"
            params.append(normalized_clan)
        if normalized_scope:
            query += " AND sl.scope = ?"
            params.append(normalized_scope)
        if normalized_status:
            query += " AND sl.status = ?"
            params.append(normalized_status)

        query += " ORDER BY sl.id DESC LIMIT 150"
        sync_logs = conn.execute(query, params).fetchall()

    return render(request, "admin_sync_logs.html", {
        "sync_logs": sync_logs,
        "clans": clans,
        "current_clan": normalized_clan,
        "current_scope": normalized_scope,
        "current_status": normalized_status,
        "active_tab": "sync_logs",
    })



# --- 404 a chybové stránky ---

ERROR_500_HTML = """<!DOCTYPE html>
<html lang="cs" class="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Interní chyba serveru (500) | BLBOUNI</title>
    <style>
        body {
            margin: 0;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            background-color: #09090b;
            color: #f4f4f5;
            font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            padding: 1rem;
        }
        .card {
            max-width: 28rem;
            width: 100%;
            text-align: center;
            background-color: rgba(24, 24, 27, 0.85);
            border: 1px solid rgba(255, 255, 255, 0.08);
            border-radius: 0.5rem;
            padding: 2rem 1.5rem;
        }
        .badge {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            width: 3.5rem;
            height: 3.5rem;
            border-radius: 0.5rem;
            background-color: rgba(244, 63, 94, 0.12);
            border: 1px solid rgba(244, 63, 94, 0.35);
            color: #fb7185;
            font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
            font-weight: 700;
            font-size: 1.25rem;
            margin-bottom: 1rem;
        }
        h1 {
            margin: 0 0 0.5rem 0;
            font-size: 1.375rem;
            font-weight: 700;
            color: #ffffff;
        }
        p {
            margin: 0 0 1.5rem 0;
            font-size: 0.875rem;
            line-height: 1.5;
            color: #a1a1aa;
        }
        .btn {
            display: inline-block;
            padding: 0.55rem 1rem;
            border-radius: 0.375rem;
            background-color: #fbbf24;
            color: #09090b;
            font-weight: 700;
            font-size: 0.75rem;
            text-decoration: none;
        }
        .btn:hover {
            background-color: #fcd34d;
        }
    </style>
</head>
<body>
    <div class="card">
        <div class="badge">500</div>
        <h1>Interní chyba serveru</h1>
        <p>Při zpracování požadavku došlo k neočekávané chybě. Událost byla zaznamenána do protokolu chyb.</p>
        <a href="/" class="btn">Zpět na Přehled</a>
    </div>
</body>
</html>"""


def _handle_unhandled_exception(request: Request, exc: Exception) -> HTMLResponse:
    """Zapíše neočekávanou chybu do tabulky error_logs a vrátí čistou českou 500 stránku."""
    already_logged = False
    try:
        already_logged = bool(getattr(request.state, "_error_logged", False))
    except Exception:
        already_logged = False

    if not already_logged:
        try:
            request.state._error_logged = True
        except Exception:
            pass
        tb = traceback.format_exc()
        if not tb or tb.strip() == "NoneType: None":
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        msg = str(exc) or exc.__class__.__name__
        path = str(request.url.path)
        ip = get_client_ip(request)
        try:
            with get_db() as conn:
                log_error_entry(
                    conn,
                    source="web",
                    level="ERROR",
                    message=msg,
                    tb=tb,
                    path=path,
                    ip_address=ip,
                )
        except Exception:
            try:
                log_error_entry(
                    None,
                    source="web",
                    level="ERROR",
                    message=msg,
                    tb=tb,
                    path=path,
                    ip_address=ip,
                )
            except Exception:
                pass

    return HTMLResponse(content=ERROR_500_HTML, status_code=500)


@app.middleware("http")
async def error_logging_middleware(request: Request, call_next):
    try:
        return await call_next(request)
    except HTTPException:
        raise
    except Exception as exc:
        return _handle_unhandled_exception(request, exc)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return _handle_unhandled_exception(request, exc)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return render(
        request,
        "404.html",
        {"detail": exc.detail},
        status_code=exc.status_code,
    )
