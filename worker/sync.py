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

            conn.execute(
                """
                INSERT INTO players (tag, name, current_clan_tag, first_seen_at, last_seen_at, is_active, last_war_preference, cg_achievement_points)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(tag) DO UPDATE SET
                    name = excluded.name,
                    current_clan_tag = excluded.current_clan_tag,
                    last_seen_at = excluded.last_seen_at,
                    is_active = 1,
                    last_war_preference = COALESCE(excluded.last_war_preference, players.last_war_preference),
                    cg_achievement_points = CASE WHEN excluded.cg_achievement_points > 0 THEN excluded.cg_achievement_points ELSE players.cg_achievement_points END
                """,
                (ptag, pname, clan_tag, ts, ts, war_pref, cg_points),
            )

        # Archivace hráčů, kteří odešli z tohoto klanu
        if active_tags:
            placeholders = ",".join("?" for _ in active_tags)
            conn.execute(
                f"UPDATE players SET is_active = 0 WHERE current_clan_tag = ? AND tag NOT IN ({placeholders})",
                [clan_tag, *active_tags],
            )

        log_sync(conn, clan_tag, "members", "ok", f"Synchronizováno {len(active_tags)} členů")
        conn.commit()
        return members
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "members", clan_path, exc, traceback.format_exc())
        return []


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
            log_sync(conn, clan_tag, "cw", "ok", "Klan momentálně není ve válce")
            conn.commit()
            return False

        opp = data.get("opponent", {})
        prep_start = data.get("preparationStartTime", "")
        war_uid = f"{clan_tag}_{prep_start}_{opp.get('tag', 'UNKNOWN')}"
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

            is_mandatory = 1 if (deployed == 1 and war_pref == "in") else 0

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
        items = data.get("items", [])
        for season in items:
            start_t = season["startTime"]
            end_t = season["endTime"]
            conn.execute(
                """
                INSERT INTO rw_events (clan_tag, start_time, end_time, state, capital_total_loot, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(clan_tag, start_time) DO UPDATE SET
                    state = excluded.state,
                    capital_total_loot = excluded.capital_total_loot
                """,
                (clan_tag, start_t, end_t, season.get("state"), season.get("capitalTotalLoot", 0), ts),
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

        log_sync(conn, clan_tag, "cwl", "ok", f"CWL sezóna {season}, zpracováno {processed_battles} našich kol")
        conn.commit()
        return cwl_active
    except Exception as exc:
        _record_unhandled_exception(conn, clan_tag, "cwl", cwl_path, exc, traceback.format_exc())
        return False


def is_cg_window_active(now_dt: datetime) -> tuple[bool, str]:
    """
    Clan Games probíhají vždy od 22. dne v měsíci (08:00 UTC) do 28. dne v měsíci (08:00 UTC).
    Sběrné okno workeru běží od 22. dne (08:00 UTC) do 28. dne (12:00 UTC).
    Vrací (is_active, season_str např. '2026-11').
    """
    season = now_dt.strftime("%Y-%m")
    try:
        start_window = now_dt.replace(day=22, hour=8, minute=0, second=0, microsecond=0)
        end_window = now_dt.replace(day=28, hour=12, minute=0, second=0, microsecond=0)
    except ValueError:
        return False, season

    is_active = (start_window <= now_dt <= end_window)
    return is_active, season


def sync_clan_games(conn, clan_tag: str):
    try:
        now_dt = datetime.now(timezone.utc)
        is_active, season = is_cg_window_active(now_dt)
        if not is_active:
            return

        ts = now_iso()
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

        # 2. Načtení aktivních členů klanu s jejich body Games Champion
        players = conn.execute(
            """
            SELECT tag, cg_achievement_points 
            FROM players 
            WHERE current_clan_tag = ? AND is_active = 1
            """,
            (clan_tag,),
        ).fetchall()

        updated_count = 0

        for p in players:
            ptag = p["tag"]
            current_cg_pts = p["cg_achievement_points"] or 0

            # Krok 1: Uložit počáteční body do cg_baselines (INSERT OR IGNORE)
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
    if "--once" in sys.argv:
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
