"""The /cup/* endpoints: the surface every cup screen goes through.

Both kinds of cup are served here, and which engine plays a round is decided in this module:

    club cups    the 16-club draw that stays in http_config.py (new_cup, cup_play_round,
                 cup_refresh_stats -- upstream code, kept where upstream wrote it)
    tournaments  the World Cup / Euro, cup type "wcpve", engine in modules/tournaments.py

The cup instance is the same shape either way, so the client draws both with CupFrontScreen /
CupMainScreen and the same CupProxy calls. What this layer adds on top of the upstream handlers is
the seam between them: /cup/new resumes a running cup instead of starting an empty one, leaving and
creating push /coach/me back so CupProxy.cupPlayList stays in sync, a forfeit counts 0-3, and every
reply carries the cup as a `resources` entry (see docs/世界杯.md).
"""
import copy
import json
import time

from modules import hc  # http_config, resolved lazily (see modules/__init__.py)
from modules.tournaments import (apply_cup_discipline, apply_cup_lineup, cup_or_tournament_meta,
                                 discipline_suspended, is_club_cup, lineup_tactic,
                                 new_tournament_cup, tournament_config, tournament_cpu_boost,
                                 tournament_entry, tournament_meta, tournament_play_round,
                                 tournament_squad)


def cup_list_sort_key(meta):
    """Star rating descending, keeping the original order among equal ratings (Python's sort is
    stable). CupFrontScreen/CupProxy tie-break on startat/endat, which all metas share, so the
    order the server sends is the order the tiles are drawn in."""
    return -(int(meta.get("quality") or 0))


def ep_cup_list(query, body):
    if "type=wcpve" in query:  # the native WCProxy list: only a client in WC mode asks for it
        # ...and it is a national-team list, so a scope-"club" cup (a Champions League) stays out
        # of it: it is reached through the ordinary cup flow like the other club cups.
        metas = [tournament_meta(e) for e in tournament_config() if not is_club_cup(e)]
    else:
        metas = hc.CUPS + [tournament_meta(e, "pve")
                           for e in tournament_config() if e.get("listed", True)]
    return hc._json(sorted(metas, key=cup_list_sort_key))


def _cup_records(row):
    """The per-AI-level `records` array of a recordsbymetaid row (one entry per level).

    CupProxy.getCupRecodeCount() sums `wins` / `challenges` over it, and
    CupCreationDifficultySelectionScene.setSelectedDifficultyButton() (configUI when the cup
    creation screen opens) reads `records.length` / `records[i].wins`. Rows saved before
    `records` existed only had the summary `wins: [0..0]`; on a first win `firstwinat` was
    written without `records`, so opening that meta's tile again threw TypeError #1010 at
    `undefined.length`. Seed a missing `records` from the legacy per-level `wins` array."""
    recs = row.get("records")
    legacy = not isinstance(recs, list)
    out = []
    wins = row.get("wins") or []
    for i in range(hc.CUP_LEVELS):
        old = recs[i] if (not legacy and i < len(recs)) else None
        rec = dict(old) if isinstance(old, dict) else {}
        rec.setdefault("wins", 0)
        rec.setdefault("challenges", 0)
        if legacy and i < len(wins) and int(wins[i] or 0) > int(rec["wins"] or 0):
            rec["wins"] = int(wins[i])
        out.append(rec)
    row["records"] = out
    return out


def cup_record_by_meta(r, meta):
    """Find or create the per-meta row of coach.record.cup.recordsbymetaid.

    CupRecordPveTabPage uses recordsbymetaid.length for 《参赛种类》 and only draws a trophy tile
    when firstwinat is set and quality > 0; CupRecordTileItemRenderer reads trophy, cupname,
    quality, difficulty, wins (5 AI levels) and firstwinat. Entries without a win still count
    toward 参赛种类 but must not carry firstwinat. Every row also carries `records`, the
    per-difficulty array the cup creation difficulty picker reads (see _cup_records)."""
    rows = r.setdefault("recordsbymetaid", [])
    metaid = int(meta.get("metaid") or 0)
    row = next((x for x in rows if int(x.get("metaid") or 0) == metaid), None)
    if row is None:
        row = {"metaid": metaid, "name": meta.get("name"), "cupname": meta.get("name"),
               "trophy": meta.get("trophy"), "quality": meta.get("quality"),
               "difficulty": meta.get("difficulty", 0), "wins": [0] * hc.CUP_LEVELS}
        rows.append(row)
    _cup_records(row)  # new row gets the 5-level array; old rows are migrated/kept intact
    return row


# --- Cup resources / resume ------------------------------------------------- #


def cup_resources(cup):
    """The cup with its meta's trophy, skin, quality and teamselect (issue #36: CupMainScreen draws
    trophies/t<currentCup.trophy>.png, and cups saved without them asked for tundefined.png;
    CupMainStandingTournamentTabPage feeds currentCup.quality into CupTournamentTreeNodeTrophy's
    starRating, so an instance without it shows 1 star while /cup/list's tile shows meta.quality;
    teamselect makes CupMainScreen/CupSquadSettingHandler treat this as a licensed side, hiding the
    squad screen's contract-extension button and the OVR rank)."""
    uri = f"/cup/{cup['_id']}"
    meta = cup_or_tournament_meta(cup.get("metaid")) or {}
    return [{"resource": uri, "uri": uri, "body": {"trophy": meta.get("trophy"), "skin": meta.get("skin"),
                                                  "teamselect": meta.get("teamselect"),
                                                  **({"quality": meta["quality"]} if meta.get("quality") is not None else {}),
                                                  **cup}}]


def ongoing_cup(st, metaid):
    """The cup of this meta that was not left yet, or None.

    POST /cup/new is what the client sends right after the team picker, and it sends it every
    time: the front screen knows a cup is already running only through CupProxy.cupPlayList, and
    that list is filled from /coach/me's `cups` and refreshed only when that resource changes --
    a cup created in this session stayed invisible to the picker until the next login, so leaving
    the cup menu and opening it again re-picked a team and started a second, empty cup while the
    one just played sat in the state (2026-11-25). Handing the running cup back instead of a new
    one keeps the progress, and the reply carries /coach/me so the list is right from then on.

    First match wins: /coach/me lists the cups in insertion order and the front screen resumes the
    first entry whose metaid matches (ArrayUtil.findIndexOf), so the same cup must win here."""
    for cup in (st.get("cups") or {}).values():
        if int(cup.get("metaid") or 0) == int(metaid or 0):
            return cup
    return None


def ep_cup_new(query, body):
    """POST /cup/new {metaid, difficulty, teamid, lineup}. For a tournament meta the client
    sends `teamid` = the national team picked in the 3-wheel picker, not the club.

    A cup already running for that metaid is returned as it is (see ongoing_cup); the original
    server answered "already this cup is in progress" here, which the client turns into an error
    popup -- resuming is what a private server wants."""
    req = json.loads(body or b"{}")
    metaid = int(req.get("metaid") or 0)
    meta = cup_or_tournament_meta(metaid)
    if meta is None:
        return hc._json({"result": False, "reason": "invalid metaid"})
    st = hc._state()
    cup = ongoing_cup(st, metaid)
    if cup is None:
        entry = tournament_entry(metaid)
        if entry is not None:
            nation = int(req.get("teamid") or 0) or hc.my_teamid(st)
            cup = new_tournament_cup(st, entry, int(req.get("difficulty") or 0), nation)
        else:
            cup = hc.new_cup(st, meta, int(req.get("difficulty") or 0))
        st.setdefault("cups", {})[cup["_id"]] = cup
        r = hc.coach_record(hc.my_coach(st), "cup")
        r["totalchallenges"] = r.get("totalchallenges", 0) + 1
        row = cup_record_by_meta(r, meta)
        lvl = min(hc.CUP_LEVELS - 1, max(0, int(cup.get("difficulty") or 0)))
        row["records"][lvl]["challenges"] += 1
        hc._save(st)
    return hc._json({"result": True, "resources":
                     cup_resources(cup) + hc.coach_me_resources(st, hc._default_slot(st))})


def cup_step(cupid, fn):
    st = hc._state(); cup = (st.get("cups") or {}).get(cupid)
    if cup is None:
        return hc._json({"result": False, "reason": "not exist cupid"})
    out = fn(st, cup) or {}
    hc._save(st)
    return hc._json(dict({"result": True, "resources": cup_resources(cup)}, **out))


def ep_cup_resume(cupid, query, body):
    return cup_step(cupid, lambda st, cup: None)


def ep_cup_next(cupid, query, body):
    """PUT /cup/<id>/next: play out the current round (my result from the match just played,
    if any) and advance (CupController.onMatchEndReceived -> ON_CUP_SCHEDULE_NEXT_ROUND)."""
    def step(st, cup):
        if cup.get("finished"):
            return
        play = tournament_play_round if cup.get("type") == "wcpve" else hc.cup_play_round
        play(st, cup, cup.pop("_mine", None))
        hc.cup_refresh_stats(cup)
    return cup_step(cupid, step)


def cup_reward_ep(cup):
    """EP for an ended cup: the meta's prize for the champion, a share of it by the round
    reached otherwise (group exit 10%, QF 20%, SF 35%, final 50%); 0 while still playing."""
    state = cup["coaches"][0]["state"]
    meta = cup_or_tournament_meta(cup["metaid"]) or hc.CUPS[0]
    prize = meta["bestrewards"][-1][0]["count"]
    if state == "won":
        return prize
    if state != "eliminated":
        return 0
    ko = cup["phases"][1]["groups"][0] if len(cup["phases"]) > 1 else None
    mine = next((i for i, t in enumerate(ko["teams"]) if t["coach"]), None) if ko else None
    if mine is None:
        return prize // 10
    played = sum(1 for r in ko["rounds"] for p in r["pairs"]
                 if mine in (p["legs"][0].get("homeidx"), p["legs"][0].get("awayidx")) and "score" in p["legs"][0])
    return prize * (20, 35, 50)[max(0, min(played, 3) - 1)] // 100


def ep_cup_leave(cupid, query, body):
    """PUT /cup/<id>/leave: give up, or collect an ended cup's reward. CupReward*Scene.onItemExpand
    reads body.rewards[]: itemid 1 = EP (count), anything else is an item card."""
    st = hc._state(); cup = (st.get("cups") or {}).pop(cupid, None)
    ep = cup_reward_ep(cup) if cup else 0
    hc.add_ep(st, ep)
    if cup:  # Info Manager's cup record: given up, won (by AI level), prize money and the best
        r, state = hc.coach_record(hc.my_coach(st), "cup"), cup["coaches"][0]["state"]
        r["abandonments"] = r.get("abandonments", 0) + (state == "playing")
        if state == "won":
            r["totalwins"] = r.get("totalwins", 0) + 1
            lvl = min(hc.CUP_LEVELS - 1, max(0, int(cup.get("difficulty", 0))))
            wins = r.setdefault("cupwins", [0] * hc.CUP_LEVELS)
            wins[lvl] += 1
            meta = cup_or_tournament_meta(cup["metaid"])
            if meta is not None:
                row = cup_record_by_meta(r, meta)
                row.setdefault("wins", [0] * hc.CUP_LEVELS)[lvl] += 1
                _cup_records(row)[lvl]["wins"] += 1
                row["difficulty"] = max(int(row.get("difficulty") or 0), lvl)
                if not row.get("firstwinat"):
                    row["firstwinat"] = hc.w3c(time.time())
        r["totalprize"] = r.get("totalprize", 0) + ep
        if ep > (r.get("best") or {}).get("prize", 0):
            r["best"] = {"prize": ep, "metaid": cup["metaid"], "date": hc.w3c(time.time())}
    hc._save(st)
    # /coach/me carries the remaining cups: feeding it makes CoachController raise onCupsChanged,
    # so CupProxy.cupPlayList drops the cup the client just left instead of offering a resume.
    return hc._json({"result": True, "rewards": [{"itemid": 1, "count": ep}] if ep else [],
                     "resources": hc.coach_me_resources(st, hc._default_slot(st))})


def ep_cup_match(cupid, query, body):
    """POST /cup/<id>/match -> my fixture of the current round as a /match/<id> resource."""
    st = hc._state(); cup = (st.get("cups") or {}).get(cupid)
    g, leg = hc.cup_my_pair(cup) if cup else (None, None)
    if leg is None or "score" in leg:
        return hc._json({"result": False, "reason": "already played match"})
    # A match side only needs the coach's identity. coach_me() also rebuilds the entire
    # /coach/me payload (virtual-manager ladder simulation + team-color templates) for every
    # cup fixture, and match_side() already computes the side's own team colors; reading the
    # coach directly keeps the reply identical without that overhead.
    coach = hc.my_coach(st)
    tournament = cup.get("type") == "wcpve"
    # In a tournament cup the side I coach is cup["nation"] (a national team for a World Cup, my
    # own club for a scope-"club" cup such as the Champions League), so home/away/opponent all key
    # off that id instead of the coach's club teamid.
    teamid = cup["nation"] if tournament else coach["teamid"]
    home = g["teams"][leg["homeidx"]]["teamid"]; away = g["teams"][leg["awayidx"]]["teamid"]
    opp = away if home == teamid else home
    user = {"id": coach["_id"], "name": coach["name"], "levelinfo": hc.coach_levelinfo(coach)}
    def my_own_club_side():
        """My stored club on a copy: suspended cards stay in players[] with the client's red-card
        badge (cupcards / seasoncards trigger) but are kept out of the 18 slots by owned_team,
        and cup["_suspended"] lets advance_cup_discipline() consume exactly one match."""
        raw = copy.deepcopy(st["teams"][str(hc._default_slot(st))])
        apply_cup_discipline(raw, cup, remove=False)
        return hc.match_side(raw, teamid, user, hc._tactics(st)[1],
                             st=st, cup=cup, exclude_spids=discipline_suspended(cup) or set(),
                             badge_trigger=True)
    if tournament:
        entry = tournament_entry(cup.get("metaid"))
        club_cup = is_club_cup(cup)
        # BOTH sides come from the cup's card sources (the event's own card season first), so the
        # opponent really is the squad the draw put in this group; a nation the sources cannot
        # make 11 players for falls back to its normal roster (tournament_roster_team does that).
        #
        # match type is Cup_PvE, NOT WorldCup_PvE: a tournament here is reached through the cup
        # flow (CupFrontScreen -> CupCreationScreen -> CupSquadSettingScreen), and that flow ends on
        # LeagueCupGameSettingScreen. Its onPlaying() branches on the match type and, for a
        # WorldCup_* type, reads the native WC screens' data (WCProxy / the WC player-pack screen),
        # which this flow never loads -- that object is null and it throws AS3 #1009 before
        # StartSingleMatch ("Cannot access a property or method of a null object reference at
        # LeagueCupGameSettingScreen/onPlaying", 2026-11-23). A Cup_PvE match keeps the same cup
        # data and rules (drawMode 2 extra time, cup_pending scoring) without that branch.
        # +N cards and the EXP level: a generated squad carries neither (grade = +0, LV.1), so an
        # AI side would show every card unenhanced. Both ends of a national-team cup are generated,
        # so both take the event's boost for this difficulty (config `cpu_difficulty`, see
        # tournament_cpu_boost); a club cup keeps my own club on my side and boosts only the AI.
        grade, level = tournament_cpu_boost(entry, cup.get("difficulty"))
        if club_cup:
            # A scope-"club" cup is my own club against the draw's clubs: my side is the club I
            # built (its own cards, formations and grades -- ep_match_squad keeps writing the XI
            # into st["teams"]), and only the opponent is generated from the event's card sources.
            mine_side = my_own_club_side()
        else:
            # My XI / formation as left on the pre-match squad screen (cup["lineup"], written by
            # ep_match_squad): a fresh round otherwise starts from the generated 4-4-2 again. A
            # copy, because tournament_squad is cached and shared with the draw and the rounds.
            mine = copy.deepcopy(tournament_squad(entry, teamid))
            apply_cup_discipline(mine, cup, remove=False)
            apply_cup_lineup(mine, cup.get("lineup"))
            # Cup percentages apply at kickoff, not at the previous match's end, so an abandoned
            # match still recovers. Stamps are cleared here, so this cannot double-recover later.
            hc.apply_cup_kickoff_recovery(cup)
            # Carry this cup's accumulated stamina / injuries onto the generated cards so the
            # pre-match squad screen and the match side do not reset to a full bar each round.
            hc.apply_fitness(mine, cup.get("fitness"))
            mine_side = hc.match_side(hc.set_card_grade(mine, grade, level), teamid, user,
                                      hc._tactics(st)[1], st=st, cup=cup,
                                      exclude_spids=discipline_suspended(cup) or set(),
                                      badge_trigger=True)
        # The CPU side gets what my side gets: the event's +N cards and EXP level, the team colors
        # its XI meets (match_side leaves an AI side empty on purpose -- "an AI side is a whole
        # club, +4 for free" -- so a World Cup opponent played without the club / nation / season
        # bonuses) and the tactic board configured for it (lineup_tactic; the default board
        # otherwise).
        theirs_squad = copy.deepcopy(tournament_squad(entry, opp))  # cached: never mutate in place
        # CPU fitness/form is not persisted: only my own fixtures reach the server, so the AI's
        # other matches can never be accounted for. match_side(cpu_form=True) rolls a fresh
        # condition + bar each kickoff and re-picks the XI by that form.
        theirs = hc.match_side(hc.set_card_grade(theirs_squad, grade, level), opp,
                               tactics=[lineup_tactic(entry, opp)], cpu_form=True)
        theirs["team"]["teamcolors"] = hc.active_teamcolors(theirs["team"])
        match = hc.new_match("Cup_PvE", mine_side, theirs)
    else:
        match = hc.new_match("Cup_PvE",
                             my_own_club_side(),
                             # the AI clubs only; my own cards keep the grades I gave them
                             hc.match_side(hc.set_card_grade(hc.roster_team(opp), hc.CUP_AI_GRADE),
                                           opp, cpu_form=True))
    gs = match["gamesettings"]
    gs["home"] = home == teamid
    gs["kit"] = ["home", "away"] if gs["home"] else ["away", "home"]
    hc.apply_prematch(st, match)
    gs["difficulty"] = cup.get("difficulty", 0)  # AI level 0..4
    if cup["phases"][cup["current"]["phase"]]["system"] == "knock-out":
        # native maps drawMode 1/2/3 to end rules 9/6/7 (0 = a draw stands). 2 plays extra time
        # (FIRST_EXTRA_HALF seen in game); a draw after it is settled by cup_play_round
        gs["drawMode"] = 2
    st["match"] = match
    st["cup_pending"] = {"id": match["id"], "cupid": cupid, "home": home, "away": away}
    hc._save(st)
    return hc._json({"result": True, "resources": [{"uri": f"/match/{match['id']}", "body": match}]})


def ep_cup_record(query, body):
    """GET /cup/record: CupProxy.onCupRecordResourceChanged takes resources[] entries whose
    `resource` is /cup/record and body._id is my coach id."""
    st = hc._state(); coach = hc.my_coach(st)
    r = coach.get("record", {}).get("cup", {})
    rows = r.get("recordsbymetaid", [])
    for row in rows:  # rows saved before records[] existed still need the picker's array
        if isinstance(row, dict):
            _cup_records(row)
    return hc._json({"result": True,
                     "resources": [{"resource": "/cup/record", "uri": "/cup/record",
                                    "body": {"_id": coach["_id"],
                                             "recordsbymetaid": rows,
                                             **{k: r.get(k, 0) for k in ("totalchallenges", "totalwins",
                                                                         "totalprize")}}}]})
