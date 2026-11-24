import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

# Načtení proměnných prostředí
load_dotenv("/var/www/blbouni/.env")
DB_PATH = os.getenv("DB_PATH", "/var/www/blbouni/data/coc.db")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "blbouni_admin_2026")
SECRET_KEY = os.getenv("SECRET_KEY", "blbouni_secret_key_8f7b2c9e1a4d")

app = FastAPI(title="Klanová kronika Clash of Clans", docs_url=None, redoc_url=None)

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


def format_date_cz(s: Optional[str], with_time: bool = True) -> str:
    """Formátuje ISO nebo Supercell datum do českého formátu."""
    if not s:
        return "—"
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
        return "—"
    try:
        return f"{float(val):.{decimals}f} %"
    except (ValueError, TypeError):
        return "—"


# Oficiální odznaky klanů z CoC CDN
CLAN_BADGES = {
    "#208JPY02U": "https://api-assets.clashofclans.com/badges/512/dkVSMg8m9hgPQPBDjg8maSyeAfb2-E1FMPC6JASKuds.png",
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


# Registrace filtrů do Jinja2
templates.env.filters["clean_tag"] = clean_tag
templates.env.filters["normalize_tag"] = normalize_tag
templates.env.filters["date_cz"] = format_date_cz
templates.env.filters["date_short"] = lambda s: format_date_cz(s, with_time=False)
templates.env.filters["num_cz"] = format_number
templates.env.filters["pct_cz"] = format_percent
templates.env.filters["clan_badge"] = clan_badge_classes
templates.env.filters["clan_badge_url"] = get_clan_badge_url

templates.env.globals["CLAN_BADGES"] = CLAN_BADGES
templates.env.globals["get_clan_badge"] = get_clan_badge_url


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
    ctx = context or {}
    if "last_sync_info" not in ctx:
        ctx["last_sync_info"] = get_last_sync_info()
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=ctx,
        status_code=status_code,
    )


def get_all_clans(conn):
    # Hlavní klan BLBOUNI (#208JPY02U) musí být vždy první, poté BÉČKO BLBOUNI a další
    return conn.execute("""
        SELECT * FROM clans 
        ORDER BY CASE WHEN tag = '#208JPY02U' OR name = 'BLBOUNI' THEN 0 ELSE 1 END, name ASC
    """).fetchall()


# --- Administrační pomocné funkce ---

def is_admin_authenticated(request: Request) -> bool:
    """Zkontroluje, zda má aktuální session platné přihlášení administrátora."""
    return bool(request.session.get("is_admin"))


def require_admin(request: Request) -> Optional[RedirectResponse]:
    """Pokud uživatel není přihlášen jako admin, přesměruje ho na /admin/login."""
    if not is_admin_authenticated(request):
        next_path = request.url.path
        if request.url.query:
            next_path += f"?{request.url.query}"
        return RedirectResponse(url=f"/admin/login?next={next_path}", status_code=303)
    return None


def log_audit(
    conn,
    admin_user: str,
    table_name: str,
    record_id: str,
    old_value: Optional[str] = None,
    new_value: Optional[str] = None,
    reason: Optional[str] = None,
):
    """Zaznamená provedenou administrátorskou operaci do tabulky audit_logs."""
    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT INTO audit_logs (admin_user, table_name, record_id, old_value, new_value, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            admin_user or "Vedení",
            table_name,
            str(record_id),
            str(old_value) if old_value is not None else None,
            str(new_value) if new_value is not None else None,
            reason or "",
            ts,
        ),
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



# --- Routy aplikace ---

@app.get("/")
@app.head("/")
def page_index(request: Request):
    """1. Hlavní stránka (Přehled)"""
    with get_db() as conn:
        # Přehled klanů s počtem aktivních a celkových členů a nejnovějšími KPI
        clans_raw = conn.execute("""
            SELECT 
                c.*,
                (SELECT COUNT(*) FROM players WHERE current_clan_tag = c.tag AND is_active = 1) AS active_members,
                (SELECT COUNT(*) FROM players WHERE current_clan_tag = c.tag) AS total_members,
                (SELECT capital_total_loot FROM rw_events WHERE clan_tag = c.tag ORDER BY start_time DESC LIMIT 1) AS latest_rw_loot,
                (SELECT state FROM cw_events WHERE clan_tag = c.tag ORDER BY created_at DESC LIMIT 1) AS latest_cw_state,
                (SELECT opponent_name FROM cw_events WHERE clan_tag = c.tag ORDER BY created_at DESC LIMIT 1) AS latest_cw_opponent,
                (SELECT clan_total_points FROM cg_events WHERE clan_tag = c.tag ORDER BY season DESC LIMIT 1) AS latest_cg_points
            FROM clans c
            ORDER BY CASE WHEN c.tag = '#208JPY02U' OR c.name = 'BLBOUNI' THEN 0 ELSE 1 END, c.name ASC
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
        recent_cw = conn.execute("""
            SELECT 
                ce.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cw_participants WHERE cw_event_id = ce.id AND deployed = 1) AS deployed_count,
                (SELECT SUM(attacks_used) FROM cw_participants WHERE cw_event_id = ce.id AND is_mandatory = 1) AS mand_attacks_used,
                (SELECT SUM(2) FROM cw_participants WHERE cw_event_id = ce.id AND is_mandatory = 1) AS mand_attacks_total
            FROM cw_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            ORDER BY ce.created_at DESC
            LIMIT 5
        """).fetchall()

        # Poslední CWL sezóny (max 4)
        recent_cwl = conn.execute("""
            SELECT 
                ce.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cwl_battles WHERE cwl_event_id = ce.id) AS battles_count
            FROM cwl_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            ORDER BY ce.season DESC, ce.created_at DESC
            LIMIT 4
        """).fetchall()

        # Poslední Clan Games (max 4)
        recent_cg = conn.execute("""
            SELECT 
                cg.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM cg_results WHERE cg_event_id = cg.id) AS players_count
            FROM cg_events cg
            LEFT JOIN clans c ON cg.clan_tag = c.tag
            ORDER BY cg.season DESC, cg.created_at DESC
            LIMIT 4
        """).fetchall()

        # Poslední Raid Weekendy (max 5)
        recent_rw = conn.execute("""
            SELECT 
                re.*,
                c.name AS clan_name,
                (SELECT COUNT(*) FROM rw_results WHERE rw_event_id = re.id) AS participants_count
            FROM rw_events re
            LEFT JOIN clans c ON re.clan_tag = c.tag
            ORDER BY re.start_time DESC
            LIMIT 5
        """).fetchall()

        # Kompaktní stav poslední synchronizace (max 8)
        sync_logs = conn.execute("""
            SELECT 
                sl.*,
                c.name AS clan_name
            FROM sync_logs sl
            LEFT JOIN clans c ON sl.clan_tag = c.tag
            ORDER BY sl.created_at DESC
            LIMIT 8
        """).fetchall()

        last_sync = sync_logs[0] if sync_logs else None

    return render(request, "index.html", {
        "clans": clans,
        "global_stats": global_stats,
        "recent_cw": recent_cw,
        "recent_cwl": recent_cwl,
        "recent_cg": recent_cg,
        "recent_rw": recent_rw,
        "sync_logs": sync_logs,
        "last_sync": last_sync,
    })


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

        players = conn.execute(query, params).fetchall()

    return render(request, "players.html", {
        "players": players,
        "clans": clans,
        "current_status": status,
        "current_clan": normalized_clan,
        "total_count": len(players),
    })


@app.get("/players/{tag}")
def page_player_detail(
    request: Request,
    tag: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    tab: str = "cw",
):
    """3. Profil hráče se souhrnnými kartami, filtrem období, záložkami CW, CWL, CG, RW a poznámkami."""
    # Podpora pro query parametry 'from' a 'to'
    if not from_date and "from" in request.query_params:
        from_date = request.query_params.get("from")
    if not to_date and "to" in request.query_params:
        to_date = request.query_params.get("to")

    normalized_tag = normalize_tag(tag)
    compact_from = to_compact_date(from_date)
    compact_to = to_compact_date(to_date)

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
            cw_query += " AND COALESCE(substr(ce.start_time, 1, 8), substr(ce.preparation_start, 1, 8), replace(substr(ce.created_at, 1, 10), '-', '')) >= ?"
            cw_params.append(compact_from)
        if compact_to:
            cw_query += " AND COALESCE(substr(ce.start_time, 1, 8), substr(ce.preparation_start, 1, 8), replace(substr(ce.created_at, 1, 10), '-', '')) <= ?"
            cw_params.append(compact_to)

        cw_query += " ORDER BY COALESCE(ce.start_time, ce.created_at) DESC"
        cw_history = conn.execute(cw_query, cw_params).fetchall()

        # Výpočet CW %: SUM(attacks_used kde is_mandatory=1) / SUM(2 kde is_mandatory=1) * 100
        # Dobrovolné útoky (když byl hráč out a přesto nasazen) zobrazit zvlášť
        cw_mand_attacks_used = sum(r["attacks_used"] for r in cw_history if r["is_mandatory"] == 1)
        cw_mand_attacks_possible = sum(2 for r in cw_history if r["is_mandatory"] == 1)
        cw_mand_wars_count = sum(1 for r in cw_history if r["is_mandatory"] == 1)
        cw_pct = (cw_mand_attacks_used / cw_mand_attacks_possible * 100) if cw_mand_attacks_possible > 0 else None

        # Dobrovolné útoky: nasazen, ale nebyl mandatory (např. byl out a vzali ho do války)
        cw_vol_wars = [r for r in cw_history if r["deployed"] == 1 and r["is_mandatory"] == 0]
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
            cwl_query += " AND COALESCE(substr(cb.start_time, 1, 8), replace(ce.season, '-', '') || '01') >= ?"
            cwl_params.append(compact_from)
        if compact_to:
            cwl_query += " AND COALESCE(substr(cb.start_time, 1, 8), replace(ce.season, '-', '') || '31') <= ?"
            cwl_params.append(compact_to)

        cwl_query += " ORDER BY ce.season DESC, cb.round_number DESC"
        cwl_history = conn.execute(cwl_query, cwl_params).fetchall()

        cwl_deployed_count = sum(1 for r in cwl_history if r["deployed"] == 1)
        cwl_attacks_done = sum(1 for r in cwl_history if r["deployed"] == 1 and r["attack_done"] == 1)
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
            cg_query += " AND (replace(ce.season, '-', '') || '01') >= ?"
            cg_params.append(compact_from)
        if compact_to:
            cg_query += " AND (replace(ce.season, '-', '') || '31') <= ?"
            cg_params.append(compact_to)

        cg_query += " ORDER BY ce.season DESC"
        cg_history = conn.execute(cg_query, cg_params).fetchall()

        cg_points_total = sum(r["points"] for r in cg_history)
        cg_seasons_count = len(cg_history)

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
            rw_query += " AND substr(re.start_time, 1, 8) >= ?"
            rw_params.append(compact_from)
        if compact_to:
            rw_query += " AND substr(re.start_time, 1, 8) <= ?"
            rw_params.append(compact_to)

        rw_query += " ORDER BY re.start_time DESC"
        rw_history = conn.execute(rw_query, rw_params).fetchall()

        rw_capital_gold_total = sum(r["capital_gold"] for r in rw_history)
        rw_attacks_used_total = sum(r["attacks_used"] for r in rw_history)
        rw_attack_limit_total = sum(r["attack_limit"] for r in rw_history)
        rw_weekends_count = len(rw_history)
        rw_pct = (rw_attacks_used_total / rw_attack_limit_total * 100) if rw_attack_limit_total > 0 else None
        rw_avg_gold = round(rw_capital_gold_total / rw_weekends_count) if rw_weekends_count > 0 else 0
        rw_avg_per_attack = round(rw_capital_gold_total / rw_attacks_used_total) if rw_attacks_used_total > 0 else 0

    return render(request, "player_detail.html", {
        "player": player,
        "notes": notes,
        "date_from": from_date or "",
        "date_to": to_date or "",
        "active_tab": tab,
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

        query += " ORDER BY COALESCE(ce.start_time, ce.created_at) DESC"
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
            raise HTTPException(status_code=404, detail=f"Válka s ID {war_id} nebyla nalezena.")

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
        deployed_count = sum(1 for p in participants if p["deployed"] == 1)
        mand_possible = sum(2 for p in participants if p["is_mandatory"] == 1)
        mand_used = sum(p["attacks_used"] for p in participants if p["is_mandatory"] == 1)
        mand_pct = (mand_used / mand_possible * 100) if mand_possible > 0 else None
        vol_attacks = sum(p["attacks_used"] for p in participants if p["deployed"] == 1 and p["is_mandatory"] == 0)
        missing_mand_attacks = sum((2 - p["attacks_used"]) for p in participants if p["is_mandatory"] == 1)

    return render(request, "cw_detail.html", {
        "war": war,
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

        query += " ORDER BY ce.season DESC, ce.created_at DESC"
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
            raise HTTPException(status_code=404, detail=f"CWL událost s ID {cwl_id} nebyla nalezena.")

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

        query += " ORDER BY cg.season DESC, cg.created_at DESC"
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

    return render(request, "cg_detail.html", {
        "event": event,
        "results": results,
        "completion_pct": pct,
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

        query += " ORDER BY re.start_time DESC"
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

        results = conn.execute("""
            SELECT 
                rr.*,
                p.name AS player_name,
                p.current_clan_tag
            FROM rw_results rr
            JOIN players p ON rr.player_tag = p.tag
            WHERE rr.rw_event_id = ?
            ORDER BY rr.capital_gold DESC, rr.attacks_used DESC, p.name COLLATE NOCASE ASC
        """, (rw_id,)).fetchall()

        total_gold = sum(r["capital_gold"] for r in results)
        total_attacks = sum(r["attacks_used"] for r in results)
        total_attack_limit = sum(r["attack_limit"] for r in results)
        avg_gold_per_attack = round(total_gold / total_attacks) if total_attacks > 0 else 0

    return render(request, "rw_detail.html", {
        "weekend": weekend,
        "results": results,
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

        # CTE dotaz pro výkonné a přesné spojení metrik bez kartézského součinu
        cw_date_clauses = []
        cw_params = []
        if compact_from:
            cw_date_clauses.append("COALESCE(substr(ce.start_time, 1, 8), substr(ce.preparation_start, 1, 8), replace(substr(ce.created_at, 1, 10), '-', '')) >= ?")
            cw_params.append(compact_from)
        if compact_to:
            cw_date_clauses.append("COALESCE(substr(ce.start_time, 1, 8), substr(ce.preparation_start, 1, 8), replace(substr(ce.created_at, 1, 10), '-', '')) <= ?")
            cw_params.append(compact_to)
        cw_where = ("WHERE " + " AND ".join(cw_date_clauses)) if cw_date_clauses else ""

        cwl_date_clauses = []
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
        if compact_from:
            cg_date_clauses.append("(replace(ce.season, '-', '') || '01') >= ?")
            cg_params.append(compact_from)
        if compact_to:
            cg_date_clauses.append("(replace(ce.season, '-', '') || '31') <= ?")
            cg_params.append(compact_to)
        cg_where = ("WHERE " + " AND ".join(cg_date_clauses)) if cg_date_clauses else ""

        rw_date_clauses = []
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
                    SUM(cr.points) AS cg_total_points
                FROM cg_results cr
                JOIN cg_events ce ON cr.cg_event_id = ce.id
                {cg_where}
                GROUP BY cr.player_tag
            ),
            rw_stats AS (
                SELECT 
                    rr.player_tag,
                    SUM(rr.attacks_used) AS rw_attacks_used,
                    SUM(rr.attack_limit) AS rw_attack_limit,
                    SUM(rr.capital_gold) AS rw_capital_gold,
                    COUNT(rr.id) AS rw_weekends_count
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

        # Doplnění vypočtených procent
        processed_players = []
        for r in raw_players:
            d = dict(r)
            # CW %
            if d["cw_mand_possible"] > 0:
                d["cw_pct"] = round((d["cw_mand_used"] / d["cw_mand_possible"]) * 100, 1)
            else:
                d["cw_pct"] = None

            # CWL %
            if d["cwl_deployed_count"] > 0:
                d["cwl_pct"] = round((d["cwl_attacks_done"] / d["cwl_deployed_count"]) * 100, 1)
            else:
                d["cwl_pct"] = None

            # RW %
            if d["rw_attack_limit"] > 0:
                d["rw_pct"] = round((d["rw_attacks_used"] / d["rw_attack_limit"]) * 100, 1)
            else:
                d["rw_pct"] = None

            processed_players.append(d)

    return render(request, "stats.html", {
        "players": processed_players,
        "clans": clans,
        "current_clan": normalized_clan,
        "date_from": from_date or "",
        "date_to": to_date or "",
        "total_count": len(processed_players),
    })


# --- Administrace (skrytý /admin portál pro vedení) ---

@app.get("/admin/login")
@app.head("/admin/login")
def admin_login_page(request: Request, next: Optional[str] = "/admin", error: Optional[str] = None):
    if is_admin_authenticated(request):
        return RedirectResponse(url=next or "/admin", status_code=303)
    return render(request, "admin_login.html", {"next": next or "/admin", "error": error})


@app.post("/admin/login")
async def admin_login_submit(request: Request):
    form = await request.form()
    password = form.get("password", "")
    next_url = form.get("next", "/admin") or "/admin"

    if password == ADMIN_PASSWORD:
        request.session["is_admin"] = True
        request.session["admin_user"] = "Vedení"
        return RedirectResponse(url=next_url, status_code=303)

    return render(
        request,
        "admin_login.html",
        {"next": next_url, "error": "Nesprávné administrátorské heslo."},
        status_code=401,
    )


@app.get("/admin/logout")
@app.post("/admin/logout")
def admin_logout(request: Request):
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

        players = conn.execute("""
            SELECT p.tag, p.name, p.is_active, c.name AS clan_name
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            ORDER BY 
                p.is_active DESC,
                CASE WHEN p.current_clan_tag = '#208JPY02U' THEN 0 WHEN p.current_clan_tag = '#2YVQ9J2Y2' THEN 1 ELSE 2 END,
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
    author = (form.get("author") or "Vedení").strip()
    content = (form.get("content") or "").strip()

    if not player_tag or not content:
        return RedirectResponse(url="/admin/notes?error=missing_data", status_code=303)

    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_db() as conn:
        cursor = conn.execute(
            "INSERT INTO player_notes (player_tag, author, content, created_at) VALUES (?, ?, ?, ?)",
            (player_tag, author, content, ts),
        )
        note_id = cursor.lastrowid
        log_audit(
            conn,
            request.session.get("admin_user", "Vedení"),
            "player_notes",
            str(note_id),
            old_value=None,
            new_value=f"Hráč: {player_tag}, Autor: {author}, Obsah: {content}",
            reason="Přidána poznámka k hráči",
        )
        conn.commit()

    return RedirectResponse(url="/admin/notes?success=created", status_code=303)


@app.post("/admin/notes/delete/{note_id}")
def admin_notes_delete(request: Request, note_id: int):
    auth_check = require_admin(request)
    if auth_check:
        return auth_check

    with get_db() as conn:
        note = conn.execute("SELECT * FROM player_notes WHERE id = ?", (note_id,)).fetchone()
        if note:
            conn.execute("DELETE FROM player_notes WHERE id = ?", (note_id,))
            log_audit(
                conn,
                request.session.get("admin_user", "Vedení"),
                "player_notes",
                str(note_id),
                old_value=f"Hráč: {note['player_tag']}, Autor: {note['author']}, Obsah: {note['content']}",
                new_value=None,
                reason="Smazána poznámka k hráči",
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

        old_desc = f"povinnost={old_row['is_mandatory']}, útoky={old_row['attacks_used']}, pozn={old_row['note']}, override={old_row['manual_override']}"
        new_desc = f"povinnost={is_mandatory}, útoky={attacks_used}, pozn={note}, override={manual_override}"
        log_audit(
            conn,
            request.session.get("admin_user", "Vedení"),
            "cw_participants",
            str(participant_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Ruční úprava CW (hráč {old_row['player_tag']})",
        )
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

        old_desc = f"nasazen={old_row['deployed']}, útok={old_row['attack_done']}, pozn={old_row['note']}, override={old_row['manual_override']}"
        new_desc = f"nasazen={deployed}, útok={attack_done}, pozn={note}, override={manual_override}"
        log_audit(
            conn,
            request.session.get("admin_user", "Vedení"),
            "cwl_participants",
            str(participant_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Ruční úprava CWL (hráč {old_row['player_tag']})",
        )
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

        old_desc = f"útoky={old_row['attacks_used']}/{old_row['attack_limit']}, zlato={old_row['capital_gold']}, pozn={old_row['note']}, override={old_row['manual_override']}"
        new_desc = f"útoky={attacks_used}/{attack_limit}, zlato={capital_gold}, pozn={note}, override={manual_override}"
        log_audit(
            conn,
            request.session.get("admin_user", "Vedení"),
            "rw_results",
            str(result_id),
            old_value=old_desc,
            new_value=new_desc,
            reason=f"Ruční úprava RW (hráč {old_row['player_tag']})",
        )
        conn.commit()

    redirect_url = f"/admin/overrides?event_type=rw&event_id={event_id}&success=updated"
    return RedirectResponse(url=redirect_url, status_code=303)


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
        events = conn.execute("""
            SELECT ce.*, c.name AS clan_name,
                   (SELECT COUNT(*) FROM cg_results WHERE cg_event_id = ce.id) AS results_count,
                   (SELECT COUNT(*) FROM cg_unmatched WHERE cg_event_id = ce.id AND resolved = 0) AS unresolved_count
            FROM cg_events ce
            LEFT JOIN clans c ON ce.clan_tag = c.tag
            ORDER BY ce.id DESC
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
        players = conn.execute("""
            SELECT p.tag, p.name, p.current_clan_tag, c.name AS clan_name
            FROM players p
            LEFT JOIN clans c ON p.current_clan_tag = c.tag
            ORDER BY 
                p.is_active DESC,
                CASE WHEN p.current_clan_tag = '#208JPY02U' THEN 0 WHEN p.current_clan_tag = '#2YVQ9J2Y2' THEN 1 ELSE 2 END,
                p.name COLLATE NOCASE ASC
        """).fetchall()

    return render(request, "admin_cg_import.html", {
        "clans": clans,
        "events": events,
        "unmatched_items": unmatched_items,
        "players": players,
        "success": success,
        "matched": matched,
        "unmatched": unmatched,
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

        log_audit(
            conn,
            request.session.get("admin_user", "Vedení"),
            "cg_events",
            str(cg_id),
            old_value=None,
            new_value=f"Sezóna: {season}, Klan: {clan_tag}, Body: {clan_total_points}/{target_points}, Spárováno: {matched_count}, Nespárováno: {unmatched_count}",
            reason="Import Clan Games z Discordu (ClashPerk)",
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

        log_audit(
            conn,
            request.session.get("admin_user", "Vedení"),
            "cg_unmatched",
            str(unmatched_id),
            old_value=f"Text: {item['raw_name']}, Body: {points}",
            new_value=f"Přiřazeno k tagu {player_tag}",
            reason="Ruční spárování neznámého hráče z CG",
        )
        conn.commit()

    return RedirectResponse(url="/admin/cg-import?success=resolved", status_code=303)



# --- 404 a chybové stránky ---

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return render(
        request,
        "404.html",
        {"detail": exc.detail},
        status_code=exc.status_code,
    )
