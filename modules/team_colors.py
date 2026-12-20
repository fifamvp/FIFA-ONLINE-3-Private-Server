"""Operator overlay for team colors.

The server has three layers of team color definitions, in this order:

1. code: the TC_* constants in http_config.py (never edited by this file)
2. config: config/team_colors.json -- disabled / overrides / add, only differences
   (a top-level "comment" field is ignored by the server and kept for humans). New ids are
   80000-80999, or 34001-34045 / 881-885 / 21007-21009 / 144 for colors that reuse a client
   color's own id; those need a localizationkey so the client shows the built-in name (and
   TOOLTIP text) instead of the raw key.
3. custom: gamedata/teamcolors.json -- colors made in the admin page

This module owns layer 2 only. http_config builds the normalized records for
layers 1 and 3, then asks this module for the validated overlay and merges them
under one id. Custom ids stay in their own range so the two writable layers can
never fight over the same color.

An absent or empty file means "no changes"; a corrupt file logs a warning and
is ignored (the code base plus the admin's own colors still work).
"""
import json
import os

FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "config", "team_colors.json")
CONFIG_MIN, CONFIG_MAX = 80000, 80999
# Client's own named colors TEAMCOLOR_ATTRIBUTES_EVOLVE34xxx (34001..34045). A few of them are
# recreated here as feature colors so they can stack; their id must stay the client's own id
# to get the localized name for free. 34024 is a built-in special and is only touched via
# overrides, never add.
CLIENT_MIN, CLIENT_MAX = 34001, 34045
# The CN club colors the client already ships as TEAMCOLOR_ATTRIBUTES_TEAM881..885 (广州恒大 /
# 山东鲁能 / 贵州人和 / 北京国安 / 上海申花). Adding them under those ids (instead of our own
# 800xx) makes the client show their built-in name and TOOLTIP text for free. They are club
# colors, not feature colors; 885 also exists as a built-in TC_NAMED_CLUBS entry and is replaced
# by the config record on merge (see http_config._tc_merged_records).
CLUB_MIN, CLUB_MAX = 881, 885
# Client's own named colors TEAMCOLOR_ATTRIBUTES_TEAM21007..21009 (赤色闪电 / 赤色指挥官 /
# 赤色铁卫). Like the 34xxx EVOLVE colors these are recreated as feature colors so they stack,
# but their key uses the TEAM<id> form. Keeping the client's own id gives the localized name/TOOLTIP
# for free. No built-in TC_* entry carries 21007-21009, so an add cannot collide here.
TEAM_MIN, TEAM_MAX = 21007, 21009
# 中国国家队: client already ships TEAMCOLOR_ATTRIBUTES_TEAM144 (nation color, teamid 155).
NATION_MIN, NATION_MAX = 144, 144
CUSTOM_MIN, CUSTOM_MAX = 81000, 81999

_TYPES = ("club", "nation", "special", "feature")
_TARGETS = ("", "fw", "mf", "df", "gk")
_MATCH_KEYS = ("seasons", "clubs", "nations", "players", "stats")
_SCALAR_KEYS = ("history", "min_ovr", "best", "special_seasons")


class ConfigError(ValueError):
    pass


def blank():
    return {"version": 1, "disabled": [], "overrides": {}, "add": []}


def _id(value, where):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s: id must be an integer" % where)
    return value


def read(path=None, quiet=False):
    """The raw JSON object, or an empty overlay when missing/corrupt."""
    path = FILE if path is None else path
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as exc:
        if not quiet:
            print("team_colors: cannot read %s (%s); using no overlay" % (path, exc))
        return blank()
    if not isinstance(raw, dict):
        if not quiet:
            print("team_colors: %s is not an object; using no overlay" % path)
        return blank()
    try:
        validate(raw)
    except ConfigError as exc:
        if not quiet:
            print("team_colors: %s rejected (%s); using no overlay" % (path, exc))
        return blank()
    return raw


def validate(raw):
    """Raise ConfigError on anything that could hurt the server. No raw SQL."""
    if not isinstance(raw, dict):
        raise ConfigError("top level must be an object")
    if raw.get("version", 1) != 1:
        raise ConfigError("unsupported version")
    disabled = raw.get("disabled") or []
    overrides = raw.get("overrides") or {}
    added = raw.get("add") or []
    if not isinstance(disabled, list) or not isinstance(overrides, dict) or not isinstance(added, list):
        raise ConfigError("disabled/overrides/add have the wrong type")
    ids = []
    for cid in disabled:
        cid = _id(cid, "disabled")
        if CUSTOM_MIN <= cid <= CUSTOM_MAX:
            raise ConfigError("disabled: %d belongs to the admin's own colors" % cid)
        ids.append(cid)
    if len(ids) != len(set(ids)):
        raise ConfigError("disabled has duplicate ids")
    for key, patch in overrides.items():
        try:
            cid = int(key)
        except (TypeError, ValueError):
            raise ConfigError("overrides key %r is not an id" % key)
        if str(cid) != str(key):
            raise ConfigError("overrides key %r is not canonical" % key)
        if CUSTOM_MIN <= cid <= CUSTOM_MAX:
            raise ConfigError("overrides: %d belongs to the admin's own colors" % cid)
        _patch(patch, "override %d" % cid)
    seen = set()
    for rec in added:
        cid = _patch(rec, "add", new=True)
        if cid in seen:
            raise ConfigError("add has duplicate id %d" % cid)
        seen.add(cid)
    return True


def _patch(p, where, new=False):
    if not isinstance(p, dict):
        raise ConfigError("%s must be an object" % where)
    if "sql" in p or "condition" in p or "cond" in p:
        raise ConfigError("%s: raw SQL is not allowed" % where)
    cid = None
    if new:
        cid = _id(p.get("id"), where)
        if not (CONFIG_MIN <= cid <= CONFIG_MAX or CLIENT_MIN <= cid <= CLIENT_MAX
                or CLUB_MIN <= cid <= CLUB_MAX or TEAM_MIN <= cid <= TEAM_MAX
                or NATION_MIN <= cid <= NATION_MAX):
            raise ConfigError("%s: new id must be %d..%d, %d..%d, %d..%d, %d..%d or %d..%d"
                              % (where, CONFIG_MIN, CONFIG_MAX, CLIENT_MIN, CLIENT_MAX,
                                 CLUB_MIN, CLUB_MAX, TEAM_MIN, TEAM_MAX,
                                 NATION_MIN, NATION_MAX))
        if CLIENT_MIN <= cid <= CLIENT_MAX and p.get("type") != "feature":
            raise ConfigError("%s: a client %d id must be a feature color" % (where, cid))
        if CLUB_MIN <= cid <= CLUB_MAX and p.get("type") != "club":
            raise ConfigError("%s: a client club %d id must be a club color" % (where, cid))
        if TEAM_MIN <= cid <= TEAM_MAX and p.get("type") != "feature":
            raise ConfigError("%s: a client team %d id must be a feature color" % (where, cid))
        if NATION_MIN <= cid <= NATION_MAX and p.get("type") != "nation":
            raise ConfigError("%s: a client nation %d id must be a nation color" % (where, cid))
        if (CLIENT_MIN <= cid <= CLIENT_MAX or CLUB_MIN <= cid <= CLUB_MAX
                or TEAM_MIN <= cid <= TEAM_MAX or NATION_MIN <= cid <= NATION_MAX) and \
                not str(p.get("localizationkey") or "").startswith("TEAMCOLOR_ATTRIBUTES_"):
            raise ConfigError("%s: a client %d id needs a localizationkey" % (where, cid))
        if (CLUB_MIN <= cid <= CLUB_MAX or TEAM_MIN <= cid <= TEAM_MAX
                or NATION_MIN <= cid <= NATION_MAX) and \
                p.get("localizationkey") != f"TEAMCOLOR_ATTRIBUTES_TEAM{cid}":
            raise ConfigError("%s: client id %d needs localizationkey TEAMCOLOR_ATTRIBUTES_TEAM%d"
                              % (where, cid, cid))
    if p.get("type", "special") not in _TYPES:
        raise ConfigError("%s: bad type" % where)
    if "localizationkey" in p and not isinstance(p["localizationkey"], str):
        raise ConfigError("%s: localizationkey must be a string" % where)
    for key in p:
        if key not in ("id", "type", "teamid", "grade", "name", "description", "label",
                       "localizationkey", "tiers", "boost", "boosts", "match", "enabled", "version"):
            raise ConfigError("%s: unknown field %s" % (where, key))
    if "tiers" in p:
        tiers = p["tiers"]
        if not isinstance(tiers, list) or not tiers:
            raise ConfigError("%s: tiers must be a non-empty list" % where)
        for t in tiers:
            if not isinstance(t, (list, tuple)) or len(t) != 3:
                raise ConfigError("%s: a tier is [min, max, ovr]" % where)
            lo, hi, n = t
            if any(isinstance(x, bool) or not isinstance(x, int) for x in (lo, hi, n)):
                raise ConfigError("%s: tier values must be integers" % where)
            if not 1 <= lo <= hi <= 11 or not 0 <= n <= 20:
                raise ConfigError("%s: bad tier %r" % (where, t))
    boosts = p.get("boosts") or ([p["boost"]] if p.get("boost") else [])
    if not isinstance(boosts, list):
        raise ConfigError("%s: boosts must be a list" % where)
    for b in boosts:
        if not isinstance(b, dict):
            raise ConfigError("%s: bad boost" % where)
        if b.get("target", "") not in _TARGETS:
            raise ConfigError("%s: bad boost target" % where)
        stat = b.get("stat", "ovr")
        if not isinstance(stat, str) or not stat:
            raise ConfigError("%s: bad boost stat" % where)
        amount = b.get("amount", 0)
        if isinstance(amount, bool) or not isinstance(amount, int) or not 0 <= amount <= 20:
            raise ConfigError("%s: boost amount must be 0..20" % where)
    if "match" in p:
        m = p["match"]
        if not isinstance(m, dict):
            raise ConfigError("%s: match must be an object" % where)
        for key in m:
            if key not in _MATCH_KEYS + _SCALAR_KEYS:
                raise ConfigError("%s: unknown match field %s" % (where, key))
        for key in _MATCH_KEYS:
            if key not in m:
                continue
            value = m[key]
            if key == "stats":
                if not isinstance(value, dict):
                    raise ConfigError("%s: match.stats must be an object" % where)
                for stat, minimum in value.items():
                    if not isinstance(stat, str) or not stat.replace("_", "").isalnum():
                        raise ConfigError("%s: bad stat filter %r" % (where, stat))
                    if isinstance(minimum, bool) or not isinstance(minimum, int):
                        raise ConfigError("%s: stat filter must be an integer" % where)
                continue
            if not isinstance(value, list) or any(isinstance(x, bool) or not isinstance(x, int) for x in value):
                raise ConfigError("%s: match.%s must be a list of integers" % (where, key))
        for key in _SCALAR_KEYS:
            if key not in m:
                continue
            value = m[key]
            if key == "history" or key == "special_seasons":
                if not isinstance(value, bool):
                    raise ConfigError("%s: match.%s must be a boolean" % (where, key))
            elif isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError("%s: match.%s must be a non-negative integer" % (where, key))
    return cid


def write(raw, path=None):
    """Atomic save; validation happens first so a bad overlay cannot be written."""
    path = FILE if path is None else path
    validate(raw)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)
    return path
