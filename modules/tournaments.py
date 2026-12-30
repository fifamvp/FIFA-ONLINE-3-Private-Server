"""Tournament cups (PvE): the World Cup / European Championship engine.

An event is data: one entry of config/tournaments.json -- metaid, name, the seeding pots, the card
sources a side is built from, and the format. This module turns that entry into a cup-shaped
instance the client already knows how to draw (CupProxy / CupMainScreen), picks both squads, plays
the AI rounds and builds the knock-out bracket.

Why a cup at all: the client has no worldcup button (MainMenuInfoDefines hardcodes league/cup/rtw)
and its competition creation scene cannot be reached, but CupFrontScreen draws any /cup/list tile.
So a tournament goes through the ordinary cup flow -- /cup/list -> the 3-wheel team picker
(SORTNATION / SORTLEAGUE / SORTTEAM) -> POST /cup/new -> /cup/<id>/match, /cup/<id>/next -- and the
player coaches a NATIONAL team. The id travels, not the squad: the client resolves nationalteamid
-> nation from its own static DB, and the squad behind the id is picked by NATIONALITY rather than
nationalteamid, because 547 of the 1040 14W cards carry -1 and the whole of Italy's 2014 set does
(gen_teams.national_code / ._team_filter).

Where the rest lives: the /cup/* endpoints for both cup kinds are in modules/cup_api.py, which
calls in here for a "wcpve" cup; the club cup engine (new_cup, cup_play_round, cup_refresh_stats) is
upstream code and stays in http_config.py, reached through `hc`.

This is a config entry and not a responses/ file on purpose: responses/<path>.json is an HTTP
response override keyed by request path (see from_file in http_config), so a file there would
shadow an endpoint.
"""
import copy
import json
import os
import random
import time
import unicodedata
from contextlib import closing

import gen_teams

from modules import hc  # http_config, resolved lazily (see modules/__init__.py)

TOURNAMENT_CONFIG = ("config", "tournaments.json")


def tournament_config_file():
    """config/tournaments.json, resolved per call: importing this module must not read anything
    off the host (see `hc` in modules/__init__.py)."""
    return os.path.join(hc.HERE, *TOURNAMENT_CONFIG)


# The event's own card sources are part of the event, not of these defaults: 14W is season 77,
# 2018 is another season code, and a config that puts one of them here would field 14W players in
# every future tournament. A cup that says nothing falls back to the plain current pool.
TOURNAMENT_DEFAULTS = {"card_sources": [{"current": True}],
                       # A tournament side is the real 23-man squad: 11 XI + 7 named + 5 reserves
                       # (config/squads.json `reserves`), so squad_size is 23 unless a cup says
                       # otherwise. squad_lines is the shape the server keeps when it fills the
                       # roster itself: at least 4 defenders / 5 midfielders / 1 striker and at
                       # most 3 keepers (gen_teams.compose).
                       "squad_size": gen_teams.ROSTER_SIZE,
                       "squad_lines": {"GK": 1, "DF": 4, "MF": 5, "FW": 1},
                       # roster_quota is the target distribution of the STRUCTURED 22
                       # (GK3/DF8/MF7/FW4); the 23rd is a wildcard: best card left in the pool,
                       # never a fourth keeper. A larger cup roster (the 26-man Super World
                       # Cup's extra 3 places) takes 1 DF, 1 MF and the rest by rating.
                       # Distinct from squad_lines' XI floor: compose()
                       # uses it to pick the roster, squad_lines still decides whether a side
                       # can field an XI in the draw. A line the pool cannot fill gives its
                       # structured places to the others round-robin.
                       "roster_quota": {"GK": 3, "DF": 8, "MF": 7, "FW": 4},
                       # roster_prefs refines each line into position roles (needs roster_quota).
                       # Role numbers are targets through ANY preferredposition1..4 (ROLE_POS);
                       # DF 4CB+2RB+2LB, MF >=1CDM+2CM, FW >=2 ST/CF, and a cross-line floor of
                       # 2 wingers (RM/LM/RW/LW). Each line's roles should sum to its roster_quota;
                       # unfilled roles and quota shortfalls go to the other lines round-robin.
                       "roster_prefs": {"DF": {"CB": 4, "RB": 2, "LB": 2},
                                        "MF": {"CDM": 1, "CM": 2},
                                        "FW": {"ST": 2},
                                        "_team": {"W": 2}},
                       "min_players": 11, "type": "wcpve",
                       # scope decides what the draw fields and how a squad is built:
                       #   "nation"  national teams, picked by NATIONALITY (see gen_teams._team_filter)
                       #   "club"    clubs, picked by teamid, filed under their real league
                       # It is the only thing that tells the World Cup and a Champions League apart
                       # in the engine; everything else is pots + format.
                       "scope": "nation",
                       # "authentic" = the player takes over a licensed side, so the team picker
                       # previews THAT side's squad instead of the coach's own club (see
                       # ep_authentic_team); "user" would lock the coach's club, "nation" opens the
                       # same picker but previews his own players. Per cup override as usual.
                       "teamselect": "authentic", "trophy": "66", "skin": "66", "quality": 4,
                       # card_grade is filled in by tournament_config(): it is the host's
                       # CUP_AI_GRADE, and nothing may read the host at import time (see _Host).
                       # It is the fallback only: `cpu_difficulty` (config/tournaments.json)
                       # gives the +N and the EXP level per AI level, see tournament_cpu_boost.
                       "matchcount": 7, "reward": 6000000, "format": {},
                       # Yellow/red card accumulation and suspensions. A cup with no `discipline`
                       # (e.g. the Champions League) keeps its old, card-free behaviour.
                       "discipline": None}
_TOUR_CACHE = {"mtime": None, "cups": [], "leagues": {}}
_TOUR_SQUADS = {}


def tournament_config():
    """The enabled cups and league config of config/tournaments.json, re-read when the file's
    mtime changes: a config edit needs no server restart for the NEXT cup / match. A cup already
    in progress keeps the copy of the format stored on it (cup["format"])."""
    try:
        mtime = os.stat(tournament_config_file()).st_mtime
    except OSError:
        return []
    if _TOUR_CACHE["mtime"] != mtime:
        with open(tournament_config_file(), encoding="utf-8") as f:
            cfg = json.load(f)
        base = dict(TOURNAMENT_DEFAULTS, **(cfg.get("defaults") or {}))
        base.setdefault("card_grade", hc.CUP_AI_GRADE)  # a config that says nothing: +1 like the AI
        cups = []
        for e in cfg.get("cups") or []:
            if not e.get("enabled", True):
                continue
            d = dict(base, **{k: v for k, v in e.items() if not k.startswith("_")})
            d["format"] = dict(base.get("format") or {}, **(e.get("format") or {}))
            cups.append(d)
        _TOUR_CACHE.update(mtime=mtime, cups=cups, leagues=cfg.get("leagues") or {})
        _TOUR_SQUADS.clear()
    return _TOUR_CACHE["cups"]


def tournament_entry(metaid):
    """One configured cup by metaid, or None."""
    try:
        metaid = int(metaid or 0)
    except (TypeError, ValueError):
        return None
    return next((e for e in tournament_config() if int(e.get("metaid") or 0) == metaid), None)


def tournament_cpu_boost(entry, difficulty):
    """(grade, level) the CPU's cards carry at this cup's AI level -- config `cpu_difficulty`.

    The key is the difficulty the client sent to POST /cup/new (0 amateur .. 4 legendary, the same
    number match.gamesettings.difficulty gets), clamped to CUP_LEVELS. An entry is
    {"grade": +N, "level": LV}; either may be left out (grade falls back to the cup's card_grade,
    level to 0 = keep the generated roster's LV.1). A difficulty the table does not list -- or a
    config with no table at all -- therefore behaves exactly like a cup did before it existed:
    card_grade at LV.1. "*" is the catch-all for every difficulty.

    Both ends of a national-team cup are generated squads, so both take this (ep_cup_match and
    cup_lineup_side); a scope-"club" cup fields my own club on my side, so only the AI takes it.
    The boost is the same one a league opponent gets (cpu_grade / cpu_level): owned_team() adds
    level - 1 + GRADE_BOOST[grade] to every stat and prices the card at its grade."""
    d = max(0, min(hc.CUP_LEVELS - 1, int(difficulty or 0)))
    table = (entry or {}).get("cpu_difficulty") or {}
    spec = table.get(str(d)) or table.get("*") or {}
    grade = spec.get("grade")
    if grade is None:
        grade = (entry or {}).get("card_grade", hc.CUP_AI_GRADE)
    return max(0, int(grade or 0)), max(0, int(spec.get("level") or 0))


def is_club_cup(cup):
    """True when this event (a cup instance or a config entry) fields clubs instead of national
    teams. A cup instance carries `scope` itself (new_tournament_cup copies it), so a config edit
    cannot turn a cup in progress into the other kind; older instances fall back to the config."""
    if not cup:
        return False
    if cup.get("scope"):
        return cup["scope"] == "club"
    return ((tournament_entry(cup.get("metaid")) or {}).get("scope")) == "club"


def tournament_group_names(entry):
    """The group letters of a cup ("ABCDEFGH" -> 8 groups), the length of every pot."""
    return str(((entry or {}).get("format") or {}).get("group_names") or "ABCDEFGH")


def tournament_size(entry):
    """How many teams the cup fields: one per pot per group, a `random` pot counting as a full
    pot. This is `teamcount_desc` on the tile and the size the client draws in the group page."""
    names = len(tournament_group_names(entry))
    total = 0
    for pot in (entry or {}).get("pots") or ():
        teams = pot.get("teams") or ()
        total += names if pot.get("random") else len(teams)
    return total


def validate_pots(entry):
    """Dry-run the pot shape for the admin save: (pot_number, message_key, *args) or None.

    Only checks what can be decided without the DB -- the named-teams mode, whose pool is right
    there in the config. A short list makes tournament_pots() raise at draw time, so catching it
    on save gives a useful error instead of a broken cup. The league mode's pool comes from
    hc.cup_club_ids() (DB); that one is left to the draw itself, which already handles a short
    pool by raising there.
    """
    names = len(tournament_group_names(entry))
    used = set()
    for pi, pot in enumerate((entry or {}).get("pots") or ()):
        written = [int(t[0]) for t in pot.get("teams") or ()]
        need = names - len(written)
        rnd = pot.get("random")
        if rnd:
            need = int(rnd.get("count") or 0) or need
            # Same inference as the form: an explicit mode wins; without one, teams present
            # means the named-teams mode, otherwise it's a league draw (old configs).
            mode = rnd.get("mode") or ("teams" if rnd.get("teams") else "league")
            if mode == "teams":
                pool = {int(t[0]) for t in rnd.get("teams") or ()}
                avail = len(pool - used - set(written))
                if avail < max(0, need):
                    return (pi + 1, "e_tn_pot_short", max(0, need), avail)
        used.update(written)
    return None


def tournament_random_pool(entry, rnd):
    """The [(teamid, "")] pool a `random` pot draws from, strongest first.

    Two mutually exclusive modes (the admin form writes `mode` when you switch):
      mode="teams" (default when teams are listed) -- rnd.teams are used as-is, no league/top cut.
      mode="league" -- rnd.teams is ignored even if stale; draw from the club pool below.
    Old configs have no `mode`: they keep the original behaviour (teams win when present).

    rnd.teams      explicit ids (same shape as a pot's teams)
    rnd.leagues    keep only clubs of these league ids (gamedata/team_league.json)
    rnd.exclude    drop these teamids (e.g. the legacy licensed id 45 "尤文图斯" when 114153
                   "皮埃蒙特" is the unlicensed Juventus already seeded in another pot)
    rnd.top        keep only the strongest N of what is left (a rank cut: 64 = ranks 1..64)
    rnd.count      how many to draw (default: the pot's missing places)

    The base pool is hc.cup_club_ids() -- clubs that can field a starting XI, strongest first --
    so a cup that asks for `{"random": {}}` still gets real clubs. A cup whose card_sources is
    wider than current (allseason / a seasons list) passes that source down, so a club whose
    current-season cards fall short but that the source CAN field (e.g. AC Milan under allseason's
    player-history pool) still joins the draw -- the pool matches the cup's actual card source."""
    excluded = {int(t) for t in (rnd.get("exclude") or ())}
    explicit = () if rnd.get("mode") == "league" else (rnd.get("teams") or ())
    if explicit:
        return [(int(t[0]), str(t[1]) if len(t) > 1 else "")
                for t in explicit if int(t[0]) not in excluded]
    # The cup-level card source (not a per-team override: the pool is a list of clubs, not one
    # team's cards). Pick the first source that widens beyond current, else stay current.
    sources = (entry or {}).get("card_sources") or TOURNAMENT_DEFAULTS["card_sources"]
    src = next((s for s in sources if s.get("allseason") or s.get("seasons")), None)
    ids = list(hc.cup_club_ids(src=src))
    leagues = rnd.get("leagues") or ()
    if leagues:
        from modules.team_picker import team_league  # lazily: team_picker imports this module
        tl = team_league()
        keep = {int(t) for lid in leagues
                for t in (tl.get(str(int(lid))) or {}).get("teamids") or ()}
        ids = [t for t in ids if t in keep]
    if excluded:
        ids = [t for t in ids if t not in excluded]
    if rnd.get("top"):
        ids = ids[:int(rnd["top"])]
    return [(t, "") for t in ids]



def tournament_teamids(entry=None):
    """The national teamids a configured cup fields, pot by pot (pot 1 = the seeds first, which is
    the order the team wheel shows). entry=None gives the whole configured set of *national* cups:
    a scope-"club" cup's pots are clubs, and 欧冠's 24 of them used to land in SORTTEAM["78"], so
    the national-team wheel ended with Real Madrid and Arsenal on it. The pots, not
    gen_teams.club_index, are the authority: club_index drops any side whose 14W cards lost
    nationalteamid (Brazil), and they are still in the draw."""
    out = []
    for e in ([entry] if entry is not None else tournament_config()):
        if entry is None and (e.get("scope") or "nation") == "club":
            continue
        for pot in e.get("pots") or ():
            for t in pot.get("teams") or ():
                tid = int(t[0])
                if tid not in out:
                    out.append(tid)
    return out


def tournament_entry_of_team(teamid):
    """The configured cup that fields this team, or None: a national team for a World Cup, a club
    for a scope-"club" cup (the team picker previews that side's squad through this, see
    ep_authentic_team)."""
    return next((e for e in tournament_config() if int(teamid) in tournament_teamids(e)), None)


def tournament_meta(entry, list_type="wcpve"):
    """A /cup/list entry for a tournament. list_type="pve" is what CupFrontScreen draws (the
    instance itself stays "wcpve", which is what ep_cup_next/ep_cup_match branch on);
    teamselect != "user" is what makes CupController open the 3-wheel nation picker instead of
    locking the coach's own club ("authentic" additionally makes the picker preview the picked
    team's own squad, and hides the squad screen's contract-extension button).

    joinable is not just a fee/flag bag: CupProxy hands it to TeamSelectionUtil.rearrangeData as
    the picker's whitelist, which runs while joinable.allteams is falsy, keeps leagueids'
    leagues / teamids' teams and then rebuilds all three wheels from them. Leaving it true hands
    the picker SORTTEAM's whole league-78 list (every nation with a playable squad plus the cups'
    pot teams, Brazil included), which is what a private server wants: pick China or India and
    the draw files you in pot 4. A cup that should only offer its own participants -- the real
    32-team World Cup -- sets joinable_teams="pots".

    A nation cup always narrows to league 78, because SORTNATION now lists every nation's clubs
    too (the same wheels feed Item > Ganti tim, which needs them, see team_picker.ep_sortnation):
    without the whitelist the picker would offer clubs for a national-team cup. leagueids, not
    teamids, so the whole "国家队" league stays -- that is the list the wheel had before."""
    n = tournament_size(entry)
    meta = hc.cup_meta(entry["metaid"], entry["name"], entry.get("trophy"), entry.get("quality"),
                    entry.get("matchcount"), n or 32, entry.get("reward"))
    teams = tournament_teamids(entry)
    pots_only = teams and entry.get("joinable_teams") == "pots"
    if pots_only:
        joinable = dict(meta["joinable"], allteams=False, teamids=teams)
    elif entry.get("scope") == "nation":
        joinable = dict(meta["joinable"], allteams=False, leagueids=[gen_teams.NATIONAL_LEAGUE])
    else:
        joinable = meta["joinable"]
    return dict(meta, type=list_type, teamselect=entry.get("teamselect"), skin=entry.get("skin"),
                joinable=joinable)


def cup_or_tournament_meta(metaid):
    """The /cup/list entry of any cup id: a club cup from CUPS, or a configured tournament (list
    type "pve"; the instance itself is "wcpve"). Callers only read trophy / skin / prize off it."""
    meta = next((m for m in hc.CUPS if m["metaid"] == metaid), None)
    if meta is not None:
        return meta
    e = tournament_entry(metaid)
    return tournament_meta(e, "pve") if e else None


def tournament_card_sources(entry, teamid):
    """The card sources of one tournament team: config/squads.json's per-team card_sources
    (which already merges defaults -> teams -> cups.<metaid>.teams), else its own override in the
    cup config, else the cup's, else the current pool."""
    sq = lineup_entry(entry, teamid)
    if sq and sq.get("card_sources"):
        return sq["card_sources"]
    ov = ((entry or {}).get("team_overrides") or {}).get(str(teamid)) or {}
    return (ov.get("card_sources") or (entry or {}).get("card_sources")
            or TOURNAMENT_DEFAULTS["card_sources"])


def league_card_sources(teamid):
    """The card sources of a league AI side: config/squads.json's per-team card_sources
    (defaults -> teams.<id>), else that league's entry in config/tournaments.json's `leagues`,
    else `leagues.defaults`, else None (the caller then uses the plain current pool)."""
    sq = lineup_entry(None, teamid)
    if sq and sq.get("card_sources"):
        return sq["card_sources"]
    tournament_config()  # refresh the cache (and its `leagues` copy) on mtime change
    cfg = _TOUR_CACHE.get("leagues") or {}
    lid = None
    try:
        from modules.team_picker import team_league  # lazy: team_picker imports this module
        tl = team_league()
        tid = int(teamid)
        lid = next((int(k) for k, v in tl.items()
                    if tid in (v.get("teamids") or ())), None)
    except (TypeError, ValueError, ImportError, AttributeError):
        lid = None
    if lid is not None:
        entry = cfg.get(str(lid)) or {}
        if entry.get("card_sources"):
            return entry["card_sources"]
    return (cfg.get("defaults") or {}).get("card_sources")


def league_discipline_rule(leagueid):
    """The discipline rule for a league id: its own `discipline` merged over
    `leagues.defaults.discipline`. Config is re-read when its mtime changes."""
    tournament_config()
    cfg = _TOUR_CACHE.get("leagues") or {}
    base = (cfg.get("defaults") or {}).get("discipline") or {}
    own = (cfg.get(str(leagueid)) or {}).get("discipline") or {}
    rule = dict(base, **own)
    return copy.deepcopy(rule) if rule else None


# --- configured squads (config/squads.json) -------------------------------- #
#
# A tournament side is generated: gen_teams picks the best XI of the event's card sources in a
# 4-4-2. This section puts a hand-written lineup on top of it -- formation, XI, bench, shirt
# numbers, captain, corner / free-kick / penalty takers, and optionally the CPU's tactic board.
#
# Why a config file and not responses/: same reason as config/tournaments.json (see the module
# docstring) -- responses/<path>.json shadows a real endpoint.
#
# Shape, one entry per team, shared by every cup with a per-cup override:
#   {"defaults": {...}, "teams": {"<teamid>": {...}},
#    "cups": {"<metaid>": {"teams": {"<teamid>": {...}}}}}
# A player is written as a name (looked up in that team's own `players` map, the 1:1 name ->
# playerid roster of the team), as a playerid (an int), or as {"playerid": N, "season": S} to force
# one card. Keeping the map per team means "R. Rodriguez" in Switzerland's block can only be the
# Swiss one, without a global map having to spell out which Ricardo it means. Names are matched
# folded: nameschi / nameseng full, short or shirt name, no case / spacing / accents (Höwedes =
# Howedes). A name missing from the map falls back to the squad's own pool.
#
# The card a player gets: his card that the squad already has (the pool's first one), else the
# event's own season (14W = 77), else the current pool's season (88 / 300), else his newest licensed
# card whatever season it is -- a 2014 side fields Fred on his 2010 card rather than a hole. A
# configured player the pool cannot offer at all is added to the squad from that season -- that is
# how a lineup names someone outside its nation's pool, or a card of another season on purpose.
#
# The roster is 11 starters + 7 named subs + 5 `reserves` = the real 23, and the configured players
# always make it: the server only fills what the config leaves open (see apply_lineup).
LINEUP_FILE = ("config", "squads.json")
LINEUP_SUBS = 7  # the bench the client expects (owned_team.fill_squad tops it up to 7)
LINEUP_RESERVES = 5  # the rest of a 23-man squad; they are in players, not in squad.positions
_LINEUP_CACHE = {"mtime": None, "data": {}}
_FOLD = str.maketrans({"ø": "o", "Ø": "o", "ł": "l", "Ł": "l", "đ": "d", "Đ": "d", "ß": "ss",
                       "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "þ": "th", "ð": "d"})


def lineup_file():
    """config/squads.json (the base). Resolved per call (importing this module reads nothing
    off the host); gamedata/squads.json overlays it with a minimal delta."""
    return os.path.join(hc.HERE, *LINEUP_FILE)


def lineup_override_file():
    """gamedata/squads.json: only edited team entries, never a copy of the base file."""
    return os.path.join(hc.HERE, "gamedata", "squads.json")


def lineup_mtime():
    """Watch both files so creating/removing the gamedata delta invalidates the cache."""
    return tuple(os.stat(p).st_mtime if os.path.isfile(p) else 0
                 for p in dict.fromkeys([lineup_file(), lineup_override_file()]))


def _sq_team_path(path):
    """Whether `path` points at one team entry (which replaces, not merges, the base entry)."""
    return ((len(path) == 3 and path[0] == "teams")
            or (len(path) == 2 and path[0] == "teams" and path[1].isdigit())
            or (len(path) == 4 and path[0] == "cups" and path[2] == "teams"))


def merge_squads_delta(base, delta, path=()):
    """Overlay gamedata/squads.json (a minimal delta) on config/squads.json.
    Container dicts merge recursively, a team entry replaces the base entry wholesale,
    and null deletes a key. The delta never needs _readme or _slots from the base."""
    if not isinstance(delta, dict):
        return base
    out = dict(base) if isinstance(base, dict) else {}
    for k, v in delta.items():
        p = path + (str(k),)
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict) and not _sq_team_path(p):
            out[k] = merge_squads_delta(out[k], v, p)
        else:
            out[k] = v
    return out


def lineup_config():
    """config/squads.json overlaid by gamedata/squads.json's delta, re-read when their mtimes
    change: editing a lineup needs no restart, and the squad cache is dropped so the next draw /
    match builds the squads again."""
    mtime = lineup_mtime()
    if not any(mtime):
        return {}
    if _LINEUP_CACHE["mtime"] != mtime:
        try:
            with open(lineup_file(), encoding="utf-8") as f:
                data = json.load(f)
            override = lineup_override_file()
            if os.path.isfile(override):
                with open(override, encoding="utf-8") as f:
                    delta = json.load(f)
                data = merge_squads_delta(data, delta)
        except (OSError, ValueError) as e:
            print("squads.json unavailable:", e, flush=True)
            return {}
        _LINEUP_CACHE.update(mtime=mtime, data=data if isinstance(data, dict) else {})
        _TOUR_SQUADS.clear()
    return _LINEUP_CACHE["data"]


def _allseason_lineup(entry, teamid, defaults, cup_team):
    """Whether the effective card sources for this side are all-season, which selects
    teams.allseason instead of teams.current as the team's default lineup layer.
    Mirrors tournament_card_sources / league_card_sources precedence without calling
    lineup_entry (which calls this function)."""
    teams = lineup_config().get("teams") or {}
    def branch_sources(key):
        branch = teams.get(key) if isinstance(teams.get(key), dict) else {}
        row = branch.get(str(teamid)) if isinstance(branch.get(str(teamid)), dict) else {}
        return row.get("card_sources")
    # squads.json layers: defaults <- teams.<id> (legacy) <- teams.current|allseason.<id>
    # <- cups.<metaid>.teams.<id>, matching tournament_card_sources / league_card_sources.
    legacy = teams.get(str(teamid)) if isinstance(teams.get(str(teamid)), dict) else {}
    sq_sources = (cup_team.get("card_sources") or branch_sources("allseason")
                  or branch_sources("current") or legacy.get("card_sources")
                  or defaults.get("card_sources"))
    if sq_sources:
        sources = sq_sources
    elif entry is not None:
        ov = ((entry or {}).get("team_overrides") or {}).get(str(teamid)) or {}
        sources = ov.get("card_sources") or entry.get("card_sources") or TOURNAMENT_DEFAULTS["card_sources"]
    else:
        # A league AI side: check its league's card_sources in tournaments.json.
        try:
            from modules.team_picker import team_league
            lid = next((int(k) for k, v in team_league().items()
                        if int(teamid) in (v.get("teamids") or ())), None)
            tournament_config()  # refresh the cache (and its `leagues` copy) on mtime change
            leagues = _TOUR_CACHE.get("leagues") or {}
            sources = ((leagues.get(str(lid)) if lid is not None else None) or {}).get("card_sources")
            if sources is None:
                sources = (leagues.get("defaults") or {}).get("card_sources")
            if sources is None:
                sources = TOURNAMENT_DEFAULTS["card_sources"]
        except (TypeError, ValueError, ImportError, AttributeError):
            sources = None
    return any(isinstance(s, dict) and s.get("allseason") for s in (sources or []))


def lineup_entry(entry, teamid):
    """The lineup of one team: defaults <- teams.<current|allseason>.<id> <- cups.<metaid>.teams.<id>.
    teams is split by card source: `current` for current-season events, `allseason` for any event
    whose card sources contain allseason (so every all-season event shares that default); a bare
    teams.<id> from the older format is still read as `current`. None when the team has no entry
    anywhere (it then keeps the generated 4-4-2). `players` (the name -> playerid roster) is merged
    key by key like `tactic`'s sub-objects, so a layer can add one name without dropping the ones
    below it."""
    cfg = lineup_config()
    if not cfg:
        return None
    teams = cfg.get("teams") or {}
    defaults = cfg.get("defaults") or {}
    cup_team = ((((cfg.get("cups") or {}).get(str((entry or {}).get("metaid"))) or {})
                 .get("teams") or {}).get(str(teamid)) or {})
    branch = teams.get("allseason") if _allseason_lineup(entry, teamid, defaults, cup_team) \
        else teams.get("current")
    team_layer = branch.get(str(teamid)) if isinstance(branch, dict) else {}
    layers = [defaults, teams.get(str(teamid)) or {}, team_layer or {}, cup_team]
    out, roster = {}, {}
    for layer in layers:
        out.update({k: v for k, v in layer.items() if k != "players"})
        roster.update(layer.get("players") or {})
    if out or roster:
        out["players"] = roster
    return out or None


def _formation(ref):
    """One entry of the client's own formation table, by formationname ("4-2-3-1(1)") or id."""
    if ref is None or ref == "":
        return None
    forms = hc.formation_table().get("common") or []
    if isinstance(ref, int) or str(ref).isdigit():
        return next((f for f in forms if f["formationid"] == int(ref)), None)
    return next((f for f in forms if f["formationname"] == str(ref)), None)


def club_formation(teamid):
    """The shape a club lines up in according to the client's own table (the generated XI's
    4-4-2(1) for a club EA gave none): a scope-"club" cup hands it to gen_teams.team, so an AI
    side plays its real formation instead of every CPU club lining up 4-4-2. hc.club_formation is
    the same table without a fallback (the league path, which keeps the generated 4-4-2 instead)."""
    return hc.club_formation(teamid) or _formation("4-4-2(1)")


def formation_lines(form):
    """{"GK": 1, "DF": 4, "MF": 3, "FW": 3} -- the per-line floor a squad needs to fill `form`."""
    return hc.formation_lines(form)


def _name_key(s):
    """A name folded for matching: no accents, no punctuation, lower case (Höwedes = Howedes)."""
    s = unicodedata.normalize("NFKD", str(s or "").translate(_FOLD))
    return "".join(ch for ch in s.lower() if ch.isalnum())


def lineup_players(cfg):
    """A team entry's own `players` roster, folded name -> playerid. Per team on purpose: "R.
    Rodriguez" cannot be the Swiss and the Colombian at once, and three de Jongs stop being a
    problem. A name missing here falls back to the pool's own name index."""
    return {key: pid for key, pid in ((_name_key(k), v)
                                      for k, v in ((cfg or {}).get("players") or {}).items())
            if key and isinstance(pid, int) and not isinstance(pid, bool)}


def _default_seasons(entry, teamid):
    """The seasons a configured player is looked up in when the squad's own pool has no card for
    him: the event's own season(s) first (14W = 77), then the current pool's. Read off the same
    card sources the squad is built from, so a European Championship asks Euro's cards first."""
    out = []
    for src in tournament_card_sources(entry, teamid):
        season = src.get("season")
        if season is not None and int(season) not in out:
            out.append(int(season))
    if gen_teams.CURRENT_SEASON not in out:
        out.append(gen_teams.CURRENT_SEASON)
    return out


def _licensed_spid(c, spid):
    """The card at one exact spid, licensed only (None when the spid is absent or unlicensed)."""
    return c.execute("""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                        WHERE p.spid = ?""", (int(spid),)).fetchone()


def _fallback_card(c, playerid, seasons):
    """A player's card from the first of `seasons` that has a licensed one; failing that his newest
    licensed card of any season (a 2014 side fields Fred on his 2010 card rather than a hole, and the
    player the file names stays the player on the pitch). Licensed only: an unlicensed card cannot
    join a squad (see gen_teams)."""
    for season in seasons:
        r = c.execute("""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                         WHERE p.playerid = ? AND p.spid / 1000000 = ?
                         ORDER BY p.overallrating DESC LIMIT 1""", (playerid, int(season))).fetchone()
        if r is not None:
            return r
    return c.execute("""SELECT p.* FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                        WHERE p.playerid = ?
                        ORDER BY p.spid / 1000000 DESC, p.overallrating DESC LIMIT 1""",
                     (playerid,)).fetchone()


def _playerid(ref, names, players=None):
    """A configured player to (playerid, forced season). The team's own roster wins over the pool,
    so a name means the same man everywhere in that block; a bare number under a million is a
    playerid; a number at or above a million is a full spid and is stripped to its playerid (the
    season prefix is NOT a forced season -- pick() tries the exact spid first, then falls back to
    the playerid through the season chain); a dict forces a card."""
    if isinstance(ref, bool) or ref is None:
        return None, None
    if isinstance(ref, dict):
        return _playerid(ref.get("playerid", ref.get("id")), names, players)[0], ref.get("season")
    if isinstance(ref, str) and ref.startswith("{"):
        # JSON object refs become dict keys in numbers / captain after serialization.
        try:
            obj = json.loads(ref)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            return _playerid(obj.get("playerid", obj.get("id")), names, players)[0], obj.get("season")
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        n = int(ref)
        # A full spid (52065662, or China's 81182224): keep its playerid; the exact card is tried
        # in pick() and, if absent or unlicensed, the season chain takes over from the playerid.
        return (n % 1_000_000, None) if n >= 1_000_000 else (n, None)
    key = _name_key(ref)
    pid = (players or {}).get(key)
    if pid is not None:
        return pid, None
    pids = names.get(key) or []
    return (pids[0], None) if pids else (None, None)


def _pool(c, team, entry, teamid):
    """(rows by spid, playerid -> spids in pool order, folded name -> playerids, shirt name) of a
    side's cards: every card of its card sources plus the ones already in the squad, so a
    configured player the 30-card cut dropped can still be put into the XI."""
    rows = {}
    nat = None if (entry or {}).get("scope") == "club" else gen_teams.national_code(c, teamid)
    for r in gen_teams.squad_rows(c, teamid, tournament_card_sources(entry, teamid),
                                  int((entry or {}).get("squad_size") or gen_teams.ROSTER_SIZE), nat):
        rows.setdefault(str(r["spid"]), r)
    extra = [int(p["spid"]) for p in team.get("players") or () if str(p["spid"]) not in rows]
    if extra:
        q = ",".join("?" * len(extra))
        # Keep every column: _best/slot_rating score these rows on ROLE_WEIGHTS attributes that a
        # 6-column projection lacks (IndexError: No item with that key on an empty card pool).
        for r in c.execute(f"SELECT p.* FROM players p WHERE p.spid IN ({q})", extra):
            rows.setdefault(str(r["spid"]), r)  # keyed by str like every other spid in here
    pids = sorted({r["playerid"] for r in rows.values()})
    names_of = {}
    if pids:
        q = ",".join("?" * len(pids))
        for table in ("nameschi", "nameseng"):
            for r in c.execute(f"""SELECT playerid, full, short, jersey, full_eng, short_eng
                                   FROM {table} WHERE playerid IN ({q})""", pids):
                names_of.setdefault(r["playerid"], []).extend(
                    n for n in (r["full"], r["short"], r["jersey"], r["full_eng"], r["short_eng"]) if n)
    pid_spids, names, jersey = {}, {}, {}
    for spid, r in rows.items():  # dict order = card source order (season 77 before the current pool)
        pid_spids.setdefault(r["playerid"], []).append(spid)
        for n in names_of.get(r["playerid"], ()):
            key = _name_key(n)
            if key:
                names.setdefault(key, [])
                if r["playerid"] not in names[key]:
                    names[key].append(r["playerid"])
    for pid, spids in pid_spids.items():  # the shirt name, for a card added to the squad
        name = next((n for n in names_of.get(pid, ()) if n and " " not in n), "")
        for spid in spids:
            jersey[spid] = name
    return rows, pid_spids, names, jersey


def _best(rows, used, pos):
    """The best unused card for a slot, on the line that slot belongs to (a missing left back is
    replaced by another defender, not by the best striker), scored like gen_teams does it: rating
    at the slot plus FIT_BONUS for a natural position. A squad with no keeper left still gets a
    body in goal rather than a hole. Skip engine-less cards up front: safe_lineup() drops them
    afterwards, which would leave a hole in the XI / bench instead of filling it with a safe card."""
    blocked = gen_teams.ng_blocked_bares()
    free = {s: r for s, r in rows.items() if s not in used and int(s) % 1000000 not in blocked}
    line = gen_teams.player_line(pos)
    tiers = ({s: r for s, r in free.items() if (r["preferredposition1"] == 0) == (pos == 0)
              and gen_teams.player_line(r["preferredposition1"]) == line},
             {s: r for s, r in free.items() if (r["preferredposition1"] == 0) == (pos == 0)}, free)
    for pool in tiers:
        if pool:
            best = max(pool, key=lambda s: (
                gen_teams.slot_rating(pool[s], pos)
                + gen_teams.FIT_BONUS * (pool[s]["preferredposition1"] in gen_teams.FITS.get(pos, ())),
                pool[s]["overallrating"]))
            # Same full-back foot preference as gen_teams.team's XI: keep the natural flank
            # unless the inverted card's OVR leads by FOOT_OVR_GAP or more.
            if pos in gen_teams.FB_SLOTS and not gen_teams.natural_foot(pool[best], pos):
                foot = max((s for s, r in pool.items()
                            if gen_teams.fb_fits(r, pos) and gen_teams.natural_foot(r, pos)),
                           key=lambda s: (pool[s]["overallrating"], gen_teams.slot_rating(pool[s], pos)),
                           default=None)
                if foot is not None and \
                        pool[best]["overallrating"] - pool[foot]["overallrating"] < gen_teams.FOOT_OVR_GAP:
                    return foot
            return best
    return None


def _best_sub(rows, used):
    """The best unused card for the bench, by the rating the client shows (any position)."""
    blocked = gen_teams.ng_blocked_bares()
    free = [(r["overallrating"], str(s)) for s, r in rows.items()
            if s not in used and int(s) % 1000000 not in blocked]
    return max(free)[1] if free else None


def _line_counts(rows, spids):
    """{line: count} over the given spids, so a filler respects the squad's shape (see
    config/tournaments.json `squad_lines`: at most MAX_GK keepers, a minimum per outfield line)."""
    out = {}
    for s in spids:
        r = rows.get(str(s))
        if r is None:
            continue
        ln = ("GK" if r["preferredposition1"] == 0
              else gen_teams.player_line(r["preferredposition1"]))
        out[ln] = out.get(ln, 0) + 1
    return out


def _best_sub_shaped(rows, used, lines):
    """_best_sub, but it first tops up any line below its floor (the server filling the 23-man
    roster must not drop a side below its required midfield/defence, unless the pool has no one
    left). `lines` is the `squad_lines` dict ({"GK":1,"DF":4,"MF":5,"FW":1})."""
    got = _line_counts(rows, used)
    for ln, floor in sorted((lines or {}).items(), key=lambda kv: -int(kv[1])):
        need = int(floor) - got.get(ln, 0)
        if need <= 0:
            continue
        blocked = gen_teams.ng_blocked_bares()
        free = [s for s, r in rows.items()
                if s not in used and int(s) % 1000000 not in blocked
                and gen_teams.player_line(r["preferredposition1"]) == ln]
        if free:  # the best of that line (overallrating, then a fuller row as a tiebreak)
            return max(free, key=lambda s: (rows[s]["overallrating"], s))
    return _best_sub(rows, used)


def apply_lineup(team, entry, teamid):
    """Put the configured formation / XI / bench / numbers / captain / kickers of a team on its
    generated squad (see the section banner). Returns the squad unchanged when the team has no
    entry; numbers, captain and kickers still apply when the entry names no XI."""
    cfg = lineup_entry(entry, teamid)
    if not cfg or not team or not team.get("players"):
        return team
    warned = set()
    with closing(hc._db()) as c:
        rows, pid_spids, names, jersey = _pool(c, team, entry, teamid)
        by_spid = {str(p["spid"]): p for p in team["players"]}
        seasons = _default_seasons(entry, teamid)
        players = lineup_players(cfg)

        def ensure(spid):
            p = by_spid.get(spid)
            if p is None:  # a configured player neither the 30-card cut nor the pool offers
                r = rows[spid]
                p = {"spid": r["spid"], "expandme": "player", "price": r["overallrating"],
                     "jersey": 0, "jerseyname": jersey.get(spid) or gen_teams.jersey_name(c, r["playerid"], spid)}
                team["players"].append(p)
                by_spid[spid] = p
            return p

        def pick(ref, used=None):
            """A configured player to a spid of this side: a full spid in the config is tried as
            that exact card first (licensed), then the card the pool already has, else the event's
            season, else the current season, else his newest licensed card (see _fallback_card),
            else None."""
            pid, season = _playerid(ref, names, players)
            spid = None
            if pid is not None:
                if isinstance(ref, (int, str)) and not isinstance(ref, bool) \
                        and str(ref).isdigit() and int(ref) >= 1_000_000:
                    r = _licensed_spid(c, int(ref))  # the exact spid, licensed only
                    if r is not None:
                        spid = str(r["spid"])
                        if spid not in rows:
                            rows[spid] = r
                            pid_spids.setdefault(pid, []).append(spid)
                            jersey.setdefault(spid, gen_teams.jersey_name(c, pid, spid))
                if spid is None and season is None:
                    spid = next(iter(pid_spids.get(pid) or ()), None)
                if spid is None:  # not in this side's pool (or another season was forced)
                    r = _fallback_card(c, pid, [int(season)] if season else seasons)
                    if r is not None:
                        spid = str(r["spid"])
                        if spid not in rows:
                            rows[spid] = r
                            pid_spids.setdefault(pid, []).append(spid)
                            jersey.setdefault(spid, gen_teams.jersey_name(c, pid, spid))
            # A configured name can also resolve to an engine-less (ng_blocked) card: pick a
            # different season of the same player if there is one, else let the bench filler
            # take the seat. safe_lineup() would otherwise drop the card afterwards and leave
            # a hole in the XI / bench.
            blocked = gen_teams.ng_blocked_bares()
            if spid is not None and int(spid) % 1000000 in blocked:
                spid = next((s for s in (pid_spids.get(pid) or ())
                             if s not in (used or ()) and int(s) % 1000000 not in blocked), None)
            if spid is None:
                if str(ref) not in warned:
                    warned.add(str(ref))
                    print(f"squads.json: {teamid}: no card for {ref!r}", flush=True)
            elif used is not None and spid in used:
                return None
            return spid

        form, starters = _formation(cfg.get("formation")), cfg.get("starters") or []
        # A club cup names a shape that the client also files under the club itself, with the same
        # positions but its own formationid and (slightly) its own offsets: 4-3-3(5) is 59 in the
        # common table and 179 in Real Madrid's row, whose wingers stand deeper. Prefer the club's
        # own row so a configured lineup keeps the id the generated squad had (club_formation).
        # `entry` is None for a league AI side (hc.roster), which is a club just the same.
        own = club_formation(teamid) if entry is None or (entry or {}).get("scope") == "club" else None
        if form and own and own.get("formationname") == form.get("formationname"):
            form = own
        roster = []
        if form and starters:
            # Two passes: every name first, then the holes. A single pass let the substitute for one
            # missing card steal a player another slot names (Djeugoue out -> Nkoulou pushed to right
            # back, Chedjou to Nkoulou's place, ...), which shifted half the XI.
            used, xi = set(), [None] * len(form["positions"])
            for i in range(len(xi)):
                spid = pick(starters[i]) if i < len(starters) else None
                if spid and spid not in used:
                    used.add(spid)
                    xi[i] = spid
            for i, pos in enumerate(form["positions"]):
                if xi[i] is None:  # no card for that name: the best of the pool on that line takes it
                    xi[i] = _best(rows, used, pos)
                    used.add(xi[i])
            if any(s is None for s in xi):
                print(f"squads.json: {teamid}: cannot fill {form['formationname']}", flush=True)
                return team
            bench = []
            for ref in cfg.get("subs") or ():
                spid = pick(ref, used)
                if spid and len(bench) < LINEUP_SUBS:
                    used.add(spid)
                    bench.append(spid)
            while len(bench) < LINEUP_SUBS:
                spid = _best_sub(rows, used)
                if spid is None:
                    break
                used.add(spid)
                bench.append(spid)
            positions = []
            for i, spid in enumerate(xi):
                ensure(spid)
                r = rows[spid]
                positions.append({"spid": spid, "pos": form["positions"][i],
                                  "starting": [gen_teams.workrate(r, "attackingworkrate"),
                                               gen_teams.workrate(r, "defensiveworkrate"),
                                               form["offsets"][i]["x"], form["offsets"][i]["y"]]})
            for spid in bench:
                ensure(spid)
                positions.append({"spid": spid, "pos": hc.POS_SUB})
            team["squad"] = dict(team.get("squad") or {}, positions=positions, formation=form["formationid"])
            team["formations"] = [form]  # the client's formation list of this side, not gen_teams' fake 4-4-2
            # The rest of the 23: `reserves` first, then the best of the pool, so a roster is a full
            # squad even when the config names fewer. A configured player always makes the roster;
            # the server only fills what the config leaves open.
            reserves = []
            for ref in cfg.get("reserves") or ():
                if len(reserves) >= LINEUP_RESERVES:
                    break
                spid = pick(ref, used)
                if spid:
                    used.add(spid)
                    reserves.append(spid)
            roster = [s for s in xi + bench + reserves if s]
            # A cup defaults to 23; a league club's roster has room for 30 cards when the
            # config uses the unlimited `candidates` list (otherwise keep the historic 23).
            size = int((entry or {}).get("squad_size") or
                       (30 if entry is None and cfg.get("candidates") else gen_teams.ROSTER_SIZE))
            shape = (entry or {}).get("squad_lines")
            # Fill the 23-man squad first from reserves / the automatic pool; `candidates` only
            # apply to seats above 23 (e.g. a 30-man league roster), in configured order.
            base = min(size, gen_teams.ROSTER_SIZE)
            while len(roster) < base:
                spid = _best_sub_shaped(rows, used, shape)
                if spid is None:
                    break
                used.add(spid)
                roster.append(spid)
            for ref in cfg.get("candidates") or ():
                if len(roster) >= size:
                    break
                spid = pick(ref, used)
                if spid:
                    used.add(spid)
                    roster.append(spid)
            while len(roster) < size:
                spid = _best_sub_shaped(rows, used, shape)
                if spid is None:
                    break
                used.add(spid)
                roster.append(spid)
            team["players"] = [ensure(spid) for spid in roster]
        sq = team["squad"]
        # Shirt numbers: explicit squads.json numbers win; everyone else follows gen_teams'
        # positional rule (1 GK, 2/3 FB, 4/5 CB, 6/8 CM, 7/11 wingers, 9/10 forwards).
        explicit, used_nums = {}, set()
        for ref, n in (cfg.get("numbers") or {}).items():
            spid = pick(ref)
            if spid is None:
                continue
            if spid in explicit or not isinstance(n, int) or not 0 < n < 100 or n in used_nums:
                print(f"squads.json: {teamid}: bad number {n!r} for {ref!r}", flush=True)
                continue
            explicit[spid] = n
            used_nums.add(n)
        positions = sq.get("positions") or ()
        entries = [(str(p["spid"]), p.get("pos", hc.POS_SUB)) for p in positions
                   if p.get("pos", hc.POS_SUB) < hc.POS_SUB and str(p["spid"]) in rows]
        entries += [(str(p["spid"]), rows[str(p["spid"])]["preferredposition1"]) for p in positions
                    if p.get("pos", hc.POS_SUB) >= hc.POS_SUB and str(p["spid"]) in rows]
        entries += [(str(spid), rows[str(spid)]["preferredposition1"]) for spid in (roster or ())
                    if str(spid) in rows]
        for spid, n in gen_teams.assign_jerseys(entries, explicit).items():
            if spid in by_spid:
                by_spid[spid]["jersey"] = n
        xi_ids = {str(p["spid"]) for p in sq.get("positions") or () if p.get("pos", hc.POS_SUB) < hc.POS_SUB}
        cap = pick(cfg["captain"]) if cfg.get("captain") else None
        if cap in xi_ids:
            sq["captain"] = cap
        elif cfg.get("captain"):
            print(f"squads.json: {teamid}: captain {cfg['captain']!r} is not a starter", flush=True)
        kick = [pick((cfg.get("kickers") or {}).get(k)) if (cfg.get("kickers") or {}).get(k) else None
                for k in ("leftcorner", "rightcorner", "freekick", "penalty", "freekick2")]
        kick = [k for k in kick if k in xi_ids]  # owned_team drops a taker who is not in the XI
        if kick:
            sq["kickers"] = (kick + [""] * hc.KICKERS)[:hc.KICKERS]
        # A configured XI with no valid captain / kickers must not keep the generated defaults
        # from a different XI (the client only shows a captain inside the eleven).
        if str(sq.get("captain")) not in xi_ids or not (cfg.get("kickers") or {}):
            xi = [(rows[str(p["spid"])], p["pos"]) for p in sq.get("positions") or ()
                  if p.get("pos", hc.POS_SUB) < hc.POS_SUB and str(p["spid"]) in rows]
            if len(xi) == 11:
                cap, kick = gen_teams.set_piece_roles(xi)
                if str(sq.get("captain")) not in xi_ids:
                    sq["captain"] = cap
                if not (cfg.get("kickers") or {}):
                    sq["kickers"] = kick
    # spids travel as ints everywhere else (gen_teams.py and the responses files the client has
    # always read), while every lookup above keys them as text. Hand them out as ints so a caller
    # comparing `p["spid"] in <ints>` (http_config.ep_new_team's quick-creation cut) keeps them.
    for p in (team.get("squad") or {}).get("positions") or ():
        if isinstance(p.get("spid"), str) and p["spid"].isdigit():
            p["spid"] = int(p["spid"])
    for p in team.get("players") or ():
        if isinstance(p.get("spid"), str) and p["spid"].isdigit():
            p["spid"] = int(p["spid"])
    return team


def lineup_tactic(entry, teamid):
    """The CPU side's tactic board: hc.default_tactic(0) with the entry's `tactic` merged in, one
    slider at a time (bus / cc / def are dicts). An entry without one keeps the default board."""
    cfg = lineup_entry(entry, teamid) or {}
    t = hc.default_tactic(0)
    for k, v in (cfg.get("tactic") or {}).items():
        t[k] = {**t[k], **v} if isinstance(v, dict) and isinstance(t.get(k), dict) else v
    return hc.fix_radios(t)


def tournament_roster(teamid, entry=None):
    """{summary, team} of a tournament side, or None when even the sources cannot make 11 players
    for it: the configured card sources, so both my side and the opponents field the real players
    of that competition instead of the best cards this DB happens to have for that nation. Picked
    by nationality (see gen_teams._team_filter), so a nation whose cards lost nationalteamid still
    gets its full set. Its formation / XI / bench come from config/squads.json when the team has an
    entry (apply_lineup), the generated 4-4-2 otherwise.

    scope "club" is about card ownership, not shape: a club is its teamid's cards, filed under the
    league its cards carry (gen_teams.team would otherwise file it under league 78, the national-
    team group, and take its squad by the club's most common nationality). Shape is independent:
    every side, club or nation, lines up in the formation the client keeps in formations.json
    (hc.club_formation), falling back to the generated 4-4-2 when that team has no row there.
    A config/squads.json lineup still overrides both, so a hand-written XI keeps its own shape."""
    club = (entry or {}).get("scope") == "club"
    form = hc.club_formation(teamid)  # client table (clubs AND nations); None -> generated 4-4-2
    lines = (entry or {}).get("squad_lines") or (formation_lines(form) if form else None)
    # Roster shape: config/squads.json's per-team entry (defaults <- teams.<id> <-
    # cups.<metaid>.teams.<id>, via lineup_entry) overrides the cup config, same as card_sources.
    # `roster_slots` is the old name for roster_prefs; still read for cups created before the rename.
    sq = lineup_entry(entry, teamid) or {}
    quota = sq.get("roster_quota")
    if quota is None:
        quota = (entry or {}).get("roster_quota")
    prefs = sq.get("roster_prefs")
    if prefs is None:
        prefs = sq.get("roster_slots")
    if prefs is None:
        prefs = (entry or {}).get("roster_prefs")
    if prefs is None:
        prefs = (entry or {}).get("roster_slots")
    with closing(hc._db()) as c:
        team = gen_teams.team(c, teamid, tournament_card_sources(entry, teamid),
                              national=True if not club else False,
                              by_nation=not club,
                              min_players=int((entry or {}).get("squad_size") or gen_teams.ROSTER_SIZE),
                              min_lines=lines,
                              squad_size=int((entry or {}).get("squad_size") or gen_teams.ROSTER_SIZE),
                              formation=form,
                              roster_quota=quota,
                              roster_prefs=prefs)
    if team:
        generated = copy.deepcopy(team)
        apply_lineup(team["team"], entry, teamid)
        team["team"] = hc.safe_lineup(team["team"], lambda: generated["team"])
    return team


def tournament_roster_team(teamid, entry=None):
    """tournament_roster's team half for a match side: a nation the sources cannot fill falls back
    to its plain roster rather than folding an empty squad into a match."""
    return (tournament_roster(teamid, entry) or {}).get("team") or hc.roster_team(teamid)


def tournament_squad(entry, teamid):
    """tournament_roster_team, cached per config revision + team: the draw, the strength estimates
    and the match sides ask for the same 32 squads over and over."""
    tournament_config()
    key = (_TOUR_CACHE["mtime"], int((entry or {}).get("metaid") or 0), teamid)
    if key not in _TOUR_SQUADS:
        _TOUR_SQUADS[key] = tournament_roster_team(teamid, entry)
    return _TOUR_SQUADS[key]


def tournament_strength(entry, teamid):
    """Best-XI average of a tournament squad -- the counterpart of team_strength(), which reads
    the plain club/nation roster and would rate a 14W side by its current-season cards."""
    ratings = sorted((p.get("price") or 0 for p in tournament_squad(entry, teamid).get("players") or ()),
                     reverse=True)
    return sum(ratings[:11]) / 11 if len(ratings) >= 11 else 60


def tournament_pots(entry, rng):
    """The pots of one cup with their `random` places filled in, as [[(teamid, name), ...], ...].

    A pot is either a written list of teams (one per group) or carries `random` (see
    tournament_random_pool) for the places it leaves open -- the last pot of a Champions League is
    eight clubs drawn fresh every time the cup is created, so the field is never the same twice.
    `used` is threaded through the pots so a club listed in pot 2 is never drawn again in pot 4, and
    the same goes for the reserves below."""
    names = len(tournament_group_names(entry))
    used, pots = set(), []
    for pot in entry.get("pots") or ():
        teams = [(int(t[0]), str(t[1]) if len(t) > 1 else "") for t in pot.get("teams") or ()]
        rnd = pot.get("random")
        if rnd:
            missing = int(rnd.get("count") or 0) or names - len(teams)
            mine = {t[0] for t in teams}
            pool = [t for t in tournament_random_pool(entry, rnd)
                    if t[0] not in used and t[0] not in mine]
            rng.shuffle(pool)
            teams += pool[:max(0, missing)]
        used |= {t[0] for t in teams}
        pots.append(teams)
    if len(pots) < 2 or any(len(p) != names for p in pots):
        raise ValueError("tournaments.json: every pot needs exactly %d teams "
                         "(written out, or filled by `random`)" % names)
    return pots


def tournament_draw(entry, mine_teamid, seed=None):
    """The teams of one tournament, group by group: every group gets exactly one team per pot.

    The player's side keeps its pot when the cup knows it (a seed stays a seed, and its group still
    gets a pot-2, a pot-3 and a pot-4 side). A team the cup does not know did not qualify, so it is
    a last-pot team: it takes the place of a random last-pot side. That is how a scope-"club" cup
    seats the player's own club -- the seeded pots are clubs, the last one is drawn at random.

    A team whose cards cannot make `min_players` players is replaced by one of `reserves` inside
    its own pot -- a fifadb without that nation would otherwise fold an empty squad into the cup.
    The pots themselves already carry a substitute for every nation the client cannot name (its
    TEAMNAMES_CHI only has 47 national teams), so this is the second line of defence."""
    fmt = entry.get("format") or {}
    names = fmt.get("group_names") or "ABCDEFGH"
    rng = random.Random(seed)
    pots = tournament_pots(entry, rng)
    floor = int(entry.get("min_players") or 11)
    reserves = [(int(t[0]), str(t[1]) if len(t) > 1 else "") for t in entry.get("reserves") or ()]
    used = {t[0] for pot in pots for t in pot}
    # With no reserves there is nobody to swap in, so the squad-size check below can only end in
    # "keep the team" -- but it still builds all 32 squads, which is seconds of full-table SQL on a
    # cold cache (2026-12-14: 2.8s for the super World Cup). Those squads are built lazily by the
    # first match and cached there anyway, so skip the check entirely when it cannot change a draw.
    if not reserves:
        dealt = [list(pot) for pot in pots]
    else:
        # The reserves swap needs to know whether a side can make a legal XI: not just `floor`
        # bodies, but the event's squad_lines (GK1/DF4/MF5/FW1 by default). Counting the card
        # sources per position line answers that in one pass (gen_teams.squad_line_counts);
        # building a whole 23-man squad to count heads cost ~5s cold (2026-12-14, 2014 WC). Only a
        # side the cheap count rejects falls through to the authoritative full generation, so a
        # conservative count can never wrongly swap a team that could actually field a squad.
        lines = (entry or {}).get("squad_lines") or TOURNAMENT_DEFAULTS["squad_lines"]
        club = (entry or {}).get("scope") == "club"
        with closing(hc._db()) as c:
            # One batched fetch for every side that might be checked (pots + reserves):
            # all nationalities in one GROUP BY, each source shape in one SELECT. The old
            # per-team path issued 96 full-table scans for a 32-team cup (~1.5s); this does 4
            # (~0.2s). Reserves are included up front so a swap needs no further SQL.
            all_ids = list(used) + [r[0] for r in reserves]
            counts = gen_teams.squad_line_counts_batch(
                c, [(tid, tournament_card_sources(entry, tid)) for tid in all_ids],
                national=not club)

            def can_field(teamid):
                cnt = counts.get(int(teamid)) or {}
                # A team with no cards at all must not pass the empty-count shortcut.
                return (sum(cnt.values()) >= floor
                        and all(cnt.get(k, 0) >= v for k, v in lines.items()))
            # First pass: settle the 32. A pot side is kept when the cheap line count says it can
            # field a legal XI; only a side the count rejects gets the authoritative full-squad
            # check (so a conservative count never swaps a team that could actually play).
            dealt = []
            short = []  # (pot index, seat index) of sides that need a reserve
            for pot in pots:
                row = []
                for team in pot:
                    ok = can_field(team[0])
                    if not ok:
                        ok = len(tournament_squad(entry, team[0]).get("players") or ()) >= floor
                    row.append(team)
                    if not ok:
                        short.append((len(dealt), len(row) - 1))
                dealt.append(row)
            # Second pass: only now that some seat is short do we look at reserves -- and a reserve
            # is only usable if IT can field the lines too (the 11 spare sides are not vetted by
            # the pots). Checking them lazily keeps the common case (32 all fit) at one SQL pass.
            for pi, si in short:
                sub = next((t for t in reserves if t[0] not in used and can_field(t[0])), None)
                if sub is None:
                    continue  # nothing suitable left: its plain roster still has 11+
                used.add(sub[0])
                dealt[pi][si] = sub
    mine = int(mine_teamid or 0)
    my_pot = next((i for i, pot in enumerate(dealt) if any(t[0] == mine for t in pot)), None)
    if my_pot is None:  # an outsider: the last pot, replacing a random team from it
        my_pot = len(dealt) - 1
        dealt[my_pot][rng.randrange(len(dealt[my_pot]))] = (mine, "")
    my_group = rng.randrange(len(names))
    groups = [{} for _ in names]
    for pi, pot in enumerate(dealt):
        teams = [t for t in pot if t[0] != mine]
        rng.shuffle(teams)
        slots = [g for g in range(len(names)) if not (pi == my_pot and g == my_group)]
        for g, team in zip(slots, teams):
            groups[g][pi] = team
        if pi == my_pot:
            groups[my_group][pi] = (mine, "")
    return [[groups[g][pi] for pi in range(len(dealt))] for g in range(len(names))]


# group_schedule is written as one letter per group matchday, read as the player's own home (H)
# and away (A) games: "HAHAAH" is 主客主客客主. The circle has two ways to lay out the second
# cycle -- "mirror" replays the first cycle's opponent order (A,B,C then A,B,C), "return" starts
# with the opponent just played (A,B,C then C,A,B) -- and the letters pick between them, because a
# return leg must switch sides: "HAHAHA" only fits mirror, "HAHAAH" only fits return.
GROUP_ORDERS = ("mirror", "return")


def group_round_index(r, per, order="mirror"):
    """Which of league_round's fixture sets matchday `r` shows.

    r < per is the first cycle exactly as the circle dealt it; the second half of that circle
    (r >= per) is the same pairings with home and away swapped. `order` only decides which of
    those return rounds comes first: "mirror" keeps the first cycle's opponent order, "return"
    begins with the last opponent (4-team groups, per 3: A,B,C then C,A,B)."""
    if per <= 0:
        return r
    if r < per:
        return r
    first = per - 1 if order == "return" else 0
    return per + (r - per + first) % per


def group_return_legs(per, nrounds, order="mirror"):
    """{matchday: the matchday it is the return leg of}, 0-based. Empty without a second cycle."""
    index = [group_round_index(r, per, order) for r in range(nrounds)]
    legs = {}
    for r, i in enumerate(index):
        if i >= per and i - per in index:
            legs[r] = index.index(i - per)
    return legs


def group_schedule(fmt, per, nrounds):
    """(order, sides) from format.group_schedule: the circle order plus the player's H/A string.

    sides is None when the key is absent. The letters must fit the return legs -- a club never
    keeps the same side when it meets the same opponent again -- and that is what picks the order
    mirror or return describes."""
    spec = str(fmt.get("group_schedule") or "").strip().upper()
    if not spec:
        return "mirror", None
    sides = spec.replace("主", "H").replace("客", "A")
    if len(sides) != nrounds or set(sides) - set("HA"):
        raise ValueError("format.group_schedule=%r: 要 %d 个字母（H=主场, A=客场），例如 %s"
                         % (spec, nrounds, "HA" * (nrounds // 2) + "H" * (nrounds % 2)))
    worst = None
    for order in GROUP_ORDERS:
        legs = group_return_legs(per, nrounds, order)
        bad = [(first, r) for r, first in sorted(legs.items()) if sides[r] == sides[first]]
        if not bad:
            return order, sides
        if worst is None or len(bad) < len(worst):
            worst = bad
    raise ValueError("format.group_schedule=%r: 第 %d 轮和第 %d 轮是同一个对手，主客必须一主一客"
                     % (spec, worst[0][0] + 1, worst[0][1] + 1))


def balance_home_away(rounds, budget=20000, pin=None):
    """Rewrite each fixture's sides so a team repeats home (or away) in consecutive matchdays as
    rarely as possible. Only homeidx/awayidx of a leg changes: every pair still meets once at home
    and once away, and the pairings are untouched.

    `pin` = (team index, "HAH..") holds that one club to the sides the config asked for; every
    other club is still optimised around it.

    Perfect alternation does not exist for a double round-robin. With four teams and every pair
    home-and-away, no ordering of the matchdays lets all four alternate -- brute force over all
    orderings and orientations finds nothing -- so one repeat per team is the floor, and the search
    below reaches it (the dealt order usually leaves 2-3 per team)."""
    team, sides = pin if pin else (None, "")

    def pinned(h, a, i):
        """True when the fixture has to be turned around to obey the pin in matchday i."""
        return team is not None and team in (h, a) and ((h == team) != (sides[i] == "H"))

    def cost_of(oriented):
        last, cost = {}, 0
        for rnd in oriented:
            for h, a in rnd:
                if None in (h, a):
                    continue
                cost += (last.get(h) == "H") + (last.get(a) == "A")
                last[h], last[a] = "H", "A"
        return cost

    start = [[(a, h) if pinned(h, a, i) else (h, a) for h, a in rnd]
             for i, rnd in enumerate(rounds)]
    best = {"cost": cost_of(start), "rounds": start, "left": budget}

    def walk(i, last, first, cost, out):
        if cost >= best["cost"] or best["left"] <= 0:
            return
        if i == len(rounds):
            best.update(cost=cost, rounds=[list(r) for r in out])
            return
        for flip in range(1 << len(rounds[i])):
            nlast, nfirst, add, ok = dict(last), dict(first), 0, True
            oriented = []
            for k, (h, a) in enumerate(rounds[i]):
                best["left"] -= 1
                if None in (h, a):
                    oriented.append((h, a))
                    continue
                if flip >> k & 1:
                    h, a = a, h
                if pinned(h, a, i):  # the config owns this side
                    ok = False
                    break
                key = frozenset((h, a))
                if key in nfirst and nfirst[key] == h:  # the return leg must switch sides
                    ok = False
                    break
                nfirst.setdefault(key, h)
                add += (nlast.get(h) == "H") + (nlast.get(a) == "A")
                nlast[h], nlast[a] = "H", "A"
                oriented.append((h, a))
            if ok:
                out.append(oriented)
                walk(i + 1, nlast, nfirst, cost + add, out)
                out.pop()

    walk(0, {}, {}, 0, [])
    return best["rounds"]


def new_tournament_cup(st, entry, difficulty, mine_teamid, seed=None):
    """A tournament instance, cup-shaped so CupProxy/CupMainScreen render it: one round-robin
    phase of len(format.group_names) groups (format.group_rounds rounds each, one team of every
    pot in each group), then the knock-out bracket built from format.knockout_pairs. The instance
    keeps its own copy of the format, so editing the config cannot change a cup in progress."""
    fmt = dict(entry.get("format") or {})
    names = fmt.get("group_names") or "ABCDEFGH"
    size = int(fmt.get("group_size") or len(entry.get("pots") or ()))
    nrounds = int(fmt.get("group_rounds") or max(1, size - 1))
    # league_round pads an odd group with a bye, so one full cycle is size + size % 2 - 1 rounds
    per = size + size % 2 - 1
    order, sides = group_schedule(fmt, per, nrounds)
    teams = tournament_draw(entry, mine_teamid, seed)
    groups = []
    for gi, seat in enumerate(teams):
        plan = [[tuple(p) for p in hc.league_round(list(range(size)),
                                                  group_round_index(r, per, order))]
                for r in range(nrounds)]
        # the letters describe my club's own matchdays, so only my group is held to them
        mine = next((i for i, t in enumerate(seat) if t[0] == mine_teamid), None)
        pin = (mine, sides) if sides and mine is not None else None
        if nrounds > per or pin:
            # a return leg already has to switch sides; re-pick which side each fixture starts on
            # so home and away change as often as possible between matchdays
            plan = balance_home_away(plan, pin=pin)
        groups.append({"name": f"Grup {names[gi]}", "id": names[gi],
                       "teams": [hc.cup_team(st, t[0], mine_teamid) for t in seat],
                       "rounds": [{"shuffle": r == 0,
                                   "pairs": [{"legs": [{"homeidx": h, "awayidx": a}]}
                                             for h, a in rnd]}
                                  for r, rnd in enumerate(plan)]})
    cupid = f"{int(time.time()):08x}{os.urandom(8).hex()}"
    cup = {"_id": cupid, "metaid": entry["metaid"], "name": entry["name"], "type": "wcpve",
           "nation": mine_teamid, "difficulty": difficulty, "scope": entry.get("scope") or "nation",
           # Per-cup accumulated stamina / injuries, keyed by spid; filled in by
           # player_status.store_cup_fitness() after the first match.
           "fitness": {}, "format": fmt, "current": {"phase": 0, "round": 0, "leg": 0},
           # Per-cup yellow/red cards keyed by full spid; `rule` is a snapshot of the
           # config entry's `discipline` so editing config cannot change a cup in progress.
           "discipline": {"rule": copy.deepcopy(entry.get("discipline") or {}),
                          "cards": {}, "cleared": []},
           "phases": [{"system": "round-robin", "name": "PVECUP_PROG_LEAGUE", "maxrounds": nrounds, "groups": groups}],
           "coaches": [{"_id": hc.coach_id(hc._default_slot(st)), "state": "playing"}],
           "teams": [hc.cup_team(st, t[0], mine_teamid) for grp in teams for t in grp]}
    hc.cup_refresh_stats(cup)
    return cup


def tournament_group_stats(g):
    """{team index: (points, goal difference, goals)} of one group: the numbers group_table()
    sorts on, kept because the best third-placed teams are compared across groups."""
    t = {i: [0, 0, 0] for i in range(len(g["teams"]))}
    for rnd in g["rounds"]:
        for pair in rnd["pairs"]:
            leg = pair["legs"][0]
            if "score" not in leg:
                continue
            for i, f, a in ((leg["homeidx"], leg["score"]["home"], leg["score"]["away"]),
                            (leg["awayidx"], leg["score"]["away"], leg["score"]["home"])):
                t[i][0] += 3 if f > a else 1 if f == a else 0
                t[i][1] += f - a
                t[i][2] += f
    return {i: tuple(v) for i, v in t.items()}


def tournament_qualifiers(cup, fmt):
    """(qualifiers, pairs). qualifiers = [A1, A2, B1, B2, ...] in group order; when
    format.best_thirds > 0 the best third-placed teams follow (points / goal difference / goals),
    so they get the indices after the per-group ones. pairs are indices into that list:
    format.knockout_pairs, or sequential pairs when the config does not say."""
    per = int(fmt.get("qualify_per_group") or 2)
    groups = cup["phases"][0]["groups"]
    qual, thirds = [], []
    for g in groups:
        stats = tournament_group_stats(g)
        order = sorted(stats, key=lambda i: tuple(-v for v in stats[i]))
        qual += [g["teams"][order[k]] for k in range(per)]
        if len(order) > per:
            thirds.append((stats[order[per]], g["teams"][order[per]]))
    best = int(fmt.get("best_thirds") or 0)
    if best:
        qual += [team for _, team in sorted(thirds, key=lambda s: tuple(-v for v in s[0]))[:best]]
    pairs = fmt.get("knockout_pairs") or [[i, i + 1] for i in range(0, len(qual), 2)]
    return qual, [list(p) for p in pairs]


def tie_legs(pair, home, away):
    """Seat two teams into a tie: leg 0 has `home` at home, every other leg is the return with the
    sides swapped. The leg count is whatever the pair was built with (tournament_knockout), so a
    single-leg round and a two-legged one come through the same call."""
    legs = pair.get("legs") or [{}]
    for i, leg in enumerate(legs):
        h, a = (home, away) if i % 2 == 0 else (away, home)
        leg.update(homeidx=h, awayidx=a)


def tournament_knockout(qual, pairs, knockout_legs=1, final_legs=None):
    """Single-elimination bracket laid out from the pairs: len(pairs) -> /2 -> ... -> 1 rounds
    (8/4/2/1 for a 16-team bracket). Legs are left empty; tournament_play_round fills each round
    from the previous winners.

    `knockout_legs` 2 makes every round a two-legged tie (leg 1 the return, home swapped) and
    `final_legs` 1 keeps the final single -- the Champions League shape. Both default to a
    single-leg round, which is what a World Cup is.

    The last round holds exactly ONE pair. CupMainStandingTournamentTabPage.shuffleNodes() walks
    the rounds from the last one backwards and, for every pair j of round k, reads
    round[k-1].pairs[2j] and [2j+1] with no bounds check — a second pair in the final round (the
    third-place match this used to append) therefore indexes past the semi-final round and the
    淘汰赛 tab dies with "TypeError: Error #1010" before anything is drawn. The client has no
    third-place node at all (no THIRD/3RD string in CupAssets), so format.third_place_match is
    gone from the config; a bracket of 8 pairs needs 8/4/2/1 rounds, nothing more."""
    n, sizes = len(pairs), []
    while n >= 1:
        sizes.append(n)
        n //= 2
    last = len(sizes) - 1
    rounds = []
    for i, k in enumerate(sizes):
        legs = int(final_legs or 0) if i == last else int(knockout_legs or 1)
        rounds.append({"shuffle": i == 0, "pairs": [{"legs": [{} for _ in range(max(1, legs))]}
                                                    for _ in range(k)]})
    for k, (i, j) in enumerate(pairs):
        tie_legs(rounds[0]["pairs"][k], i, j)
    return {"system": "knock-out", "name": "MODENAME_MULTI_TOUNAMENT", "maxrounds": len(rounds),
            "groups": [{"teams": qual, "rounds": rounds}]}


def tie_result(pair, away_goals=False):
    """(winner, loser) of a knock-out tie over ALL of its legs, or None while a leg is unplayed.

    The aggregate settles it. Level on aggregate, the tie goes to `format.away_goals` when the card
    asks for the old rule, and to the shootout of the LAST leg otherwise (the client plays extra
    time in a cup match, so a level single leg has one; a level aggregate takes the return leg's
    penalties)."""
    legs = pair.get("legs") or ()
    if not legs or any("score" not in l or l.get("homeidx") is None for l in legs):
        return None
    home, away = legs[0]["homeidx"], legs[0]["awayidx"]
    agg, away_goals_for = {home: 0, away: 0}, {home: 0, away: 0}
    for leg in legs:
        agg[leg["homeidx"]] += leg["score"]["home"]
        agg[leg["awayidx"]] += leg["score"]["away"]
        away_goals_for[leg["awayidx"]] += leg["score"]["away"]  # X's goals scored away
    if agg[home] != agg[away]:
        return (home, away) if agg[home] > agg[away] else (away, home)
    if away_goals and away_goals_for[home] != away_goals_for[away]:
        return (home, away) if away_goals_for[home] > away_goals_for[away] else (away, home)
    s, last = legs[-1].get("shootout"), legs[-1]
    if not s or s["home"] == s["away"]:
        return None
    win = last["homeidx"] if s["home"] > s["away"] else last["awayidx"]
    lose = last["awayidx"] if s["home"] > s["away"] else last["homeidx"]
    return win, lose


def _sim_shootout(rng):
    """A simulated penalty shootout: someone always wins it (5-4 at worst, 3-2 at best)."""
    ph = rng.randint(3, 5)
    return {"home": ph, "away": ph + rng.choice((-1, 1)) if ph < 5 else ph - 1}


# --- yellow / red cards and suspensions ------------------------------------- #
def discipline_rule(cup):
    """The discipline rule frozen on a cup instance, or {} when disabled."""
    return (cup.get("discipline") or {}).get("rule") or {}


def discipline_suspended(cup):
    """{spid(str): remaining matches} for cards currently serving a suspension.
    Accepts either a cup instance or a discipline state dict."""
    disc = cup.get("discipline") if isinstance(cup.get("discipline"), dict) else cup
    cards = (disc or {}).get("cards") or {}
    return {spid: int((rec or {}).get("suspended") or 0) for spid, rec in cards.items()
            if int((rec or {}).get("suspended") or 0) > 0}


def accumulate_discipline(disc, rule, stats, match, mine=True, tag="cup"):
    """Accumulate this match's yellow/red cards for my side into `disc["cards"]`, from
    matchStats' per-player `cards: [yellow, red]` (both starters and substitutes report them).

    One yellow per match counts toward accumulation; a straight red or two yellows in
    one match is a sending-off. Reaching `yellow_limit` suspends the card for the next
    match and clears its accumulated yellows, as does a red card. Only my own side is
    tracked: the server never sees an AI team's other fixtures. Shared by cups and leagues.
    """
    if not rule or not disc:
        return {}
    from modules import player_status
    played = player_status._played_by_spid(stats, match, mine=mine)
    cards = disc.setdefault("cards", {})
    ylimit = int(rule.get("yellow_limit") or 2)
    ysusp = int(rule.get("yellow_suspension") or 1)
    rsusp = int(rule.get("red_suspension") or 1)
    changed = {}
    for spid, entry in played.items():
        cr = entry.get("cards") or []
        yellow = int(cr[0]) if len(cr) > 0 else 0
        red = int(cr[1]) if len(cr) > 1 else 0
        if yellow <= 0 and red <= 0:
            continue
        key = str(spid)
        rec = cards.setdefault(key, {"yellow": 0, "suspended": 0})
        if red >= 1 or yellow >= 2:
            rec["yellow"] = 0
            rec["suspended"] = max(int(rec.get("suspended") or 0), rsusp)
            changed[key] = "red"
        else:
            rec["yellow"] = int(rec.get("yellow") or 0) + 1
            if rec["yellow"] >= ylimit:
                rec["yellow"] = 0
                rec["suspended"] = max(int(rec.get("suspended") or 0), ysusp)
                changed[key] = "yellow"
            else:
                changed[key] = "caution"
    if changed:
        print("[%s] discipline: %s" % (tag, changed), flush=True)
    return changed


def store_cup_discipline(cup, match, stats):
    """Accumulate a cup match's cards using the rule frozen when the cup was created."""
    return accumulate_discipline(cup.get("discipline"), discipline_rule(cup), stats, match,
                                 mine=True, tag="cup")


def league_discipline_state(st):
    """The season's discipline state on st.league2, frozen from config when the season starts.
    Old saves (created before this rule existed) initialise it on first use."""
    lg = st.get("league2")
    if not isinstance(lg, dict):
        return None
    disc = lg.get("discipline")
    if not isinstance(disc, dict):
        rule = league_discipline_rule(lg.get("leagueid"))
        if not rule:
            return None
        disc = {"rule": copy.deepcopy(rule), "cards": {}, "cleared": []}
        lg["discipline"] = disc
    return disc


def store_league_discipline(st, match, stats):
    """Accumulate the cards my side received in a league match (played or simulated),
    using the rule frozen for this season."""
    disc = league_discipline_state(st)
    return accumulate_discipline(disc, (disc or {}).get("rule"), stats, match,
                                 mine=True, tag="league")


def advance_league_discipline(st, rnd):
    """After league round `rnd`: apply any configured `clear_after` checkpoints and consume
    one match of the suspensions served in the fixture just played (`_suspended`, recorded
    when its lineup was built). Clearing yellows never shortens an active suspension.
    Leagues default to no clear_after: cards accumulate for the whole season."""
    disc = league_discipline_state(st)
    if not disc:
        return
    rule = disc.get("rule") or {}
    cleared = disc.setdefault("cleared", [])
    for node in rule.get("clear_after") or []:
        if int(node.get("round", -1)) == int(rnd) and rnd not in cleared:
            for rec in (disc.get("cards") or {}).values():
                rec["yellow"] = 0
            cleared.append(rnd)
            print("[league] discipline: yellow cards cleared after round %s" % rnd, flush=True)
    cards = disc.setdefault("cards", {})
    for spid in disc.pop("_suspended", None) or []:
        rec = cards.get(str(spid))
        if rec:
            rec["suspended"] = max(0, int(rec.get("suspended") or 0) - 1)


def _remove_suspended_from_raw(raw, suspended):
    """Drop suspended spids from a raw club copy's players and squad slots (owned_team /
    fill_squad then refills the 18). Returns the number of card instances removed."""
    players = raw.get("players") or []
    bad_iids = {str(hc.iid(p)) for p in players if str(p.get("spid")) in suspended}
    bad_spids = {str(p.get("spid")) for p in players if str(p.get("spid")) in suspended}
    raw["players"] = [p for p in players if str(hc.iid(p)) not in bad_iids]
    sq = raw.get("squad") or {}
    if sq.get("positions") is not None:
        sq["positions"] = [s for s in sq["positions"]
                           if str(s.get("id") or s.get("spid")) not in bad_iids
                           and str(s.get("spid")) not in bad_spids]
    return len(bad_iids)


def apply_league_discipline(raw, st, remove=True):
    """Before a league kickoff, record the served suspensions on the season's discipline state
    so advance_league_discipline() consumes exactly one match. With `remove=True` (default) the
    cards and their squad slots are also stripped from the raw squad copy; with `remove=False`
    they stay in players[] for the pre-match list's red-card badge, and owned_team()/fill_squad()
    excludes them from the 18 slots instead."""
    disc = league_discipline_state(st)
    suspended = discipline_suspended(disc) if disc else {}
    if not suspended or not raw:
        return 0
    disc["_suspended"] = sorted(suspended)
    return _remove_suspended_from_raw(raw, suspended) if remove else len(suspended)


# --- Rank (Ladder) and Regional_League (KOTH) : same cards rule, fixed per the game's rule ----
# Red card -> miss the next match in that mode; every 3rd single yellow -> miss the next match.
# Accumulated cards are cleared when the suspension is triggered (and on a red).
# The two modes keep separate ledgers (like their separate stamina slots), so a ban in one
# does not carry into the other.
LADDER_YELLOW_LIMIT = 3
LADDER_YELLOW_SUSPENSION = 1
LADDER_RED_SUSPENSION = 1
LADDER_DISCIPLINE_RULE = {"yellow_limit": LADDER_YELLOW_LIMIT,
                          "yellow_suspension": LADDER_YELLOW_SUSPENSION,
                          "red_suspension": LADDER_RED_SUSPENSION, "clear_after": []}
ES2_DISCIPLINE_KEY = "es2_discipline"


def ladder_discipline_state(st, key="ladder_discipline"):
    """The card ledger on the saved state (`st["ladder_discipline"]` or `st["es2_discipline"]`),
    created lazily. `ladder_discipline` is shared by every Ladder_* mode (1v1 / 2v2 / 3v3 /
    Manager); `es2_discipline` is Regional_League (KOTH)'s own ledger."""
    if not isinstance(st, dict):
        return None
    disc = st.get(key)
    if not isinstance(disc, dict):
        disc = {"rule": dict(LADDER_DISCIPLINE_RULE), "cards": {}, "cleared": []}
        st[key] = disc
    return disc


def store_ladder_discipline(st, match, stats, key="ladder_discipline"):
    """Accumulate the cards my side received in a Rank / KOTH match (matchStats cards:[yellow, red])."""
    disc = ladder_discipline_state(st, key)
    return accumulate_discipline(disc, (disc or {}).get("rule"), stats, match, mine=True,
                                 tag="ladder" if key == "ladder_discipline" else "es2")


def apply_ladder_discipline(raw, st, key="ladder_discipline", remove=True):
    """On a copy of my stored club before a Rank / KOTH kickoff, record the served list so
    advance_ladder_discipline() consumes exactly one match. With `remove=False` the cards stay in
    players[] with their `rankedcards` badge and owned_team()'s exclude_spids keeps them out of
    the 18 slots, like the league and cup pre-match sides."""
    disc = ladder_discipline_state(st, key)
    suspended = discipline_suspended(disc) if disc else {}
    if not suspended or not raw:
        return 0
    disc["_suspended"] = sorted(suspended)
    return _remove_suspended_from_raw(raw, suspended) if remove else len(suspended)


def advance_ladder_discipline(st, key="ladder_discipline"):
    """After a completed Rank / KOTH match: consume one match of each suspension that was served.
    An abandoned match never reaches this, so the card stays suspended for the next one."""
    disc = ladder_discipline_state(st, key)
    if not disc:
        return
    cards = disc.setdefault("cards", {})
    for spid in disc.pop("_suspended", None) or []:
        rec = cards.get(str(spid))
        if rec:
            rec["suspended"] = max(0, int(rec.get("suspended") or 0) - 1)
            if rec["suspended"] == 0 and not rec.get("yellow"):
                cards.pop(str(spid), None)


def es2_discipline_state(st):
    return ladder_discipline_state(st, ES2_DISCIPLINE_KEY)


def store_es2_discipline(st, match, stats):
    return store_ladder_discipline(st, match, stats, ES2_DISCIPLINE_KEY)


def apply_es2_discipline(raw, st):
    return apply_ladder_discipline(raw, st, ES2_DISCIPLINE_KEY)


def advance_es2_discipline(st):
    return advance_ladder_discipline(st, ES2_DISCIPLINE_KEY)


def advance_cup_discipline(cup, phase, rnd):
    """After phase/rnd is finished: clear single yellow cards at the configured
    checkpoints (`clear_after`) and consume one match of the suspensions actually
    served in the fixture just played (`cup["_suspended"]`, recorded when its lineup
    was built). Clearing yellows never shortens an active suspension.
    """
    disc = cup.get("discipline")
    rule = (disc or {}).get("rule") or {}
    if not rule:
        cup.pop("_suspended", None)
        return
    key = "%d:%d" % (phase, rnd)
    cleared = disc.setdefault("cleared", [])
    for node in rule.get("clear_after") or []:
        if int(node.get("phase", -1)) == phase and int(node.get("round", -1)) == rnd and key not in cleared:
            for rec in (disc.get("cards") or {}).values():
                rec["yellow"] = 0
            cleared.append(key)
            print("[cup] discipline: yellow cards cleared after %s" % key, flush=True)
    cards = disc.setdefault("cards", {})
    for spid in cup.pop("_suspended", None) or []:
        rec = cards.get(str(spid))
        if rec:
            rec["suspended"] = max(0, int(rec.get("suspended") or 0) - 1)


def _suspended_replacement(players, used, pos):
    """Best eligible card for a slot vacated by a suspension (position fit first)."""
    def score(p):
        try:
            fit = gen_teams.slot_rating(p, pos) if pos < hc.POS_SUB else 0
        except (KeyError, TypeError):
            fit = 0
        spid = str(p.get("spid") or "")
        return (fit + int(p.get("overallrating") or 0), -int(spid) if spid.isdigit() else 0)
    cands = [p for p in players if str(p.get("spid")) not in used]
    return max(cands, key=score) if cands else None


def apply_cup_discipline(team, cup, remove=True):
    """On a raw generated squad (before owned_team), record the served suspensions on the cup
    so advance_cup_discipline() consumes exactly one match. With `remove=True` (default) the
    suspended cards are swapped out of the XI and bench with the best eligible cards in the
    same squad; with `remove=False` they stay in players[] so the pre-match list shows the
    client's red-card badge, and owned_team()/fill_squad() excludes them from the 18 slots.

    Returns the number of suspended cards handled.
    """
    suspended = discipline_suspended(cup)
    if not suspended or not team:
        return 0
    raw_players = team.get("players") or ()
    sq = team.get("squad") or {}
    positions = sq.get("positions") or []
    in_squad = {str(p.get("spid")) for p in raw_players} | {str(s.get("spid")) for s in positions}
    # Only consume a suspension when the card actually sat out this squad.
    removed = sorted(spid for spid in suspended if spid in in_squad)
    if not removed:
        return 0
    cup["_suspended"] = removed
    if not remove:
        return len(removed)
    out = set(removed)
    players = [p for p in raw_players if str(p.get("spid")) not in out]
    team["players"] = players
    used = {str(s.get("spid")) for s in positions if str(s.get("spid")) not in out}
    for s in positions:
        if str(s.get("spid")) not in out:
            continue
        rep = _suspended_replacement(players, used, int(s.get("pos", hc.POS_SUB)))
        if rep is None:
            continue
        spid = str(rep["spid"])
        s["spid"] = spid
        s["id"] = str(rep.get("id") or spid)
        s.pop("starting", None)  # owned_team/fill_squad recomputes x/y for the new starter
        used.add(spid)
    sq["captain"] = str(sq.get("captain") or "")
    sq["kickers"] = [k for k in (sq.get("kickers") or ()) if str(k) not in out]
    return len(removed)


def tournament_play_round(st, cup, mine=None):
    """Same contract as cup_play_round but generic in the format: the group stage advances through
    its rounds then builds the bracket from tournament_qualifiers(); a knock-out tie is settled on
    the aggregate of its legs (penalties when level), and the two semi-final losers go into the
    third-place pair.

    One call plays ONE leg of the round: a two-legged round (format.knockout_legs 2) is played in
    two calls, which is what the client asks for -- play the match, PUT /cup/<id>/next, play the
    return, PUT again. The group stage is one leg per round and gets its home/away return as
    separate rounds (format.group_rounds 6 with 4-team groups: hc.league_round swaps home/away for
    rounds 3..5), so nothing there needs a second leg."""
    entry = tournament_entry(cup.get("metaid")) or {}
    fmt = cup.get("format") or entry.get("format") or {}
    cur = cup["current"]; phase = cup["phases"][cur["phase"]]; ko = phase["system"] == "knock-out"
    rng = random.Random()
    for g in phase["groups"]:
        for pair in g["rounds"][cur["round"]]["pairs"]:
            leg = pair["legs"][cur["leg"]] if cur["leg"] < len(pair["legs"]) else None
            if leg is None or "score" in leg or leg.get("homeidx") is None:
                continue
            h, a = g["teams"][leg["homeidx"]], g["teams"][leg["awayidx"]]
            played = mine is not None and (h["coach"] or a["coach"])
            if played:
                gh, ga = mine[:2]
            else:
                gh, ga = hc.sim_score(rng, tournament_strength(entry, h["teamid"]), tournament_strength(entry, a["teamid"]))
            leg["score"] = {"home": gh, "away": ga}
            if h["coach"] or a["coach"]:
                hc.record_match(st, "cup", *((gh, ga) if h["coach"] else (ga, gh)))
            # A single-leg tie is settled on the night, so the shootout belongs to its one leg.
            # A two-legged one is settled on the aggregate instead (tie_result), and the return
            # leg is where its penalties go -- see the settlement below.
            if ko and len(pair["legs"]) == 1 and gh == ga:
                if played and len(mine) > 3 and mine[2] != mine[3]:
                    leg["shootout"] = {"home": mine[2], "away": mine[3]}
                else:
                    leg["shootout"] = _sim_shootout(rng)
    # The round is done: clear single yellow cards at this checkpoint and consume one
    # match of any suspension served in the fixture just played. Two-legged ties must
    # not consume a suspension or clear cards between the first and return leg.
    legs_now = max(len(p["legs"]) for p in phase["groups"][0]["rounds"][cur["round"]]["pairs"])
    if cur["leg"] + 1 >= legs_now:
        advance_cup_discipline(cup, cur["phase"], cur["round"])
    me_state = cup["coaches"][0]
    if not ko:
        if cur["round"] + 1 < len(phase["groups"][0]["rounds"]):
            cur["round"] += 1
            return
        qual, pairs = tournament_qualifiers(cup, fmt)
        cup["phases"].append(tournament_knockout(qual, pairs, int(fmt.get("knockout_legs") or 1),
                                                 fmt.get("final_legs")))
        cup.update(current={"phase": cur["phase"] + 1, "round": 0, "leg": 0})
        if not any(t["coach"] for t in qual):
            me_state["state"] = "eliminated"
        return
    g = phase["groups"][0]; rounds = g["rounds"]
    ties = rounds[cur["round"]]["pairs"]
    legs_now = max(len(p["legs"]) for p in ties)
    if cur["leg"] + 1 < legs_now:  # the return legs of this round come next
        cur["leg"] += 1
        return
    away_goals = bool(fmt.get("away_goals"))
    my_idx = next((i for i, t in enumerate(g["teams"]) if t["coach"]), None)
    results = []
    for pair in ties:
        res = tie_result(pair, away_goals)
        if res is None:
            # all legs played and the aggregate is level: the return leg takes the penalties
            last = pair["legs"][-1]
            if mine is not None and len(mine) > 3 and mine[2] != mine[3] and \
                    my_idx in (last.get("homeidx"), last.get("awayidx")):
                last["shootout"] = {"home": mine[2], "away": mine[3]}
            elif not last.get("shootout"):
                last["shootout"] = _sim_shootout(rng)
            res = tie_result(pair, away_goals)
        results.append(res)
    played = [r for r in results if r]
    winners = [w for w, _ in played]
    if my_idx is not None and me_state["state"] == "playing" and my_idx not in winners and \
            any(my_idx in (p["legs"][0].get("homeidx"), p["legs"][0].get("awayidx")) for p in ties):
        me_state["state"] = "eliminated"
    if cur["round"] < len(rounds) - 2:  # before the semis: fill the next round from the winners
        for k, pair in enumerate(rounds[cur["round"] + 1]["pairs"]):
            tie_legs(pair, winners[2 * k], winners[2 * k + 1])
        cur["round"] += 1
        cur["leg"] = 0
    elif cur["round"] == len(rounds) - 2:  # semis done: the final (no third-place match, see
        tie_legs(rounds[-1]["pairs"][0], played[0][0], played[1][0])  # tournament_knockout: the
        cur["round"] = len(rounds) - 1  # client cannot draw it)
        cur["leg"] = 0
    else:  # final (and third place) played
        cup["finished"] = True
        if me_state["state"] == "playing":
            res = tie_result(rounds[-1]["pairs"][0], away_goals)
            if res:
                me_state["state"] = "won" if my_idx == res[0] else "eliminated"


def stored_lineup(squad):
    """A squad in the compact, restart-proof shape a cup keeps: every slot by SPID, not by the
    card instance id. The generated tournament squads use str(spid) as their instance id, but an
    id that is stable across a state reload (and a DB re-import) is what makes the XI survive
    into the next round."""
    return {"positions": [{"spid": str(p.get("spid") or p.get("id")), "pos": int(p.get("pos", hc.POS_SUB)),
                           **({"starting": p["starting"]} if p.get("starting") else {})}
                          for p in squad.get("positions") or ()],
            "formation": squad.get("formation"),
            "captain": str(squad.get("captain") or ""),
            "kickers": [str(k or "") for k in (squad.get("kickers") or ())][:hc.KICKERS]}


def apply_cup_lineup(team, lineup):
    """Put a stored lineup (see stored_lineup) on a generated squad; False when the shape no
    longer fits (fewer than 11 known starters), which leaves the default XI in place.

    The clamp is deliberate: the card sources of a cup can change between rounds (a config edit,
    a team that fell back to its plain roster), and dropping one unknown card must not field a
    10-man side."""
    if not lineup or not team:
        return False
    squad = team.get("squad") or {}
    players = {str(p.get("spid")): p for p in team.get("players") or ()}
    positions, seen = [], set()
    for p in lineup.get("positions") or ():
        spid = str(p.get("spid") or "")
        pos = int(p.get("pos", hc.POS_SUB))
        if spid not in players or spid in seen or pos > hc.POS_SUB:
            continue
        seen.add(spid)
        positions.append({"spid": spid, "pos": pos,
                          **({"starting": p["starting"]} if p.get("starting") else {})})
    if sum(1 for p in positions if p["pos"] < hc.POS_SUB) != 11:
        return False
    squad["positions"] = positions
    if lineup.get("formation"):
        squad["formation"] = lineup["formation"]
    if str(lineup.get("captain") or "") in players:
        squad["captain"] = str(lineup["captain"])
    kickers = [str(k) for k in lineup.get("kickers") or () if str(k or "") in players][:hc.KICKERS]
    if kickers:
        squad["kickers"] = kickers
    return True


def cup_lineup_side(cup, req, st=None):
    """My side of a tournament match rebuilt from the cup's own squad + the squad the client just
    sent: the pre-match screen's swap / formation changes land on the CUP, not on the coach's club
    (ep_match_squad used to write them into st["teams"], so a World Cup side came back as the
    club's default 4-4-2). Returns the owned team, or None when the request does not fit."""
    entry = tournament_entry(cup.get("metaid"))
    base = copy.deepcopy(tournament_squad(entry, cup.get("nation")))
    if not base:
        return None
    # +N / LV.n as `ep_cup_match` does it: this path rebuilds the side from the raw squad (grade 0,
    # LV.1), so without the boost every pre-match squad PUT downgraded my XI while the AI kept the
    # event's cards (2026-11-26 for the grade; the level comes from the same cpu_difficulty entry).
    grade, level = tournament_cpu_boost(entry, cup.get("difficulty"))
    # Suspended cards stay in the pre-match list with the client's native red-card badge
    # (cupcards / seasoncards trigger from attach_discipline_cards); owned_team keeps them
    # out of the 18 slots, so a ban can never be played around via the lineup PUT.
    apply_cup_discipline(base, cup, remove=False)
    excl = discipline_suspended(cup) or set()
    team = hc.owned_team(hc.set_card_grade(base, grade, level), st=st, exclude_spids=excl)
    if st is not None:
        hc.attach_discipline_cards(team, st, cup=cup, badge_trigger=True)
    apply_cup_lineup(team, cup.get("lineup"))
    hc.apply_cup_kickoff_recovery(cup)  # cup percentages at kickoff; clears the played/rested stamp
    hc.apply_fitness(team, cup.get("fitness"))  # carry accumulated stamina across rounds
    if not hc.apply_squad(team, req):
        return None
    cup["lineup"] = stored_lineup(team["squad"])  # the next round starts from this XI
    return team
