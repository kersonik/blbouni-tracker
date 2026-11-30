import os
import sys
import time
import sqlite3
import traceback
from datetime import datetime, timezone
from urllib.parse import quote
import httpx
from dotenv import load_dotenv

load_dotenv("/var/www/blbouni/.env")

API_TOKEN = os.getenv("COC_API_TOKEN")
CLAN_TAGS = [t.strip() for t in os.getenv("CLAN_TAGS", "").split(",") if t.strip()]
DB_PATH = os.getenv("DB_PATH", "/var/www/blbouni/data/coc.db")
BASE_URL = "https://api.clashofclans.com/v1"
ERROR_WEBHOOK_RATE_LIMIT_SECONDS = 600
_WEBHOOK_LAST_SENT: dict[tuple[str, str, str], float] = {}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cg_baselines (
            season TEXT,
            player_tag TEXT,
            start_points INTEGER,
            captured_at TEXT,
            PRIMARY KEY (season, player_tag)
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

    player_cols = {row[1] for row in conn.execute("PRAGMA table_info(players)").fetchall()}
    if player_cols:
        if "role" not in player_cols:
            conn.execute("ALTER TABLE players ADD COLUMN role TEXT")
        if "town_hall" not in player_cols:
            conn.execute("ALTER TABLE players ADD COLUMN town_hall INTEGER")

    rw_cols = {row[1] for row in conn.execute("PRAGMA table_info(rw_events)").fetchall()}
    if rw_cols and "expected_members_count" not in rw_cols:
        conn.execute("ALTER TABLE rw_events ADD COLUMN expected_members_count INTEGER")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    init_db(conn)
    return conn


def log_sync(conn, clan_tag: str, scope: str, status: str, message: str = ""):
    conn.execute(
        "INSERT INTO sync_logs (clan_tag, scope, status, message, created_at) VALUES (?, ?, ?, ?, ?)",
        (clan_tag, scope, status, message, now_iso()),
    )


def _send_error_webhook(level: str, message: str, tb: str = "", path: str = ""):
    webhook_url = os.getenv("ERROR_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return

    now_mono = time.monotonic()
    signature = (level or "ERROR", path or "", (message or "")[:120])
    last_sent = _WEBHOOK_LAST_SENT.get(signature)
    if last_sent is not None and (now_mono - last_sent) < ERROR_WEBHOOK_RATE_LIMIT_SECONDS:
        return

    # Prune stale rate-limit entries if the cache grows
    if len(_WEBHOOK_LAST_SENT) > 500:
        cutoff = now_mono - ERROR_WEBHOOK_RATE_LIMIT_SECONDS
        for k in [key for key, ts_val in _WEBHOOK_LAST_SENT.items() if ts_val < cutoff]:
            del _WEBHOOK_LAST_SENT[k]

    _WEBHOOK_LAST_SENT[signature] = now_mono

    parts = [f"**[blbouni-worker] {level}**"]
    if path:
        parts[0] += f" `{path}`"
    if message:
        parts.append(message[:500])
    if tb:
        parts.append(f"```{tb[-800:]}```")
    payload = {"content": "\n".join(parts)[:1950]}

    try:
        httpx.post(webhook_url, json=payload, timeout=5.0)
    except Exception as exc:
        print(f"[{now_iso()}] Failed to send ERROR_WEBHOOK_URL notification: {exc}", file=sys.stderr)


def log_error(conn, level: str, message: str, tb: str = "", path: str = "", ip_address: str = ""):
    """Persist a worker error/warning to error_logs and optionally notify via Discord webhook."""
    conn.execute(
        """
        INSERT INTO error_logs (source, level, message, traceback, path, ip_address, created_at)
        VALUES ('worker', ?, ?, ?, ?, ?, ?)
        """,
        (level, message, tb, path, ip_address, now_iso()),
    )
    _send_error_webhook(level, message, tb=tb, path=path)


def _snippet(data) -> str:
    if data is None:
        return ""
    text = data if isinstance(data, str) else str(data)
    return text.replace("\n", " ").strip()[:300]


def _log_coc_http_error(conn, clan_tag: str, scope: str, path: str, code: int, data, subject: str = ""):
    """Log CoC API HTTP errors (401, 403, 429, 5xx) to error_logs in addition to sync_logs."""
    snippet = _snippet(data)
    prefix = f"{subject} " if subject else ""
    log_sync(conn, clan_tag, scope, "error", f"{prefix}HTTP {code}: {snippet[:200]}")
    if code in (401, 403, 429) or code >= 500:
        level = "WARNING" if code == 429 else "ERROR"
        msg = f"CoC API {prefix}HTTP {code} ({clan_tag}): {snippet}"
        log_error(conn, level, msg, path=path)


def _record_unhandled_exception(conn, clan_tag: str, scope: str, path: str, exc: Exception, tb: str):
    """Safely record an unhandled exception to sync_logs and error_logs."""
    try:
        conn.rollback()
    except Exception:
        pass
    try:
        log_sync(conn, clan_tag, scope, "error", str(exc)[:500])
        log_error(conn, "ERROR", f"Unhandled exception in {path} ({clan_tag}): {exc}", tb=tb, path=path)
        conn.commit()
    except Exception as log_exc:
        print(f"[{now_iso()}] Failed to record exception for {path} ({clan_tag}): {log_exc}\n{tb}", file=sys.stderr)


def api_get(client: httpx.Client, path: str):
    resp = client.get(f"{BASE_URL}{path}")
    if resp.status_code == 200:
        return 200, resp.json()
    return resp.status_code, resp.text


def sync_clan_and_members(conn, client: httpx.Client, clan_tag: str) -> list[dict]:
    enc = quote(clan_tag, safe="")
    clan_path = f"/clans/{enc}"
    try:
        code, clan_data = api_get(client, clan_path)
        if code != 200:
            _log_coc_http_error(conn, clan_tag, "clan", clan_path, code, clan_data)
            conn.commit()
            return []

        ts = now_iso()
        conn.execute(
            """
            INSERT INTO clans (tag, name, is_war_log_public, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(tag) DO UPDATE SET
                name = excluded.name,
                is_war_log_public = excluded.is_war_log_public,
                updated_at = excluded.updated_at
            """,
            (clan_data["tag"], clan_data["name"], int(clan_data.get("isWarLogPublic", False)), ts),
        )

        # Snapshot stávajících aktivních členů před úpravou tabulky players
        db_active_rows = conn.execute(
            "SELECT tag, name, role, town_hall FROM players WHERE current_clan_tag = ? AND is_active = 1",
            (clan_tag,),
        ).fetchall()
        db_active_map = {row["tag"]: row for row in db_active_rows}
        had_existing_active = len(db_active_map) > 0

        members = clan_data.get("memberList", [])
        active_tags = []

        for m in members:
            ptag = m["tag"]
            pname = m["name"]
            active_tags.append(ptag)

            # Stažení detailu hráče kvůli warPreference a Games Champion
            player_path = f"/players/{quote(ptag, safe='')}"
            pcode, pdata = api_get(client, player_path)
            war_pref = None
            cg_points = 0
            if pcode == 200:
                war_pref = pdata.get("warPreference")
                for ach in pdata.get("achievements", []):
                    if ach.get("name") == "Games Champion":
                        cg_points = ach.get("value", 0)
                        break
            elif pcode in (401, 403, 429) or pcode >= 500:
                _log_coc_http_error(conn, clan_tag, "player", player_path, pcode, pdata, subject=f"Player {ptag}")

            # CoC API používá 'admin' pro Elder
            pdata_dict = pdata if pcode == 200 and isinstance(pdata, dict) else {}
            raw_role = m.get("role") or pdata_dict.get("role")
            new_role = "elder" if raw_role == "admin" else raw_role
            new_th = m.get("townHallLevel")
            if new_th is None:
                new_th = pdata_dict.get("townHallLevel")

            if had_existing_active and ptag not in db_active_map:
                prev_player = conn.execute(
                    """
                    SELECT p.current_clan_tag, c.name AS clan_name
                    FROM players p
                    LEFT JOIN clans c ON c.tag = p.current_clan_tag
                    WHERE p.tag = ?
                    """,
                    (ptag,),
                ).fetchone()
                old_clan_val = None
                if prev_player and prev_player["current_clan_tag"] and prev_player["current_clan_tag"] != clan_tag:
                    old_clan_val = prev_player["clan_name"] or prev_player["current_clan_tag"]
                th_disp = new_th if new_th is not None else "?"
                role_disp = new_role or "?"
                conn.execute(
                    """
                    INSERT INTO membership_events (clan_tag, player_tag, player_name, event_type, old_value, new_value, created_at)
                    VALUES (?, ?, ?, 'join', ?, ?, ?)
                    """,
                    (clan_tag, ptag, pname, old_clan_val, f"TH {th_disp}, role: {role_disp}", ts),
                )
            elif ptag in db_active_map:
                old_role = db_active_map[ptag]["role"]
                if old_role and new_role and old_role != new_role:
                    conn.execute(
                        """
                        INSERT INTO membership_events (clan_tag, player_tag, player_name, event_type, old_value, new_value, created_at)
                        VALUES (?, ?, ?, 'role_change', ?, ?, ?)
                        """,
                        (clan_tag, ptag, pname, old_role, new_role, ts),
                    )

            conn.execute(
                """
                INSERT INTO players (tag, name, current_clan_tag, first_seen_at, last_seen_at, is_active, last_war_preference, cg_achievement_points, role, town_hall)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(tag) DO UPDATE SET
                    name = excluded.name,
                    current_clan_tag = excluded.current_clan_tag,
                    last_seen_at = excluded.last_seen_at,
                    is_active = 1,
                    last_war_preference = COALESCE(excluded.last_war_preference, players.last_war_preference),
                    cg_achievement_points = CASE WHEN excluded.cg_achievement_points > 0 THEN excluded.cg_achievement_points ELSE players.cg_achievement_points END,
                    role = COALESCE(excluded.role, players.role),
                    town_hall = COALESCE(excluded.town_hall, players.town_hall)
                """,
                (ptag, pname, clan_tag, ts, ts, war_pref, cg_points, new_role, new_th),
            )

        # Archivace hráčů, kteří odešli z tohoto klanu
        if active_tags:
            active_tag_set = set(active_tags)
            placeholders = ",".join("?" for _ in active_tags)
            conn.execute(
                f"UPDATE players SET is_active = 0 WHERE current_clan_tag = ? AND tag NOT IN ({placeholders})",
                [clan_tag, *active_tags],
            )
            for ptag, old_row in db_active_map.items():
                if ptag not in active_tag_set:
                    old_th = old_row["town_hall"]
                    old_role = old_row["role"]
                    old_val = f"TH {old_th if old_th is not None else '?'}, role: {old_role or '?'}"
                    conn.execute(
                        """
                        INSERT INTO membership_events (clan_tag, player_tag, player_name, event_type, old_value, new_value, created_at)
                        VALUES (?, ?, ?, 'leave', ?, NULL, ?)
                        """,
                        (clan_tag, ptag, old_row["name"], old_val, ts),
                    )

        log_sync(conn, clan_tag, "members", "ok", f"Synchronizováno {len(active_tags)} členů")
        conn.commit()
        return members
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "members", clan_path, exc, traceback.format_exc())
        return []


def update_missed_attacks_for_cw(conn, cw_event_id: int):
    """Upsert missed_attacks rows for an ended regular Clan War without overwriting excuse fields."""
    cw = conn.execute(
        "SELECT id, clan_tag, state, opponent_name, end_time, created_at FROM cw_events WHERE id = ?",
        (cw_event_id,),
    ).fetchone()
    if not cw or cw["state"] != "warEnded":
        return

    # Smazat případné starší neplatné záznamy pro hráče, kteří neměli povinnost útočit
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

    war_end_time = cw["end_time"] or cw["created_at"] or now_iso()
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
                cw_event_id,
                cw["clan_tag"],
                r["player_tag"],
                r["player_name"],
                cw["opponent_name"],
                attacks_used,
                attacks_missed,
                r["war_preference"],
                war_end_time,
            ),
        )


def update_missed_attacks_for_cwl(conn, battle_id: int):
    """Upsert missed_attacks rows for an ended CWL battle without overwriting excuse fields."""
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

    # Smazat případné starší neplatné záznamy pro hráče, kteří byli odnasazeni nebo útok doplnili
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

    war_end_time = battle["end_time"] or battle["event_created_at"] or now_iso()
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
                battle_id,
                battle["clan_tag"],
                r["player_tag"],
                r["player_name"],
                battle["opponent_name"],
                battle["round_number"],
                attacks_used,
                attacks_missed,
                war_end_time,
            ),
        )


def backfill_missed_attacks(conn):
    """Backfill missed_attacks for all existing ended CW and CWL battles in the database."""
    cw_rows = conn.execute("SELECT id FROM cw_events WHERE state = 'warEnded'").fetchall()
    for row in cw_rows:
        update_missed_attacks_for_cw(conn, row["id"])

    cwl_rows = conn.execute("SELECT id FROM cwl_battles WHERE state = 'warEnded'").fetchall()
    for row in cwl_rows:
        update_missed_attacks_for_cwl(conn, row["id"])
    conn.commit()


def _close_stale_cw_events(conn, clan_tag: str, exclude_war_uid: str = ""):
    """Uzavře otevřené války klanu (preparation/inWar), kterým již uplynul end_time a API už přešlo na další válku/notInWar."""
    now_compact = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    rows = conn.execute(
        """
        SELECT id, war_uid, end_time
        FROM cw_events
        WHERE clan_tag = ? AND state IN ('preparation', 'inWar') AND war_uid != ?
        """,
        (clan_tag, exclude_war_uid),
    ).fetchall()
    for row in rows:
        end_digits = "".join(c for c in str(row["end_time"] or "") if c.isdigit())[:14]
        if end_digits and len(end_digits) >= 12 and end_digits.ljust(14, "0") <= now_compact:
            conn.execute("UPDATE cw_events SET state = 'warEnded', pref_locked = 1 WHERE id = ?", (row["id"],))
            update_missed_attacks_for_cw(conn, row["id"])


def sync_current_war(conn, client: httpx.Client, clan_tag: str) -> bool:
    enc = quote(clan_tag, safe="")
    cw_path = f"/clans/{enc}/currentwar"
    try:
        code, data = api_get(client, cw_path)
        if code == 403:
            log_sync(conn, clan_tag, "cw", "skipped", "Public War Log je vypnutý (HTTP 403)")
            conn.commit()
            return False
        if code != 200:
            _log_coc_http_error(conn, clan_tag, "cw", cw_path, code, data)
            conn.commit()
            return False

        state = data.get("state", "notInWar")
        if state == "notInWar":
            _close_stale_cw_events(conn, clan_tag)
            log_sync(conn, clan_tag, "cw", "ok", "Klan momentálně není ve válce")
            conn.commit()
            return False

        opp = data.get("opponent", {})
        prep_start = data.get("preparationStartTime", "")
        war_uid = f"{clan_tag}_{prep_start}_{opp.get('tag', 'UNKNOWN')}"
        _close_stale_cw_events(conn, clan_tag, exclude_war_uid=war_uid)
        ts = now_iso()

        conn.execute(
            """
            INSERT INTO cw_events (clan_tag, war_uid, state, team_size, opponent_tag, opponent_name, preparation_start, start_time, end_time, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(war_uid) DO UPDATE SET
                state = excluded.state,
                start_time = excluded.start_time,
                end_time = excluded.end_time
            """,
            (
                clan_tag, war_uid, state, data.get("teamSize"),
                opp.get("tag"), opp.get("name"), prep_start,
                data.get("startTime"), data.get("endTime"), ts
            ),
        )

        ev = conn.execute("SELECT id, pref_locked FROM cw_events WHERE war_uid = ?", (war_uid,)).fetchone()
        cw_id = ev["id"]
        pref_locked = ev["pref_locked"]

        roster = {m["tag"]: m for m in data.get("clan", {}).get("members", [])}
        clan_players = conn.execute(
            "SELECT tag, last_war_preference FROM players WHERE current_clan_tag = ? AND is_active = 1",
            (clan_tag,),
        ).fetchall()

        # Sjednocení aktivních členů klanu a nasazených v soupisce
        all_tags = {p["tag"]: p["last_war_preference"] for p in clan_players}
        for rtag, rdata in roster.items():
            if rtag not in all_tags:
                conn.execute(
                    "INSERT OR IGNORE INTO players (tag, name, current_clan_tag, first_seen_at, last_seen_at, is_active) VALUES (?, ?, ?, ?, ?, 1)",
                    (rtag, rdata["name"], clan_tag, ts, ts),
                )
                all_tags[rtag] = None

        for ptag, current_pref in all_tags.items():
            deployed = 1 if ptag in roster else 0
            attacks_used = len(roster[ptag].get("attacks", [])) if deployed else 0
            a1 = 1 if attacks_used >= 1 else 0
            a2 = 1 if attacks_used >= 2 else 0

            existing = conn.execute(
                "SELECT war_preference, pref_verified, manual_override FROM cw_participants WHERE cw_event_id = ? AND player_tag = ?",
                (cw_id, ptag),
            ).fetchone()

            if existing and existing["manual_override"]:
                continue

            # Během preparation aktualizujeme snapshot preference; po startu války ho zamkneme
            if state == "preparation" and not pref_locked:
                war_pref = current_pref
                pref_verified = 1 if war_pref in ("in", "out") else 0
            elif existing and existing["pref_verified"]:
                war_pref = existing["war_preference"]
                pref_verified = 1
            else:
                # Válka byla zachycena až po startu – preference není historicky ověřená
                war_pref = None
                pref_verified = 0

            is_mandatory = 1 if (deployed == 1 and war_pref == "in" and pref_verified == 1) else 0

            conn.execute(
                """
                INSERT INTO cw_participants (cw_event_id, player_tag, war_preference, pref_verified, deployed, is_mandatory, attack_1_done, attack_2_done, attacks_used, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cw_event_id, player_tag) DO UPDATE SET
                    war_preference = excluded.war_preference,
                    pref_verified = excluded.pref_verified,
                    deployed = excluded.deployed,
                    is_mandatory = excluded.is_mandatory,
                    attack_1_done = excluded.attack_1_done,
                    attack_2_done = excluded.attack_2_done,
                    attacks_used = excluded.attacks_used,
                    updated_at = excluded.updated_at
                WHERE cw_participants.manual_override = 0
                """,
                (cw_id, ptag, war_pref, pref_verified, deployed, is_mandatory, a1, a2, attacks_used, ts),
            )

        if state in ("inWar", "warEnded") and not pref_locked:
            conn.execute("UPDATE cw_events SET pref_locked = 1 WHERE id = ?", (cw_id,))

        if state == "warEnded":
            update_missed_attacks_for_cw(conn, cw_id)

        log_sync(conn, clan_tag, "cw", "ok", f"Stav: {state}, soupeř: {opp.get('name')}, nasazeno: {len(roster)}")
        conn.commit()
        return state in ("preparation", "inWar")
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "cw", cw_path, exc, traceback.format_exc())
        return False


def sync_raid_weekends(conn, client: httpx.Client, clan_tag: str):
    enc = quote(clan_tag, safe="")
    rw_path = f"/clans/{enc}/capitalraidseasons?limit=5"
    try:
        code, data = api_get(client, rw_path)
        if code != 200:
            _log_coc_http_error(conn, clan_tag, "rw", rw_path, code, data)
            conn.commit()
            return

        ts = now_iso()
        active_members_cnt = conn.execute(
            "SELECT COUNT(*) FROM players WHERE current_clan_tag = ? AND is_active = 1",
            (clan_tag,),
        ).fetchone()[0]
        items = data.get("items", [])
        for season in items:
            start_t = season["startTime"]
            end_t = season["endTime"]
            has_members = 1 if season.get("members") else 0
            expected_cnt = active_members_cnt if has_members else None
            conn.execute(
                """
                INSERT INTO rw_events (clan_tag, start_time, end_time, state, capital_total_loot, expected_members_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(clan_tag, start_time) DO UPDATE SET
                    state = excluded.state,
                    capital_total_loot = excluded.capital_total_loot,
                    expected_members_count = CASE
                        WHEN excluded.expected_members_count IS NOT NULL AND (rw_events.state != 'ended' OR rw_events.expected_members_count IS NULL)
                        THEN excluded.expected_members_count
                        ELSE rw_events.expected_members_count
                    END
                """,
                (clan_tag, start_t, end_t, season.get("state"), season.get("capitalTotalLoot", 0), expected_cnt, ts),
            )
            rw_id = conn.execute(
                "SELECT id FROM rw_events WHERE clan_tag = ? AND start_time = ?",
                (clan_tag, start_t),
            ).fetchone()["id"]

            for m in season.get("members", []):
                ptag = m["tag"]
                conn.execute(
                    "INSERT OR IGNORE INTO players (tag, name, current_clan_tag, first_seen_at, last_seen_at, is_active) VALUES (?, ?, ?, ?, ?, 0)",
                    (ptag, m["name"], clan_tag, ts, ts),
                )
                limit = m.get("attackLimit", 5) + m.get("bonusAttackLimit", 0)
                conn.execute(
                    """
                    INSERT INTO rw_results (rw_event_id, player_tag, attacks_used, attack_limit, capital_gold, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rw_event_id, player_tag) DO UPDATE SET
                        attacks_used = excluded.attacks_used,
                        attack_limit = excluded.attack_limit,
                        capital_gold = excluded.capital_gold,
                        updated_at = excluded.updated_at
                    WHERE rw_results.manual_override = 0
                    """,
                    (rw_id, ptag, m.get("attacks", 0), limit, m.get("capitalResourcesLooted", 0), ts),
                )

        log_sync(conn, clan_tag, "rw", "ok", f"Zpracováno {len(items)} Raid Weekendů")
        conn.commit()
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "rw", rw_path, exc, traceback.format_exc())


def sync_cwl(conn, client: httpx.Client, clan_tag: str) -> bool:
    enc = quote(clan_tag, safe="")
    cwl_path = f"/clans/{enc}/currentwar/leaguegroup"
    try:
        code, data = api_get(client, cwl_path)
        if code in (403, 404):
            log_sync(conn, clan_tag, "cwl", "skipped", f"CWL není aktivní nebo není dostupná (HTTP {code})")
            conn.commit()
            return False
        if code != 200:
            _log_coc_http_error(conn, clan_tag, "cwl", cwl_path, code, data)
            conn.commit()
            return False

        season = data.get("season")
        if not season:
            log_sync(conn, clan_tag, "cwl", "error", "Chybí údaj o sezóně CWL")
            conn.commit()
            return False

        ts = now_iso()
        conn.execute(
            """
            INSERT INTO cwl_events (clan_tag, season, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(clan_tag, season) DO NOTHING
            """,
            (clan_tag, season, ts),
        )
        ev = conn.execute(
            "SELECT id FROM cwl_events WHERE clan_tag = ? AND season = ?",
            (clan_tag, season),
        ).fetchone()
        cwl_id = ev["id"]

        rounds = data.get("rounds", [])
        processed_battles = 0
        cwl_active = False

        for r_idx, round_item in enumerate(rounds, start=1):
            war_tags = round_item.get("warTags", [])
            for war_tag in war_tags:
                if not war_tag or war_tag == "#0":
                    continue

                existing_battle = conn.execute(
                    "SELECT id, state FROM cwl_battles WHERE war_tag = ?",
                    (war_tag,),
                ).fetchone()
                if existing_battle and existing_battle["state"] == "warEnded":
                    processed_battles += 1
                    continue

                war_path = f"/clanwarleagues/wars/{quote(war_tag, safe='')}"
                wcode, wdata = api_get(client, war_path)
                if wcode != 200:
                    if wcode in (401, 403, 429) or wcode >= 500:
                        _log_coc_http_error(conn, clan_tag, "cwl", war_path, wcode, wdata, subject=f"CWL war {war_tag}")
                    continue

                clan_obj = wdata.get("clan", {})
                opp_obj = wdata.get("opponent", {})

                if clan_obj.get("tag") == clan_tag:
                    our_team = clan_obj
                    opp_team = opp_obj
                elif opp_obj.get("tag") == clan_tag:
                    our_team = opp_obj
                    opp_team = clan_obj
                else:
                    # Zápas cizích klanů ve skupině CWL
                    continue

                opp_tag = opp_team.get("tag")
                opp_name = opp_team.get("name")
                state = wdata.get("state")
                if state in ("preparation", "inWar"):
                    cwl_active = True

                start_time = wdata.get("startTime")
                end_time = wdata.get("endTime")

                conn.execute(
                    """
                    INSERT INTO cwl_battles (cwl_event_id, war_tag, round_number, state, opponent_tag, opponent_name, start_time, end_time)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(war_tag) DO UPDATE SET
                        round_number = excluded.round_number,
                        state = excluded.state,
                        opponent_tag = excluded.opponent_tag,
                        opponent_name = excluded.opponent_name,
                        start_time = excluded.start_time,
                        end_time = excluded.end_time
                    """,
                    (cwl_id, war_tag, r_idx, state, opp_tag, opp_name, start_time, end_time),
                )
                battle = conn.execute(
                    "SELECT id FROM cwl_battles WHERE war_tag = ?",
                    (war_tag,),
                ).fetchone()
                battle_id = battle["id"]
                processed_battles += 1

                for m in our_team.get("members", []):
                    ptag = m.get("tag")
                    if not ptag:
                        continue
                    pname = m.get("name", "Neznámý")
                    conn.execute(
                        "INSERT OR IGNORE INTO players (tag, name, current_clan_tag, first_seen_at, last_seen_at, is_active) VALUES (?, ?, ?, ?, ?, 1)",
                        (ptag, pname, clan_tag, ts, ts),
                    )
                    attacks = m.get("attacks", [])
                    attack_done = 1 if len(attacks) > 0 else 0

                    existing = conn.execute(
                        "SELECT manual_override FROM cwl_participants WHERE battle_id = ? AND player_tag = ?",
                        (battle_id, ptag),
                    ).fetchone()

                    if existing and existing["manual_override"]:
                        continue

                    conn.execute(
                        """
                        INSERT INTO cwl_participants (battle_id, player_tag, deployed, attack_done, updated_at)
                        VALUES (?, ?, 1, ?, ?)
                        ON CONFLICT(battle_id, player_tag) DO UPDATE SET
                            deployed = excluded.deployed,
                            attack_done = excluded.attack_done,
                            updated_at = excluded.updated_at
                        WHERE cwl_participants.manual_override = 0
                        """,
                        (battle_id, ptag, attack_done, ts),
                    )

                if state == "warEnded":
                    update_missed_attacks_for_cwl(conn, battle_id)

        log_sync(conn, clan_tag, "cwl", "ok", f"CWL sezóna {season}, zpracováno {processed_battles} našich kol")
        conn.commit()
        return cwl_active
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "cwl", cwl_path, exc, traceback.format_exc())
        return False


def get_cg_phase(now_dt: datetime) -> tuple[str, str]:
    """
    Clan Games probíhají vždy od 22. dne v měsíci (08:00 UTC) do 28. dne v měsíci (08:00 UTC).
    - 'pre': od 20. dne (00:00 UTC) do 22. dne (08:00 UTC) - průběžné ukládání čisté pre-CG baseline.
    - 'active': od 22. dne (08:00 UTC) do 28. dne (08:15 UTC) - sběr CG výsledků bez přepisování baseline.
    - 'inactive': mimo CG okno.
    """
    season = now_dt.strftime("%Y-%m")
    try:
        pre_start = now_dt.replace(day=20, hour=0, minute=0, second=0, microsecond=0)
        start_window = now_dt.replace(day=22, hour=8, minute=0, second=0, microsecond=0)
        end_window = now_dt.replace(day=28, hour=8, minute=15, second=0, microsecond=0)
    except ValueError:
        return "inactive", season

    if pre_start <= now_dt < start_window:
        return "pre", season
    if start_window <= now_dt <= end_window:
        return "active", season
    return "inactive", season


def is_cg_window_active(now_dt: datetime) -> tuple[bool, str]:
    """Vrací (is_active, season_str např. '2026-11') pro aktivní CG okno."""
    phase, season = get_cg_phase(now_dt)
    return (phase == "active"), season


def sync_clan_games(conn, clan_tag: str):
    try:
        now_dt = datetime.now(timezone.utc)
        phase, season = get_cg_phase(now_dt)
        if phase == "inactive":
            return

        ts = now_iso()

        # Načtení aktivních členů klanu s jejich body Games Champion
        players = conn.execute(
            """
            SELECT tag, cg_achievement_points 
            FROM players 
            WHERE current_clan_tag = ? AND is_active = 1
            """,
            (clan_tag,),
        ).fetchall()

        # Fáze 'pre' (20. 00:00 - 22. 08:00 UTC): průběžně aktualizovat pre-CG baseline před startem
        if phase == "pre":
            for p in players:
                ptag = p["tag"]
                current_cg_pts = p["cg_achievement_points"] or 0
                conn.execute(
                    """
                    INSERT INTO cg_baselines (season, player_tag, start_points, captured_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(season, player_tag) DO UPDATE SET
                        start_points = excluded.start_points,
                        captured_at = excluded.captured_at
                    """,
                    (season, ptag, current_cg_pts, ts),
                )
            conn.commit()
            return

        # Fáze 'active' (22. 08:00 - 28. 08:15 UTC):
        # 1. Zajištění existence cg_events pro klan a danou sezónu
        conn.execute(
            """
            INSERT INTO cg_events (clan_tag, season, target_points, created_at)
            VALUES (?, ?, 50000, ?)
            ON CONFLICT(clan_tag, season) DO NOTHING
            """,
            (clan_tag, season, ts),
        )
        ev = conn.execute(
            "SELECT id, clan_total_points FROM cg_events WHERE clan_tag = ? AND season = ?",
            (clan_tag, season),
        ).fetchone()
        cg_id = ev["id"]

        updated_count = 0

        for p in players:
            ptag = p["tag"]
            current_cg_pts = p["cg_achievement_points"] or 0

            # Krok 1: Uložit počáteční body do cg_baselines pouze pokud ještě neexistují (INSERT OR IGNORE)
            conn.execute(
                """
                INSERT OR IGNORE INTO cg_baselines (season, player_tag, start_points, captured_at)
                VALUES (?, ?, ?, ?)
                """,
                (season, ptag, current_cg_pts, ts),
            )

            # Načíst uloženou výchozí baseline
            base_row = conn.execute(
                "SELECT start_points FROM cg_baselines WHERE season = ? AND player_tag = ?",
                (season, ptag),
            ).fetchone()
            start_pts = base_row["start_points"] if base_row else current_cg_pts

            # Krok 2: Výpočet delty (oříznuto na >= 0)
            delta = max(0, current_cg_pts - start_pts)

            # Ochrana proti duplicitnímu započítání při přestupu mezi klany v téže sezóně
            if delta > 0:
                other_clan_row = conn.execute(
                    """
                    SELECT 1 FROM cg_results cr
                    JOIN cg_events ce ON cr.cg_event_id = ce.id
                    WHERE cr.player_tag = ? AND ce.season = ? AND ce.clan_tag != ? AND cr.points > 0
                    LIMIT 1
                    """,
                    (ptag, season, clan_tag),
                ).fetchone()
                if other_clan_row:
                    delta = 0

            # Krok 3: Ochrana manuálních zásahů a Discord importů
            existing_res = conn.execute(
                "SELECT id, points, source, manual_override FROM cg_results WHERE cg_event_id = ? AND player_tag = ?",
                (cg_id, ptag),
            ).fetchone()

            if existing_res:
                if existing_res["manual_override"] == 1:
                    # Manuální override je chráněn před jakýmkoliv přepsáním
                    continue
                if existing_res["source"] == "discord":
                    # Pokud záznam vznikl z Discordu, nesmíme ho přepsat nižší hodnotou
                    if delta > existing_res["points"]:
                        conn.execute(
                            "UPDATE cg_results SET points = ?, updated_at = ? WHERE id = ?",
                            (delta, ts, existing_res["id"]),
                        )
                        updated_count += 1
                else:
                    # Standardní aktualizace api_delta
                    conn.execute(
                        "UPDATE cg_results SET points = ?, source = 'api_delta', updated_at = ? WHERE id = ?",
                        (delta, ts, existing_res["id"]),
                    )
                    updated_count += 1
            else:
                conn.execute(
                    """
                    INSERT INTO cg_results (cg_event_id, player_tag, points, source, updated_at)
                    VALUES (?, ?, ?, 'api_delta', ?)
                    """,
                    (cg_id, ptag, delta, ts),
                )
                updated_count += 1

        # Aktualizace celkových bodů klanu (pokud je součet vyšší než stávající)
        conn.execute(
            """
            UPDATE cg_events 
            SET clan_total_points = MAX(clan_total_points, (SELECT COALESCE(SUM(points), 0) FROM cg_results WHERE cg_event_id = ?))
            WHERE id = ?
            """,
            (cg_id, cg_id),
        )

        log_sync(conn, clan_tag, "cg", "ok", f"Clan Games sezóna {season}: zpracováno {len(players)} hráčů, aktualizováno {updated_count}")
        conn.commit()
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "cg", f"sync_clan_games/{clan_tag}", exc, traceback.format_exc())


def run_once() -> bool:
    war_active = False
    try:
        if not API_TOKEN:
            raise RuntimeError("Chybí COC_API_TOKEN v .env")

        headers = {"Authorization": f"Bearer {API_TOKEN}", "Accept": "application/json"}
        with get_db() as conn, httpx.Client(headers=headers, timeout=15.0) as client:
            backfill_missed_attacks(conn)
            for tag in CLAN_TAGS:
                try:
                    sync_clan_and_members(conn, client, tag)
                    if sync_current_war(conn, client, tag):
                        war_active = True
                    if sync_cwl(conn, client, tag):
                        war_active = True
                    sync_clan_games(conn, tag)
                    sync_raid_weekends(conn, client, tag)
                    conn.commit()
                except Exception as exc:
                    _record_unhandled_exception(conn, tag, "global", f"run_once/{tag}", exc, traceback.format_exc())
    except Exception as exc:
        tb = traceback.format_exc()
        print(f"[{now_iso()}] Unhandled error in run_once: {exc}\n{tb}", file=sys.stderr)
        try:
            with get_db() as err_conn:
                _record_unhandled_exception(err_conn, "GLOBAL", "global", "run_once", exc, tb)
        except Exception as log_exc:
            print(f"[{now_iso()}] Failed to log run_once error: {log_exc}", file=sys.stderr)
    return war_active


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        with get_db() as conn:
            backfill_missed_attacks(conn)
        print("Backfill dokončen.")
    elif "--once" in sys.argv:
        run_once()
        print("Sync dokončen.")
    else:
        while True:
            active = False
            try:
                active = run_once()
            except Exception as exc:
                tb = traceback.format_exc()
                print(f"[{now_iso()}] Unhandled error in worker loop: {exc}\n{tb}", file=sys.stderr)
                try:
                    with get_db() as err_conn:
                        _record_unhandled_exception(err_conn, "GLOBAL", "worker_loop", "__main__", exc, tb)
                except Exception as log_exc:
                    print(f"[{now_iso()}] Failed to log worker loop error: {log_exc}", file=sys.stderr)
            time.sleep(300 if active else 1800)
