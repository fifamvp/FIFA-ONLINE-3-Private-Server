"""Player condition, injury and stamina across the squad and match screens.

The squad screens (`http_config.owned_team`) treat `condition` as a float OVR
multiplier and `stamina` as a 0..1 bar; the match HUD reads `condition` as a
SIGNED INTEGER grade (5/2/0/-2/-5) instead.  roll_match_conditions() therefore
replaces the field on the match side only, leaving the squad side as a float.
MatchStats reports injuries and long-term stamina per player;
store_match_fitness() writes those back to the player's own stored instances
after the match and ticks the rest counters.

`hc` is http_config, resolved on first use (see modules/__init__.py): this
module only needs iid() and _default_slot() from the host, never at import time.
"""
import os
import random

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
CONDITION_GRADE_WEIGHTS = {5: 15, 2: 20, 0: 30, -2: 20, -5: 15}
# Highest priority: set this to one of the grades above and every card in every
# match uses it, ignoring both a saved `conditiongrade` and the roll. None = random.
# FO3_CONDITION_GRADE_FIXED in the environment does the same without editing the file.
CONDITION_GRADE_FIXED = os.environ.get("FO3_CONDITION_GRADE_FIXED") or None

# Match-day fitness rules. Client text (NEWS_101 / NEWS_122) counts recovery in
# MATCHES; the published FO3 guide gives light = no missed match, orange = 1-3
# matches at 50% stamina, red = 4-7 matches out, and stamina back to full after
# 2-3 rested matches. Friendly matches consume nothing. Native owns the exact
# roll, so these are server-side ranges/gains, not a hidden switch.
INJURY_REST_MATCHES = {0: (0, 0), 1: (0, 0), 2: (1, 3), 3: (4, 7)}
STAMINA_REST_GAIN = 0.25
FITNESS_PREFIXES = ("", "ranked", "es2")  # kept in sync: match_side nulls rankedcards for my side


def _env_flag(name, default=True):
    """Read an on/off switch from the environment; unset means `default`."""
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() not in ("0", "false", "no", "off")


# Independent switches. Off means: write the DEFAULT instead of the matchStats value --
# injuries off clears every injury field and the rest counter, stamina off pins every
# stamina variant and longTermStamina to 1.0 (an orange injury's 50% cap no longer applies).
# FO3_INJURY_ENABLED=0 / FO3_STAMINA_ENABLED=0 do the same without editing this file.
INJURY_ENABLED = _env_flag("FO3_INJURY_ENABLED")
STAMINA_ENABLED = _env_flag("FO3_STAMINA_ENABLED")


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


def store_match_fitness(st, match, stats):
    """Write the player's own post-match injuries, remaining rest matches and stamina back.

    Cards are matched by the full spid that fill_players() normalised in the report and the
    instance id that owned_team()/match_side() put on the match-side card. matchStats has no
    instance id, so two copies of the same card cannot be told apart. A card absent from the
    report rested this match day: its injury countdown ticks down and its stamina recovers.

    Only the player's own stored team is written: the CPU's report, generated cup /
    tournament squads (no stored instance) and Friendly matches are skipped. All three
    card variants are kept in sync because match_side nulls rankedcards.
    """
    if str(match.get("type", "")).startswith("Friendly"):
        return  # friendly matches consume no stamina and leave no persistent injury
    sides = match.get("side") or {}
    left = (sides.get("left") or {}).get("team") or {}
    cards = {hc.iid(p): p for p in (left.get("players") or [])}
    if not cards:
        return
    team = (st.get("teams") or {}).get(str(hc._default_slot(st)))
    if not team:
        return
    instances = {hc.iid(p): p for p in (team.get("players") or [])}
    # Prefer the label native sent; fall back to whichever stats side carries the left team's
    # teamid (the same match-up fill_players uses), so a stale myTeam never writes CPU numbers.
    label = stats.get("myTeam")
    if label not in ("home", "away"):
        def side_of(key):
            tid = str((stats.get(key) or {}).get("id"))
            hits = [s for s, v in sides.items() if str((v.get("team") or {}).get("teamid")) == tid]
            return hits[0] if len(hits) == 1 else ("left" if key == "home" else "right")
        label = "home" if side_of("home") == "left" else "away"
    report = stats.get(label) or {}
    played = {}
    for e in list(report.get("players") or []) + list(report.get("substitutes") or []):
        if isinstance(e, dict) and e.get("spid"):
            try:
                played[int(e["spid"])] = e
            except (TypeError, ValueError):
                pass
    saved = 0
    for inst_id, inst in instances.items():
        card = cards.get(inst_id)
        if card is None:  # generated cup / tournament squad, not a stored card
            continue
        try:
            spid = int(card["spid"])
        except (TypeError, ValueError):
            continue
        entry = played.get(spid)
        rest = int(inst.get("injury_rest_matches") or 0)
        if entry is not None:
            inj = entry.get("injure") or [0, 0]
            try:
                grade = max(0, min(3, int(inj[0])))
                part = max(0, int(inj[1])) if len(inj) > 1 else 0
            except (TypeError, ValueError):
                grade, part = 0, 0
            if grade > 0 and (int(inst.get("injurytype") or 0) != grade or rest <= 0):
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
            grade = int(inst.get("injurytype") or 0) if rest else 0
            part = int(inst.get("injurypart") or 0) if rest else 0
            try:
                stamina = max(0.0, min(1.0, float(inst.get("stamina", 1))))
            except (TypeError, ValueError):
                stamina = 1.0
            stamina = min(1.0, stamina + STAMINA_REST_GAIN)
            lt = stamina
        if not rest:
            grade, part = 0, 0
        if not INJURY_ENABLED:
            rest, grade, part = 0, 0, 0  # default: healthy, no countdown
        if not STAMINA_ENABLED:
            stamina = lt = 1.0  # default: full bar, whatever matchStats said
        for prefix in FITNESS_PREFIXES:
            inst[prefix + "injurytype"] = grade
            inst[prefix + "injurypart"] = part
            inst[prefix + "injured"] = bool(grade)
            # Orange: can still play but only at 50% stamina until the rest counter expires.
            # With stamina switched off the default 1.0 wins over that cap.
            inst[prefix + "stamina"] = round(min(stamina, 0.5) if grade == 2 and STAMINA_ENABLED else stamina, 6)
        inst["longTermStamina"] = lt
        inst["injury_rest_matches"] = rest
        saved += 1
    if saved:
        print("[match] persisted fitness for %d own card(s)" % saved, flush=True)
