"""Build the starter-team responses from the client's own player DB (extract_fifadb.py).

StartupQuickCreationScreen reads /static/info/authentic/team/recommendation as an ARRAY of
    {teamid, summary:{numofselectableplayers}, team:{squad:{positions,captain,kickers}, players}}
and calls PlayerListUtil.createPlayerList(item.team, false). Players are sent as
{"spid", "expandme": "player"}: ResourceController.expandResource collects every object with
`expandme` and builds `staticdata` from the client's own DB (its `stats` is an Array with named
keys, which JSON cannot express). squad.positions = [{spid, pos}] with pos an index into
Enums.PLAYERPOSITION: 0..27 are the eleven starters, 28 (SUB) the seven role-shaped substitutes
(bench_rows), the rest of `players` are reserves. The detail button reads
/static/info/authentic/team/all/<teamid> as {summary, team}. Rosters are the real teamid
links in fifadb (base cards preferred); a national team's are its players' nationalteamid.

Usage: python gen_teams.py [teamid ...]   (default: clubs whose crest is in the game cache)
"""
import json, os, sqlite3, sys

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "gamedata", "fifadb.sqlite")
OUT = os.path.join(HERE, "responses")
CRESTS = r"D:\FO3ID\32795\_cache\games\fo3id\externalAssets\crests\large"
DEFAULT_TEAMS = [241, 243, 1, 9, 45, 22]  # Barcelona, Real Madrid, Arsenal, Liverpool, Juventus, Dortmund

# Seasons dropped from the exhibition team-picker's allseason fallback (http_config.roster).
# The WC-2014 set (79) is filed at tournament teamids with historyopen=1, so a plain allseason
# pool pulls those cards into a club's squad via the former-player career path -- wrong for a
# club preview. Deliberately NOT a blanket allseason filter: the World Cup modes field 79 cards
# themselves (2014 cup card_sources=[{season:79},...]; super cup uses allseason), so this is
# applied only where a caller opts in via a card source's "exclude_seasons" key.
EXCLUDED_SEASONS = [79]

# 4-4-2: (Enums.PLAYERPOSITION index, pitch x, y). x/y are FIFA-style formation offsets (0..1,
# y from own goal); SquadScreenHandler reads them from squad.positions[i].starting[2..3] and
# team.formations[].offsets.
FORMATION = [
    (0, 0.5, 0.02),                                                                    # GK
    (3, 0.85, 0.22), (4, 0.62, 0.16), (6, 0.38, 0.16), (7, 0.15, 0.22),                # RB RCB LCB LB
    (12, 0.85, 0.5), (13, 0.62, 0.46), (15, 0.38, 0.46), (16, 0.15, 0.5),              # RM RCM LCM LM
    (24, 0.62, 0.8), (26, 0.38, 0.8),                                                  # RS LS
]
LINES = {"DF": range(1, 9), "MF": range(9, 20), "FW": range(20, 28)}  # Enums.PLAYERPOSITION
# preferredposition1 values that are natural for each slot (keeps LB/RB, LM/RM on their side)
FITS = {0: {0}, 3: {3, 2}, 4: {4, 5, 1}, 6: {6, 5, 1}, 7: {7, 8}, 12: {12, 23}, 13: {13, 14, 10, 9, 11, 18},
        15: {15, 14, 10, 11, 9, 18}, 16: {16, 27}, 24: {24, 25, 21, 20, 22, 23}, 26: {26, 25, 21, 22, 20, 27}}
FIT_BONUS = 4  # a natural player keeps the slot unless an out-of-position one rates 4+ higher
FORMATION_ID = 1
# The seven-sub bench the client expects. Six role slots (Enums.PLAYERPOSITION indices), then
# the best card left by rating. A card fits a slot through ANY of preferredposition1..4, so a
# player's natural second/third position counts (a RB who also plays CB can cover the CB slot).
BENCH_ROLES = (
    (0,),                               # GK
    (4, 5, 6),                          # CB
    (2, 3, 7, 8),                       # RB / LB / RWB / LWB
    (9, 10, 11, 13, 14, 15),            # CDM / CM
    (12, 16, 23, 27),                   # LM / RM / RW / LW (WM + W)
    (20, 21, 22, 24, 25, 26),           # ST / CF
)
# FIFA-standard role name -> Enums.PLAYERPOSITION indices (see http_config.POS_ROLE). Used by
# compose's roster_prefs: a card fits a role through ANY of preferredposition1..4, so a natural
# second/third position counts ("no first-position restriction"). Config uses the familiar FIFA
# names; the indices are the client's (where RB/LB are FB, CDM is DM, RW/LW/RM/LM are W/WM).
ROLE_POS = {
    "GK":  {0},
    "SW":  {1},
    "CB":  {1, 4, 5, 6},                   # SW counts as a centre-back
    "RB":  {2, 3},                          # RB + RWB
    "LB":  {7, 8},                          # LB + LWB
    "CDM": {9, 10, 11},                     # DM
    "CM":  {13, 14, 15},
    "CAM": {17, 18, 19},                    # AM
    "RM":  {12}, "LM": {16}, "RW": {23}, "LW": {27},
    "ST":  {20, 21, 22, 24, 25, 26},        # ST + CF ("at least two ST/CF")
    "CF":  {20, 21, 22},
    "W":   {12, 16, 23, 27},                # every winger: RM/LM/RW/LW (the cross-line team floor)
}
# starting = [attacking participation, defensive participation, x, y]; 1 = medium
PARTICIPATION = 1
# The squad screen lets a player's participation go up to his own work rate and no higher
# (PlayerListUtil: a higher starting[0]/[1] is clamped back down to staticdata.attackingworkrate /
# defensiveworkrate). A generated squad used to write the flat medium/medium for every slot, so
# every AI card (and a tournament side) showed 参与度 1/1 regardless of who it was. Take the card's
# own work rate instead: 0 low, 1 medium, 2 high, the same 0..2 the DB stores.
def workrate(row, column):
    """One work-rate column of a players row (0..2), PARTICIPATION when the row has none."""
    try:
        return max(0, min(2, int(row[column] or 0)))
    except (IndexError, KeyError, TypeError, ValueError):
        return PARTICIPATION


def participation(row):
    """starting[0..1] of a squad slot: the card's own attacking / defensive work rate."""
    return [workrate(row, "attackingworkrate"), workrate(row, "defensiveworkrate")]
SELECTABLE = 18
# A tournament side is a 23-man squad (the real World Cup roster): 11 + 7 named + 5 reserves.
# modules/tournaments.py passes the cup's own squad_size; a club keeps the 30-card room below.
ROSTER_SIZE = 23
MAX_GK = 3  # a 23-man roster never carries more than three keepers (unless the pool has no one else)
# summary text the client shows as-is (TeamStaticInfo: name, nation.name, rival.name); team and
# nation names are not in fifadb. league/nation ids come from the roster.
TEAM_INFO = {241: ("FC Barcelona", "Real Madrid"), 243: ("Real Madrid", "FC Barcelona"),
             1: ("Arsenal", "Tottenham Hotspur"), 9: ("Liverpool", "Everton"),
             45: ("Juventus", "Inter"), 22: ("Borussia Dortmund", "FC Schalke 04")}
NATION_NAMES = {45: "Spanyol", 14: "Inggris", 27: "Italia", 21: "Jerman"}


def formation_slots(form=None):
    """The (Enums.PLAYERPOSITION index, pitch x, y) slots of a shape: FORMATION (4-4-2) unless a
    client formation entry is handed in ({positions, offsets}, as hc.formation_table returns).
    modules/tournaments.py passes a club's own entry so an AI side lines up the way the club does
    instead of always 4-4-2; anything it cannot use falls back to the 4-4-2 above."""
    if form:
        pos = list(form.get("positions") or ())
        off = list(form.get("offsets") or ())
        if len(pos) == len(off) == 11:
            return [(int(p), float(o.get("x") or 0), float(o.get("y") or 0)) for p, o in zip(pos, off)]
    return FORMATION


def jersey_name(c, playerid, spid=None):
    """Short name on the shirt, from the name table of the server language.

    Chinese (FO3_LANGUAGE=chi) reads nameschi, every other locale namesind.  New
    season cards are keyed by their 8-digit spid in nameschi while classic cards
    use the bare playerid, so try both and prefer the card-specific (8-digit) row.
    """
    from modules.localization import name_table
    ids = [int(x) for x in (spid, playerid) if x]
    if not ids:
        return ""
    table = name_table()
    q = ",".join("?" for _ in ids)
    r = c.execute("SELECT jersey FROM %s WHERE playerid IN (%s) "
                  "ORDER BY playerid DESC LIMIT 1" % (table, q), ids).fetchone()
    if not r and playerid:
        # Callers that only have the bare id: the card's 8-digit spid is the key
        # nameschi uses for added seasons (e.g. 79 cards), the bare id is for
        # classic cards.  Look the spid up rather than returning an empty shirt.
        card = c.execute("SELECT spid FROM players WHERE playerid=? "
                         "ORDER BY spid DESC LIMIT 1", (int(playerid),)).fetchone()
        if card:
            r = c.execute("SELECT jersey FROM %s WHERE playerid=? ORDER BY "
                          "playerid DESC LIMIT 1" % table, (card[0],)).fetchone()
    return r[0] if r else ""


LEGACY_SEASON = 88  # spid // 1e6 of the "2017" cards (fifaaddict season badge y2088)
FO4_SEASON = 300  # FIFA Online 4's 26 LIVE (tools/fo4_season.py)


# The game world (issue #38: "keep all original FIFA Online 3 teams, squads, players, and card
# seasons unchanged ... new players and card seasons added separately"): the admin page's
# Database tab picks it, the server reads it when it starts. "modern": clubs play their 26 LIVE
# cards once installed; "classic": FO3's own 2017 squads everywhere, the added seasons (25 / 26
# LIVE, WC18, own seasons) only to collect (packs, Market, admin page).
WORLD_FILE = os.path.join(HERE, "gamedata", "world.json")


def world():
    try:
        with open(WORLD_FILE, encoding="utf-8") as f:
            return "classic" if json.load(f).get("world") == "classic" else "modern"
    except (OSError, ValueError, AttributeError):
        return "modern"


def _current_season():
    """26 LIVE once tools/fo4_season.py has put it in fifadb (user: "nanti ganti default session
    ke 26"), else 2017; always 2017 in the classic world. Clubs take their 26 LIVE cards first and
    fill up with 2017 ones."""
    if world() == "classic" or not os.path.exists(DB):
        return LEGACY_SEASON
    c = sqlite3.connect(DB)
    try:
        lo = FO4_SEASON * 1000000
        hit = c.execute("SELECT 1 FROM players WHERE spid BETWEEN ? AND ? LIMIT 1", (lo, lo + 999999)).fetchone()
    except sqlite3.Error:
        hit = None
    finally:
        c.close()
    return FO4_SEASON if hit else LEGACY_SEASON


_OPEN = []


def open_clubs():
    """The clubs FO3 ID never had (tools/fo4_season.py OPEN_CLUBS: AC Milan, Genoa, Udinese, Bologna,
    Cagliari, Sampdoria). FO3 has a few 2017 cards of theirs, so in the classic world their squads are
    FO3's cards of every year (issue #43: "Does AC Milan ... work in Classic FO3 Game world setting?")."""
    if not _OPEN:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fo4_season", os.path.join(HERE, "tools", "fo4_season.py"))
        fo4 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fo4)
        _OPEN[:] = sorted(fo4.OPEN_CLUBS)
    return _OPEN


WORLD = world()  # as the server started (the admin page tells a newer choice apart)
CURRENT_SEASON = _current_season()
# fifadb leagueid of the national teams ("International"). A national team's squad is its
# players' nationalteamid: most of them are at clubs (teamid = the club), so building it from
# teamid alone left out Italy, England, Germany, Spain, ... (GitHub issue #24).
NATIONAL_LEAGUE = 78


def team_grade(avg):
    """summary.teamgrade = "Rating klub" stars, 0..5 in halves (TeamInfoNew.setTeamGrade), from
    the XI's average client rating (2017 cards): 76 = 5 stars (Real Madrid), -0.5 per 1.75."""
    return max(0.5, min(5.0, round((avg - 59) / 1.75) / 2))


def _hc():
    """http_config (the client's ratings, ROLE_WEIGHTS), also while it runs as the server's
    __main__ (a plain import there would load a second copy)."""
    m = sys.modules.get("__main__")
    return m if hasattr(m, "ROLE_WEIGHTS") else __import__("http_config")


_NATION_CODES = None
_NATIONAL_CODES = {}  # teamid -> nationality, cached (national_code scans players with no index)
NATIONS_JSON = os.path.join(HERE, "config", "nations.json")

# NG engine bare gaps: `players` are cards hidden from CPU squads (the player's own
# team is left alone), `teams` are squads too short even after that -- excluded from
# league/cup opponents. A bare missing from the client's eadb CZUM makes getBestEleven()
# throw #1010 (see docs/NG数据库限制.md). Both lists live in one JSON exported by
# tools/ng_blocked.py. Loaded lazily so importing this module reads nothing off the host.
_NG_BLOCKED = None
NG_BLOCKED_JSON = os.path.join(HERE, "config", "ng_blocked.json")


def _ng_blocked():
    global _NG_BLOCKED
    if _NG_BLOCKED is None:
        try:
            with open(NG_BLOCKED_JSON, encoding="utf-8") as fh:
                data = json.load(fh)
            _NG_BLOCKED = (set(int(b) for b in data.get("players", ())),
                           {int(t["teamid"] if isinstance(t, dict) else t)
                            for t in data.get("teams", ())})
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            _NG_BLOCKED = (set(), set())
    return _NG_BLOCKED


def ng_blocked_teams():
    """{teamid} that must never be fielded as an opponent (engine bare gap). {} if absent."""
    return _ng_blocked()[1]


def ng_blocked_bares():
    """{spid % 1e6} whose engine row is missing; hidden from CPU squads only."""
    return _ng_blocked()[0]


_NG_SQL = None


def _ng_sql():
    """SQL fragment appended to every squad query: omit cards whose bare has no engine row.
    Kept as a stable string so sqlite's statement cache still hits, and cached because the
    list is immutable for the life of the process (reload by restarting the server)."""
    global _NG_SQL
    if _NG_SQL is None:
        bares = sorted(ng_blocked_bares())
        _NG_SQL = (" AND p.spid %% 1000000 NOT IN (%s)" % ",".join(map(str, bares))) if bares else ""
    return _NG_SQL


def drop_unsafe_cards(team):
    """Last line of defence for a generated squad: a hand-written lineup can put a card back
    into squad.positions that the SQL pools excluded. Drop it there and from players; callers
    regenerate the squad when fewer than eleven starters are left."""
    blocked = ng_blocked_bares()
    if not blocked or not team:
        return team
    bad = {p["spid"] for p in team["players"] if int(p["spid"]) % 1000000 in blocked}
    if not bad:
        return team
    team["players"] = [p for p in team["players"] if p["spid"] not in bad]
    kept = [s for s in (team.get("squad") or {}).get("positions", ())
            if int(s.get("id") or s["spid"]) % 1000000 not in blocked]
    if len(kept) >= 11:
        team["squad"]["positions"] = kept
    return team


def _nation_entry(value):
    """A ``config/nations.json`` row -> its nationality code, or None.

    Rows are ``{"nation": 8, "name": "波黑"}``; the bare ``8`` form of the first draft is still
    accepted so an older file keeps working. ``name`` is a note for whoever reads the file -- the
    code never looks at it, so renaming a team in chi.big can never change a roster."""
    if isinstance(value, dict):
        value = value.get("nation")
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def nation_codes():
    """{teamid: nationality code} of the national sides, from config/nations.json.

    Deliberately NOT derived from the client's naming tables: TEAMNAMES_CHI maps a teamid to a
    *display* string, and one side can carry two ids with two translations (Bosnia: 105013
    "波斯尼亚黑塞可维亚" next to 14105013 "波黑"), so a name lookup silently emptied the squad of a
    side whose cards keep no nationalteamid -- 11 of them (France 1335, Croatia 1328, Bosnia
    105013, ...). Ids are stable, strings are not: renaming a team in chi.big must never decide
    whether a roster exists. The file's own ``name`` column is a comment, never read. {} when the
    file is missing, which leaves those 11 sides unbuildable but breaks nothing else."""
    global _NATION_CODES
    if _NATION_CODES is None:
        try:
            with open(NATIONS_JSON, encoding="utf-8") as fh:
                data = json.load(fh)
            rows = (data.get("teams") or {}).items() if hasattr(data, "get") else ()
            codes = {}
            for teamid, value in rows:
                code = _nation_entry(value)
                if code is not None:
                    codes[int(teamid)] = code
            _NATION_CODES = codes
        except (OSError, ValueError, TypeError, AttributeError):
            _NATION_CODES = {}
    return _NATION_CODES


def national_code(c, teamid):
    """A national team's nationality code: fifadb links the two 1:1 (England 1318 -> 14), but only
    on the cards that kept the link -- 547 of the 1040 14W cards carry nationalteamid -1 and
    Italy's 49 carry none at all, so the code is read from the cards that do have it. A side whose
    cards lost it completely is looked up by its teamid in config/nations.json (France 1335 -> 18).
    Cached per teamid: the lookup scans all 65k players (no index) yet the answer is fixed for the
    life of the process; a cold World Cup draw asked it 64 times for the same 32 ids (0.55s)."""
    teamid = int(teamid)
    if teamid not in _NATIONAL_CODES:
        r = c.execute("""SELECT nationality FROM players WHERE nationalteamid = ?
                         GROUP BY nationality ORDER BY count(*) DESC, nationality LIMIT 1""",
                      (teamid,)).fetchone()
        _NATIONAL_CODES[teamid] = r[0] if r else nation_codes().get(teamid)
    return _NATIONAL_CODES[teamid]


def _team_filter(teamid, nation):
    """(SQL condition, params) for "this team's cards": by nationality for a national side, by
    teamid for a club. nationalteamid is only set on half the 14W cards (Italy: none), so a
    nationalteamid filter leaves a national squad half empty -- nationality is the real key."""
    if nation:
        return "p.nationality = ?", (int(nation),)
    return "? IN (p.teamid, p.nationalteamid)", (int(teamid),)


def current_rows(c, teamid, nation=None):
    """The team's current-season cards (licensed, NG-safe) -- strictly season `CURRENT_SEASON`.
    While no 26 LIVE is installed CURRENT == LEGACY == 88, so this is exactly the 88 cards: it is
    NOT the full-season pool. Every licensed season is the explicit {"allseason": True} opt-in
    (see _source_rows); using one SQL for both made `current` silently mean "all seasons" because
    its `? = ?` guard was always true, and left `allseason` with no effect at all.

    Once 26 LIVE is installed (CURRENT != LEGACY), a player with a current card plays for the club
    of that card, and one without falls back to older seasons. `nation` selects the pool by
    nationality instead (a national team). Cards whose bare has no engine row are excluded at the
    SQL level (see _ng_sql)."""
    cond, args = _team_filter(teamid, nation)
    if CURRENT_SEASON == LEGACY_SEASON:
        return c.execute(f"""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                             WHERE {cond}{_ng_sql()} AND p.spid / 1000000 = ?
                             ORDER BY p.overallrating DESC, p.spid""",
                         args + (CURRENT_SEASON,)).fetchall()
    return c.execute(f"""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                         WHERE {cond}{_ng_sql()}
                         AND (p.spid / 1000000 = ?
                              OR p.playerid NOT IN (SELECT playerid FROM players WHERE spid / 1000000 = ?))
                         ORDER BY (p.spid / 1000000 != ?), (p.spid / 1000000 != ?), (p.spid < 1000000), p.spid""",
                     args + (CURRENT_SEASON, CURRENT_SEASON, CURRENT_SEASON, LEGACY_SEASON)).fetchall()


def _source_rows(c, teamid, src, nation=None):
    """The cards one card source offers, best first, licensed only (an unlicensed card -- the
    fake-name / no-likeness ones -- never joins a squad). {"team": T} means T's own cards whatever
    the squad is (a club's, e.g. China's "2016 中国最强"); anything else follows the squad's own
    key -- nationality for a national team, teamid for a club (see _team_filter). `allseason`
    means every licensed season, not just the current one (see squad_rows)."""
    team = int(src["team"]) if src.get("team") else teamid
    nat = None if src.get("team") else nation
    if src.get("current"):
        return current_rows(c, team, nat)
    cond, args = _team_filter(team, nat)
    seasons = src.get("seasons")
    if seasons and not src.get("allseason"):
        # Strict multi-season pick: only these seasons of this team's own cards (nationality
        # for a national side). The admin form offers several seasons in one card-source row;
        # a single selection is stored as {"season": N} so the fast batch path still applies.
        codes = [int(s) for s in seasons if str(s).strip()]
        if codes:
            return c.execute(f"""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                                 WHERE {cond}{_ng_sql()} AND p.spid / 1000000 IN ({','.join('?' * len(codes))})
                                 ORDER BY p.overallrating DESC, p.spid DESC""",
                             tuple(args) + tuple(codes)).fetchall()
    if src.get("allseason"):
        # Every season of this club's cards, plus the career cards of players who once played
        # here. Two membership paths, deliberately OR'd:
        #   p.teamid = team          -> cards filed at this club; kept regardless of historyopen
        #                               (the flag is a client "club career" display switch, not
        #                               a card-validity mark: 96% of 88 cards have historyopen=0)
        #   history = team AND historyopen = 1 -> old cards of former players filed at another
        #                               club / nation / REST_OF_WORLD; the flag keeps only cards
        #                               the client's career view accepts.
        # A national side has no club career in playerhistory, so it still selects by nationality
        # (see _team_filter). {"team": T} picks T's own teamid + history, whatever the squad is.
        #   seasons: [88, 85, ...] = fill from 88 first, then 85, ... (one card per player,
        #     the earlier season wins); the caller's card_sources array works the same way
        #     across sources, so this is the same "supplement in order" rule inside one source.
        #   default (no seasons) = each player's best-rated card, squad ordered by rating.
        if nat is not None:
            hcond, hargs = "p.nationality = ?", (int(nat),)
        else:
            hcond = ("(p.teamid = ? OR (p.historyopen = 1 AND p.playerid IN "
                     "(SELECT playerid FROM playerhistory WHERE teamid = ?)))")
            hargs = (int(team), int(team))
        # exclude_seasons: e.g. [79] to drop the World-Cup-2014 set, whose cards are filed at
        # tournament teamids and carry historyopen=1 -- so an allseason pool otherwise pulls them
        # in as "career cards" of a former player and puts WC cards in a club's exhibition squad.
        # Opt-in only: plain allseason keeps every season, so configured allseason card sources
        # (and the batch counter's fallback to this function) are unchanged.
        excluded = [int(s) for s in (src.get("exclude_seasons") or [])]
        excond = (" AND p.spid / 1000000 NOT IN (%s)" % ",".join("?" * len(excluded))) if excluded else ""
        exargs = tuple(excluded)
        seasons = src.get("seasons")
        if seasons:
            out, seen = [], set()
            for s in seasons:
                rows = c.execute(f"""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                                     WHERE {hcond}{_ng_sql()} AND p.spid / 1000000 = ?{excond}
                                     ORDER BY p.overallrating DESC, p.spid DESC""",
                                 hargs + (int(s),) + exargs).fetchall()
                for r in rows:
                    if r["playerid"] not in seen:
                        seen.add(r["playerid"])
                        out.append(r)
            return out
        rows = c.execute(f"""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                             WHERE {hcond}{_ng_sql()}{excond}""", hargs + exargs).fetchall()
        best = {}
        for r in rows:
            pid = r["playerid"]
            if pid not in best or (r["overallrating"], r["spid"]) > (best[pid]["overallrating"], best[pid]["spid"]):
                best[pid] = r
        return sorted(best.values(), key=lambda r: (-r["overallrating"], -r["spid"]))
    return c.execute(f"""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                         WHERE {cond}{_ng_sql()} AND p.spid / 1000000 = ?
                         ORDER BY p.overallrating DESC""",
                     args + (int(src["season"]),)).fetchall()


def can_field(c, teamid, src, nation=None):
    """True if the card source `src` can field a starting XI: at least 11 cards, at least one of
    them a goalkeeper, after the NG-engine filter. `_source_rows` already applies licensed=1,
    _ng_sql() and (for allseason) the player-history pool, so this reuses it -- a single source of
    truth for "can this side play", shared by the cup pool and the league's opponent list."""
    rows = _source_rows(c, teamid, src, nation)
    return len(rows) >= 11 and any(r["preferredposition1"] == 0 for r in rows)


def can_field_batch(c, teamids, src):
    """can_field for many clubs in one pass: {teamid} that can field a starting XI.

    The plain allseason club source (no team override / seasons / exclude_seasons) is answered
    with ONE scan of licensed+NG-safe players plus ONE scan of playerhistory, rebuilt per team in
    memory with the exact `_source_rows` dedupe rule (best card per distinct playerid, then
    >= 11 cards and at least one GK). Any other source shape falls back to per-team can_field,
    so the answer is always identical to calling can_field in a loop -- only faster.

    fifadb has no indexes on players/permid, so the old 337 per-team allseason queries cost ~7.7s
    of full-table scans (23ms each); this brings the whole cup pool down to ~0.2s."""
    src = src or {}
    if not (src.get("allseason") and not (src.get("team") or src.get("seasons")
                                         or src.get("exclude_seasons") or src.get("season"))):
        return {t for t in teamids if can_field(c, t, src)}
    teamids = [int(t) for t in teamids]
    if not teamids:
        return set()
    rows = c.execute(f"""SELECT p.playerid, p.teamid, p.spid, p.overallrating,
                                p.preferredposition1, p.historyopen
                         FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                         WHERE 1 = 1{_ng_sql()}""").fetchall()
    filed = {}  # teamid -> {playerid: (rating, spid, preferredposition1)}
    hist = {}   # playerid -> best card among historyopen=1 cards (independent of teamid)
    for r in rows:
        pid, tid, spid, rating, pos = r[0], r[1], r[2], r[3], r[4]
        card = (rating, spid, pos)
        d = filed.setdefault(tid, {})
        if pid not in d or card[:2] > d[pid][:2]:
            d[pid] = card
        if r[5]:
            if pid not in hist or card[:2] > hist[pid][:2]:
                hist[pid] = card
    team_hist = {}
    for tid, pid in c.execute("SELECT teamid, playerid FROM playerhistory"):
        team_hist.setdefault(tid, set()).add(pid)
    ok = set()
    for tid in teamids:
        best = dict(filed.get(tid, {}))
        for pid in team_hist.get(tid, ()):
            card = hist.get(pid)
            if card and (pid not in best or card[:2] > best[pid][:2]):
                best[pid] = card
        if len(best) >= 11 and any(card[2] == 0 for card in best.values()):
            ok.add(tid)
    return ok


def squad_pool(c, teamid, sources=None, nation=None):
    """Every card the sources offer, one list per source, in priority order."""
    return ([_source_rows(c, teamid, src, nation) for src in sources] if sources
            else [current_rows(c, teamid, nation)])


def _counts_from_pools(pools):
    """{line: distinct players} from already-fetched card-source row lists, in source order.
    Shared by squad_line_counts and squad_line_counts_batch so both dedupe identically."""
    counts = {"GK": 0, "DF": 0, "MF": 0, "FW": 0}
    seen = set()
    for rows in pools:
        for r in rows:
            pid = r["playerid"]
            if pid in seen:
                continue
            seen.add(pid)
            counts[player_line(r["preferredposition1"])] += 1
    return counts


def squad_line_counts(c, teamid, sources=None, nation=None):
    """{line: distinct players} the card sources offer, using the SAME pool squad_rows builds
    from (licensed, NG-safe, the sources' seasons / allseason / team overrides). One pass over
    the sources, de-duplicated by player (first source wins), bucketed by preferredposition1 via
    player_line -- no XI selection, fill_lines, jersey/name lookups or apply_lineup.

    A cheap stand-in for team() when the caller only needs to know whether the side can field
    its squad_lines (e.g. GK1/DF4/MF5/FW1): counting heads alone is not enough, a 51-card pool
    with no keeper is unusable. The draw asks this for every pot team before deciding if a
    `reserves` swap is needed; generating a whole 23-man squad for that yes/no cost ~5s cold.
    For a whole cup use squad_line_counts_batch instead -- this one is one fetch per source."""
    return _counts_from_pools(squad_pool(c, teamid, sources, nation))


def squad_line_counts_batch(c, requests, national=True):
    """squad_line_counts for a whole cup: {teamid: counts} from [(teamid, sources), ...].

    fetches all the cup's nationalities in one GROUP BY and each distinct source shape
    (season/current × nationality/teamid) in one SELECT, then rebuilds every team's pools
    in source order and hands them to the shared _counts_from_pools. The 2014 World Cup's
    can_field pass went from 96 full-table SQL (~1.5s) to 4 (~0.2s) with identical counts.

    `national=True` resolves each team's nationality in bulk (the national_code query, with
    its nations.json fallback) and filters sources by nationality; False filters by team id.
    Source shapes the batch cannot express -- `allseason` / a `seasons` list / a current
    season that differs from LEGACY -- fall back to the ordinary per-source _source_rows,
    so a future cup using them still gets the exact same answer, just slower."""
    reqs = [(int(t), tuple(srcs or ({"current": True},))) for t, srcs in requests]
    if not reqs:
        return {}

    # 1) all nationalities in one pass, exactly as national_code() would resolve them:
    #    most common linked code, then nations.json, cached for later team() calls too.
    ids = sorted({t for t, _ in reqs})
    nat_of = {}
    if national:
        for r in c.execute("SELECT nationalteamid, nationality, count(*) n FROM players "
                           "WHERE nationalteamid IN (%s) GROUP BY nationalteamid, nationality "
                           "ORDER BY nationalteamid, n DESC, nationality" %
                           ",".join(map(str, ids))):
            nat_of.setdefault(r["nationalteamid"], r["nationality"])
        codes = nation_codes()
        for tid in ids:
            if tid not in nat_of:
                nat_of[tid] = codes.get(tid)
            _NATIONAL_CODES[tid] = nat_of[tid]
    else:
        nat_of = {tid: None for tid in ids}

    # 2) group every source by the one SELECT that can answer all teams at once.
    groups = {}   # (kind, mode, season) -> [(key, teamid, source index)]
    fallback = []  # (teamid, src, index) -- shapes handled by the ordinary path
    for tid, srcs in reqs:
        nat = nat_of.get(tid)
        for i, src in enumerate(srcs):
            if src.get("allseason") or src.get("seasons"):
                fallback.append((tid, src, i))
                continue
            if src.get("current"):
                if CURRENT_SEASON != LEGACY_SEASON:  # current_rows' fallback SQL differs
                    fallback.append((tid, src, i))
                    continue
                kind, season = "current", CURRENT_SEASON
            elif src.get("season"):
                kind, season = "season", int(src["season"])
            else:
                fallback.append((tid, src, i))
                continue
            if src.get("team"):
                mode, key = "team", int(src["team"])
            elif nat:
                mode, key = "nat", int(nat)
            else:
                mode, key = "team", tid
            groups.setdefault((kind, mode, season), []).append((key, tid, i))

    # 3) one SELECT per shape; keep each source's own ORDER BY so a player with two cards
    #    of equal rating is de-duplicated the same way the per-team query would.
    pools = {}
    for (kind, mode, season), members in groups.items():
        keys = sorted({k for k, _, _ in members})
        joined = ",".join(map(str, keys))
        cond = ("p.nationality IN (%s)" % joined if mode == "nat" else
                "(p.teamid IN (%s) OR p.nationalteamid IN (%s))" % (joined, joined))
        order = "p.overallrating DESC, p.spid" if kind == "current" else "p.overallrating DESC"
        rows = c.execute("SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid "
                         "AND m.licensed = 1 WHERE %s%s AND p.spid / 1000000 = ? "
                         "ORDER BY %s%s" %
                         (cond, _ng_sql(), ("p.nationality, " if mode == "nat" else ""),
                          order), (season,)).fetchall()
        split = {k: [] for k in keys}
        for r in rows:
            if mode == "nat":
                split[r["nationality"]].append(r)
            else:
                for k in keys:  # a card can belong to several teamids (team + nationalteam)
                    if r["teamid"] == k or r["nationalteamid"] == k:
                        split[k].append(r)
        for key, tid, i in members:
            pools[(tid, i)] = split[key]
    for tid, src, i in fallback:
        pools[(tid, i)] = _source_rows(c, tid, src, nat_of.get(tid))

    return {tid: _counts_from_pools([pools[(tid, i)] for i in range(len(srcs))])
            for tid, srcs in reqs}


def squad_rows(c, teamid, sources=None, min_players=SELECTABLE, nation=None):
    """The cards a squad is built from, in priority order, one entry per card source:
    [{"season": 77}, {"season": 81, "team": 113395}, {"current": True}]

    - {"season": N} = the team's own cards of season N, licensed only (an unlicensed card never
      joins a squad). For a national team "own" means its nationality, not nationalteamid (see
      _team_filter). {"seasons": [N, M]} = the same rule for several seasons at once (the admin
      form's multi-select; order does not matter, cards are sorted by rating). {"season": N,
      "team": T} / {"seasons": [...], "team": T} = another team's cards of those seasons -- China's
      best squad is "2016 中国最强" (team 113395, 39 cards), filed under that club, not under
      nationalteamid 1413.
    - {"current": True} = strictly the current season (88 while no 26 LIVE, see current_rows).
    - {"allseason": True} = every season of the club's own cards (p.teamid = team, no historyopen
      filter) plus career cards of former players (playerhistory + historyopen = 1); by nationality
      for a national side. Each player's best-rated card, squad by rating.
      {"allseason": True, "seasons": [88, 85]} = fill from season 88, then 85, ... in that order.

    Sources are concatenated in order and de-duplicated by player (first source wins), so the
    earlier entries are the ones that make the squad; later ones only top it up to `min_players`.
    The first source is always taken whole (a nation with 23 14W cards fields all 23, not the best
    18). `sources=None` is the plain current-season pool the clubs use."""
    if not sources:
        return current_rows(c, teamid, nation)
    out, seen = [], set()
    for i, rows in enumerate(squad_pool(c, teamid, sources, nation)):
        whole = i == 0  # the first source decides the squad; the rest only fill the bench
        for r in rows:
            if r["playerid"] in seen:
                continue
            seen.add(r["playerid"])
            out.append(r)
            if not whole and len(out) >= min_players:
                return out
        if whole and len(out) >= min_players:
            return out
    return out


def player_line(pos):
    """Enums.PLAYERPOSITION index -> the line it belongs to."""
    return "GK" if pos == 0 else ("DF" if pos in LINES["DF"] else ("MF" if pos in LINES["MF"] else "FW"))


def bench_rows(rows, used, count=7):
    """Row indices of the seven substitutes. One card per BENCH_ROLES slot (a card fits when
    any of preferredposition1..4 is one of the slot's positions), then the best cards left
    by rating. `rows` are in priority/rating order, so the first fit is the highest-rated;
    `used` is the set of row indices already in the XI and is updated with the picks.

    The client used to fill an AI side's bench with the next seven cards by rating, which
    gave benches of seven midfielders or seven strikers. Sending the sub slots explicitly
    (pos = Enums.PLAYERPOSITION.SUB, see http_config.POS_SUB) makes the squad screen show a
    real 1 GK / 1 CB / 1 FB / 1 CM / 1 W / 1 ST shape; a hand-written squads.json lineup
    still replaces these with its own named bench (modules/tournaments.apply_lineup).

    The rating fill at the end holds keepers back until no outfielder is left, so the extra
    substitute is never a second keeper just because it out-rates the remaining field players --
    the roster's keeper count is decided by compose's quota, not by this bench."""
    out = []
    for slots in BENCH_ROLES:
        best = None
        for i, r in enumerate(rows):
            if i in used:
                continue
            # A natural fit in that role wins over a higher-rated card who only lists it
            # as a second/third position; rows are in rating order, so the first of equal
            # fitness is the best-rated one.
            primary = r["preferredposition1"] in slots
            any_pos = any(r[f"preferredposition{k}"] in slots for k in (1, 2, 3, 4))
            if not any_pos:
                continue
            key = (primary, r["overallrating"])
            if best is None or key > best[0]:
                best = (key, i)
        if best is not None:
            used.add(best[1])
            out.append(best[1])
    # Fill the remaining slots by rating. A keeper is held back to the last pass: the 23-man
    # roster already carries its quota of three (one starts, one takes the GK role slot above),
    # so rating-filling a third keeper into the bench is what used to produce two GK substitutes.
    # Only when no outfielder is left does a keeper get picked here ("unless nobody else").
    for keepers in (False, True):
        for i, r in enumerate(rows):
            if len(out) >= count:
                break
            if i in used:
                continue
            if (r["preferredposition1"] == 0) != keepers:
                continue
            used.add(i)
            out.append(i)
        if len(out) >= count:
            break
    return out[:count]


def slot_rating(row, pos):
    """The client's rating of a card at one squad slot: the ROLE_WEIGHTS of that position over
    his stats (the "Attr" the squad screens print). Used to pick the XI, and by
    modules/tournaments.py to fill a slot a configured lineup leaves open."""
    hc = _hc()
    return sum(row[k] * w for k, w in hc.ROLE_WEIGHTS[hc.POS_ROLE[pos]].items()) // 100


# trait1 bit order = PlayerListUtil.PLAYER_TRAITS (see tools/fo4_season.FO3_TRAITS[10]);
# FO3 has no separate leadership stat, the "leadership" characteristic is this bit.
LEADERSHIP_BIT = 1 << 10
# Enums.PLAYERPOSITION flanks, for corner-taker side preference: full-backs (RB/RWB, LB/LWB)
# and wide midfielders/wingers (RM/RW, LM/LW).
RIGHT_FB, RIGHT_WIDE = {2, 3}, {12, 23}
LEFT_FB, LEFT_WIDE = {7, 8}, {16, 27}
# fifadb.players.preferredfoot: 1 = right, 2 = left. Full-backs on their natural flank are
# preferred: an inverted full-back only starts the opposite side when his OVR beats the best
# natural-footed alternative by FOOT_OVR_GAP or more (e.g. a left-footed LB at RWB).
FOOT_RIGHT, FOOT_LEFT = 1, 2
FB_SLOTS = {2, 3, 7, 8}  # RB / RWB / LB / LWB
FB_POS = {2: {2, 3}, 3: {3, 2}, 7: {7, 8}, 8: {8, 7}}
FOOT_OVR_GAP = 5


def natural_foot(row, pos):
    """Whether a card's preferred foot matches a full-back slot's flank (other slots: True)."""
    if pos not in FB_SLOTS:
        return True
    try:
        foot = int(row["preferredfoot"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return True
    return foot == (FOOT_RIGHT if pos in (2, 3) else FOOT_LEFT)


def fb_fits(row, pos):
    """Whether a card can play a full-back slot through ANY preferredposition1..4."""
    return any(int(row[f"preferredposition{k}"] or -1) in FB_POS.get(pos, ())
               for k in (1, 2, 3, 4))


def enforce_strong_foot(rows, pick, at=None):
    """In `pick` ({slot: row index}), replace an inverted full-back by the best unassigned
    natural-footed candidate unless the inverted card's OVR leads by FOOT_OVR_GAP or more.
    The global slot-rating greedy alone can put a left-footed LB at RWB when no right-footed
    full-back outrates him at that slot."""
    at = at or slot_rating
    for pos in sorted(FB_SLOTS):
        i = pick.get(pos)
        if i is None or natural_foot(rows[i], pos):
            continue
        taken = set(pick.values())
        cands = [j for j, r in enumerate(rows)
                 if j not in taken and fb_fits(r, pos) and natural_foot(r, pos)]
        if not cands:
            continue
        best = max(cands, key=lambda j: (int(rows[j]["overallrating"]), at(rows[j], pos)))
        if int(rows[i]["overallrating"]) - int(rows[best]["overallrating"]) < FOOT_OVR_GAP:
            pick[pos] = best
    return pick

# Shirt numbers by Enums.PLAYERPOSITION: classic first choice, then positional alternates.
# 1 GK, 2/3 full-backs, 4/5 centre-backs, 6/8 midfielders, 7/11 wide, 9/10 forwards.
# A starter takes the first free number of his position; the rest of the roster follows, so
# every side keeps familiar numbers instead of numbering players by formation slot order.
POS_JERSEYS = {
    0:  (1, 12, 13, 22, 23),                # GK
    1:  (5, 4, 14, 15),                     # SW
    2:  (2, 12, 22), 3: (2, 12, 22),        # RB / RWB
    4:  (4, 5, 14, 15), 5: (5, 4, 14, 15), 6: (5, 4, 15, 14),  # RCB / CB / LCB
    7:  (3, 13, 23), 8: (3, 13, 23),        # LB / LWB
    9:  (6, 16, 21), 10: (6, 16, 21), 11: (6, 16, 21),          # CDM / DM
    12: (7, 17), 23: (7, 17),               # RM / RW
    13: (8, 6, 18, 20), 14: (8, 6, 18, 20), 15: (8, 6, 18, 20), # RCM / CM / LCM
    16: (11, 21), 27: (11, 21),             # LM / LW
    17: (10, 20, 22), 18: (10, 20, 22), 19: (10, 20, 22),       # CAM
    20: (9, 19, 20), 21: (9, 19, 20), 22: (9, 19, 20),          # ST / CF
    24: (9, 19, 20), 25: (9, 19, 20), 26: (10, 20, 22),         # RS / LS
}


def assign_jerseys(entries, explicit=None):
    """1..99 shirt numbers for `entries` = [(spid, pos), ...] in priority order (starters first).
    Each player takes the first free number of his position's POS_JERSEYS list, falling back to
    the lowest unused number; `explicit` = {spid: number} (from squads.json) wins and reserves
    its number first, so a configured lineup overrides only the players it actually names."""
    taken = {int(n) for n in (explicit or {}).values() if 0 < int(n) < 100}
    out = {spid: int(n) for spid, n in (explicit or {}).items() if 0 < int(n) < 100}
    for spid, pos in entries:
        if spid in out:
            continue
        n = next((x for x in POS_JERSEYS.get(pos, ()) if x not in taken), None)
        if n is None:
            n = next((x for x in range(1, 100) if x not in taken), 99)
        taken.add(n)
        out[spid] = n
    return out


def _corner_side_bonus(pos, corner):
    """Keep a right-sided player off the left corner and vice versa. A wrong-sided full-back
    is penalised hardest ("avoid a right back taking the left corner"), a wrong-sided winger
    less; a natural flank gets a small bonus so crossing alone rarely picks the wrong side."""
    if corner == "leftcorner":
        if pos in RIGHT_FB:
            return -30
        if pos in RIGHT_WIDE:
            return -15
        if pos in LEFT_FB or pos in LEFT_WIDE:
            return 8
    elif corner == "rightcorner":
        if pos in LEFT_FB:
            return -30
        if pos in LEFT_WIDE:
            return -15
        if pos in RIGHT_FB or pos in RIGHT_WIDE:
            return 8
    return 0


def set_piece_roles(xi):
    """Captain and the five Enums.KICKER_TYPES takers of a generated side, from its 11 starters
    `xi` = [(row, pos), ...]. Everything is picked from the XI because the client's Formasi and
    Peran panels only show a captain / taker who is in the starting eleven.

    Captain (including the keeper): the "leadership" trait1 bit wins first, then the slot rating
    and overall rating. Kickers (leftcorner, rightcorner, freekick, penalty, freekick2):
      leftcorner / rightcorner : crossing + own-flank bonus / wrong-flank penalty
      freekick                 : freekickaccuracy
      penalty                  : penalties + finishing
      freekick2                : freekickaccuracy + longpassing, excluding the freekick taker
    Keepers are excluded from set pieces. Equal scores break by slot rating, then overall rating,
    then position index, so the choice is deterministic. Manually configured squads.json entries
    still override these defaults (modules/tournaments.apply_lineup)."""
    if not xi:
        return "", [""] * 5

    def stat(row, name):
        return int(row[name] or 0)

    def rank(item):
        row, pos = item
        return (slot_rating(row, pos), stat(row, "overallrating"), -pos)

    captain = max(xi, key=lambda it: (bool(stat(it[0], "trait1") & LEADERSHIP_BIT), *rank(it)))[0]["spid"]
    outfield = [it for it in xi if it[1] != 0]
    if not outfield:
        return captain, [""] * 5

    def best(score, pool=outfield):
        return max(pool, key=lambda it: (score(it), *rank(it)))[0]["spid"] if pool else ""

    fk = best(lambda it: stat(it[0], "freekickaccuracy"))
    fk2 = best(lambda it: stat(it[0], "freekickaccuracy") + stat(it[0], "longpassing"),
               [it for it in outfield if it[0]["spid"] != fk])
    lc = best(lambda it: stat(it[0], "crossing") + _corner_side_bonus(it[1], "leftcorner"))
    rc = best(lambda it: stat(it[0], "crossing") + _corner_side_bonus(it[1], "rightcorner"))
    pen = best(lambda it: stat(it[0], "penalties") + stat(it[0], "finishing"))
    return captain, [lc, rc, fk, pen, fk2]


def fill_lines(c, teamid, sources, rows, mins, nation=None):
    """Append players until the squad meets the per-line minimums ({"GK": 1, "DF": 4, "MF": 5,
    "FW": 1}), taking the best ones still available. Picking 18 cards by rating does not give that
    for free: Austria's 14W set has no goalkeeper at all and Scotland's two defenders, so the XI
    would put an outfielder in goal. Cards the sources skip (older seasons) are the last resort --
    an Austrian keeper exists in season 88 but not as a 14W card. Licensed only, like the sources."""
    have = [player_line(r["preferredposition1"]) for r in rows]
    seen = {r["playerid"] for r in rows}
    pools = squad_pool(c, teamid, sources, nation) + [None]
    extra = []
    for ln, need in mins.items():
        short = int(need) - have.count(ln)
        for pool in pools:
            if short <= 0:
                break
            if pool is None:  # any licensed card this team has, whatever its season
                cond, args = _team_filter(teamid, nation)
                pool = c.execute(f"""SELECT p.* FROM players p
                                     JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                                     WHERE {cond}{_ng_sql()}
                                     ORDER BY p.overallrating DESC""", args).fetchall()
            for r in pool:
                if short <= 0:
                    break
                if r["playerid"] in seen or player_line(r["preferredposition1"]) != ln:
                    continue
                seen.add(r["playerid"])
                extra.append(r)
                short -= 1
    if not extra:
        return rows
    return (rows[:max(0, 30 - len(extra))] + extra) if len(rows) + len(extra) > 30 else rows + extra


def compose(rows, size, mins=None, max_gk=MAX_GK, quota=None, prefs=None):
    """Take `size` cards out of `rows` (already in priority order) for a real roster.

    Two shaping modes, both keeping `rows`'s priority order (rows[0] stays the captain):
      * `quota` (config `roster_quota`, e.g. {"GK":3,"DF":8,"MF":7,"FW":4}) is the target HEAD
        COUNT per line: take that many best cards of each line. Unlike `mins` (a floor that must
        be met but can be exceeded by the rating fill), a quota is the intended distribution of
        the STRUCTURED part of the roster -- it is what stops a 51-card pool of high-rated
        midfielders from squeezing the defenders out. `GK` doubles as the keeper cap. The quota
        need not add up to `size`: 3+8+7+4 = 22 of 23 leaves one WILDCARD place, taken at the end
        from the highest-rated card left in the whole pool, regardless of line or role -- except a
        keeper once the quota is met (no fourth GK unless the pool cannot field `size`). A roster
        larger than 23 (the 26-man Super World Cup) keeps that same 23rd wildcard, and its extra
        places beyond 23 take one defender, one midfielder, then the best cards left by rating.
      * `prefs` (config `roster_prefs`, needs `quota`) refines each line into POSITION roles,
        e.g. {"DF":{"CB":4,"RB":2,"LB":2},"MF":{"CDM":1,"CM":2},"FW":{"ST":2},
              "_team":{"W":2}}. Each role's number is a TARGET head count: take that many best
        cards fitting the role through ANY preferredposition1..4 (see ROLE_POS). Roles the pool
        cannot fill, and line head-count shortfalls, go to the OTHER lines round-robin so the
        spare places are shared instead of dumped on one high-rated line. `_team` holds cross-line
        floors (W = RM/LM/RW/LW). A role whose indices add up to more than its line quota is capped
        at the line quota; the remainder of each line (quota minus its named roles) is filled by
        rating from whatever fits the line.
      * without a quota, the old `mins` floor ("GK":1,"DF":4,"MF":5,"FW":1) plus at most `max_gk`
        keepers, then the best of the rest (clubs / a config that opts out).

    Needed because a rating-ordered cut does not respect a squad's shape: Brazil's 14W set has four
    keepers and a nation can end up with two left backs and no striker. Only what the pool cannot
    meet is skipped -- a side with three defenders still fields three."""
    if size <= 0 or len(rows) <= size:
        return rows

    def line_of(r):
        return player_line(r["preferredposition1"])

    if quota:
        targets = {ln: max(0, int(quota.get(ln, 0))) for ln in ("GK", "DF", "MF", "FW")}
        prefs = prefs or {}
        # The quota shapes the STRUCTURED places; any places up to `size` that it does not cover
        # (3+8+7+4 = 22 of 23) are wildcards, filled at the end by the best card left in the pool.
        structured = min(size, sum(targets.values()))
        keep, counts = set(), {}

        def add(i, ln):
            keep.add(i)
            counts[ln] = counts.get(ln, 0) + 1

        def role_fits(r, role):
            return any(r[f"preferredposition{k}"] in ROLE_POS.get(role, ())
                       for k in (1, 2, 3, 4))

        # 1) Named roles first, best (highest-rated) card per role. Each line's named roles are
        #    capped at that line's quota so a bad config cannot overrun the structured places.
        #    GK has no slots beyond its own count; it is taken whole first to guarantee the habit.
        for ln in ("GK", "DF", "MF", "FW"):
            named = prefs.get(ln) or {}
            if ln == "GK":
                named = {"GK": targets["GK"]}
            room = targets[ln]
            for role, want in sorted(named.items(), key=lambda kv: -int(kv[1])):
                want = min(max(0, int(want)), room)
                for i, r in enumerate(rows):
                    if want <= 0 or len(keep) >= structured:
                        break
                    # The role is matched on ANY preferredposition1..4, but the card must still
                    # BELONG to this line (by preferredposition1) -- otherwise an MF card whose
                    # p2 is CB would fill a DF role and head-count it as MF, breaking the quota.
                    if i in keep or line_of(r) != ln or not role_fits(r, str(role)):
                        continue
                    add(i, ln)
                    want -= 1
                    room -= 1

        # 2) Cross-line team floors (currently W = at least N of RM/LM/RW/LW). A card already
        #    picked for a line role counts; only the shortfall is picked from the pool, by rating.
        for role, want in (prefs.get("_team") or {}).items():
            want = max(0, int(want))
            have = sum(1 for i in keep if role_fits(rows[i], str(role)))
            for i, r in enumerate(rows):
                if have >= want or len(keep) >= structured:
                    break
                if i in keep or not role_fits(r, str(role)):
                    continue
                add(i, line_of(r))
                have += 1

        # 3) Fill each line up to its quota by rating (roles not named, or a role the pool could
        #    not fill), never exceeding a line's target while other lines are still short.
        for ln in ("GK", "DF", "MF", "FW"):
            for i, r in enumerate(rows):
                if counts.get(ln, 0) >= targets[ln] or len(keep) >= structured:
                    break
                if i in keep or line_of(r) != ln:
                    continue
                add(i, ln)

        # 4) Shortfall round-robin: whatever the pool could not supply on one line is handed to
        #    the OTHER lines turn by turn, allowing them to EXCEED their quota, so FW missing 3
        #    becomes MF+2/DF+1 (roughly even) instead of all three going to the highest-rated line.
        #    A line whose pool is exhausted drops out. Keepers stay capped at their quota, so a
        #    shortfall never smuggles in a fourth GK. Only fills the STRUCTURED places.
        lines = [ln for ln in ("DF", "MF", "FW", "GK") if any(line_of(r) == ln for r in rows)]
        while len(keep) < structured:
            picked = False
            for ln in list(lines):
                if len(keep) >= structured:
                    break
                if ln == "GK" and counts.get("GK", 0) >= targets["GK"]:
                    lines.remove("GK")
                    continue
                got = next((i for i, r in enumerate(rows)
                            if i not in keep and line_of(r) == ln), None)
                if got is None:  # this line's pool is exhausted -> stop offering it a turn
                    lines.remove(ln)
                    continue
                add(got, ln)
                picked = True
            if not picked:
                break

        # 5) Last resort for the STRUCTURED places: only keepers left (or every other line
        #    exhausted). Fill by rating; hold the keeper cap first, break it only if that is
        #    literally all there is.
        gk_cap = targets["GK"]
        for i, r in enumerate(rows):
            if len(keep) >= structured:
                break
            if i in keep:
                continue
            ln = line_of(r)
            if ln == "GK" and counts.get("GK", 0) >= gk_cap:
                continue
            add(i, ln)
        for i in range(len(rows)):
            if len(keep) >= structured:
                break
            if i not in keep:
                add(i, line_of(rows[i]))

        # 6) Wildcards: a quota that sums to less than `size` (3+8+7+4 = 22 of 23) leaves places
        #    for the highest-rated cards still unselected, whatever line or role they belong to --
        #    i.e. the best players who did not make the structured 22. Keepers are excluded once
        #    the quota is met: a fourth keeper only happens when the pool itself is too small to
        #    field `size` (compose returns early in that case, so the wildcard never smuggles one in).
        def wildcard_ok(i, ln):
            return i not in keep and not (ln == "GK" and counts.get("GK", 0) >= gk_cap)

        # 6a) The standard 23rd place: highest-rated card left in the pool, any line.
        first = max(0, min(size, ROSTER_SIZE) - structured)
        while first > 0:
            i = next((i for i, r in enumerate(rows) if wildcard_ok(i, line_of(r))), None)
            if i is None:
                break
            add(i, line_of(rows[i]))
            first -= 1
        # 6b) Places beyond the 23-man baseline (the 26-man Super World Cup has three): one
        #     defender, one midfielder, then the rest by rating. Without these, all four
        #     wildcards went to the best-rated cards left and a 26-man squad could carry only
        #     its quota of 8 DF / 7 MF while stacking forwards.
        if size > ROSTER_SIZE:
            for ln in ("DF", "MF"):
                if len(keep) >= size:
                    break
                i = next((i for i, r in enumerate(rows)
                          if i not in keep and line_of(r) == ln), None)
                if i is not None:
                    add(i, ln)
        # 6c) Everything left: best cards by rating (same keeper cap as above).
        for i, r in enumerate(rows):
            if len(keep) >= size:
                break
            if i in keep:
                continue
            ln = line_of(r)
            if ln == "GK" and counts.get("GK", 0) >= gk_cap:
                continue
            add(i, ln)
        return [r for i, r in enumerate(rows) if i in keep]

    mins = {k: int(v) for k, v in (mins or {}).items()}
    keep, counts = set(), {}

    def line_of(r):
        return player_line(r["preferredposition1"])

    def add(i, ln):
        keep.add(i)
        counts[ln] = counts.get(ln, 0) + 1

    for ln, need in mins.items():  # the shape first, best card of each line
        for i, r in enumerate(rows):
            if counts.get(ln, 0) >= need or len(keep) >= size:
                break
            if i in keep or line_of(r) != ln or (ln == "GK" and counts.get("GK", 0) >= max_gk):
                continue
            add(i, ln)
    for i, r in enumerate(rows):  # then the best of the rest
        if len(keep) >= size:
            break
        ln = line_of(r)
        if i in keep or (ln == "GK" and counts.get("GK", 0) >= max_gk):
            continue
        add(i, ln)
    for i, r in enumerate(rows):  # a pool of nothing but keepers still fills the roster
        if len(keep) >= size:
            break
        if i not in keep:
            add(i, line_of(r))
    return [r for i, r in enumerate(rows) if i in keep]


def team(c, teamid, sources=None, national=None, min_players=SELECTABLE, min_lines=None, by_nation=False,
         squad_size=None, formation=None, roster_quota=None, roster_prefs=None):
    """A stored team {teamid, summary, team}. `sources` picks the card seasons (see squad_rows);
    `national` says the team is a national side even when its cards are filed under a club (China
    fields "2016 中国最强", whose cards carry nationalteamid -1), so the squad still counts as a
    national team for the league/nation fields; `min_lines` ({"GK": 1, "DF": 4, ...}) tops the
    squad up per line, see fill_lines; `squad_size` cuts the roster to that many cards with the
    per-line shape above (a tournament's 23, see compose) -- None keeps the club default of 30 --
    and asks for a few spare cards so the cut can drop surplus keepers; `roster_quota` overrides
    that floor with a target head count per line ({"GK":3,"DF":8,"MF":7,"FW":4}, see compose);
    `roster_prefs` further refines each line into position roles (see compose/ROLE_POS);
    `by_nation` builds a
    national squad from its players' nationality instead of nationalteamid (which half the 14W
    cards lost); `formation` is the shape the XI lines up in -- a client formation entry, see
    formation_slots; None is the 4-4-2 below. Cards whose bare has no engine row are excluded by
    every squad query (see _ng_sql); a player's own team is read from stored state, not built here."""
    hc = _hc()
    if teamid <= 0:  # no card has one; nationalteamid -1 = none (would match 53k cards)
        return None
    slots = formation_slots(formation)
    formationid = int((formation or {}).get("formationid") or FORMATION_ID)
    nat = national_code(c, teamid) if by_nation else None
    if nat is not None:
        national = True  # a squad picked by nationality is a national side by construction
    # A cut to `squad_size` needs spare cards to keep the shape: a nation whose pool is exactly 23
    # cards cannot drop two of its five keepers without falling short (see compose).
    want = max(min_players, int(squad_size) + 6) if squad_size else min_players
    rows = squad_rows(c, teamid, sources, want, nat)
    inferred = national is None
    national = any(r["nationalteamid"] == teamid for r in rows) if inferred else bool(national)
    if sources:
        # already in priority order: first source first, its cards by rating
        best = {}
        for r in rows:
            best.setdefault(r["playerid"], r)
        # A roster_quota must pick from the WHOLE pool: the rating top-30 is mostly
        # midfielders (Spain's 1839-card allseason pool has 603 DF, but only 5 of them
        # are in the top 30), so carving a 3/8/7/4 distribution out of 30 cards can never
        # reach 8 DF. Keep every de-duplicated card and let compose take each line's
        # best quota. Without a quota the club keeps its historic 30-card cut.
        rows = list(best.values()) if roster_quota else list(best.values())[:30]
    else:
        best = {}
        # the club's current-season cards (as on fifaaddict); older seasons (former players, e.g.
        # a 2006 Ronaldinho at Barcelona) and season 0 (engine template cards, ratings 120+, not on
        # fifaaddict) only when the current squad is too small
        keep = (CURRENT_SEASON, LEGACY_SEASON)
        for r in rows:
            if r["spid"] // 1000000 in keep or len(best) < SELECTABLE:
                best.setdefault(r["playerid"], r)
        # current-season cards first (2017's overallrating column runs ~5 above the client's rating)
        rows = sorted(best.values(), key=lambda r: (r["spid"] // 1000000 != CURRENT_SEASON, -r["overallrating"]))[:30]
    if min_lines:  # 1 GK / 4 DF / 5 MF / 1 FW, before the XI is picked
        rows = fill_lines(c, teamid, sources, rows, min_lines, nat)
    if squad_size:  # a tournament's 23: a roster_quota if given, else per-line minimums + keeper cap
        rows = compose(rows, int(squad_size), min_lines, quota=roster_quota, prefs=roster_prefs)
    if len(rows) < 11:
        return None
    # XI: best (player, slot) pairs by the client's rating at that slot (the "Attr" the squad
    # screens show); goalkeepers only in goal. A slot left over takes the best remaining player.
    at = slot_rating
    pick = {}
    for _, i, pos in sorted(((at(r, pos) + FIT_BONUS * (r["preferredposition1"] in FITS.get(pos, {pos})), i, pos)
                             for i, r in enumerate(rows) for pos, _, _ in slots
                             if (pos == 0) == (r["preferredposition1"] == 0)), reverse=True):
        if pos not in pick and i not in pick.values():
            pick[pos] = i
    pick = enforce_strong_foot(rows, pick, at)
    for pos, _, _ in slots:
        if pos not in pick:
            pick[pos] = max((i for i in range(len(rows)) if i not in pick.values()), key=lambda i: at(rows[i], pos))
    positions = [{"spid": rows[pick[pos]]["spid"], "pos": pos, "starting": [*participation(rows[pick[pos]]), x, y]}
                 for pos, x, y in slots]
    # Shirt numbers by position (MenuScreen kicker data reads player.jersey; 0 = no number):
    # XI in slot order first, then the role-shaped bench, then the rest of the roster.
    bench = bench_rows(rows, set(pick.values()))
    order = [(p["spid"], p["pos"]) for p in positions]
    order += [(rows[i]["spid"], rows[i]["preferredposition1"]) for i in bench]
    order += [(r["spid"], r["preferredposition1"]) for r in rows]
    numbers = assign_jerseys(order)
    players = [{"spid": r["spid"], "expandme": "player", "price": r["overallrating"],
                "jersey": numbers[r["spid"]],
                "jerseyname": jersey_name(c, r["playerid"], r["spid"])}
               for r in rows]
    # kickers is an Array indexed by Enums.KICKER_TYPES (leftcorner, rightcorner, freekick,
    # penalty, freekick2); an Object here fails "Type Coercion ... to Array". Captain and the
    # five takers are picked from the XI by set_piece_roles (leadership / set-piece attributes /
    # corner flank), not by roster order or the last five formation slots.
    captain, kickers = set_piece_roles([(rows[pick[pos]], pos) for pos, _, _ in slots])
    squad = {"positions": positions, "captain": captain, "kickers": kickers, "formation": formationid}
    formations = [{"formationid": formationid,
                   "formationname": (formation or {}).get("formationname") or "4-4-2",
                   "positions": [f[0] for f in slots], "offsets": [{"x": f[1], "y": f[2]} for f in slots]}]
    league = NATIONAL_LEAGUE if national else max(set(r["leagueid"] for r in rows), key=[r["leagueid"] for r in rows].count)
    # A national side is named by the nation its cards carry, not by the team id: the client names
    # nations by the nationality code (NATIONNAMES_CHI 27 = 意大利, 54 = 巴西), so nation.id 1343
    # names nothing. The code is read from the cards that kept nationalteamid and falls back to the
    # squad's most common nationality (Italy kept 4 of them in 14W).
    nation = nat if nat is not None else (national_code(c, teamid) if national else None)
    if nation is None:
        nation = max(set(r["nationality"] for r in rows), key=[r["nationality"] for r in rows].count)
    # A league has no country of its own, but the cup picker's right panel asks for one:
    # CupCreationTeamSelectionScene.setTeamInfo prints NATIONNAME(summary.league.nationid) and
    # loads the flag by the same id, so a national side carries its nation code next to league 78
    # (NATIONNAMES_CHI 54 = 巴西). Only for national sides -- a club's league id is a real league.
    league_info = {"id": league}
    if national:
        league_info["nationid"] = int(nation)
    name, rival = TEAM_INFO.get(teamid, ("", ""))
    # TeamInfoNew (club confirmation popup): TEAMNAME + crest by id, ovr.FW/MF/DF bars and
    # teamgrade stars: card ratings at each player's own position (the lobby HUD's
    # http_config.team_summary adds slot, grade, level and team color, as the squad list does)
    ovr = {p["spid"]: hc.card_ovr(p["spid"]) for p in positions}
    line = {k: round(sum(ovr[p["spid"]] for p in positions if p["pos"] in r) / sum(p["pos"] in r for p in positions))
            for k, r in LINES.items()}
    summary = {"teamid": teamid, "id": teamid, "numofselectableplayers": int(squad_size or SELECTABLE),
               "name": name,
               "league": league_info, "nation": {"id": nation, "name": NATION_NAMES.get(nation, "")},
               "rival": {"name": rival}, "ovr": line, "teamgrade": team_grade(sum(ovr.values()) / len(ovr))}
    # The bench is appended last so ovr/line/teamgrade above stay the XI's numbers. An explicit
    # SUB slot keeps the client from re-filling the bench with the next seven cards by rating;
    # a configured squads.json lineup overwrites the whole positions list with its own bench.
    positions += [{"spid": rows[i]["spid"], "pos": hc.POS_SUB} for i in bench]
    return {"teamid": teamid, "summary": summary,
            "team": {"teamid": teamid, "squad": squad, "players": players, "formations": formations}}


def main():
    ids = [int(a) for a in sys.argv[1:]] or [t for t in DEFAULT_TEAMS
                                             if os.path.exists(os.path.join(CRESTS, f"s{t}.png"))]
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    items = [t for t in (team(c, i) for i in ids) if t]
    for t in items:
        with open(os.path.join(OUT, f"static_info_authentic_team_all_{t['teamid']}.json"), "w") as f:
            json.dump({"summary": t["summary"], "team": t["team"]}, f)
        print(t["teamid"], len(t["team"]["players"]), "players, captain", t["team"]["squad"]["captain"])
    with open(os.path.join(OUT, "static_info_authentic_team_recommendation.json"), "w") as f:
        json.dump(items, f)


if __name__ == "__main__":
    main()
