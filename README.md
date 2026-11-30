# BLBOUNI - Clash of Clans Tracker

Webová kronika a analytický dashboard pro klanovou rodinu **BLBOUNI** (`#208JPY02U`), **BÉČKO BLBOUNI** (`#2YVQ9J2Y2`) a **C - BLBOUNI** (`#2GUC8CRC8`). Aplikace automaticky sbírá data z oficiálního Clash of Clans API, vyhodnocuje účast a spolehlivost hráčů a poskytuje přehled pro vedení klanů.

## Architektura

- **`web/app.py`** - FastAPI backend, veřejné přehledy, JSON API (`/api/players/search`, `/api/players/{tag}/attack-history`, `/api/cw/{war_id}/attack-summary`), CSV export bilance a zabezpečená administrace (`/admin`).
- **`web/owner.py` & `web/security.py`** - Oddělená diagnostická sekce majitele (`/owner/logs`), správa admin účtů, chybové a auditní logy, bcrypt autentizace a rate-limiting.
- **`web/templates/` & `web/static/`** - Mobile-first rozhraní v Jinja2, Tailwind CSS a vanilla JS (klientské řazení tabulek, živé filtrování, příkazové vyhledávání `/` / `Ctrl+K`, rozbalovací historie CW/CWL útoků).
- **`worker/sync.py`** - Synchronizační worker komunikující s CoC API (členové, pohyby a změny rolí, CW, CWL, Raid Weekendy, pre-CG/active Clan Games a evidence neodehraných útoků).
- **`db/schema.sql`** - Výchozí SQLite schéma (`data/coc.db` v režimu WAL).

## Hlavní funkce

- **Úvodní rozcestník a bilance klanů (`/`, `/clans/<tag>`):** Přehled všech tří klanů, bilance členů za `30 dní`, `90 dní`, `6 měsíců`, `Celkem` nebo vlastní rozsah `Od - Do`, včetně exportu do CSV.
- **Profily hráčů a srovnávací statistiky (`/players/<tag>`, `/stats`):** Agregované metriky napříč CW, CWL, CG a RW, chronologická časová osa událostí (příchody, odchody, změny rolí, absence) a poznámky vedení.
- **Rozbalovací historie útoků (CW & CWL):** Kliknutím na souhrnné útoky v profilu hráče, v tabulkách bilance/statistik nebo v přehledu válek (`/cw`) se rozbalí chronologický rozpis výhradně z ukončených válek a kol (`warEnded`) s rozlišením odehraných, zapomenutých/omluvených a dobrovolných (`OUT`) útoků.
- **Pravidla Clan Wars & War League:** Povinné útoky (`is_mandatory = 1`) se počítají pouze pro nasazené hráče s ověřenou preferencí `IN`. Dobrovolné útoky (`OUT`) se evidují odděleně a nezkreslují povinné procento. Neodehrané povinné útoky se ukládají do `missed_attacks` s možností omluvení v `/admin/absences`.
- **Clan Games (CG):** Pre-CG baseline se snímá průběžně před startem (20. 00:00 - 22. 08:00 UTC) a během CG (do 28. 08:15 UTC) počítá deltu z achievementu `Games Champion`, s podporou speciálních CG do `10 000` bodů i ručního importu z Discord bota ClashPerk (`/admin/cg-import`).
- **Raid Weekendy (RW):** Přehled víkendů včetně neaktivních členů (`0 / 6`) v detailu víkendu a započítávání vynechaných víkendů do spolehlivosti.

## Konfigurace (`.env`)

Viz `.env.example`:

```env
COC_API_TOKEN=...
CLAN_TAGS=#208JPY02U,#2YVQ9J2Y2,#2GUC8CRC8
DB_PATH=/var/www/blbouni/data/coc.db
SECRET_KEY=...
OWNER_PASSWORD_HASH=...
ERROR_WEBHOOK_URL=
```

## Provoz a správa

- **Webová služba:** `coc-web.service` (Uvicorn na `127.0.0.1:8050` za Nginxem)
- **Synchronizační worker:** `coc-worker.service` (cyklus 300 s při aktivní válce/CWL, jinak 1800 s)
- **Denní zálohy DB:** `blbouni-backup.timer` (každý den v `03:30` spouští `/usr/local/bin/backup-blbouni-db.sh` -> atomická záloha do `/var/backups/blbouni/`)

### Ruční příkazy

```bash
# Jednorázová synchronizace
/var/www/blbouni/venv/bin/python /var/www/blbouni/worker/sync.py --once

# Zpětné doplnění absencí (missed_attacks)
/var/www/blbouni/venv/bin/python /var/www/blbouni/worker/sync.py --backfill

# Restart služeb
sudo systemctl restart coc-web coc-worker
```
