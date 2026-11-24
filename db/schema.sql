PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS clans (
    tag TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    is_war_log_public INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS players (
    tag TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    current_clan_tag TEXT REFERENCES clans(tag),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    is_active INTEGER DEFAULT 1,
    last_war_preference TEXT,
    cg_achievement_points INTEGER DEFAULT 0
);

-- CW (Klasické války)
CREATE TABLE IF NOT EXISTS cw_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_tag TEXT NOT NULL REFERENCES clans(tag),
    war_uid TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    team_size INTEGER,
    opponent_tag TEXT,
    opponent_name TEXT,
    preparation_start TEXT,
    start_time TEXT,
    end_time TEXT,
    pref_locked INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cw_participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cw_event_id INTEGER NOT NULL REFERENCES cw_events(id),
    player_tag TEXT NOT NULL REFERENCES players(tag),
    war_preference TEXT,
    pref_verified INTEGER DEFAULT 0,
    deployed INTEGER DEFAULT 0,
    is_mandatory INTEGER DEFAULT 0,
    attack_1_done INTEGER DEFAULT 0,
    attack_2_done INTEGER DEFAULT 0,
    attacks_used INTEGER DEFAULT 0,
    note TEXT,
    manual_override INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(cw_event_id, player_tag)
);

-- CWL (Clan War League)
CREATE TABLE IF NOT EXISTS cwl_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_tag TEXT NOT NULL REFERENCES clans(tag),
    season TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(clan_tag, season)
);

CREATE TABLE IF NOT EXISTS cwl_battles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cwl_event_id INTEGER NOT NULL REFERENCES cwl_events(id),
    war_tag TEXT NOT NULL UNIQUE,
    round_number INTEGER NOT NULL,
    state TEXT,
    opponent_tag TEXT,
    opponent_name TEXT,
    start_time TEXT,
    end_time TEXT
);

CREATE TABLE IF NOT EXISTS cwl_participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    battle_id INTEGER NOT NULL REFERENCES cwl_battles(id),
    player_tag TEXT NOT NULL REFERENCES players(tag),
    deployed INTEGER DEFAULT 1,
    attack_done INTEGER DEFAULT 0,
    note TEXT,
    manual_override INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(battle_id, player_tag)
);

-- CG (Clan Games)
CREATE TABLE IF NOT EXISTS cg_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_tag TEXT NOT NULL REFERENCES clans(tag),
    season TEXT NOT NULL,
    clan_total_points INTEGER DEFAULT 0,
    target_points INTEGER DEFAULT 50000,
    discord_message_id TEXT,
    raw_content TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(clan_tag, season)
);

CREATE TABLE IF NOT EXISTS cg_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cg_event_id INTEGER NOT NULL REFERENCES cg_events(id),
    player_tag TEXT NOT NULL REFERENCES players(tag),
    points INTEGER DEFAULT 0,
    source TEXT DEFAULT 'api_achievement',
    note TEXT,
    manual_override INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(cg_event_id, player_tag)
);

CREATE TABLE IF NOT EXISTS cg_unmatched (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cg_event_id INTEGER NOT NULL REFERENCES cg_events(id),
    raw_name TEXT NOT NULL,
    points INTEGER NOT NULL,
    resolved INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

-- RW (Raid Weekend)
CREATE TABLE IF NOT EXISTS rw_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_tag TEXT NOT NULL REFERENCES clans(tag),
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    state TEXT,
    capital_total_loot INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(clan_tag, start_time)
);

CREATE TABLE IF NOT EXISTS rw_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rw_event_id INTEGER NOT NULL REFERENCES rw_events(id),
    player_tag TEXT NOT NULL REFERENCES players(tag),
    attacks_used INTEGER DEFAULT 0,
    attack_limit INTEGER DEFAULT 6,
    capital_gold INTEGER DEFAULT 0,
    note TEXT,
    manual_override INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(rw_event_id, player_tag)
);

-- Poznámky, logy a audit
CREATE TABLE IF NOT EXISTS player_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_tag TEXT NOT NULL REFERENCES players(tag),
    author TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_tag TEXT,
    scope TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_user TEXT NOT NULL,
    table_name TEXT NOT NULL,
    record_id TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cw_part_player ON cw_participants(player_tag);
CREATE INDEX IF NOT EXISTS idx_cwl_part_player ON cwl_participants(player_tag);
CREATE INDEX IF NOT EXISTS idx_rw_res_player ON rw_results(player_tag);
CREATE INDEX IF NOT EXISTS idx_cg_res_player ON cg_results(player_tag);
