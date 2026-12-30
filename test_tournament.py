"""Self-check for the tournament engine (modules/tournaments.py) and the /cup/* endpoints it drives.

    python test_tournament.py

No client, no server process: the engine is called directly, the endpoints through route()/
ENDPOINTS against a temporary state.json. Squads come from gamedata/fifadb.sqlite the same way
the server builds them, so the draw and the seat of every card grade are the real ones.

The checks are grouped by what they protect:

    config       config/tournaments.json is read with defaults merged, disabled cups skipped and
                 no restart needed; the shipped file cannot crash the draw or the bracket
    draw         one team of every pot per group, the player's own nation in its pot, a nation
                 outside the pots replacing a pot-4 side
    bracket      group rounds -> knock-out of 8/4/2/1 rounds, exactly one pair in the final
                 (a second one there killed the 淘汰赛 tab with AS3 #1010), no third-place match
    lineup       the XI / formation left on the pre-match screen survives into the next round,
                 and my cards keep the event's +N grade (they dropped to +0 on every PUT)
    squads       config/squads.json: every configured team comes out with the formation, XI, bench,
                 numbers, captain and takers asked for, the three layers win in the right order,
                 and a team without an entry keeps the generated 4-4-2
    endpoints    /cup/list -> /cup/new -> /cup/<id>/match -> next/leave, with every resources
                 entry carrying `resource` (missing one is the same #1010)
    modules      every hc.<name> a module reaches for exists on http_config, and no module
                 assigns to the proxy (a write there is silently lost)
"""
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import closing

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import http_config as hc  # noqa: E402
import gen_teams  # noqa: E402

from modules import cup_api, localization, team_picker, tournaments  # noqa: E402


def body(resp):
    return json.loads(resp[1])


def call(path, query="", payload=None):
    """The handler a request path resolves to (ENDPOINTS first, then the regex table)."""
    fn = hc.ENDPOINTS.get(path) or hc.route(path)
    assert fn is not None, path
    return body(fn(query, json.dumps(payload).encode() if payload is not None else b""))


def reset_config():
    tournaments._TOUR_CACHE.update(mtime=None, cups=[])
    tournaments._TOUR_SQUADS.clear()


# --------------------------------------------------------------------------- #
# 1. config: the file, not the code, decides what a cup is
# --------------------------------------------------------------------------- #

def check_config():
    cup_json = {
        "defaults": {"trophy": "9", "quality": 3, "card_grade": 2,
                     "cpu_difficulty": {"2": {"grade": 4, "level": 12},
                                        "3": {"level": 7}},
                     "format": {"group_names": "AB", "group_size": 2, "group_rounds": 1}},
        "cups": [
            {"metaid": 90001, "name": "Test Cup", "_comment": "dropped",
             "pots": [{"teams": [[1, "A"], [2, "B"]]}, {"teams": [[3, "C"], [4, "D"]]}],
             "format": {"best_thirds": 5}},
            {"metaid": 90002, "name": "Disabled", "enabled": False},
            {"metaid": 90003, "name": "Pots Only", "joinable_teams": "pots", "card_grade": 0,
             "cpu_difficulty": {"2": {"grade": 7, "level": 3}},
             "pots": [{"teams": [[5, "E"]]}, {"teams": [[6, "F"]]}]},
        ],
    }
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "tournaments.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cup_json, f)

    original = tournaments.tournament_config_file
    tournaments.tournament_config_file = lambda: path
    reset_config()
    try:
        cups = tournaments.tournament_config()
        assert [c["name"] for c in cups] == ["Test Cup", "Pots Only"], cups  # enabled: false skipped
        entry, pots_only = cups
        assert "_comment" not in entry  # underscore keys are notes, not fields
        assert entry["card_grade"] == 2 and pots_only["card_grade"] == 0  # per-cup over defaults
        # cpu_difficulty: the difficulty the client sent picks the (grade, level) pair; a per-cup
        # table replaces the defaults' one wholesale, a missing key falls back to card_grade/LV.1
        assert tournaments.tournament_cpu_boost(entry, 2) == (4, 12)
        assert tournaments.tournament_cpu_boost(entry, 3) == (2, 7)   # grade left out = card_grade
        assert tournaments.tournament_cpu_boost(entry, 0) == (2, 0)   # not listed = old behaviour
        assert tournaments.tournament_cpu_boost(pots_only, 2) == (7, 3)
        assert tournaments.tournament_cpu_boost(pots_only, 0) == (0, 0)  # its card_grade is 0
        assert tournaments.tournament_cpu_boost({"card_grade": 3}, 4) == (3, 0)  # no table at all
        assert tournaments.tournament_cpu_boost({"cpu_difficulty": {"*": {"level": 8}}}, 4) == \
            (hc.CUP_AI_GRADE, 8)  # "*" catches every difficulty, grade still card_grade
        assert tournaments.tournament_cpu_boost({"cpu_difficulty": {"4": {"grade": 10, "level": 23}}},
                                                9) == (10, 23)  # clamped to the last AI level
        assert tournaments.tournament_cpu_boost({"cpu_difficulty": {"4": {"grade": 10}}}, 4) == (10, 0)
        assert entry["trophy"] == "9" and entry["quality"] == 3
        assert entry["format"] == {"group_names": "AB", "group_size": 2, "group_rounds": 1,
                                   "best_thirds": 5}, entry["format"]  # format merges key by key
        assert entry["teamselect"] == "authentic"  # TOURNAMENT_DEFAULTS fills what the file omits

        meta = tournaments.tournament_meta(entry)
        assert meta["type"] == "wcpve" and meta["teamcount_desc"] == 4, meta
        # a nation cup narrows its picker to league 78: SORTNATION lists the clubs too (Item >
        # Ganti tim needs them), so the wheel's national teams have to come from the whitelist
        assert meta["joinable"]["allteams"] is False and meta["joinable"]["leagueids"] == [78], meta
        assert meta["bestrewards"][0][0]["count"] == 6000000  # reward = champion prize
        meta = tournaments.tournament_meta(pots_only, "pve")
        assert meta["type"] == "pve"  # what CupFrontScreen lists; the instance stays wcpve
        assert meta["joinable"]["allteams"] is False and meta["joinable"]["teamids"] == [5, 6], meta
        assert "leagueids" not in meta["joinable"]  # "pots" wins over the default league 78
        assert meta["skin"] == "66"  # client asks trophies/t<trophy>.png + skins/<skin>

        assert tournaments.tournament_teamids() == [1, 2, 3, 4, 5, 6]
        assert tournaments.tournament_entry_of_team(3)["metaid"] == 90001
        assert tournaments.tournament_entry_of_team(241) is None  # a club, not a pot team
        assert tournaments.tournament_entry("abc") is None and tournaments.tournament_entry(999) is None
        assert tournaments.cup_or_tournament_meta(1)["metaid"] == 1  # a club cup from CUPS
        assert tournaments.cup_or_tournament_meta(90001)["metaid"] == 90001
        assert tournaments.cup_or_tournament_meta(424242) is None

        # a config edit needs no restart: the next cup created reads the new file
        cup_json["cups"][0]["name"] = "Test Cup v2"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cup_json, f)
        later = time.time() + 5
        os.utime(path, (later, later))
        assert tournaments.tournament_config()[0]["name"] == "Test Cup v2"
        # ...and the squads cached for the old revision are dropped with it
        assert tournaments._TOUR_SQUADS == {}
    finally:
        tournaments.tournament_config_file = original
        reset_config()


def check_shipped_config():
    """The shipped file must be able to drive a cup as it stands: a bad pot size or a pair index
    past the qualifiers is a TypeError in the client, not a nice error on the tile."""
    reset_config()
    cups = tournaments.tournament_config()
    assert cups, "config/tournaments.json enables no cup"
    club_ids = {m["metaid"] for m in hc.CUPS}
    for e in cups:
        assert int(e["metaid"]) not in club_ids, e["metaid"]  # would shadow a club cup's meta
        fmt = e["format"]
        names = fmt.get("group_names") or "ABCDEFGH"
        pots, random_pots = [], []
        for i, pot in enumerate(e.get("pots") or ()):
            teams = [(int(t[0]), t[1] if len(t) > 1 else "") for t in pot.get("teams") or ()]
            rnd = pot.get("random")
            if rnd:  # a `random` pot fills exactly the places it leaves open, never more
                missing = len(names) - len(teams)
                count = int(rnd.get("count") or 0) or missing
                assert missing > 0 and count == missing, \
                    "%s: pot %d random count %d for %d open place(s)" % (e["name"], i + 1, count, missing)
                random_pots.append(rnd)
            else:
                assert len(teams) == len(names), \
                    "%s: pot %d needs exactly %d teams" % (e["name"], i + 1, len(names))
            pots.append(teams)
        assert len(pots) >= 2, e["name"]
        ids = [t[0] for pot in pots for t in pot]
        assert len(ids) == len(set(ids)), "%s: a team appears in two pots" % e["name"]
        assert not (set(ids) & {t[0] for t in e.get("reserves") or ()}), \
            "%s: a reserve is already in a pot" % e["name"]
        if random_pots:  # the pool must be able to fill the pots it was asked for
            for rnd in random_pots:
                pool = tournaments.tournament_random_pool(e, rnd)
                assert len(pool) >= int(rnd.get("count") or len(names)), \
                    "%s: the random pool is too small (%d)" % (e["name"], len(pool))
        per = int(fmt.get("qualify_per_group") or 2)
        best = int(fmt.get("best_thirds") or 0)
        qual = len(names) * per + best
        pairs = fmt.get("knockout_pairs") or []
        if best:
            # a best-third slot makes the qualifier count odd or non-power-of-two, and the
            # sequential fallback would pair an index past the list: the pairs must be explicit
            assert pairs, "%s: best_thirds needs explicit knockout_pairs" % e["name"]
        if pairs:
            assert len(pairs) * 2 == qual, \
                "%s: %d pairs for %d qualifiers" % (e["name"], len(pairs), qual)
            assert len(pairs) & (len(pairs) - 1) == 0, \
                "%s: %d pairs is not a power of two" % (e["name"], len(pairs))
            assert max(i for p in pairs for i in p) < qual and min(i for p in pairs for i in p) >= 0
        assert e["metaid"] == int(e["metaid"])
        assert tournaments.tournament_teamids(e), e["name"]
        # +N must be a real grade: set_card_grade ignores 0, the client shows 0 as unenhanced
        assert 0 <= int(e.get("card_grade") or 0) <= 10, e["name"]
        # cpu_difficulty: AI level 0..CUP_LEVELS-1 (or "*") -> {"grade": 0..10, "level": 0..23},
        # and every shipped cup must resolve a pair for every difficulty the client can send
        table = e.get("cpu_difficulty") or {}
        for key, spec in table.items():
            assert key == "*" or 0 <= int(key) < hc.CUP_LEVELS, (e["name"], key)
            assert isinstance(spec, dict) and set(spec) <= {"grade", "level"}, (e["name"], spec)
            if "grade" in spec:
                assert 0 <= int(spec["grade"]) <= 10, (e["name"], spec)
            if "level" in spec:
                assert 0 <= int(spec["level"]) <= hc.PLAYER_MAX_LEVEL, (e["name"], spec)
        for d in range(hc.CUP_LEVELS):
            g, lv = tournaments.tournament_cpu_boost(e, d)
            assert 0 <= g <= 10 and 0 <= lv <= hc.PLAYER_MAX_LEVEL, (e["name"], d, g, lv)
        # legs: 1 or 2 per round, and `scope` is the only thing that says clubs or nations
        assert e.get("scope", "nation") in ("nation", "club"), e["name"]
        assert int(fmt.get("knockout_legs") or 1) in (1, 2), e["name"]
        assert int(fmt.get("final_legs") or 0) in (0, 1, 2), e["name"]
        # group stage: group_schedule is one letter per matchday (H = home, A = away) and must be
        # playable -- a return leg never keeps the same side, which is what picks the round order
        gsize = int(fmt.get("group_size") or len(e.get("pots") or ()))
        tournaments.group_schedule(fmt, gsize + gsize % 2 - 1,
                                   int(fmt.get("group_rounds") or max(1, gsize - 1)))
        if e.get("scope") == "club":
            # my own club is seated by the draw, so no picker: "user" is what makes the client
            # skip it (a club picker would ask for a licensed national team)
            assert e.get("teamselect") == "user", e["name"]
        for pot in e.get("pots") or ():
            rnd = pot.get("random") or {}
            if rnd.get("exclude"):
                assert all(isinstance(t, int) for t in rnd["exclude"]), (e["name"], rnd["exclude"])
    # random.exclude removes teamids from the pool (before top / count)
    pool = tournaments.tournament_random_pool(
        {"card_sources": [{"current": True}]},
        {"mode": "teams", "teams": [[45, "尤文图斯"], [114153, "皮埃蒙特"]], "exclude": [45]})
    assert pool == [(114153, "皮埃蒙特")], pool


# --------------------------------------------------------------------------- #
# 2. draw: one team of every pot per group
# --------------------------------------------------------------------------- #

def check_draw():
    entry = tournaments.tournament_config()[0]
    pots = [[int(t[0]) for t in (p.get("teams") or ())] for p in entry["pots"]]
    reserves = {int(t[0]) for t in entry.get("reserves") or ()}
    mine = pots[0][0]
    groups = tournaments.tournament_draw(entry, mine, seed=7)
    assert len(groups) == len(entry["format"]["group_names"]), len(groups)
    assert all(len(g) == len(pots) for g in groups)  # one slot per pot
    flat = [t[0] for g in groups for t in g]
    assert len(flat) == len(set(flat)) == len(pots) * len(groups), "a team was drawn twice"
    for g in groups:
        for pi, team in enumerate(g):
            assert team[0] == mine or team[0] in pots[pi] or team[0] in reserves, \
                "pot %d got %d" % (pi, team[0])
    assert sum(1 for g in groups if any(t[0] == mine for t in g)) == 1  # I am in exactly one group
    mine_pot = next(i for i, pot in enumerate(pots) if mine in pot)
    assert next(g for g in groups if any(t[0] == mine for t in g))[mine_pot][0] == mine

    # a nation the cup does not field did not qualify: it takes a pot-4 slot
    outsider = next(t for t in (1413, 1318, 999999) if t not in flat)
    groups = tournaments.tournament_draw(entry, outsider, seed=11)
    flat = [t[0] for g in groups for t in g]
    assert flat.count(outsider) == 1 and len(flat) == len(set(flat))
    last = len(pots) - 1
    assert next(g for g in groups if any(t[0] == outsider for t in g))[last][0] == outsider


# --------------------------------------------------------------------------- #
# 3. bracket: the group phase feeds a knock-out of powers of two
# --------------------------------------------------------------------------- #

def check_qualifiers():
    """Pure function, no DB: the qualifier order the bracket indexes into."""
    def group(name, results):
        return {"name": "Grup " + name, "id": name,
                "teams": [{"teamid": i + 1} for i in range(4)],
                "rounds": [{"shuffle": False, "pairs": [
                    {"legs": [{"homeidx": h, "awayidx": a, "score": {"home": gh, "away": ga}}]}
                    for h, a, gh, ga in results]}]}

    cup = {"phases": [{"groups": [
        # A: 0 wins twice (6 pts), 1 wins once, 2 and 3 lose out
        group("A", [(0, 1, 2, 0), (0, 2, 1, 0), (0, 3, 1, 0), (1, 2, 2, 0), (1, 3, 1, 1), (2, 3, 0, 3)]),
        group("B", [(0, 1, 0, 1), (0, 2, 0, 1), (0, 3, 0, 4), (1, 2, 1, 2), (1, 3, 0, 0), (2, 3, 0, 1)]),
    ]}]}
    groups = cup["phases"][0]["groups"]
    qual, pairs = tournaments.tournament_qualifiers(cup, {"qualify_per_group": 2, "best_thirds": 1})
    # qualifiers are listed group by group, then the best third-placed sides
    assert [t["teamid"] for t in qual[:2]] == [groups[0]["teams"][i]["teamid"]
                                              for i in hc.group_table(groups[0])[:2]], qual
    assert [t["teamid"] for t in qual[2:4]] == [groups[1]["teams"][i]["teamid"]
                                               for i in hc.group_table(groups[1])[:2]], qual
    assert len(qual) == 5  # 2 + 2 + the best third
    # both thirds have 4 points here; A's has the better goal difference, so it is the one added
    a3, b3 = hc.group_table(groups[0])[2], hc.group_table(groups[1])[2]
    assert qual[4]["teamid"] == groups[0]["teams"][a3]["teamid"], qual[4]
    assert tournaments.tournament_group_stats(groups[0])[a3] > \
        tournaments.tournament_group_stats(groups[1])[b3]
    # no knockout_pairs in the format: sequential pairs over an even qualifier list
    qual4, pairs = tournaments.tournament_qualifiers(cup, {"qualify_per_group": 2, "best_thirds": 0})
    assert len(qual4) == 4 and pairs == [[0, 1], [2, 3]], pairs
    _, pairs = tournaments.tournament_qualifiers(cup, {"qualify_per_group": 2, "best_thirds": 1,
                                                       "knockout_pairs": [[0, 2], [1, 3], [4, 4]]})
    assert pairs == [[0, 2], [1, 3], [4, 4]]  # the config's pairs, as lists


def check_group_rounds():
    """group_rounds 6 is the double round-robin as six matchdays, and group_schedule writes my own
    six letters (H = home, A = away). The letters also pick which return leg comes first: a return
    leg must switch sides, so "HAHAHA" only fits the mirror order while "HAHAAH" only fits the
    rotated one (A,B,C then C,A,B -- straight back to the opponent just played)."""
    teams, per, n = [0, 1, 2, 3], 3, 6
    R = hc.league_round

    def plan_of(order):
        return [[tuple(p) for p in R(teams, tournaments.group_round_index(r, per, order))]
                for r in range(n)]

    def sides(plan):
        return {t: "".join("H" if h == t else "A" for rnd in plan for h, a in rnd if t in (h, a))
                for t in teams}

    def opponents(order):
        out = []
        for h, a in (p for r in range(n) for p in R(teams, tournaments.group_round_index(r, per, order))):
            if 0 in (h, a):
                out.append(a if h == 0 else h)
        return out

    # the config key is absent: mirror, no pin
    assert tournaments.group_schedule({}, per, n) == ("mirror", None)
    # the letters decide the order, and the first cycle is whatever the circle dealt
    for letters, order in (("HAHAHA", "mirror"), ("HAHAAH", "return"), ("AHHAHA", "return"),
                           ("HHHAAA", "mirror")):  # the last one fits both: mirror wins
        assert tournaments.group_schedule({"group_schedule": letters}, per, n) == (order, letters)
    for broken in ("HHHHHH", "HAHAH", "HAHAHX", "return"):
        try:
            tournaments.group_schedule({"group_schedule": broken}, per, n)
        except ValueError:
            pass
        else:
            raise AssertionError("group_schedule=%r should not be playable" % (broken,))

    first = opponents("mirror")[:per]
    assert opponents("mirror")[per:] == first, "mirror replays the first cycle"
    for order in tournaments.GROUP_ORDERS:
        assert opponents(order)[:per] == first, "the first cycle never moves"
        assert sorted(opponents(order)) == sorted(first * 2), "the same three opponents, twice each"
        # every pair still meets once at home and once away
        met = {}
        for h, a in (p for rnd in plan_of(order) for p in rnd):
            met.setdefault(frozenset((h, a)), []).append((h, a))
        assert len(met) == 6 and all(v[0] == v[1][::-1] for v in met.values()), (order, met)
    # 4-team group whose first cycle is A,B,C: the rotated order opens with C (C,A,B)
    assert opponents("return")[per:] == [first[2], first[0], first[1]], opponents("return")

    # new_tournament_cup re-picks the sides: same pairings, every return leg still switches sides,
    # and consecutive same-side matchdays drop. Perfect alternation has no solution for a 4-team
    # double round robin, so one repeat per team (4 per group) is the floor.
    def repeats(rounds):
        total, per_team = 0, {}
        for t in teams:
            seq = [h == t for rnd in rounds for h, a in rnd if t in (h, a)]
            per_team[t] = [i for i in range(len(seq) - 1) if seq[i] == seq[i + 1]]
            total += len(per_team[t])
        return total, per_team

    for order in tournaments.GROUP_ORDERS:
        plan = plan_of(order)
        balanced = tournaments.balance_home_away(plan)
        assert [[frozenset(p) for p in rnd] for rnd in balanced] == \
               [[frozenset(p) for p in rnd] for rnd in plan], "balanced must not move a pairing"
        met = {}
        for rnd in balanced:
            for h, a in rnd:
                met.setdefault(frozenset((h, a)), []).append((h, a))
        assert all(v[0] == v[1][::-1] for v in met.values()), (order, met)
        total, per_team = repeats(balanced)
        assert 4 <= total <= repeats(plan)[0], (order, repeats(plan)[0], total)
        if order == "return":  # the order the shipped 310 uses
            assert total == 4, total
            # one repeat per team, and only ever on the 2nd/3rd or the 4th/5th matchday: a team
            # with the latter reads 主客主 → 客客主 (the opponent just played comes back first and
            # the return leg flips sides). Two teams get each shape -- every other split needs a
            # third repeat, which brute force over all 64 legal orientations confirms.
            assert sorted(i for v in per_team.values() for i in v) == [1, 1, 3, 3], per_team

    # a pinned club keeps exactly the letters the config asked for, whoever it is in the group
    for seat in teams:
        pinned = tournaments.balance_home_away(plan_of("return"), pin=(seat, "HAHAAH"))
        assert sides(pinned)[seat] == "HAHAAH", (seat, sides(pinned))
        assert [[frozenset(p) for p in rnd] for rnd in pinned] == \
               [[frozenset(p) for p in rnd] for rnd in plan_of("return")], "the pin moves no pairing"
        assert repeats(pinned)[0] == 4, repeats(pinned)  # the pin still leaves the floor reachable
        met = {}
        for rnd in pinned:
            for h, a in rnd:
                met.setdefault(frozenset((h, a)), []).append((h, a))
        assert all(v[0] == v[1][::-1] for v in met.values()), (seat, met)
    # my own six letters, in order: 主 A 客 B 主 C | 客 C 客 A 主 B
    mine = sides(tournaments.balance_home_away(plan_of("return"), pin=(0, "HAHAAH")))[0]
    assert mine == "HAHAAH" and mine[3] != mine[2], mine


def check_engine():
    """A whole cup through the engine: draw -> group phase -> knock-out -> final."""
    entry = tournaments.tournament_config()[0]
    mine = tournaments.tournament_teamids(entry)[0]
    st = {"coaches": [{"slot": 0, "_id": hc.coach_id(0), "teamid": 241, "record": {}}],
          "defaultcoachid": hc.coach_id(0), "teams": {}}
    cup = tournaments.new_tournament_cup(st, entry, 2, mine, seed=3)

    assert cup["type"] == "wcpve" and cup["metaid"] == entry["metaid"] and cup["nation"] == mine
    assert cup["format"] == entry["format"]  # the instance keeps its own copy of the format
    assert len(cup["teams"]) == len(tournaments.tournament_teamids(entry))
    coached = [t for t in cup["teams"] if t["coach"]]
    assert len(coached) == 1 and coached[0]["teamid"] == mine, coached  # only my side has a coach
    phase = cup["phases"][0]
    assert phase["system"] == "round-robin" and phase["name"] == "PVECUP_PROG_LEAGUE"
    assert len(phase["groups"]) == len(cup["format"]["group_names"])
    rounds = len(phase["groups"][0]["rounds"])
    assert rounds == int(cup["format"]["group_rounds"])
    assert all(len(g["teams"]) == int(cup["format"]["group_size"]) for g in phase["groups"])

    for i in range(rounds):
        tournaments.tournament_play_round(st, cup, (2, 1))
        assert cup["current"]["round"] == i + 1 or len(cup["phases"]) == 2, cup["current"]
    assert len(cup["phases"]) == 2, "the group phase did not build a bracket"
    ko = cup["phases"][1]
    assert ko["system"] == "knock-out" and ko["name"] == "MODENAME_MULTI_TOUNAMENT"
    qual = len(ko["groups"][0]["teams"])
    assert qual == len(cup["format"]["group_names"]) * int(cup["format"]["qualify_per_group"]) \
        + int(cup["format"]["best_thirds"]), qual
    sizes = [len(r["pairs"]) for r in ko["groups"][0]["rounds"]]
    assert sizes == [8, 4, 2, 1], sizes  # 16 teams: R16 -> QF -> SF -> final
    assert sizes[-1] == 1, "the final must hold exactly one pair (AS3 #1010 in the 淘汰赛 tab)"

    played = rounds
    while not cup.get("finished"):
        tournaments.tournament_play_round(st, cup, (2, 1))
        played += 1
        assert played < 40, "the cup never finished"
    assert sizes[-1] == 1
    assert cup["coaches"][0]["state"] in ("won", "eliminated"), cup["coaches"]
    rec = st["coaches"][0]["record"]["cup"]
    # one record per match I actually played: the whole group phase, plus the knock-out rounds
    # reached (an eliminated side stops appearing, so this is a floor, not the call count)
    assert rec["wins"] + rec["draws"] + rec["losses"] >= rounds, rec
    fin = ko["groups"][0]["rounds"][-1]["pairs"][0]["legs"][0]
    assert fin.get("homeidx") is not None and fin.get("awayidx") is not None
    assert "score" in fin


# --------------------------------------------------------------------------- #
# 4. lineup: the pre-match screen's XI survives, at the event's grade
# --------------------------------------------------------------------------- #

def check_set_pieces():
    """Default captain / kickers of a generated side: leadership, set-piece attributes and flanks."""
    base = {k: 60 for k in set().union(*(w.keys() for w in hc.ROLE_WEIGHTS.values()))}
    slots = [0, 7, 6, 4, 3, 16, 15, 13, 12, 26, 24]
    def row(spid, **kw):
        r = dict(base)
        r.update(spid=spid, trait1=0, overallrating=60, crossing=60,
                 freekickaccuracy=50, longpassing=50, penalties=50, finishing=50)
        r.update(kw)
        return r
    assert gen_teams.set_piece_roles([]) == ("", [""] * hc.KICKERS)
    xi = [(row(1000 + i), p) for i, p in enumerate(slots)]
    xi[5] = (row(1005, trait1=gen_teams.LEADERSHIP_BIT), slots[5])
    cap, kick = gen_teams.set_piece_roles(xi)
    assert cap == 1005 and len(kick) == hc.KICKERS and all(kick)
    # A right back with better crossing must not take the left corner, nor a left back the right.
    xi[4] = (row(1004, crossing=99), 3)
    xi[1] = (row(1001, crossing=98), 7)
    _, kick = gen_teams.set_piece_roles(xi)
    assert (kick[0], kick[1]) == (1001, 1004), kick
    # freekick / freekick2 / penalty use their own attribute mixes.
    xi[4] = (row(1004, crossing=60), 3)
    xi[1] = (row(1001, crossing=60), 7)
    xi[6] = (row(1006, freekickaccuracy=99, longpassing=40), 15)
    xi[8] = (row(1008, freekickaccuracy=88, longpassing=98), 12)
    xi[10] = (row(1010, penalties=99, finishing=98), 24)
    _, kick = gen_teams.set_piece_roles(xi)
    assert (kick[2], kick[4], kick[3]) == (1006, 1008, 1010), kick


def check_jerseys():
    """Positional shirt numbers, with explicit squads.json numbers taking precedence."""
    xi = [("gk", 0), ("rb", 2), ("rcb", 4), ("lcb", 6), ("lb", 7), ("cdm", 9),
          ("cm", 13), ("rm", 12), ("lm", 16), ("rs", 24), ("st", 20)]
    got = gen_teams.assign_jerseys(xi)
    assert [got[p] for p, _ in xi[:10]] == [1, 2, 4, 5, 3, 6, 8, 7, 11, 9], got
    assert got["gk"] == 1 and len(set(got.values())) == 11
    over = gen_teams.assign_jerseys(xi, {"gk": 22, "st": 10})
    assert over["gk"] == 22 and over["st"] == 10 and 22 not in [v for k, v in over.items() if k != "gk"]
    # 23-man (World Cup) and 26-man (super World Cup) rosters fill 1..N without gaps.
    positions = [pos for _, pos in xi]
    for size in (23, 26):
        squad = xi + [("extra%d" % i, positions[i % len(positions)])
                      for i in range(size - len(xi))]
        js = gen_teams.assign_jerseys(squad)
        assert sorted(js.values()) == list(range(1, size + 1)), (size, js)


def check_strong_foot():
    """Full-backs keep their natural foot unless an inverted card leads by 5+ OVR."""
    def row(pid, foot, ovr, p1, p2=-1):
        d = {k: 0 for k in hc.STAT_COLS}
        d.update(spid=pid, overallrating=ovr, preferredfoot=foot,
                 preferredposition1=p1, preferredposition2=p2,
                 preferredposition3=-1, preferredposition4=-1)
        return d

    # RWB: left-footed LB (96) vs right-footed RWB/CDM (94, gap 2 < 5) -> prefer natural foot
    rows = [row(1, 2, 96, 7), row(2, 1, 94, 10, 3)]
    assert gen_teams.enforce_strong_foot(rows, {3: 0})[3] == 1
    # RWB: gap 6 >= 5 -> the inverted higher-rated card stays
    rows = [row(1, 2, 96, 7), row(2, 1, 90, 3)]
    assert gen_teams.enforce_strong_foot(rows, {3: 0})[3] == 0
    # LB: right-footed RB (94) vs left-footed LB (90, gap 4 < 5) -> prefer natural foot
    rows = [row(1, 1, 94, 3), row(2, 2, 90, 7)]
    assert gen_teams.enforce_strong_foot(rows, {7: 0})[7] == 1
    # Already natural, or no alternative -> untouched
    rows = [row(1, 1, 90, 3)]
    assert gen_teams.enforce_strong_foot(rows, {3: 0})[3] == 0
    assert gen_teams.natural_foot(rows[0], 2) and not gen_teams.natural_foot(rows[0], 7)
    assert gen_teams.fb_fits(rows[0], 3) and not gen_teams.fb_fits(rows[0], 7)


def check_discipline():
    """Yellow cards accumulate per match (max one per match), two accumulated yellows
    or a red card suspend the next match, and clear_after wipes single yellows only."""
    rules = {e["metaid"]: e.get("discipline") for e in tournaments.tournament_config()}
    assert rules[10002]["clear_after"] == [{"phase": 1, "round": 1}]
    assert rules[91001]["clear_after"] == [{"phase": 1, "round": 1}]
    assert rules[91002]["clear_after"] == [{"phase": 0, "round": 2}, {"phase": 1, "round": 2}]
    assert rules[310] is None

    match = {"side": {"left": {"team": {"teamid": 1370}},
                      "right": {"team": {"teamid": 1362}}}}
    def report(rows):
        return {"myTeam": "home", "home": {"players": [{"spid": s, "cards": c} for s, c in rows],
                                          "substitutes": []}}
    A, B, C, D = 79100001, 79100002, 79100003, 79100004

    # Disabled rule is a no-op
    off = {"discipline": {"rule": {}, "cards": {}, "cleared": []}}
    assert tournaments.store_cup_discipline(off, match, report([(A, [1, 0])])) == {}

    cup = {"discipline": {"rule": copy.deepcopy(rules[10002]), "cards": {}, "cleared": []}}
    cards = cup["discipline"]["cards"]
    tournaments.store_cup_discipline(cup, match, report([(A, [1, 0]), (B, [1, 0]), (C, [1, 0])]))
    assert all(cards[str(s)]["yellow"] == 1 and cards[str(s)]["suspended"] == 0 for s in (A, B, C))
    tournaments.store_cup_discipline(cup, match, report([(A, [1, 0]), (B, [0, 1]), (C, [2, 0]), (D, [1, 0])]))
    assert cards[str(A)] == {"yellow": 0, "suspended": 1}  # 2 yellows in 2 matches
    assert cards[str(B)] == {"yellow": 0, "suspended": 1}  # straight red
    assert cards[str(C)] == {"yellow": 0, "suspended": 1}  # two yellows = red
    assert cards[str(D)] == {"yellow": 1, "suspended": 0}
    # A second caution in the same match is a red, not two accumulated yellows
    tournaments.store_cup_discipline(cup, match, report([(D, [2, 0])]))
    assert cards[str(D)] == {"yellow": 0, "suspended": 1}

    # 2014 WC / 91001: no clear after the group stage or the round of 16; clear after QF
    cards.clear()
    cards.update({str(D): {"yellow": 1, "suspended": 0},
                  str(A): {"yellow": 0, "suspended": 1}})
    for r in range(3):
        tournaments.advance_cup_discipline(cup, 0, r)
    assert cards[str(D)]["yellow"] == 1
    tournaments.advance_cup_discipline(cup, 1, 0)
    assert cards[str(D)]["yellow"] == 1
    cup["_suspended"] = [str(A)]
    tournaments.advance_cup_discipline(cup, 1, 1)
    assert cards[str(D)]["yellow"] == 0 and "1:1" in cup["discipline"]["cleared"]
    assert cards[str(A)]["suspended"] == 0  # one served match consumed

    # 48-team cup: clear after MD3 of the group stage and after the quarter-finals
    cup2 = {"discipline": {"rule": copy.deepcopy(rules[91002]),
                           "cards": {"1": {"yellow": 1, "suspended": 0}}, "cleared": []}}
    c2 = cup2["discipline"]["cards"]
    tournaments.advance_cup_discipline(cup2, 0, 0)
    assert c2["1"]["yellow"] == 1
    tournaments.advance_cup_discipline(cup2, 0, 2)
    assert c2["1"]["yellow"] == 0 and "0:2" in cup2["discipline"]["cleared"]
    c2["1"]["yellow"] = 1
    tournaments.advance_cup_discipline(cup2, 1, 1)
    assert c2["1"]["yellow"] == 1
    tournaments.advance_cup_discipline(cup2, 1, 2)
    assert c2["1"]["yellow"] == 0 and "1:2" in cup2["discipline"]["cleared"]

    # Suspended cards are removed from a generated squad and their slots refilled
    entry = next(e for e in tournaments.tournament_config() if e["metaid"] == 10002)
    squad = copy.deepcopy(tournaments.tournament_squad(entry, 1370))
    starter = next(str(s["spid"]) for s in squad["squad"]["positions"]
                   if s["pos"] < hc.POS_SUB and s["pos"] != 0)
    cup3 = {"discipline": {"rule": copy.deepcopy(rules[10002]),
                           "cards": {starter: {"yellow": 0, "suspended": 1}}, "cleared": []}}
    assert tournaments.apply_cup_discipline(squad, cup3) == 1
    assert cup3["_suspended"] == [starter]
    assert all(str(p["spid"]) != starter for p in squad["players"])
    slots = squad["squad"]["positions"]
    assert all(str(s["spid"]) != starter for s in slots)
    assert sum(1 for s in slots if s["pos"] < hc.POS_SUB) == 11
    assert len({str(s["spid"]) for s in slots}) == 18


def check_league_discipline():
    """Leagues accumulate cards for the whole season: 3 yellows by default, 4 in the CSL,
    red / two yellows in one match suspend one round, and suspended cards are removed from
    the kickoff squad copy (not from the saved club)."""
    assert tournaments.league_discipline_rule(53)["yellow_limit"] == 3
    assert tournaments.league_discipline_rule(2012)["yellow_limit"] == 4
    assert tournaments.league_discipline_rule(53)["clear_after"] == []
    assert tournaments.league_discipline_rule(2012)["clear_after"] == []

    match = {"side": {"left": {"team": {"teamid": 241}},
                      "right": {"team": {"teamid": 240}}},
             "gamesettings": {"home": True}}
    def report(rows):
        return {"myTeam": "home", "home": {"players": [{"spid": s, "cards": c} for s, c in rows],
                                          "substitutes": []}}
    A, B, C = 88100001, 88100002, 88100003

    st = {"league2": {"leagueid": 53, "discipline": {
        "rule": tournaments.league_discipline_rule(53), "cards": {}, "cleared": []}}}
    for _ in range(2):
        tournaments.store_league_discipline(st, match, report([(A, [1, 0]), (B, [0, 1]), (C, [2, 0])]))
    cards = st["league2"]["discipline"]["cards"]
    assert cards[str(A)] == {"yellow": 2, "suspended": 0}
    assert cards[str(B)] == {"yellow": 0, "suspended": 1}
    assert cards[str(C)] == {"yellow": 0, "suspended": 1}
    tournaments.store_league_discipline(st, match, report([(A, [1, 0])]))
    assert cards[str(A)] == {"yellow": 0, "suspended": 1}
    # no automatic clearing in a league, even across many rounds
    for r in range(10):
        tournaments.advance_league_discipline(st, r)
    assert cards[str(A)]["yellow"] == 0 and all(cards[str(s)]["suspended"] == 1
                                                for s in (A, B, C))  # no clear_after, no served round
    st["league2"]["discipline"]["_suspended"] = [str(A), str(B), str(C)]
    tournaments.advance_league_discipline(st, 10)
    assert all(cards[str(s)]["suspended"] == 0 for s in (A, B, C))
    assert st["league2"]["discipline"]["cleared"] == []

    # CSL: 4 yellows needed
    csl = {"league2": {"leagueid": 2012, "discipline": {
        "rule": tournaments.league_discipline_rule(2012), "cards": {}, "cleared": []}}}
    for _ in range(3):
        tournaments.store_league_discipline(csl, match, report([(A, [1, 0])]))
    assert csl["league2"]["discipline"]["cards"][str(A)] == {"yellow": 3, "suspended": 0}
    tournaments.store_league_discipline(csl, match, report([(A, [1, 0])]))
    assert csl["league2"]["discipline"]["cards"][str(A)] == {"yellow": 0, "suspended": 1}

    # Suspended card is removed from a copy of a stored club, and no clear_after wipes it
    raw = {"players": [{"_id": "i1", "spid": A}, {"_id": "i2", "spid": B},
                       {"_id": "i3", "spid": C}, {"_id": "i4", "spid": 88100004}],
           "squad": {"positions": [{"id": "i1", "spid": A, "pos": 0},
                                   {"id": "i2", "spid": B, "pos": 1},
                                   {"id": "i3", "spid": C, "pos": 2}]}}
    saved = copy.deepcopy(raw)
    ban = {"league2": {"leagueid": 53, "discipline": {
        "rule": tournaments.league_discipline_rule(53),
        "cards": {"88100001": {"yellow": 1, "suspended": 1}}, "cleared": []}}}
    assert tournaments.apply_league_discipline(raw, ban) == 1
    assert ban["league2"]["discipline"]["_suspended"] == [str(A)]
    assert [p["_id"] for p in raw["players"]] == ["i2", "i3", "i4"]
    assert [s["id"] for s in raw["squad"]["positions"]] == ["i2", "i3"]
    assert saved["players"][0]["spid"] == A  # original untouched
    tournaments.advance_league_discipline(ban, 0)
    assert ban["league2"]["discipline"]["cards"][str(A)]["suspended"] == 0
    assert ban["league2"]["discipline"]["cards"][str(A)]["yellow"] == 1  # no clearing


def check_lineup():
    entry = tournaments.tournament_config()[0]
    mine = tournaments.tournament_teamids(entry)[0]
    fresh = tournaments.tournament_squad(entry, mine)
    assert fresh and len(fresh["players"]) >= 11, "no squad for the first pot team"

    squad = copy.deepcopy(fresh["squad"])
    squad["formation"] = 63
    squad["positions"][1]["pos"], squad["positions"][2]["pos"] = \
        squad["positions"][2]["pos"], squad["positions"][1]["pos"]
    kept = tournaments.stored_lineup(squad)
    assert kept["formation"] == 63 and kept["kickers"] == [str(k) for k in squad["kickers"]][:hc.KICKERS]
    assert {p["spid"] for p in kept["positions"]} == {str(p["spid"]) for p in squad["positions"]}
    assert all("id" not in p for p in kept["positions"])  # by spid, not by card instance id

    team = copy.deepcopy(fresh)
    assert tournaments.apply_cup_lineup(team, kept) is True
    assert team["squad"]["formation"] == 63
    assert sum(1 for p in team["squad"]["positions"] if p["pos"] < hc.POS_SUB) == 11

    # one unknown card must not field a 10-man side: the whole lineup is refused
    short = copy.deepcopy(kept)
    short["positions"][0]["spid"] = "999999999"
    team = copy.deepcopy(fresh)
    assert tournaments.apply_cup_lineup(team, short) is False
    assert team["squad"]["formation"] == fresh["squad"]["formation"]
    assert tournaments.apply_cup_lineup(team, None) is False

    # the pre-match PUT rebuilds my side from the cup's squad -- at the event's grade
    cup = tournaments.new_tournament_cup(
        {"coaches": [{"slot": 0, "_id": hc.coach_id(0), "teamid": 241, "record": {}}],
         "defaultcoachid": hc.coach_id(0), "teams": {}}, entry, 0, mine, seed=5)
    req = {"squad": {"positions": [{"id": p["spid"], "pos": p["pos"]} for p in kept["positions"]],
                     "formation": kept["formation"]},
           "captain": kept["captain"], "kickers": kept["kickers"]}
    side = tournaments.cup_lineup_side(cup, req)
    assert side is not None
    grade, level = tournaments.tournament_cpu_boost(entry, 0)
    assert {p["grade"] for p in side["players"]} == {grade} and \
        {p["levelinfo"]["level"] for p in side["players"]} == {max(1, level)}, \
        "my cards dropped to the event's boost on the pre-match PUT (2026-11-26)"
    assert side["squad"]["formation"] == 63
    assert (cup["lineup"] or {}).get("formation") == 63, "the cup did not keep the XI"
    assert tournaments.cup_lineup_side(cup, {"squad": {"positions": []}}) is None


# --------------------------------------------------------------------------- #
# 4b. club cups: a Champions League is the same engine with scope "club"
# --------------------------------------------------------------------------- #

def club_cup_entry():
    """The shipped scope-"club" cup, or None when the config does not have one."""
    return next((e for e in tournaments.tournament_config() if e.get("scope") == "club"), None)


def my_score(cup, goals=5):
    """A score line oriented the way the engine and ep_match_end write it: (home, away) of the
    fixture, not (mine, theirs)."""
    g, leg = hc.cup_my_pair(cup)
    if leg is None:
        return (0, 0)
    return (goals, 0) if g["teams"][leg["homeidx"]]["teamid"] == cup["nation"] else (0, goals)


def check_club_cup():
    entry = club_cup_entry()
    if entry is None:
        return
    fmt = entry["format"]
    names = fmt["group_names"]
    # its pots are clubs: tournament_teamids() (entry=None) must not feed them to the national-team
    # wheel, which is how Real Madrid ended up selectable under 国家代表 > 国家队
    pids = {int(t[0]) for pot in entry["pots"] for t in pot.get("teams") or ()}
    leaked = pids & set(tournaments.tournament_teamids())
    assert not leaked, sorted(leaked)
    assert tournaments.tournament_size(entry) == len(names) * len(entry["pots"]), \
        "a `random` pot is a full pot on the tile"
    assert tournaments.tournament_meta(entry, "pve")["teamcount_desc"] == \
        len(names) * len(entry["pots"])

    # a club squad is its teamid's cards, filed under its REAL league: gen_teams.team flags a
    # national side (league 78) when it is asked to, which is what scope "nation" does
    club = tournaments.tournament_roster(241, entry)
    assert club["summary"]["league"]["id"] != gen_teams.NATIONAL_LEAGUE, club["summary"]["league"]
    assert len(club["team"]["players"]) >= 11

    # ...and it lines up in the club's own shape, not the generated 4-4-2: the client's formation
    # table keys a club two below the squad id (hc.FORMATION_TEAMID_SHIFT), Barcelona 4-3-3(2)
    form = tournaments.club_formation(241)
    squad = club["team"]["squad"]
    if tournaments.lineup_entry(entry, 241) is None:  # a configured XI would set its own shape
        assert form["formationname"] == "4-3-3(2)", form
        assert squad["formation"] == form["formationid"], (squad["formation"], form["formationid"])
        assert club["team"]["formations"][0]["formationname"] == form["formationname"]
        assert [p["pos"] for p in squad["positions"]] == form["positions"]
        assert tournaments.formation_lines(form) == {"GK": 1, "DF": 4, "MF": 3, "FW": 3}, \
            tournaments.formation_lines(form)
    # a club EA gave no shape keeps the 4-4-2(1) of the generated XI (no such team id at all)
    assert tournaments.club_formation(0)["formationname"] == "4-4-2(1)"

    # a configured club (config/squads.json teams."243"): the generator picks by slot rating, which
    # put Ronaldo -- a ST card, rating 77 at CF -- ahead of Benzema (CF, 72 + 4 = 76) and benched
    # him; the file pins the real 11 instead
    if tournaments.lineup_entry(entry, 243) is not None:
        rm = tournaments.tournament_roster(243, entry)["team"]
        sq = rm["squad"]
        xi = [p for p in sq["positions"] if p["pos"] != hc.POS_SUB]
        assert [p["pos"] for p in xi] == tournaments.club_formation(243)["positions"], xi
        assert sq["formation"] == tournaments.club_formation(243)["formationid"], sq["formation"]
        assert rm["formations"][0]["formationname"] == "4-3-3(5)", rm["formations"][0]
        with closing(hc._db()) as c:
            pids = [c.execute("SELECT playerid FROM players WHERE spid = ?", (int(p["spid"]),)).fetchone()[0]
                    for p in xi]
        assert pids[8] == 165153, "CF is Benzema (165153), not %r" % (pids[8],)
        assert pids[10] == 20801, "LW is Ronaldo (20801), not %r" % (pids[10],)
        assert str(sq["captain"]) in {str(p["spid"]) for p in xi}, "captain is not a starter"
        assert len(rm["players"]) == int(entry.get("squad_size") or 23), len(rm["players"])

    seeds = [int(t[0]) for p in entry["pots"][:-1] for t in p["teams"]]
    mine = 241
    assert mine in seeds, "the check expects a seeded club for 'my' side"
    st = {"coaches": [{"slot": 0, "_id": hc.coach_id(0), "teamid": mine, "record": {}}],
          "defaultcoachid": hc.coach_id(0), "teams": {}}
    cup = tournaments.new_tournament_cup(st, entry, 2, mine, seed=3)
    assert cup["scope"] == "club" and tournaments.is_club_cup(cup)
    groups = cup["phases"][0]["groups"]
    assert len(groups) == len(names) and all(len(g["teams"]) == 4 for g in groups)
    my_group = next(g for g in groups if any(t["teamid"] == mine for t in g["teams"]))
    assert my_group["teams"][0]["teamid"] == mine, "a seeded club keeps pot 1"
    # double round-robin: 4 teams -> 6 matchdays, every pair twice with the sides swapped
    assert len(my_group["rounds"]) == int(fmt["group_rounds"]) == 6
    met = {}
    for rnd in my_group["rounds"]:
        for pair in rnd["pairs"]:
            leg = pair["legs"][0]
            met.setdefault(frozenset((leg["homeidx"], leg["awayidx"])), []).append(
                (leg["homeidx"], leg["awayidx"]))
    assert len(met) == 6, met  # 4 teams: 6 different pairings
    assert all(len(v) == 2 and v[0] == v[1][::-1] for v in met.values()), met

    # a club outside the seeds (did not qualify) takes a last-pot place
    outsider = next(t for t in (69, 1824, 325) if t not in seeds)
    drawn = tournaments.tournament_draw(entry, outsider, seed=5)
    last = len(entry["pots"]) - 1
    assert next(g for g in drawn if any(t[0] == outsider for t in g))[last][0] == outsider
    # ...and the random pot is drawn fresh every time: two cups never field the same 32
    a = {t[0] for g in tournaments.tournament_draw(entry, mine, seed=1) for t in g}
    b = {t[0] for g in tournaments.tournament_draw(entry, mine, seed=2) for t in g}
    assert len(a) == len(b) == len(names) * len(entry["pots"]) == 32
    assert a != b, "the last pot is picked at random, not fixed"

    # the bracket: two legs a round, the final one leg
    n = 0
    while not cup.get("finished") and n < 60:
        tournaments.tournament_play_round(st, cup, my_score(cup))
        n += 1
    assert cup["finished"] and n == 13, n  # 6 group + R16/QF/SF 2 legs each + 1 final
    assert cup["coaches"][0]["state"] in ("won", "eliminated"), cup["coaches"]
    ko = cup["phases"][1]["groups"][0]
    shape = [(len(r["pairs"]), len(r["pairs"][0]["legs"])) for r in ko["rounds"]]
    assert shape == [(8, 2), (4, 2), (2, 2), (1, 1)], shape
    # every pair of a two-legged round has its return with home and away swapped
    for rnd in ko["rounds"][:-1]:
        for pair in rnd["pairs"]:
            assert pair["legs"][0]["homeidx"] == pair["legs"][1]["awayidx"]
            assert pair["legs"][0]["awayidx"] == pair["legs"][1]["homeidx"]
    # the aggregate decides: same score both legs is a win, not a coin toss
    assert tournaments.tie_result({"legs": [{"homeidx": 1, "awayidx": 2, "score": {"home": 2, "away": 0}},
                                            {"homeidx": 2, "awayidx": 1, "score": {"home": 1, "away": 0}}]}) \
        == (1, 2)
    # level on aggregate: the return leg's shootout (the player's own, when he played it)
    level = {"legs": [{"homeidx": 1, "awayidx": 2, "score": {"home": 1, "away": 0}},
                      {"homeidx": 2, "awayidx": 1, "score": {"home": 2, "away": 1}}]}
    assert tournaments.tie_result(level) is None  # nobody won it yet: penalties are owed
    level["legs"][1]["shootout"] = {"home": 4, "away": 5}  # away side of leg 1 = team 1
    assert tournaments.tie_result(level) == (1, 2)
    # away goals, when the card asks for the old rule
    away = {"legs": [{"homeidx": 1, "awayidx": 2, "score": {"home": 1, "away": 1}},
                     {"homeidx": 2, "awayidx": 1, "score": {"home": 0, "away": 0}}]}
    assert tournaments.tie_result(away) is None  # 1-1 / 0-0: to penalties without the rule
    assert tournaments.tie_result(away, away_goals=True) == (2, 1)  # team 2 scored away


def check_club_endpoints(tmp):
    """My side of a club cup is MY club (my cards, my grades), only the opponent is generated."""
    entry = club_cup_entry()
    if entry is None:
        return
    new_state_with_coach(tmp)
    st = hc._state()
    mine = hc.my_teamid(st)
    assert mine in [int(t[0]) for p in entry["pots"][:-1] for t in p["teams"]]
    listed = [m["metaid"] for m in call("/cup/list")]
    assert entry["metaid"] in listed
    tile = next(m for m in call("/cup/list") if m["metaid"] == entry["metaid"])
    assert tile["teamselect"] == "user", "no picker: I coach my own club"
    assert tile["teamcount_desc"] == 32

    reply = call("/cup/new", payload={"metaid": entry["metaid"], "difficulty": 2, "teamid": mine})
    assert reply["result"], reply
    cupid = next(iter(hc._state()["cups"]))
    cup = hc._state()["cups"][cupid]
    assert cup["scope"] == "club" and cup["nation"] == mine

    match = call("/cup/%s/match" % cupid)["resources"][0]["body"]
    sides = {t["teamid"]: t for t in (v["team"] for v in match["side"].values())}
    own = hc._state()["teams"]["0"]
    assert {str(p["spid"]) for p in sides[mine]["players"]} == \
        {str(p["spid"]) for p in own["players"]}, "my side must be my own club, not a generated one"
    opp = next(t for tid, t in sides.items() if tid != mine)
    opp_grade, opp_level = tournaments.tournament_cpu_boost(entry, 2)
    assert {p["grade"] for p in opp["players"]} == {opp_grade}
    assert {p["levelinfo"]["level"] for p in opp["players"]} == {max(1, opp_level)}
    assert sum(1 for p in opp["squad"]["positions"] if p["pos"] < hc.POS_SUB) == 11

    # the pre-match XI of a club cup lands on my club (like any other match), not on the cup
    side_key = next(k for k, v in match["side"].items() if v["team"]["teamid"] == mine)
    squad = copy.deepcopy(match["side"][side_key]["team"]["squad"])
    squad["formation"] = 63
    saved = call("/match/%s/side/%s/squad" % (match["id"], side_key),
                 payload={"squad": squad, "captain": squad.get("captain"),
                          "kickers": squad.get("kickers")})
    assert saved["result"], saved
    # A club cup plays with my own club: the pre-match tweak lives on the match side only,
    # never on st["teams"] (Tim > Formasi owns that).
    assert saved["resources"][0]["body"]["side"][side_key]["team"]["squad"]["formation"] == 63
    assert not (cup.get("lineup") or {}), "a club cup must not keep a cup-side lineup"

    # group stage down, then the knock-out tie is served leg by leg. One state object, one save:
    # tournament_play_round mutates the cup it is handed, and hc._state() hands out a fresh copy.
    st = hc._state(); cup = st["cups"][cupid]
    while len(cup["phases"]) == 1:
        tournaments.tournament_play_round(st, cup, my_score(cup))
    hc._save(st)
    assert cup["current"] == {"phase": 1, "round": 0, "leg": 0}, cup["current"]
    leg0 = call("/cup/%s/match" % cupid)["resources"][0]["body"]
    assert leg0["gamesettings"].get("drawMode") == 2
    home0 = leg0["gamesettings"]["home"]
    st = hc._state(); st["cups"][cupid]["_mine"] = [5, 0] if home0 else [0, 5]; hc._save(st)
    assert call("/cup/%s/next" % cupid)["result"]
    cup = hc._state()["cups"][cupid]
    assert cup["current"]["leg"] == 1, "the return leg is next, not the next round"
    leg1 = call("/cup/%s/match" % cupid)["resources"][0]["body"]
    assert leg1["gamesettings"]["home"] != home0, "the return leg swaps home and away"
    home1 = leg1["gamesettings"]["home"]
    st = hc._state(); st["cups"][cupid]["_mine"] = [5, 0] if home1 else [0, 5]; hc._save(st)
    assert call("/cup/%s/next" % cupid)["result"]
    cur = hc._state()["cups"][cupid]["current"]
    assert (cur["round"], cur["leg"]) == (1, 0), cur


# --------------------------------------------------------------------------- #
# 5. configured squads: config/squads.json on top of the generated 4-4-2
# --------------------------------------------------------------------------- #

def _with_lineup_file(data, fn):
    """Run fn() with config/squads.json replaced by `data` (the real file is never touched)."""
    path = os.path.join(tempfile.mkdtemp(), "squads.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    old = tournaments.lineup_file, tournaments.lineup_override_file
    tournaments.lineup_file = lambda: path
    tournaments.lineup_override_file = lambda: ""  # isolate tests from gamedata/squads.json
    tournaments._LINEUP_CACHE.update(mtime=None, data={})
    try:
        return fn()
    finally:
        tournaments.lineup_file, tournaments.lineup_override_file = old
        tournaments._LINEUP_CACHE.update(mtime=None, data={})  # re-read the real file next time


def check_squads():
    """Every configured team comes out of the generator with the formation, XI, bench, reserves,
    numbers, captain and takers the file asks for -- and a team without an entry keeps its 4-4-2."""
    cfg = tournaments.lineup_config()
    assert cfg.get("_slots"), "config/squads.json lost its slot reference"
    # teams.<id> is the any-cup layer: clubs live there (Real Madrid), while 2014's sides stay in
    # cups.10002 so a World Cup lineup never leaks into another cup
    worlds = ((cfg.get("cups") or {}).get("10002") or {}).get("teams") or {}
    for layer in ("current", "allseason"):
        assert not (set((cfg.get("teams") or {}).get(layer) or {}) & set(worlds)), \
            f"teams.{layer} is the default layer; 2014's sides live in cups.10002"
    assert not cfg.get("players"), "players lives in each team's own block now, not at the top level"
    entry = tournaments.tournament_entry(10002)
    teams = ((cfg.get("cups") or {}).get("10002") or {}).get("teams") or {}
    assert len(teams) >= 20, "the 2014 cup should configure its participants, got %d" % len(teams)
    size = int(entry.get("squad_size") or 0)
    assert size == 23, "a 2014 side is a 23-man squad (config/tournaments.json), got %r" % size
    lines = entry.get("squad_lines") or {}
    assert lines.get("GK") == 1 and lines.get("DF") == 4 and lines.get("MF") >= 4 \
        and lines.get("FW") == 1, lines
    pinned = 0
    for tid, spec in teams.items():
        roster = spec.get("players") or {}
        assert roster, "%s: no per-team name -> playerid roster" % tid
        assert all(isinstance(pid, int) for pid in roster.values()), "%s: a roster value is not a playerid" % tid
        folded = {}
        for name in roster:
            key = tournaments._name_key(name)
            assert key not in folded, "%s: two names fold to the same key: %r / %r" % (
                tid, folded.get(key), name)
            folded[key] = name
        pinned += len(roster)
        names_in_file = list(spec["starters"]) + list(spec.get("subs") or ()) + list(spec.get("reserves") or ())
        assert len(spec["starters"]) == 11, "%s: starters must be 11, not %d" % (tid, len(spec["starters"]))
        assert len(spec.get("subs") or ()) == 7, "%s: subs must be 7, not %d" % (tid, len(spec.get("subs") or ()))
        if tid != "1413":  # China has no real 2014 list: the server tops its 18 up
            assert len(spec.get("reserves") or ()) == 5, "%s: reserves must be 5" % tid
            assert len(names_in_file) == 23, "%s: a squad list is 23 names, not %d" % (tid, len(names_in_file))
        assert sorted((spec.get("numbers") or {}).values()) == list(range(1, 24)) or tid == "1413", \
            "%s: shirt numbers are %s, not 1..23" % (tid, sorted((spec.get('numbers') or {}).values()))

        team = tournaments.tournament_roster(int(tid), entry)["team"]
        squad = team["squad"]
        form = tournaments._formation(spec["formation"])
        assert form, "%s: unknown formation %r" % (tid, spec["formation"])
        xi = [p for p in squad["positions"] if p["pos"] < hc.POS_SUB]
        bench = [p for p in squad["positions"] if p["pos"] == hc.POS_SUB]
        assert [p["pos"] for p in xi] == form["positions"], "%s: XI does not follow %s" % (tid, form["formationname"])
        assert len(bench) == 7, "%s: bench is %d, the client expects 7" % (tid, len(bench))
        assert squad["formation"] == form["formationid"], tid
        spids = [str(p["spid"]) for p in squad["positions"]]
        assert len(set(spids)) == len(spids), "%s: a card is in two slots" % tid
        assert set(spids) <= {str(p["spid"]) for p in team["players"]}, "%s: slot without a card" % tid
        xi_ids = {str(p["spid"]) for p in xi}
        assert str(squad["captain"]) in xi_ids, "%s: captain is not a starter" % tid
        assert all(not k or k in xi_ids for k in squad["kickers"]), "%s: a taker is not a starter" % tid
        for p in xi:  # participation + the slot's x/y, read by SquadScreenHandler / native
            assert len(p["starting"]) == 4 and 0 <= p["starting"][2] <= 1 and 0 <= p["starting"][3] <= 1, tid
        # the 23-man roster: the client treats everyone outside squad.positions as a reserve
        assert len(team["players"]) == size, "%s: roster is %d, the cup asks for %d" % (
            tid, len(team["players"]), size)
        with closing(hc._db()) as c:
            rows, pid_spids, poolnames, _ = tournaments._pool(c, team, entry, int(tid))
            by_spid = {str(p["spid"]): p for p in team["players"]}
            players = tournaments.lineup_players(spec)
            for ref, n in (spec.get("numbers") or {}).items():
                pid, _ = tournaments._playerid(ref, poolnames, players)
                if not pid:
                    continue  # a name with no card at all (Fred, Ozil, ...): the slot is filled
                # spid = season * 1e6 + playerid, and a configured player may sit on a card the pool
                # never offered (the season fallback in apply_lineup)
                cards = [s for s in by_spid if int(s) % 1000000 == pid]
                if not cards:
                    continue  # no card of him anywhere: the slot is filled from the pool
                assert by_spid[cards[0]]["jersey"] == n, "%s: %r wears %s, not %s" % (
                    tid, ref, by_spid[cards[0]]["jersey"], n)
            # shirt numbers: 23 distinct ones, exactly 1..23 (reserves included)
            worn = [by_spid[str(p["spid"])]["jersey"] for p in team["players"]]
            assert len(set(worn)) == 23, "%s: duplicate shirt numbers %s" % (tid, sorted(worn))
            assert sorted(set(worn)) == list(range(1, 24)), "%s: %s" % (tid, sorted(worn))
            # licensed only: an unauthorised card never joins a squad
            for s in [str(p["spid"]) for p in team["players"]]:
                r = c.execute("SELECT licensed FROM permid WHERE spid = ?", (int(s),)).fetchone()
                assert r and r[0] == 1, "%s: spid %s is not licensed" % (tid, s)
            # the shape of a server-filled 23: never four keepers, never a squad without lines
            lines_of = {}
            for s in [str(p["spid"]) for p in team["players"]]:
                pos = rows[s]["preferredposition1"]
                key = ("GK" if pos == 0 else "DF" if pos in gen_teams.LINES["DF"]
                       else "MF" if pos in gen_teams.LINES["MF"] else "FW")
                lines_of[key] = lines_of.get(key, 0) + 1
            assert lines_of.get("GK", 0) <= gen_teams.MAX_GK, "%s: %d keepers" % (tid, lines_of.get("GK", 0))
            for key in ("DF", "MF", "FW"):
                floor = int(lines.get(key, 0))
                assert lines_of.get(key, 0) >= min(floor, len(team["players"]) - 1), \
                    "%s: only %d %s (floor %d)" % (tid, lines_of.get(key, 0), key, floor)
    assert pinned > 450, "the rosters lost entries, got %d names" % pinned

    # a name the pool has no card for does not push the players behind it out of their slots
    germany = tournaments.tournament_roster(1337, entry)["team"]
    slot = {str(p["spid"]): p["pos"] for p in germany["squad"]["positions"]}
    gotze = next(p for p in germany["players"] if p.get("jerseyname") == "M. Gotze")
    assert slot[str(gotze["spid"])] == 25, "Ozil is missing from the DB; that moved Gotze off the striker slot"

    # the season fallback: Valdivia has no 14W card, so he comes back on his newest licensed one
    chile = tournaments.tournament_roster(111459, entry)["team"]
    valdivia = next(p for p in chile["players"] if p.get("jerseyname") == "Valdivia")
    assert valdivia["spid"] // 1000000 != 77, "the 14W pool offered him after all"
    assert valdivia["jersey"] == 10, valdivia
    assert str(valdivia["spid"]) in [str(p["spid"]) for p in chile["squad"]["positions"]
                                     if p["pos"] < hc.POS_SUB], "the fallback card did not reach the XI"

    # a number at or above a million is a full spid: the exact card is tried first, then the
    # playerid is pulled out and found through the season chain (the prefix is not a forced season)
    with closing(hc._db()) as c:
        chain = tournaments._default_seasons(entry, 1370)
        assert tournaments._licensed_spid(c, 77009676)["spid"] == 77009676  # exact hit, licensed
        pid, season = tournaments._playerid("52009676", {}, {})  # 52 = a season that does not exist
        assert pid == 9676 and season is None, (pid, season)
        # The 10002 season chain is [79, 88] now: 79W is preferred over the older 14W card,
        # and neither is season 52 (which does not exist in the DB).
        assert tournaments._fallback_card(c, pid, chain)["spid"] == 79009676
        pid, _ = tournaments._playerid(20231942, {}, {})  # an unlicensed 20-season spid
        assert pid == 231942
        assert tournaments._licensed_spid(c, 20231942) is None  # unlicensed: the exact spid is refused
        got = tournaments._fallback_card(c, pid, chain)
        assert got["spid"] // 1000000 == 88, "the unlicensed card leaked through"  # only his 88 is licensed
        assert tournaments._playerid(65662, {}, {}) == (65662, None)  # a plain playerid stays put
        # China: playerids resolve against its own card source (season 81), not the cup's 77
        assert tournaments._default_seasons(entry, 1413) == [81, 88]
        wang = next(iter(tournaments.lineup_entry(entry, 1413)["players"].values()))
        assert tournaments._fallback_card(c, wang, [81, 88])["spid"] // 1000000 == 81

    # a team with no entry keeps its client formations.json shape (4-4-2 when absent),
    # with XI + 7 role-shaped subs and a legal 23
    plain = tournaments.tournament_roster(1322, entry)["team"]  # Austria: not in the config
    form = hc.club_formation(1322)
    assert plain["squad"]["formation"] == (form["formationid"] if form else 1)
    assert sum(p["pos"] < hc.POS_SUB for p in plain["squad"]["positions"]) == 11
    assert sum(p["pos"] == hc.POS_SUB for p in plain["squad"]["positions"]) == 7
    assert len(plain["players"]) == int(entry["squad_size"]), "the generated roster is not 23"
    with closing(hc._db()) as c:
        got = {"GK": 0, "DF": 0, "MF": 0, "FW": 0}
        for p in plain["players"]:
            pos = c.execute("SELECT preferredposition1 FROM players WHERE spid = ?",
                            (int(p["spid"]),)).fetchone()[0]
            got["GK" if pos == 0 else "DF" if pos in gen_teams.LINES["DF"]
                else "MF" if pos in gen_teams.LINES["MF"] else "FW"] += 1
    assert got["GK"] <= gen_teams.MAX_GK, "compose left %d keepers in a 23-man roster" % got["GK"]
    assert got["DF"] >= 4 and got["MF"] >= 4 and got["FW"] >= 1, got

    # China sits in the cup (it only ever plays this tournament) on the 4-2-3-1(2) the side used
    china = teams["1413"]
    assert china["formation"] == "4-2-3-1(2)", china["formation"]
    assert tournaments._formation(china["formation"])["formationid"] == 47

    # the three layers: defaults <- teams <- cups.<metaid>.teams, one field at a time
    def layers():
        mine = tournaments.tournament_roster(1370, entry)["team"]
        with closing(hc._db()) as c:
            rows, pid_spids, names, _ = tournaments._pool(c, mine, entry, 1370)
        return mine, (tournaments._playerid("Neymar Jr", names)[0] or 0)

    def neymar_spid(mine):
        return str(next(p["spid"] for p in mine["players"] if p.get("jerseyname") == "Neymar Jr"))

    def merged():
        return _with_lineup_file({
            "defaults": {"formation": "4-3-3(1)",
                         "starters": ["Julio Cesar", "Dani Alves", "T.Silva", "David Luiz", "Marcelo",
                                      "L. Gustavo", "Paulinho", "Oscar", "Hulk", "Neymar Jr", "Bernard"],
                         "captain": "Oscar", "numbers": {"Neymar Jr": 22}},
            "teams": {"1370": {"captain": "Hulk"}},
            "cups": {"10002": {"teams": {"1370": {"captain": "Neymar Jr"}}}}}, layers)

    mine, _ = merged()
    assert mine["squad"]["formation"] == 19, "cups.<metaid> did not override defaults.formation"
    assert str(mine["squad"]["captain"]) == neymar_spid(mine), "cups.<metaid>.captain lost to teams.captain"
    worn = next(p for p in mine["players"] if str(p["spid"]) == neymar_spid(mine))["jersey"]
    assert worn == 22, "defaults.numbers lost, got %s" % worn

    # no cups entry: teams.<id> wins over defaults
    mine, _ = _with_lineup_file({
        "defaults": {"captain": "Oscar"}, "teams": {"1370": {"captain": "Hulk"}}}, layers)
    hulk = next(p for p in mine["players"] if p.get("jerseyname") == "Hulk")
    assert str(mine["squad"]["captain"]) == str(hulk["spid"]), "teams.<id> lost to defaults"

    # the club layer (teams.<id>: Real Madrid) hands its cards out as ints, like gen_teams and the
    # canned responses files. apply_lineup keyed everything by text instead, so the quick-creation
    # cut in hc.ep_new_team (int spids from the client) dropped the whole squad.positions and the
    # client threw AS3 #1010 in PlayerListUtil.createPlayerList (new account -> Real Madrid,
    # 2026-12-03). A cut to 18 of the 23 must still leave an XI.
    club = hc.roster(243)["team"]
    assert club["squad"]["positions"], "Real Madrid's configured squad has no XI"
    assert all(isinstance(p["spid"], int) for p in club["squad"]["positions"]), \
        "squad.positions must key a card by int spid"
    assert all(isinstance(p["spid"], int) for p in club["players"]), \
        "players must key a card by int spid"
    fast = {str(p["spid"]) for p in club["players"][:18]}
    assert [p for p in club["squad"]["positions"] if str(p["spid"]) in fast], \
        "the quick-creation cut kept no XI slot"


def check_squads_layers():
    """teams.current / teams.allseason split by the event's card sources, cups override both,
    and the older bare `teams.<id>` format still works as current."""
    slots = tournaments.lineup_config().get("_slots") or {}
    event_all = tournaments.tournament_entry(91001)
    event_cur = tournaments.tournament_entry(10002)
    assert event_all and any(s.get("allseason") for s in event_all.get("card_sources") or [])
    assert event_cur and not any(s.get("allseason") for s in event_cur.get("card_sources") or [])
    cfg = {"_slots": slots, "defaults": {},
           "teams": {"current": {"1337": {"formation": "4-4-2(1)"}},
                     "allseason": {"1337": {"formation": "4-3-3(1)"}}},
           "cups": {"91001": {"teams": {"1337": {"captain": "Neuer"}}}}}
    def probe(data):
        return _with_lineup_file(data, lambda: (
            tournaments.lineup_entry(event_all, 1337),
            tournaments.lineup_entry(event_cur, 1337),
            tournaments.lineup_entry(None, 243)))
    a, b, _ = probe(cfg)
    assert a["formation"] == "4-3-3(1)" and a["captain"] == "Neuer", a
    assert b["formation"] == "4-4-2(1)" and "captain" not in b, b
    legacy = {"_slots": slots, "defaults": {}, "teams": {"1337": {"formation": "5-3-2"}}, "cups": {}}
    a2, b2, _ = probe(legacy)
    assert a2["formation"] == "5-3-2" and b2["formation"] == "5-3-2"


def check_squads_delta():
    """gamedata/squads.json is a minimal delta over config/squads.json: no _readme/_slots,
    team entries replace wholesale, and null deletes a base entry."""
    base = {"_readme": ["keep me"], "_slots": {"4-4-2(1)": ["GK"]},
            "defaults": {"name": "base"},
            "teams": {"current": {"243": {"name": "Madrid", "formation": "4-4-2(1)"},
                                  "241": {"name": "Barca"}},
                      "allseason": {}},
            "cups": {"10002": {"teams": {"1370": {"name": "Brazil"}}}}}
    delta = {"teams": {"current": {"243": {"name": "Madrid edited"},
                                   "241": None}},
             "cups": {"10002": {"teams": {"1370": {"name": "Brazil edited", "formation": "4-3-3(1)"}}}}}
    merged = tournaments.merge_squads_delta(base, delta)
    assert merged["_readme"] == ["keep me"] and merged["_slots"] == base["_slots"], merged
    assert merged["defaults"] == {"name": "base"}
    assert merged["teams"]["current"] == {"243": {"name": "Madrid edited"}}, merged["teams"]
    assert "241" not in merged["teams"]["current"]
    assert merged["cups"]["10002"]["teams"]["1370"] == delta["cups"]["10002"]["teams"]["1370"]
    assert "formation" not in merged["teams"]["current"]["243"]  # replace, not field merge


# --------------------------------------------------------------------------- #
# 6. endpoints: the exact calls the cup screens make
# --------------------------------------------------------------------------- #

def new_state_with_coach(tmp):
    """A created manager (the client's own creation flow), on a temporary state.json."""
    hc.STATE = os.path.join(tmp, "state.json")
    hc._save({"coaches": [], "defaultcoachid": "", "teams": {}})
    spids = [p["spid"] for p in hc.roster(241)["team"]["players"]]
    assert call("/coach/0/new/step/3", payload={"id": 241, "spids": spids})["result"]
    assert call("/coach/0", payload={"id": 241, "coachName": "Tester"})["result"]
    assert call("/coach/0/default")["result"]
    st = hc._state()
    assert hc.my_teamid(st) == 241 and st["teams"].get("0")
    return st


def check_endpoints(tmp):
    new_state_with_coach(tmp)
    entry = tournaments.tournament_config()[0]
    mine = tournaments.tournament_teamids(entry)[0]
    grade, level = tournaments.tournament_cpu_boost(entry, 2)  # the difficulty POST /cup/new sends

    # /cup/list: the native WC list holds only the national-team tournaments (a scope-"club" cup
    # is reached through the ordinary cup flow); the front screen also gets CUPS
    assert [m["metaid"] for m in call("/cup/list", "type=wcpve")] == \
        [e["metaid"] for e in tournaments.tournament_config() if not tournaments.is_club_cup(e)]
    listed = call("/cup/list")
    # ep_cup_list() sorts every tile by descending quality, so CUPS are not a prefix any more.
    assert {m["metaid"] for m in hc.CUPS} <= {m["metaid"] for m in listed}
    qualities = [int(m.get("quality") or 0) for m in listed]
    assert qualities == sorted(qualities, reverse=True)
    assert entry["metaid"] in [m["metaid"] for m in listed]

    # /cup/new: a resources entry per cup AND /coach/me; both keys on every entry (#1010 in
    # CupProxy.onCupCreateReceived, which reads .resource to skip /cup)
    reply = call("/cup/new", payload={"metaid": entry["metaid"], "difficulty": 2, "teamid": mine})
    assert reply["result"]
    assert all("resource" in r and "uri" in r for r in reply["resources"]), reply["resources"]
    assert [r["resource"] for r in reply["resources"]][-1] == "/coach/me"
    st = hc._state()
    assert len(st["cups"]) == 1
    cupid = next(iter(st["cups"]))
    assert st["cups"][cupid]["nation"] == mine and st["cups"][cupid]["coaches"][0]["state"] == "playing"
    assert st["coaches"][0]["record"]["cup"]["totalchallenges"] == 1

    # a second /cup/new resumes instead of starting an empty second cup (the picker sent it again)
    again = call("/cup/new", payload={"metaid": entry["metaid"], "teamid": mine})
    assert again["resources"][0]["body"]["_id"] == cupid and len(hc._state()["cups"]) == 1
    assert again["resources"][0]["body"]["teamselect"] == entry["teamselect"]

    # the cup itself (/cup/<id>): trophy and skin come from the meta, the cup from the state
    cup_body = call("/cup/%s" % cupid)
    assert cup_body["_id"] == cupid and cup_body["trophy"] == entry["trophy"] and cup_body["skin"]

    # /cup/<id>/match: both sides from the cup's card sources, both at the difficulty's boost
    match = call("/cup/%s/match" % cupid)["resources"][0]["body"]
    assert match["type"] == "Cup_PvE", match["type"]  # not WorldCup_PvE: that flow throws #1009
    assert match["gamesettings"].get("drawMode") == 0  # group stage: a draw stands
    sides = {k: v["team"] for k, v in match["side"].items()}
    assert {s["teamid"] for s in sides.values()} and mine in {s["teamid"] for s in sides.values()}
    for t in sides.values():
        assert {p["grade"] for p in t["players"]} == {grade}, (t["teamid"], t["players"][:1])
        assert {p["levelinfo"]["level"] for p in t["players"]} == {max(1, level)}
        assert sum(1 for p in t["squad"]["positions"] if p["pos"] < hc.POS_SUB) == 11

    # the pre-match squad screen: a new formation lands on the cup, not on my club, and the next
    # round starts from it -- at +N
    side_key = next(k for k, v in match["side"].items() if v["team"]["teamid"] == mine)
    squad = copy.deepcopy(match["side"][side_key]["team"]["squad"])
    squad["formation"] = 63
    saved = call("/match/%s/side/%s/squad" % (match["id"], side_key),
                 payload={"squad": squad, "captain": squad.get("captain"),
                          "kickers": squad.get("kickers")})
    assert saved["result"], saved
    back = saved["resources"][0]["body"]["side"][side_key]["team"]
    assert back["squad"]["formation"] == 63 and {p["grade"] for p in back["players"]} == {grade}
    assert {p["levelinfo"]["level"] for p in back["players"]} == {max(1, level)}, \
        "the pre-match PUT dropped the difficulty's EXP level"
    # _mine is what ep_match_end leaves for /next (my result of the match just played); forcing
    # 5-0 keeps the rest of this check independent of the simulated scores
    st = hc._state()
    st["cups"][cupid]["_mine"] = [5, 0]
    hc._save(st)
    assert call("/cup/%s/next" % cupid)["result"]
    nxt = call("/cup/%s/match" % cupid)["resources"][0]["body"]
    my_side = next(v["team"] for v in nxt["side"].values() if v["team"]["teamid"] == mine)
    assert my_side["squad"]["formation"] == 63, "the next round lost the formation"
    assert {p["grade"] for p in my_side["players"]} == {grade}
    assert {p["levelinfo"]["level"] for p in my_side["players"]} == {max(1, level)}

    # through the remaining group rounds, then a knock-out tie plays extra time (drawMode 2).
    # Stop as soon as the bracket exists: letting the engine simulate my R16 could knock me out,
    # and then there is no fixture left to ask for.
    st = hc._state()
    cup = st["cups"][cupid]
    while len(cup["phases"]) == 1:
        tournaments.tournament_play_round(st, cup, (5, 0))  # win every group match: I go through
    hc._save(st)
    assert cup["current"]["phase"] == 1 and cup["current"]["round"] == 0, cup["current"]
    ko = call("/cup/%s/match" % cupid)["resources"][0]["body"]
    assert ko["gamesettings"].get("drawMode") == 2, "a knock-out tie must play extra time"
    assert next(t for t in ko["side"].values() if t["team"]["teamid"] == mine)

    # /cup/record: CupProxy takes only resources entries whose resource is /cup/record
    rec = call("/cup/record")
    assert rec["resources"][0]["resource"] == "/cup/record"
    assert rec["resources"][0]["body"]["_id"] == hc._state()["coaches"][0]["_id"]

    # /cup/<id>/leave: giving up pays nothing and drops the cup; /coach/me comes back with it
    left = call("/cup/%s/leave" % cupid)
    assert left["result"] and left["rewards"] == []  # still playing: no prize
    assert cupid not in hc._state()["cups"]
    assert any(r["resource"] == "/coach/me" for r in left["resources"])
    assert hc._state()["coaches"][0]["record"]["cup"]["abandonments"] == 1


# --------------------------------------------------------------------------- #
# 7. the module boundary itself
# --------------------------------------------------------------------------- #

def check_modules():
    """Every host name a module reaches for must exist, and no module may write to the proxy."""
    used, writes = {}, []
    for name in sorted(os.listdir(os.path.join(HERE, "modules"))):
        if not name.endswith(".py"):
            continue
        with open(os.path.join(HERE, "modules", name), encoding="utf-8") as f:
            src = f.read()
        used[name] = sorted(set(re.findall(r"\bhc\.([A-Za-z_]\w*)", src)))
        writes += ["%s: %s" % (name, m) for m in
                   re.findall(r"^\s*hc\.([A-Za-z_]\w*)\s*=[^=]", src, re.M)]
    assert writes == [], "a write to the lazy proxy is silently lost: %s" % writes
    missing = [(mod, n) for mod, names in used.items() for n in names if not hasattr(hc, n)]
    assert missing == [], "modules reach for names http_config does not define: %s" % missing
    assert used["localization.py"] == [], "localization is the leaf: it must not need the host"
    # and the four modules are importable and answer their own entry points
    assert callable(cup_api.ep_cup_list) and callable(cup_api.ep_cup_new)
    assert callable(team_picker.ep_sortnation) and callable(team_picker.ep_authentic_team)
    assert localization.tr("no.such.key") is None and localization.tr("no.such.key", "d") == "d"


def check_import_order():
    """Either import order works: the modules resolve http_config on first use, not on import."""
    for cmd in ("import modules.team_picker, modules.cup_api, modules.tournaments, modules.localization",
                "import http_config; import modules.cup_api, modules.tournaments",
                "import modules.tournaments as t; t.tournament_config()"):
        r = subprocess.run([sys.executable, "-c", cmd], cwd=HERE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert r.returncode == 0, "%s\n%s" % (cmd, r.stdout.decode("utf-8", "replace"))


# --------------------------------------------------------------------------- #

def run(name, fn, *args):
    started = time.time()
    fn(*args)
    print("  PASS  %-24s %5.1fs" % (name, time.time() - started))


def main():
    print("test_tournament: %s" % HERE)
    run("modules", check_modules)
    run("import order", check_import_order)
    run("config", check_config)
    run("shipped config", check_shipped_config)
    run("draw", check_draw)
    run("qualifiers", check_qualifiers)
    run("group rounds", check_group_rounds)
    run("engine", check_engine)
    run("club cup", check_club_cup)
    run("lineup", check_lineup)
    run("captain & kickers", check_set_pieces)
    run("jerseys", check_jerseys)
    run("strong foot", check_strong_foot)
    run("discipline", check_discipline)
    run("league discipline", check_league_discipline)
    run("squads", check_squads)
    run("squads layers", check_squads_layers)
    run("squads delta", check_squads_delta)
    tmp = tempfile.mkdtemp()
    run("endpoints", check_endpoints, tmp)
    run("club endpoints", check_club_endpoints, tempfile.mkdtemp())
    print("ALL PASS")


if __name__ == "__main__":
    main()
