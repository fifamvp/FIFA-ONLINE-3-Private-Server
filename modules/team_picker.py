"""Team picker: the nation -> league -> club wheels and the squad preview behind them.

The client's "Tim lain" club creation (StartupTeamCreationScreen / TeamSelectionUtil), the cup
team picker (CupCreationScreen -> CupCreationTeamSelectionScene), Item > Ganti tim
(TeamManagementTeamChangeScreen) and the Friendly room's AI picker are the same three steppers:
SORTNATION [nationid] -> SORTLEAGUE {nationid: [leagueid]} -> SORTTEAM {leagueid: [teamid]}. This
module answers them, and previews the squad under the cursor
(/static/info/authentic/team/<licensed|all>/<teamid>).

A team's league comes from gamedata/team_league.json (exported by tools/team_manager.py) and never
from a card's own leagueid: a player once on loan in Italy keeps leagueid 31 on a later Sevilla
card. National sides are league 78; the ones a cup may offer come from the tournament configs, the
only thing this module needs from modules/tournaments.py.
"""
import collections
import json
import os
from contextlib import closing

import gen_teams

from modules import hc  # http_config, resolved lazily (see modules/__init__.py)
from modules.tournaments import (tournament_config, tournament_entry_of_team, tournament_roster,
                                 tournament_teamids)

# tools/team_manager.py writes gamedata/team_league.json next to this package.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# Club creation > "Tim lain" (StartupTeamCreationScreen + TeamSelectionUtil): nation -> league ->
# club steppers from SORTNATION [nationid], SORTLEAGUE {nationid: [leagueid]} and SORTTEAM
# {leagueid: [teamid]}; the picked club's squad is /static/info/authentic/team/licensed/<id>
# ({teamid, summary, team}, built by gen_teams.team like the six recommended clubs).
CLUB_MIN_PLAYERS = 16  # licensed 2017 cards a club needs to be listed
# Authoritative league -> teams from the client's chi.db.db2 (its `team` table), exported by
# tools/team_manager.py to gamedata/team_league.json as {leagueid: {chi_name, teamids}}. A card's
# own leagueid is unreliable: a player once on loan in Italy keeps leagueid 31 on a later Sevilla
# card (spid 88179645). The transfer market looks a club up by teamid, so do we: league membership
# comes from this table, never from the card.
TEAM_LEAGUE_FILE = os.path.join(ROOT, "gamedata", "team_league.json")
_TEAM_LEAGUE = None


def team_league():
    """The raw {leagueid: {chi_name, teamids}} map from gamedata/team_league.json."""
    global _TEAM_LEAGUE
    if _TEAM_LEAGUE is None:
        try:
            with open(TEAM_LEAGUE_FILE, encoding="utf-8") as f:
                _TEAM_LEAGUE = json.load(f)
        except (OSError, ValueError):
            _TEAM_LEAGUE = {}
    return _TEAM_LEAGUE

def _team_league_lookup():
    """{teamid: leagueid} reverse map built from team_league(), for club_index."""
    return {tid: int(lid) for lid, info in team_league().items()
            for tid in info.get("teamids", ())}


REST_OF_WORLD = 999998  # FO3's team for players of unlicensed clubs (26 LIVE has 91 such cards): not a club
# The picker's first wheel is a NATION name, so the national-team group (league 78) must not be
# labelled with one country. fifadb has no row for 300 and the client's NATIONNAMES_CHI names it
# "国家代表", which reads as the group header we want -- used for league 78 only.
NATION_PLACEHOLDER = 300
# EA's junk buckets hold clubs of many countries at once: 76 "其他联赛" (Chinese, Greek, Czech,
# Ukrainian, South African sides), 2028 "世界联赛" (legend elevens), 9998/9999 "其他球队 1/2".
# Filing one under its players' most common nationality made 76 read "中国" -- 5 Chinese clubs in
# it outnumbered every other country -- so Item > Ganti tim answered 中国 with "其他联赛". They
# take NATIONNAMES_CHI 211 "其他地区" instead, and sit just before the national-team group.
CATCH_ALL_LEAGUES = {76, 2028, 9998, 9999}
CATCH_ALL_NATION = 211
_CLUBS = []
_CLUB_POWER = {}  # teamid -> average OVR of the best eleven (upstream all_clubs; Arena's star grades)


def club_index():
    """[(nationid, [(leagueid, [teamid])])] of clubs with a full CURRENT-season squad, strongest
    first (by their best eleven); a league's nation is its players' most common nationality, except
    the national-team group (NATION_PLACEHOLDER) and the multi-country junk buckets (CATCH_ALL_NATION).
    National teams are league 78 with their players' nationalteamid as the squad (gen_teams.team).

    CURRENT-season ONLY. This is the generic team wheel (SORTNATION / SORTLEAGUE / SORTTEAM), the
    league's club list, the ranked VM clubs and the Arena pool -- every one of them a current-season
    surface. A mode with its own card source must NOT go through this: a cup's pool uses
    cup_club_ids(card_sources) and a league opponent's list uses league_teams (league_card_sources),
    so an allseason cup can field a club whose current-season cards fall short (e.g. AC Milan 47)."""
    if not _CLUBS:
        with closing(hc._db()) as c:  # current-season cards + 2017 cards of the players without one
            rows = c.execute(f"""SELECT p.spid, p.leagueid, p.teamid, p.nationalteamid, p.nationality, {hc.POSOVR}
                                 FROM players p JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                                 WHERE (p.spid / 1000000 = ?1 OR (p.spid / 1000000 = ?2 AND p.playerid NOT IN
                                       (SELECT playerid FROM players WHERE spid / 1000000 = ?1))){gen_teams._ng_sql()}""",
                             (gen_teams.CURRENT_SEASON, gen_teams.LEGACY_SEASON)).fetchall()
        # League membership is authoritative from the team table, not the card's own leagueid.
        # A club with no table row (e.g. a newly injected local team) falls back to its cards'
        # league; national teams are keyed by nationalteamid as before.
        tl = _team_league_lookup()
        blocked = gen_teams.ng_blocked_teams()  # docs/NG数据库限制.md: engine bare gap -> AS3 #1010
        squads, nats = {}, {}
        for spid, card_lid, tid, ntid, nat, ovr in rows:
            lid = tl.get(tid, card_lid)
            if tid not in blocked:
                squads.setdefault((lid, tid), {})[spid] = ovr
            if ntid > 0 and ntid not in blocked:  # -1 / 0 = none
                squads.setdefault((gen_teams.NATIONAL_LEAGUE, ntid), {})[spid] = ovr
            nats.setdefault(lid, collections.Counter())[nat] += 1
        power = {k: sum(sorted(v.values())[-11:]) / 11 for k, v in squads.items()
                 if len(v) >= CLUB_MIN_PLAYERS and k[1] != REST_OF_WORLD}
        _CLUB_POWER.update({tid: p for (_, tid), p in power.items()})
        leagues = {}
        for (lid, tid), p in power.items():
            leagues.setdefault(lid, []).append((p, tid))
        by_nation = {}
        for lid, teams in leagues.items():
            teams.sort(reverse=True)
            # League 78 is not a country: label it with NATION_PLACEHOLDER ("国家代表") instead of
            # its players' most common nationality (which made the wheel read "印度"). A junk
            # bucket is no country either: "其他地区", never the majority nationality.
            nat = (NATION_PLACEHOLDER if lid == gen_teams.NATIONAL_LEAGUE
                   else CATCH_ALL_NATION if lid in CATCH_ALL_LEAGUES
                   else nats[lid].most_common(1)[0][0])
            by_nation.setdefault(nat, []).append((teams[0][0], lid, [t for _, t in teams]))
        # the national teams' nation last (they made it the strongest; the picker opens on the first)
        # and the junk buckets just before it, so the wheel opens on a real league.
        # One assignment: two first builds at once (a request and presence_loop) give the same list
        _CLUBS[:] = [(n, [(lid, ts) for _, lid, ts in sorted(ls, reverse=True)])
                     for n, ls in sorted(by_nation.items(), key=lambda kv: (
                         any(l[1] == gen_teams.NATIONAL_LEAGUE for l in kv[1]),
                         any(l[1] in CATCH_ALL_LEAGUES for l in kv[1]),
                         -max(l[0] for l in kv[1])))]
    return _CLUBS


def ep_sortnation(query, body):
    """SORTNATION: the 3-wheel picker's first wheel -- every nation that has clubs, strongest
    group first, the junk buckets ("其他地区", CATCH_ALL_NATION) next to last, and the
    national-team group (NATION_PLACEHOLDER, "国家代表") last.

    Two screens drive the same three tables and send an identical request (no query, and the
    client caches them for the whole session), so one body has to serve both:

    * CupCreationScreen -- a cup's team picker. It narrows itself with the cup's joinable
      whitelist: tournament_meta() hands a national cup allteams=false + leagueids=[78], and
      TeamSelectionUtil.rearrangeData() rebuilds all three wheels from the kept teams, so the
      picker still shows "国家代表 / 国家队 / SORTTEAM 的 78 那一列" and never a club.
    * TeamManagementTeamChangeScreen (Item > Ganti tim) and the Friendly room's AI picker --
      no whitelist, so they get the clubs they are for. The first wheel used to be [300], which
      left the change-team screen able to pick national teams only."""
    return hc._json([n for n, _ in club_index()])


def ep_sortleague(query, body):
    return hc._json({str(n): [lid for lid, _ in ls] for n, ls in club_index()})


def national_teamids():
    """league-78 ids the cup picker offers: every national side club_index can field, plus every
    configured pot team appended in place (club_index files a nation by the cards that kept
    nationalteamid, and the 14W set lost it on 547 of 1040, which drops Brazil). Appended rather
    than merged so the wheel's default entry does not move. A national side being here is also what
    tells ep_authentic_team that a teamid is a nation, not a club -- the picker offers China and
    India too (joinable.allteams stays true), and those are in no cup's pots."""
    base = next((ts for _, ls in club_index() for lid, ts in ls
                 if lid == gen_teams.NATIONAL_LEAGUE), [])
    have = set(base)
    return base + [t for t in tournament_teamids() if t not in have]


def ep_sortteam(query, body):
    """/static/db/SORTTEAM {leagueid: [teamid]}: the club picker above; Liga's creation screen
    counts my own league's clubs (the ones its calendar will use)."""
    st = hc._state()
    out = {str(lid): ts for _, ls in club_index() for lid, ts in ls}
    nations = national_teamids()
    if nations:
        out[str(gen_teams.NATIONAL_LEAGUE)] = nations
    if st["coaches"]:
        teamid = hc.my_teamid(st)
        lid = hc.roster_summary(teamid).get("league", {}).get("id", 0)
        out[str(lid)] = hc.league_teams(lid, teamid)
    return hc._json(out)


def ep_authentic_team(kind, teamid, query, body):
    """/static/info/authentic/team/licensed|all/<teamid>: a team's starter squad {teamid, summary,
    team} (responses/ files override for the recommended clubs). StartupPlayerSelectionScreen
    (after "Tim lain") looks up team.captain among team.players by id and dresses its 3D player
    in kit.availables.home/goalie.

    A national side takes the other branch: with cup.teamselect == "authentic" the cup's team
    picker previews the squad of the team under the cursor
    (CupCreationTeamSelectionScene.updateSelectedTeamInfo -> setPlayerStepper), and asks here for
    it -- the plain roster files one by teamid, which for a national team is empty. Every card
    comes back state "first": setPlayerStepper keeps only Enums.isFirstTeam(state) and
    getPlayerState(undefined) is SECOND team, i.e. an empty player wheel.

    Not every national side the picker offers is in a cup's pots (China, India: the wheel stays
    open via joinable.allteams), so tournament_entry_of_team has nothing for those; they borrow the
    card sources of the tournament whose picker this is (the authentic one -- the request carries
    no cup id)."""
    t = int(teamid)
    entry = tournament_entry_of_team(t)
    # The picker request carries no cup id. A side can sit in several cups' pots (China is in both
    # the 2014 and the super World Cup), and the first one is not necessarily the cup being built.
    # An EXPLICIT per-team card-source override is the only trustworthy hint we have: China 1413
    # has one only in the 2014 World Cup (season 81 "China strongest"), so prefer that cup for its
    # preview instead of the super cup's all-season pool. Teams with no override keep the first
    # pot entry; a side outside every pot borrows the first authentic cup as before.
    if t in national_teamids():
        explicit = next((e for e in tournament_config()
                         if e.get("teamselect") == "authentic"
                         and (e.get("team_overrides") or {}).get(str(t))), None)
        if explicit is not None:
            entry = explicit
    if entry is None and t in national_teamids():
        entry = next((e for e in tournament_config() if e.get("teamselect") == "authentic"), {})
    if entry is not None:
        r = tournament_roster(t, entry) or hc.roster(t)
        raw_players = [dict(p, id=str(p["spid"]), state="first")
                       for p in r["team"]["players"]]
    else:
        # ExhibitionPlayerdisplaylist pages a five-slot substitute wheel starting at players[11],
        # so the picker needs a full bench, not just a XI. Clubs whose current-season pool has
        # only 11 cards (e.g. PSV 247) otherwise render a valid XI but throw #1010 on that wheel.
        # min_players makes roster() fall back to allseason (minus EXCLUDED_SEASONS) for those.
        r = hc.roster(t, min_players=18)
        raw_players = [dict(p, id=str(p["spid"])) for p in r["team"]["players"]]

    # ExhibitionTeamSelectFormation.data() (the exhibition team-picker's pitch) pairs the
    # starting XI by ARRAY INDEX, not by spid: for i in 0..10 it reads squad.positions[i]
    # together with players[i] (name/OVR/spid/x/y). gen_teams sorts players by OVR while
    # squad.positions is in position-slot order, so unless we align them the picker draws
    # the wrong man on each spot (e.g. the top-rated outfield player at goalkeeper). The
    # official canned rosters used to happen to be laid out that way; generated ones are not.
    # Reorder players so the first len(positions) entries follow squad.positions exactly,
    # keeping the remaining players after them in their original order.
    positions = r["team"]["squad"].get("positions") or []
    if positions:
        by_spid = {}
        for p in raw_players:
            by_spid.setdefault(int(p["spid"]), p)
        ordered = [by_spid[int(pos["spid"])] for pos in positions if int(pos["spid"]) in by_spid]
        seen = {id(p) for p in ordered}
        ordered += [p for p in raw_players if id(p) not in seen]
        players = ordered
    else:
        players = raw_players

    team = dict(r["team"], players=players)
    team["captain"] = str(team["squad"].get("captain") or "")
    return hc._json({**r, "team": team, "teamid": t, "kit": hc.team_kit(t)})
