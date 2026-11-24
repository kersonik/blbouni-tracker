import os
import sys
import time
import sqlite3
from datetime import datetime, timezone
from urllib.parse import quote
import httpx
from dotenv import load_dotenv

load_dotenv("/var/www/blbouni/.env")

API_TOKEN = os.getenv("COC_API_TOKEN")
CLAN_TAGS = [t.strip() for t in os.getenv("CLAN_TAGS", "").split(",") if t.strip()]
DB_PATH = os.getenv("DB_PATH", "/var/www/blbouni/data/coc.db")
BASE_URL = "https://api.clashofclans.com/v1"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def log_sync(conn, clan_tag: str, scope: str, status: str, message: str = ""):
    conn.execute(
        "INSERT INTO sync_logs (clan_tag, scope, status, message, created_at) VALUES (?, ?, ?, ?, ?)",
        (clan_tag, scope, status, message, now_iso()),
    )


def api_get(client: httpx.Client, path: str):
    resp = client.get(f"{BASE_URL}{path}")
    if resp.status_code == 200:
        return 200, resp.json()
    return resp.status_code, resp.text


def sync_clan_and_members(conn, client: httpx.Client, clan_tag: str) -> list[dict]:
    enc = quote(clan_tag, safe="")
    code, clan_data = api_get(client, f"/clans/{enc}")
    if code != 200:
        log_sync(conn, clan_tag, "clan", "error", f"HTTP {code}: {clan_data[:200]}")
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
        pcode, pdata = api_get(client, f"/players/{quote(ptag, safe='')}")
        war_pref = None
        cg_points = 0
        if pcode == 200:
            war_pref = pdata.get("warPreference")
            for ach in pdata.get("achievements", []):
                if ach.get("name") == "Games Champion":
                    cg_points = ach.get("value", 0)
                    break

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
    return members


def sync_current_war(conn, client: httpx.Client, clan_tag: str) -> bool:
    enc = quote(clan_tag, safe="")
    code, data = api_get(client, f"/clans/{enc}/currentwar")
    if code == 403:
        log_sync(conn, clan_tag, "cw", "skipped", "Public War Log je vypnutý (HTTP 403)")
        return False
    if code != 200:
        log_sync(conn, clan_tag, "cw", "error", f"HTTP {code}: {data[:200]}")
        return False

    state = data.get("state", "notInWar")
    if state == "notInWar":
        log_sync(conn, clan_tag, "cw", "ok", "Klan momentálně není ve válce")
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
    return state in ("preparation", "inWar")


def sync_raid_weekends(conn, client: httpx.Client, clan_tag: str):
    enc = quote(clan_tag, safe="")
    code, data = api_get(client, f"/clans/{enc}/capitalraidseasons?limit=5")
    if code != 200:
        log_sync(conn, clan_tag, "rw", "error", f"HTTP {code}: {data[:200]}")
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


def run_once() -> bool:
    if not API_TOKEN:
        raise RuntimeError("Chybí COC_API_TOKEN v .env")

    headers = {"Authorization": f"Bearer {API_TOKEN}", "Accept": "application/json"}
    war_active = False

    with get_db() as conn, httpx.Client(headers=headers, timeout=15.0) as client:
        for tag in CLAN_TAGS:
            try:
                sync_clan_and_members(conn, client, tag)
                if sync_current_war(conn, client, tag):
                    war_active = True
                sync_raid_weekends(conn, client, tag)
                conn.commit()
            except Exception as e:
                conn.rollback()
                log_sync(conn, tag, "global", "error", str(e))
                conn.commit()
    return war_active


if __name__ == "__main__":
    if "--once" in sys.argv:
        run_once()
        print("Sync dokončen.")
    else:
        while True:
            active = run_once()
            time.sleep(300 if active else 1800)
