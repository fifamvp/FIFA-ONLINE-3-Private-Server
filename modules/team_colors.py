"""Operator overlay for team colors.

The server has three layers of team color definitions, in this order:

1. code: the TC_* constants in http_config.py (never edited by this file)
2. config: config/team_colors.json -- disabled / overrides / add, only differences
   (a top-level "comment" field is ignored by the server and kept for humans)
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
        if not CONFIG_MIN <= cid <= CONFIG_MAX:
            raise ConfigError("%s: new id must be %d..%d" % (where, CONFIG_MIN, CONFIG_MAX))
    if p.get("type", "special") not in _TYPES:
        raise ConfigError("%s: bad type" % where)
    for key in p:
        if key not in ("id", "type", "teamid", "grade", "name", "description", "label",
                       "tiers", "boost", "boosts", "match", "enabled", "version"):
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
