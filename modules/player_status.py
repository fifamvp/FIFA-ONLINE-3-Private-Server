"""Player condition, injury and stamina across the squad and match screens.

The squad screens (`http_config.owned_team`) treat `condition` as a float OVR
multiplier and `stamina` as a 0..1 bar; the match HUD reads `condition` as a
SIGNED INTEGER grade (5/2/0/-2/-5) instead.  roll_match_conditions() therefore
replaces the field on the match side only, leaving the squad side as a float.
MatchStats reports injuries and long-term stamina per player;
store_match_fitness() writes those back to the player's own stored instances
after the match and ticks the rest counters. PLAYER_MATCH_RATING and the shared
post-match rating helpers also live here so every player-stat-driven rule
that consumes MatchStats sits in one module.

`hc` is http_config, resolved on first use (see modules/__init__.py): this
module only needs iid() and _default_slot() from the host, never at import time.
"""
import random

from modules import game_settings as _gs
from modules import hc

# Squad-screen defaults used by owned_team(). Stored instances override them.
# These must stay a float / a 0..1 bar: SquadUtil.getPositionScore() multiplies
# the position OVR by `condition`, so a match grade code here would wreck the
# best-XI and rating math on every squad screen.
SQUAD_STAMINA_DEFAULT = 1
SQUAD_CONDITION_DEFAULT = 1.0

# Native's match HUD reads condition as a signed INTEGER grade: 5=极佳, 2=佳,
# 0=一般, -2=差, -5=极差. These are the per-card roll weights (they need not add
# to 100). Every card on both sides -- the player's own and every CPU opponent
# -- gets rolled when match_side builds the side.
CONDITION_GRADE_WEIGHTS = _gs.CONDITION_GRADE_WEIGHTS
# Game-reported form swing: +8% / +4% / 0% / -4% / -8% (~+11 / +6 / 0 / -6 / -11 rating
# points on a 140 OVR card), applied to lineup selection rating. Same five grade codes
# as CONDITION_GRADE_WEIGHTS; 1.0 = neutral (一般). Fixed game rule, not configurable.
CONDITION_BUFF = {5: 1.08, 2: 1.04, 0: 1.0, -2: 0.96, -5: 0.92}
# Highest priority: set this to one of the grades above and every card in every
# match uses it, ignoring both a saved `conditiongrade` and the roll. None = random.
# Configurable in config/game_settings.json; FO3_CONDITION_GRADE_FIXED in the
# environment overrides it without editing the file.
CONDITION_GRADE_FIXED = _gs.CONDITION_GRADE_FIXED

# Match-day fitness rules. Client text (NEWS_101 / NEWS_122) counts recovery in
# MATCHES; the published FO3 guide gives light = no missed match, orange = 1-3
# matches at 50% stamina, red = 4-7 matches out, and stamina back to full after
# 2-3 rested matches. Friendly matches consume nothing. Native owns the exact
# roll, so these are server-side ranges/gains, not a hidden switch.
INJURY_REST_MATCHES = _gs.INJURY_REST_MATCHES
STAMINA_REST_GAIN = _gs.STAMINA_REST_GAIN
# Stored club cards keep three independent fitness slots, matching the client's per-mode fields:
#   ""      -> stamina / injurytype / injurypart / injured      (league, cup, other modes)
#   "ranked"-> rankedstamina / rankedinjurytype / ...           (Rank / Ladder)
#   "es2"   -> es2stamina / es2injurytype / ...                 (Regional_League / KOTH)
# A match only writes the slot its HUD reads; league and Rank no longer overwrite each other.
FITNESS_PREFIXES = ("", "ranked", "es2")
# Generated cup/national squads have no rankedcard/es2card variants -- the client never reads
# those fields for a system-provided side. Keep ONE stamina/injury set per cup card instead.
CUP_FITNESS_PREFIXES = ("",)


def match_fitness_prefix(match):
    """The stored-club fitness slot a match reads and writes: `ranked` for the Ladder group,
    `es2` for Regional_League (KOTH), bare `""` for the league / cup / other modes."""
    mtype = str((match or {}).get("type") or "") if isinstance(match, dict) else str(match or "")
    if mtype == "Regional_League":
        return "es2"
    if mtype.startswith("Ladder_"):  # Ladder_PvP_1v1 / 2v2 / 3v3 / Ladder_MGR_PvP_1v1
        return "ranked"
    return ""


def _fitness_keys(prefix):
    """Field names of one fitness slot: client-facing stamina/injury fields plus the server's
    own rest counter, kickoff stamp and (bare slot only) longTermStamina report mirror."""
    if not prefix:
        return {"type": "injurytype", "part": "injurypart", "injured": "injured", "stamina": "stamina",
                "rest": "injury_rest_matches", "stamp": "_last_match_played", "long": "longTermStamina"}
    return {"type": prefix + "injurytype", "part": prefix + "injurypart", "injured": prefix + "injured",
            "stamina": prefix + "stamina", "rest": "_" + prefix + "_injury_rest_matches",
            "stamp": "_" + prefix + "_last_match_played", "long": None}
# Liga kickoff recovery: a FRACTION OF THE MISSING bar, restored before each league match.
# Played the previous round -> 60%, rested -> 80%; s' = s + p*(1-s), capped at 1. No week counter,
# no round history, and deliberately no env override -- this is a gameplay rule, not a debug knob.
LEAGUE_PLAYED_RECOVERY = _gs.LEAGUE_PLAYED_RECOVERY
LEAGUE_RESTED_RECOVERY = _gs.LEAGUE_RESTED_RECOVERY
# Cup rounds are much closer together than league rounds, so the same rule uses lower percentages.
CUP_PLAYED_RECOVERY = _gs.CUP_PLAYED_RECOVERY
CUP_RESTED_RECOVERY = _gs.CUP_RESTED_RECOVERY
# CPU sides are rebuilt from the roster every match. The server only receives /match/<id>/end for
# matches the player actually plays, so an AI club's other fixtures can never be tracked. Give
# each CPU card a one-off random bar at kickoff rather than pretending to accumulate fatigue.
CPU_STAMINA_MIN = _gs.CPU_STAMINA_MIN
CPU_STAMINA_MAX = _gs.CPU_STAMINA_MAX

# Independent switches. Off means: write the DEFAULT instead of the matchStats value -- injuries
# off clears every injury field and the rest counter, stamina off pins every stamina variant and
# longTermStamina to 1.0 (an orange injury's 50% cap no longer applies). Both come from
# config/game_settings.json (restart the server after editing).
INJURY_ENABLED = _gs.INJURY_ENABLED
STAMINA_ENABLED = _gs.STAMINA_ENABLED


def _recover_fraction(value, fraction):
    """Close `fraction` of the gap between `value` and a full bar. Snap to exactly 1 near the
    top so a couple of rested rounds really leave the card at full stamina."""
    try:
        v = max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        v = 1.0
    v = 1.0 - (1.0 - v) * (1.0 - max(0.0, min(1.0, fraction)))
    return 1.0 if v >= 0.995 else round(v, 6)


def condition_factor(grade):
    """Multiplier of one match-day condition grade (5/2/0/-2/-5) for CPU lineup selection."""
    try:
        return CONDITION_BUFF.get(int(grade), 1.0)
    except (TypeError, ValueError):
        return 1.0


def cpu_card_form_score(p):
    """Rating used to order a CPU side's bench / spare cards: OVR scaled by the card's
    match-day condition and stamina; injured cards sort last. Passed to fill_squad()."""
    try:
        ovr = float(hc.player_ovr(p))
    except (KeyError, TypeError, ValueError):
        ovr = float(p.get("price") or 0)
    if int(p.get("injurytype") or 0) >= 3 or p.get("injured"):
        return -1.0
    sta = max(0.0, min(1.0, float(p.get("stamina", 1) or 1)))
    return ovr * condition_factor(p.get("conditiongrade")) * sta


def _cpu_injured(p):
    """Whether a CPU card is unfit to start (red injury or empty stamina bar)."""
    return (int(p.get("injurytype") or 0) >= 3 or bool(p.get("injured"))
            or float(p.get("stamina", 1) or 1) <= 0)


def select_cpu_lineup(team):
    """Re-pick a generated CPU side's XI from its own roster using the form rolled on each card.

    Keeps the team's formation and 30/23-man roster; only swaps which of its cards start (and
    refreshes captain / kickers so owned_team() recomputes them from the new XI). Scoring is the
    same slot_rating + FIT_BONUS as gen_teams.team(), multiplied by the condition factor and
    stamina, so a bad-form starter yields to a fitter team-mate at his slot. Red-injured cards
    are excluded; the natural full-back foot rule is kept.
    """
    players = (team or {}).get("players") or []
    sq = (team or {}).get("squad") or {}
    positions = sq.get("positions") or []
    if not players or not positions:
        return team
    slots = [int(s["pos"]) for s in positions if int(s["pos"]) < hc.POS_SUB]
    if not slots:
        return team
    by_spid = {str(p["spid"]): p for p in players}
    eligible = {s: p for s, p in by_spid.items() if not _cpu_injured(p)}
    if not eligible:
        return team
    spids = [int(s) for s in eligible]
    rows = {}
    with hc.closing(hc._db()) as c:
        for i in range(0, len(spids), 500):
            chunk = spids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for r in c.execute(f"SELECT * FROM players WHERE spid IN ({marks})", chunk):
                rows[str(r["spid"])] = r
    gt = hc.gen_teams

    def pref(r, k):
        v = r[f"preferredposition{k}"]
        return int(v) if v is not None else -1

    def score(spid, pos):
        r = rows.get(spid)
        if r is None:
            return -1.0
        fit = gt.FIT_BONUS * (pref(r, 1) in gt.FITS.get(pos, ()))
        sta = max(0.0, min(1.0, float(eligible[spid].get("stamina", 1) or 1)))
        return (gt.slot_rating(r, pos) + fit) * condition_factor(eligible[spid].get("conditiongrade")) * sta

    def is_gk(spid):
        r = rows.get(spid)
        return pref(r, 1) == 0 if r is not None else False

    pick = {}
    for val, spid, pos in sorted(
            ((score(s, pos), s, pos) for s in eligible for pos in slots
             if (pos == 0) == is_gk(s)), reverse=True):
        if pos not in pick and spid not in pick.values():
            pick[pos] = spid
    for pos in slots:  # a slot nothing fit can fill keeps its original card
        if pos not in pick:
            left = [s for s in eligible if s not in pick.values()]
            if left:
                pick[pos] = max(left, key=lambda s: score(s, pos))
    for pos in sorted(set(slots) & gt.FB_SLOTS):  # same natural-foot rule as gen_teams.team
        spid = pick.get(pos)
        if spid is None or rows.get(spid) is None or gt.natural_foot(rows[spid], pos):
            continue
        taken = set(pick.values())
        cands = [s for s in eligible if s not in taken and rows.get(s) is not None
                 and gt.fb_fits(rows[s], pos) and gt.natural_foot(rows[s], pos)]
        if not cands:
            continue
        best = max(cands, key=lambda s: score(s, pos))
        if int(rows[spid]["overallrating"]) - int(rows[best]["overallrating"]) < gt.FOOT_OVR_GAP:
            pick[pos] = best
    # Rebuild every slot: a promoted sub must leave the bench and the replaced starter must
    # drop to it, so the 18-man squad never lists one card twice (duplicate = match load crash).
    for pos in slots:
        if pos not in pick:
            old = next((str(s.get("spid")) for s in positions if int(s["pos"]) == pos), None)
            if old in by_spid:
                pick[pos] = old
    taken = set(pick.values())

    def bench_fit(spid, role):
        r = rows.get(spid)
        if r is None:
            return 0
        slots = set(role)
        if pref(r, 1) in slots:  # 0 is the keeper's position, so never use `or`
            return 2
        return 1 if any(pref(r, k) in slots for k in (2, 3, 4)) else 0

    # Keep gen_teams' bench shape (one keeper, CB, FB, CM, W, ST, then the best card left) when
    # swapping by form. Sorting the whole remaining roster by score alone put seven outfielders
    # on the bench and dropped the backup keeper (Argentina's reserve GK rated below the rest).
    rest = []
    for role in gt.BENCH_ROLES:
        cands = [s for s in eligible if s not in taken and bench_fit(s, role)]
        if cands:
            best = max(cands, key=lambda s: (bench_fit(s, role), cpu_card_form_score(by_spid[s])))
            rest.append(best)
            taken.add(best)
    # The seventh sub is the best outfielder left, as in gen_teams.bench_rows: a spare keeper only
    # takes it when no outfielder remains.
    for keepers in (False, True):
        if len(rest) >= 7:
            break
        pool = sorted((s for s in eligible if s not in taken and is_gk(s) == keepers),
                      key=lambda s: -cpu_card_form_score(by_spid[s]))
        for s in pool:
            if len(rest) >= 7:
                break
            rest.append(s)
            taken.add(s)
    subs = [s for s in positions if int(s["pos"]) >= hc.POS_SUB]

    def set_slot(s, spid):
        p = by_spid.get(spid)
        if p is None:
            return
        s["spid"] = p["spid"]
        s["id"] = hc.iid(p)
        if int(s["pos"]) < hc.POS_SUB:
            r = rows.get(spid)
            old = s.get("starting") or [gt.PARTICIPATION, gt.PARTICIPATION, 0.5, 0.5]
            xy = old[2:4] if len(old) >= 4 else [0.5, 0.5]
            s["starting"] = [*gt.participation(r), *xy] if r is not None else [*old[:2], *xy]

    for s in positions:
        pos = int(s["pos"])
        spid = pick.get(pos)
        if pos < hc.POS_SUB and spid is not None:
            set_slot(s, spid)
    for s, spid in zip(subs, rest):
        set_slot(s, spid)
    if len(rest) < len(subs):  # fewer fit cards than bench slots: drop the empty extra ones
        drop = {id(s) for s in subs[len(rest):]}
        sq["positions"] = [s for s in positions if id(s) not in drop]
    sq.pop("captain", None)
    sq.pop("kickers", None)
    return team


def randomize_cpu_fitness(team, select=True):
    """Give a freshly generated CPU side a one-off kickoff condition and 0.9..1.0 bar, in place.

    Called for BOTH league and cup opponents. Nothing is saved: the next match builds a new
    roster and rolls again, because the server never sees the AI's other fixtures. The condition
    grade is written as `conditiongrade` so match_side()'s roll_match_conditions() reuses the
    exact grade the lineup was picked with instead of rolling a second one.
    """
    for p in (team.get("players") or ()) if team else ():
        v = round(random.uniform(CPU_STAMINA_MIN, CPU_STAMINA_MAX), 6)
        p["stamina"] = v
        p["longTermStamina"] = v
        p["injurytype"] = 0
        p["injurypart"] = 0
        p["injured"] = False
        p["injury_rest_matches"] = 0
        p["conditiongrade"] = match_condition_grade()
    if select:
        select_cpu_lineup(team)


# Older call sites / tools used this name when the league CPU side did accumulate. It no longer
# does -- keep the alias so they keep working, with st/teamid accepted and ignored.
def apply_league_cpu_fitness(team, st=None, teamid=None):
    randomize_cpu_fitness(team)


def match_condition_grade(saved=None):
    """Grade code for one match-side card: fixed override > saved `conditiongrade` > weighted roll.

    Kept as its own function so tests/tools can pin the roll with random.seed(), and so the
    optional override is one assignment at the top of this module."""
    if CONDITION_GRADE_FIXED is not None:
        return int(CONDITION_GRADE_FIXED)
    if saved is not None:
        return int(saved)
    grades = tuple(CONDITION_GRADE_WEIGHTS)
    weights = tuple(max(0, int(CONDITION_GRADE_WEIGHTS[g])) for g in grades)
    return random.choices(grades, weights=weights, k=1)[0] if sum(weights) > 0 else 0


def roll_match_conditions(team):
    """Put the 5-grade HUD condition on every card of a match side, in place.

    R2W's 251/254 are the uint8 spellings of -5/-2: sending them as positive
    integers is read as a huge multiplier and shows 极佳, so the grades here are
    negative. A saved `conditiongrade` (from an older state) wins over the roll,
    but not over CONDITION_GRADE_FIXED."""
    for p in team["players"]:
        saved = p.pop("conditiongrade", None)
        p["condition"] = match_condition_grade(saved)


def fitness_for_card(inst, entry, prefix="", rest_gain=STAMINA_REST_GAIN):
    """Write one card's post-match injuries / stamina into `inst` (in place), stamping whether
    it played so the NEXT kickoff can apply the percentage recovery.

    `inst` is either a stored club instance (st.teams) or an entry in a cup's `fitness` map.
    `entry` is that card's matchStats row, or None when it rested this match day. Shared by
    store_match_fitness() and store_cup_fitness() so the two paths cannot drift apart.
    `prefix` selects one fitness slot: bare `""` for the league / cup card, `"ranked"` for Rank,
    `"es2"` for Regional_League. Other slots are left untouched so league and Rank stamina are
    tracked independently.

    `rest_gain` is the flat recovery for a rested card; league / cup / Rank / KOTH pass 0 because
    their recovery is applied at match START by apply_kickoff_recovery() (so an abandoned match
    still recovers), while other match types keep the old +0.25 here. Played cards always take
    the client report.
    """
    keys = _fitness_keys(prefix)
    rest = int(inst.get(keys["rest"]) or 0)
    if entry is not None:
        inj = entry.get("injure") or [0, 0]
        try:
            grade = max(0, min(3, int(inj[0])))
            part = max(0, int(inj[1])) if len(inj) > 1 else 0
        except (TypeError, ValueError):
            grade, part = 0, 0
        if grade > 0 and (int(inst.get(keys["type"]) or 0) != grade or rest <= 0):
            lo, hi = INJURY_REST_MATCHES.get(grade, (0, 0))
            rest = random.randint(lo, hi) if hi > lo else lo
        elif grade == 0:
            rest = 0
        try:
            lt = max(0.0, min(1.0, float(entry.get("longTermStamina", 1))))
        except (TypeError, ValueError):
            lt = 1.0
        stamina = lt
    else:
        rest = max(0, rest - 1)
        grade = int(inst.get(keys["type"]) or 0) if rest else 0
        part = int(inst.get(keys["part"]) or 0) if rest else 0
        try:
            stamina = max(0.0, min(1.0, float(inst.get(keys["stamina"], 1))))
        except (TypeError, ValueError):
            stamina = 1.0
        stamina = min(1.0, stamina + rest_gain)
    lt = stamina
    if not rest:
        grade, part = 0, 0
    if not INJURY_ENABLED:
        rest, grade, part = 0, 0, 0  # default: healthy, no countdown
    if not STAMINA_ENABLED:
        stamina = lt = 1.0  # default: full bar, whatever matchStats said
    inst[keys["type"]] = grade
    inst[keys["part"]] = part
    # The client interpolates `injured` into '{0}比赛' / '{0}需要休息' (it is NOT a
    # boolean flag): send the remaining match count so the tooltip reads "5比赛", not
    # "true比赛". 0 is falsy for every AS3 `data.injured > 0` / Boolean() check.
    inst[keys["injured"]] = int(rest) if grade else 0
    # Orange: can still play but only at 50% stamina until the rest counter expires.
    # With stamina switched off the default 1.0 wins over that cap.
    inst[keys["stamina"]] = round(min(stamina, 0.5) if grade == 2 and STAMINA_ENABLED else stamina, 6)
    if keys["long"]:
        inst[keys["long"]] = lt
    inst[keys["rest"]] = rest
    inst[keys["stamp"]] = entry is not None


def apply_kickoff_recovery(inst, played, fractions, prefix=""):
    """Close `fractions[0]` (played) / `fractions[1]` (rested) of one slot's missing bar at kickoff.

    Called when the NEXT match is built, not at the previous match's end: a match the player
    quits without /match/<id>/end still leaves its stamp untouched, so the following match
    recovers normally. The stamp is set to None ("consumed") here so repeated squad screens /
    aborted starts cannot recover twice. Only the slot `prefix` recovers: league and Rank
    stamina no longer bleed into each other.
    """
    if not inst or not fractions:
        return
    keys = _fitness_keys(prefix)
    fraction = fractions[0] if played else fractions[1]
    for k in (keys["stamina"], keys["long"]):
        if k and k in inst:
            inst[k] = _recover_fraction(inst[k], fraction)
    # The orange-injury 50% cap lasts for the whole injury, not just the match it was
    # picked up in: kickoff recovery must not undo the cap set by store_match_fitness().
    if STAMINA_ENABLED and int(inst.get(keys["type"]) or 0) == 2 and keys["stamina"] in inst:
        inst[keys["stamina"]] = min(inst[keys["stamina"]], 0.5)
    inst[keys["stamp"]] = None


def _pending_kickoff(inst, prefix=""):
    """Whether a card still owes a kickoff recovery. Old saves have no stamp: treat them as
    rested once; None means the recovery already ran for this match."""
    mark = inst.get(_fitness_keys(prefix)["stamp"], False)
    return mark is not None


def apply_league_kickoff_recovery(st):
    """Apply Liga's kickoff percentages to the bare stamina slot of the coach's stored cards."""
    team = (st.get("teams") or {}).get(str(hc._default_slot(st))) if isinstance(st, dict) else None
    for inst in (team.get("players") or ()) if team else ():
        if _pending_kickoff(inst):
            apply_kickoff_recovery(inst, bool(inst.get("_last_match_played")),
                                   (LEAGUE_PLAYED_RECOVERY, LEAGUE_RESTED_RECOVERY))


def apply_ladder_kickoff_recovery(st, prefix):
    """Apply the same kickoff percentages to Rank (`ranked`) / KOTH (`es2`) stamina at match
    start. Those slots are separate from the league's `stamina` and are not touched by league
    or cup kickoffs."""
    team = (st.get("teams") or {}).get(str(hc._default_slot(st))) if isinstance(st, dict) else None
    keys = _fitness_keys(prefix)
    for inst in (team.get("players") or ()) if team else ():
        if _pending_kickoff(inst, prefix):
            apply_kickoff_recovery(inst, bool(inst.get(keys["stamp"])),
                                   (LEAGUE_PLAYED_RECOVERY, LEAGUE_RESTED_RECOVERY), prefix)


def apply_cup_kickoff_recovery(cup):
    """Apply the cup's (lower) kickoff percentages to the generated national XI's fitness map."""
    if not isinstance(cup, dict):
        return
    for inst in (cup.get("fitness") or {}).values():
        if _pending_kickoff(inst):
            apply_kickoff_recovery(inst, bool(inst.get("_last_match_played")),
                                   (CUP_PLAYED_RECOVERY, CUP_RESTED_RECOVERY))


def normalize_injury_flags(p):
    """Coerce `injured` / `rankedinjured` / `es2injured` from a legacy bool to the
    remaining-match count the client expects. Old saves and manually seeded samples
    store `True` with the count in `injury_rest_matches` (or no count at all), which
    made the client's '{0}比赛' / '{0}需要休息' tooltips render "true比赛". All AS3
    checks are `injured > 0` or Boolean(injured), so an integer is fully compatible."""
    if not isinstance(p, dict):
        return p
    for prefix in FITNESS_PREFIXES:
        keys = _fitness_keys(prefix)
        grade = int(p.get(keys["type"]) or 0)
        flag = p.get(keys["injured"])
        rest = int(p.get(keys["rest"]) or 0)
        if grade > 0 and (flag or rest > 0):
            if rest <= 0:
                lo, hi = INJURY_REST_MATCHES.get(grade, (1, 1))
                rest = max(1, (lo + hi) // 2 if hi > lo else lo)
            p[keys["injured"]] = rest
        else:
            p[keys["injured"]] = 0
    return p


def apply_fitness(team, fitness_map):
    """Put a cup's persisted fitness on a freshly generated squad, keyed by spid (the stable
    key a tournament lineup also uses). Called after apply_cup_lineup so both the pre-match
    squad screen and the match side carry over the same stamina / injury. Only the bare fields
    are used: a system-provided side has no rankedcard/es2card variant, so old saved
    `rankedstamina` / `es2stamina` entries are neither written nor read here. Cards with no
    saved entry keep the defaults owned_team() gives them (full bar, healthy)."""
    if not fitness_map:
        return
    for p in team.get("players") or ():
        saved = fitness_map.get(str(p.get("spid")))
        if not saved:
            continue
        for k in ("stamina", "longTermStamina", "injurytype", "injurypart", "injured",
                  "injury_rest_matches"):
            if k in saved:
                p[k] = saved[k]
        normalize_injury_flags(p)


def _report_label(stats, match, mine=True):
    """Which matchStats side (home/away) is mine. `myTeam` is authoritative when present;
    otherwise match the report's teamid against the match side (a stale myTeam would write
    CPU numbers onto my cards). mine=False returns the opponent's label."""
    sides = match.get("side") or {}
    label = stats.get("myTeam")
    if label not in ("home", "away"):
        def side_of(key):
            tid = str((stats.get(key) or {}).get("id"))
            hits = [s for s, v in sides.items() if str((v.get("team") or {}).get("teamid")) == tid]
            return hits[0] if len(hits) == 1 else ("left" if key == "home" else "right")
        label = "home" if side_of("home") == "left" else "away"
    return label if mine else ("away" if label == "home" else "home")


def _played_by_spid(stats, match, mine=True):
    """{full spid: matchStats row} for one side. spid is already normalised by fill_players().
    mine=True is the player's side; mine=False is the CPU side (for its own fitness map). Both
    sides report longTermStamina, so CPU fitness normally uses real numbers rather than a roll."""
    report = stats.get(_report_label(stats, match, mine)) or {}
    played = {}
    for e in list(report.get("players") or []) + list(report.get("substitutes") or []):
        if isinstance(e, dict) and e.get("spid"):
            try:
                played[int(e["spid"])] = e
            except (TypeError, ValueError):
                pass
    return played


def _store_generated_fitness(fitness, side_data, played):
    """Reconcile the player's generated cup XI's spid-keyed fitness map with this match's report.

    tournament_squad() cards have no stored instance, so only the player's national side is
    persisted here (cup["fitness"]). CPU cards are deliberately NOT accumulated: the server
    never sees an AI team's other fixtures, and cup HUDs do not read the stamina fields anyway.
    """
    live = {str(p.get("spid")) for p in (side_data.get("players") or [])}
    for spid in list(fitness):  # drop cards no longer in this cup's squad
        if spid not in live:
            fitness.pop(spid, None)
    for p in side_data.get("players") or ():
        spid = str(p.get("spid"))
        if spid and spid not in fitness:
            fitness[spid] = {"stamina": 1.0, "longTermStamina": 1.0, "injurytype": 0,
                             "injurypart": 0, "injured": False, "injury_rest_matches": 0}
    for spid, inst in fitness.items():
        try:
            entry = played.get(int(spid))
        except (TypeError, ValueError):
            entry = None
        # Old saves stored three variants per cup card. Drop the dead ones on the next match
        # so a cup's fitness map really holds a single stamina / injury set.
        for prefix in FITNESS_PREFIXES[1:]:
            for k in ("stamina", "injurytype", "injurypart", "injured"):
                inst.pop(prefix + k, None)
        fitness_for_card(inst, entry, "", rest_gain=0)
    return len(fitness)


def store_cup_fitness(cup, match, stats):
    """Persist the player's generated cup XI's post-match fitness on the CUP, keyed by spid.

    tournament_squad() has no stored instances (its iid is the spid itself), so the club path
    has nothing to write. The cup instance is the per-cup state that survives a restart, and
    cup["lineup"] already keys its XI by spid. This keeps stamina / injuries across a cup's
    rounds while different cups stay isolated. CPU fitness is no longer stored -- those sides
    get a fresh random bar every time they are generated.
    """
    my_side = ((match.get("side") or {}).get("left") or {}).get("team") or {}
    mine = _store_generated_fitness(cup.setdefault("fitness", {}), my_side,
                                    _played_by_spid(stats, match, mine=True))
    from modules import tournaments
    tournaments.store_cup_discipline(cup, match, stats)
    print("[match] persisted cup fitness: %d my card(s)" % mine, flush=True)


def store_league_cpu_fitness(st, match, stats):
    """No-op kept for older callers: CPU fitness is never persisted any more."""
    return 0


def store_match_fitness(st, match, stats, cup=None):
    """Write the player's own post-match injuries, remaining rest matches and stamina back.

    Cards are matched by the full spid that fill_players() normalised in the report and the
    instance id that owned_team()/match_side() put on the match-side card. matchStats has no
    instance id, so two copies of the same card cannot be told apart. A card absent from the
    report rested this match day: its injury countdown ticks down and its stamina recovers.

    Only the fitness slot of this match type is written: league / cup use the bare `stamina`
    fields, Rank uses `rankedstamina` (and ranked injuries), Regional_League uses `es2stamina`.
    League / cup / Rank / KOTH stamp their slot here; the percentage recovery runs when the NEXT
    match is built (apply_league_kickoff_recovery / apply_ladder_kickoff_recovery /
    apply_cup_kickoff_recovery), so quitting a match without an end report cannot skip it. No
    week/round history is kept.

    `cup` is the running cup when this match belongs to one. A fixed/system side (teamselect
    != "user") has no stored instances, so its fitness goes to cup["fitness"] instead. CPU
    fitness is never persisted (their other fixtures never reach the server); Friendly matches
    are skipped entirely.
    """
    mtype = str(match.get("type", ""))
    if mtype.startswith("Friendly"):
        return  # friendly matches consume no stamina and leave no persistent injury
    if cup is not None and not hc.cup_uses_own_club(cup):
        store_cup_fitness(cup, match, stats)
        return
    if cup is not None:
        # A cup played with my own stored club: the fitness path above is for generated sides,
        # but the yellow/red card ledger lives on the cup either way.
        from modules import tournaments
        tournaments.store_cup_discipline(cup, match, stats)
    league = mtype.startswith("League_2_league")
    prefix = match_fitness_prefix(match)
    sides = match.get("side") or {}
    left = (sides.get("left") or {}).get("team") or {}
    cards = {hc.iid(p): p for p in (left.get("players") or [])}
    if not cards:
        return
    team = (st.get("teams") or {}).get(str(hc._default_slot(st)))
    if not team:
        return
    instances = {hc.iid(p): p for p in (team.get("players") or [])}
    played = _played_by_spid(stats, match)
    saved = 0
    for inst_id, inst in instances.items():
        card = cards.get(inst_id)
        if card is None:  # generated cup / tournament squad, not a stored card
            continue
        try:
            spid = int(card["spid"])
        except (TypeError, ValueError):
            continue
        fitness_for_card(inst, played.get(spid), prefix=prefix,
                         rest_gain=0 if (league or prefix) else STAMINA_REST_GAIN)
        if not STAMINA_ENABLED:
            for p_ in FITNESS_PREFIXES:
                inst[p_ + "stamina"] = 1.0
            inst["longTermStamina"] = 1.0
        if not INJURY_ENABLED:
            for p_ in FITNESS_PREFIXES:
                inst[p_ + "injurytype"] = 0
                inst[p_ + "injurypart"] = 0
                inst[p_ + "injured"] = False
                inst[_fitness_keys(p_)["rest"]] = 0
        saved += 1
    if saved:
        print("[match] persisted fitness for %d own card(s)" % saved, flush=True)
    if league:
        from modules import tournaments
        tournaments.store_league_discipline(st, match, stats)
    elif mtype.startswith("Ladder_"):
        from modules import tournaments
        tournaments.store_ladder_discipline(st, match, stats)
    elif mtype == "Regional_League":
        from modules import tournaments
        tournaments.store_es2_discipline(st, match, stats)


# Shared post-match rating parameters. Currently wired to league matches only, but the
# naming is mode-neutral so the same formula can be enabled elsewhere later. Both real
# matchStats reports and simulated results carry the same per-player fields; http_config
# imports these names and uses them in ep_match_end() and sim_result().
PLAYER_MATCH_RATING = {
    "base": 6.0, "min": 2.0, "max": 10.0,
    # per-player stat score (both real reports and simulated results carry the same fields)
    "goal": 1.0, "goal_extra": 0.6,
    "assist": 0.8, "assist_extra": 0.5,
    "save": 0.3, "save_cap": 2.1,
    "shot": 0.08, "shot_cap": 0.4,
    "pass_base": 0.75, "pass_gain": 1.2, "pass_cap": 0.3, "pass_min_tries": 5,
    "dribble": 0.1, "dribble_cap": 0.5,
    "tackle": 0.2, "tackle_cap": 1.0,
    "yellow": -0.4, "red": -1.0,
    # result bonus (GK + DF also get the clean-sheet / conceded-goal adjustment)
    "win": 1.0, "big_win": 1.5, "big_win_margin": 3,
    "draw": 0.0, "loss": -0.5, "big_loss": -1.2,
    "clean_sheet": 1.0, "conceded": -0.2, "defense_role_max": 8,
    # simulated-only late winner bonus (no goal timestamps in real reports)
    "late_goal_minute": 85, "late_goal": 0.5, "late_assist": 0.3,
    "noise": (-0.4, 0.9),  # simulated baseline only
}


def _rating_pair(s, key):
    v = s.get(key) if isinstance(s, dict) else None
    return (list(v) + [0, 0])[:2] if isinstance(v, (list, tuple)) else [0, 0]


def substitution_scale(p, stats):
    """Fraction of the match a substitute was on the pitch, used to scale result bonuses.

    `outTime` in MatchStats is the substitution minute (subOrder 0/1/2 -> 58/60/77 in the
    saved report), so playing time = match length - outTime; matchFinishedTime is in seconds.
    Missing/zero outTime leaves the scale at 1.0 (no scaling).
    """
    try:
        out = float(p.get("outTime") or 0)
        total = float((stats or {}).get("matchFinishedTime") or 5400) / 60.0
    except (TypeError, ValueError):
        return 1.0
    if total <= 0 or out <= 0:
        return 1.0
    return min(1.0, max(0.0, (total - out) / total))


def match_player_rating(p, gf, ga, cfg=PLAYER_MATCH_RATING, result_scale=1.0):
    """Server-side match rating from one player's stats + the match result.
    Keepers are not penalised for failed passes; GK + DF share clean-sheet and conceded-goal
    adjustments so the defensive unit is graded on the goals it let in. `result_scale` only
    scales the result/defensive bonus for substitutes -- individual stats stay unscaled."""
    step = lambda n, first, extra: 0 if n <= 0 else first + extra * (n - 1)
    goals, assists = int(p.get("goals") or 0), int(p.get("assists") or 0)
    saves, sog = int(p.get("saves") or 0), int(p.get("shotsOnGoal") or 0)
    pas, pat = _rating_pair(p, "passes")
    drb, _ = _rating_pair(p, "dribbles")
    tkl, _ = _rating_pair(p, "tackles")
    yel, red = _rating_pair(p, "cards")
    keeper = int(p.get("role") or 0) == 0
    defender = int(p.get("role") or 0) <= cfg["defense_role_max"]
    rate = (pas / pat - cfg["pass_base"]) * cfg["pass_gain"] if pat >= cfg["pass_min_tries"] else 0
    if keeper:  # keepers may kick long; failed passes should not drag their rating down
        rate = max(0, rate)
    score = (cfg["base"]
             + step(goals, cfg["goal"], cfg["goal_extra"])
             + step(assists, cfg["assist"], cfg["assist_extra"])
             + min(saves * cfg["save"], cfg["save_cap"])
             + min(max(0, sog - goals) * cfg["shot"], cfg["shot_cap"])
             + max(-cfg["pass_cap"], min(cfg["pass_cap"], rate))
             + min(drb * cfg["dribble"], cfg["dribble_cap"])
             + min(tkl * cfg["tackle"], cfg["tackle_cap"])
             + cfg["yellow"] * yel + cfg["red"] * red)
    margin = gf - ga
    result = (cfg["big_win"] if margin >= cfg["big_win_margin"]
              else cfg["win"] if margin > 0
              else cfg["big_loss"] if margin <= -cfg["big_win_margin"]
              else cfg["loss"] if margin < 0 else cfg["draw"])
    if defender:
        result += cfg["clean_sheet"] if ga == 0 else cfg["conceded"] * ga
    return min(cfg["max"], max(cfg["min"], score + result * result_scale))


def match_late_bonus(events, cfg=PLAYER_MATCH_RATING):
    """Simulated-only: a winning goal at/after late_goal_minute gives its scorer and assister
    a bonus. Real matchStats carry no goal timestamps, so this never fires for played leagues."""
    score, goals = [0, 0], []
    for e in events or []:
        if e.get("event") == "GOAL_EVENT":
            score[int(e.get("team") or 0)] += 1
            goals.append((e, tuple(score)))
    if score[0] == score[1]:
        return {}
    win = 0 if score[0] > score[1] else 1
    last = next((e for e, sc in reversed(goals)
                 if int(e.get("team") or 0) == win and sc[win] > sc[1 - win]), None)
    if not last or int(last.get("time") or 0) < cfg["late_goal_minute"]:
        return {}
    minute, team, scorer = last.get("time"), int(last.get("team") or 0), int(last.get("player") or 0)
    bonus = {scorer: cfg["late_goal"]}
    for e in events or []:
        if e.get("event") == "ASSIST_EVENT" and e.get("time") == minute and int(e.get("team") or 0) == team:
            pid = int(e.get("player") or 0)
            bonus[pid] = bonus.get(pid, 0) + cfg["late_assist"]
    return bonus


def match_rating_adjust(stats, cfg=PLAYER_MATCH_RATING, events=None):
    """Apply the shared league rating formula to a matchStats dict, keeping the higher of the
    client's rating and the server's computed one. Recomputes team ratings and MOTM."""
    late = match_late_bonus(events, cfg) if events else {}
    g = lambda s: int((stats.get(s) or {}).get("score") or 0)
    for side, other in (("home", "away"), ("away", "home")):
        t = stats.get(side) or {}
        gf, ga = g(side), g(other)
        # Starters get the full result bonus; substitutes scale only that shared result/defensive
        # part by playing time (their own goals/assists/stats stay unscaled).
        for arr, fixed_scale in ((t.get("players") or [], 1.0), (t.get("substitutes") or [], None)):
            for p in arr:
                r = float(p.get("rating") or 0)
                if r <= 0:
                    continue
                scale = fixed_scale if fixed_scale is not None else substitution_scale(p, stats)
                server = match_player_rating(p, gf, ga, cfg, result_scale=scale)
                bonus = late.get(int(p.get("spid") or 0), 0)
                p["rating"] = round(min(cfg["max"], max(cfg["min"], max(r, server) + bonus)), 1)
        ps = t.get("players") or []
        if ps:
            t["rating"] = round(sum(float(p["rating"]) for p in ps) / len(ps), 2)
    best = max(((s, p) for s in ("home", "away")
                for p in (stats.get(s) or {}).get("players") or []),
               key=lambda x: float(x[1]["rating"]), default=(None, None))
    if best[1]:
        motm = stats.get("motm") or {}
        motm.update(team=best[0], id=best[1]["id"], spid=best[1]["spid"],
                    dbid=best[1]["dbid"], rating=best[1]["rating"])
        stats["motm"] = motm
    return stats
