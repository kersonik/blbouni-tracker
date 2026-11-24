import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

# Načtení proměnných prostředí
load_dotenv("/var/www/blbouni/.env")
DB_PATH = os.getenv("DB_PATH", "/var/www/blbouni/data/coc.db")

app = FastAPI(title="Klanová kronika Clash of Clans", docs_url=None, redoc_url=None)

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


def render(request: Request, template_name: str, context: Optional[dict] = None, status_code: int = 200):
    """Pomocná funkce pro bezpečné vykreslení šablon kompatibilní s novou verzí Starlette."""
    ctx = context or {}
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=ctx,
        status_code=status_code,
    )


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


def get_all_clans(conn):
    # Hlavní klan BLBOUNI (#208JPY02U) musí být vždy první, poté BÉČKO BLBOUNI a další
    return conn.execute("""
        SELECT * FROM clans 
        ORDER BY CASE WHEN tag = '#208JPY02U' OR name = 'BLBOUNI' THEN 0 ELSE 1 END, name ASC
    """).fetchall()


# --- Routy aplikace ---

@app.get("/")
def page_index(request: Request):
    """1. Hlavní stránka (Přehled)"""
    with get_db() as conn:
        # Přehled klanů s počtem aktivních a celkových členů
        clans = conn.execute("""
            SELECT 
                c.*,
                (SELECT COUNT(*) FROM players WHERE current_clan_tag = c.tag AND is_active = 1) AS active_members,
                (SELECT COUNT(*) FROM players WHERE current_clan_tag = c.tag) AS total_members
            FROM clans c
            ORDER BY CASE WHEN c.tag = '#208JPY02U' OR c.name = 'BLBOUNI' THEN 0 ELSE 1 END, c.name ASC
        """).fetchall()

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

    return render(request, "cw_list.html", {
        "wars": wars,
        "clans": clans,
        "current_clan": normalized_clan,
        "current_state": state or "",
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


# --- 404 a chybové stránky ---

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return render(
        request,
        "404.html",
        {"detail": exc.detail},
        status_code=exc.status_code,
    )
