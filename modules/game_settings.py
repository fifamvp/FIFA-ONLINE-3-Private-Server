"""Gameplay knobs read once at startup from config/game_settings.json.

The knobs used to be scattered constants in http_config.py / player_status.py.
They now live in the JSON so they can be tuned without touching code; edit the
file and RESTART the server (values are snapshotted at import, like BALLS and
the language patches). A missing/corrupt key falls back to the pre-migration
value below, so an absent file keeps the old behaviour.

The JSON is grouped into Match / Player / Tournaments / Ehancement / User (see
_GROUPS); flatten() reads the sections and save() writes them back, so the
module still exports one flat constant per knob. The old flat layout is still
read for compatibility, but a save rewrites it in the grouped layout.

JSON has no tuple and no integer dict keys, so each key declares a converter.
The two legacy env overrides are still honoured here, env > JSON > default:
    FO3_HALF_LENGTH            -> HALF_LENGTH
    FO3_CONDITION_GRADE_FIXED  -> CONDITION_GRADE_FIXED

Leaf module: imports only json/os, never `hc`, so both http_config and
player_status can import it at module level.
"""
import json
import os

FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "config", "game_settings.json")
_FILE = FILE  # keep the old private name for the loader below


def _int(v):
    return int(v)


def _bool(v):
    return bool(v)


def _float(v):
    return float(v)


def _float_tuple(v):
    return tuple(float(x) for x in v)


# Upgrade odds, indexed by the target's current grade +0..+9 (same index as the
# legacy 11-element 1D list, whose first entry is +0 -> +1):
#   [0]    a single float for +0 -> +1
#   [tg]   a tg-element tuple for +tg -> +(tg+1), one rate per legal material
#          grade +1..+tg ("mg+tg", e.g. row 9 = 1+9, 2+9, ..., 9+9).
# A +10 target cannot take a +1..+9 material, so the old [10] (0) is unused.
# Each cell IS the final base chance (no separate material-grade multiplier):
# defaults interpolate linearly between the row's lowest rate (material +1,
# the legacy rate for that target grade) and its highest rate (material +tg).
_ENHANCE_OLD_1D = (1.0, 1.0, 0.81, 0.64, 0.50, 0.26, 0.15, 0.07, 0.04, 0.02, 0)
_ENHANCE_DEFAULT = (
    1.0,
    (0.95,),
    (0.81, 0.9),
    (0.64, 0.745, 0.85),
    (0.5, 0.593333, 0.686667, 0.78),
    (0.26, 0.36, 0.46, 0.56, 0.66),
    (0.15, 0.236, 0.322, 0.408, 0.494, 0.58),
    (0.07, 0.133333, 0.196667, 0.26, 0.323333, 0.386667, 0.45),
    (0.04, 0.081429, 0.122857, 0.164286, 0.205714, 0.247143, 0.288571, 0.33),
    (0.02, 0.04875, 0.0775, 0.10625, 0.135, 0.16375, 0.1925, 0.22125, 0.25),
)


def _enhance_rate_matrix(v):
    """Validate the 10-row stepped rate table; also accept the legacy 11-float list."""
    if isinstance(v, (list, tuple)) and not any(isinstance(x, (list, tuple)) for x in v):
        if len(v) != 11:
            raise ValueError("legacy ENHANCE_RATE must have 11 values (target +0..+10)")
        rows = [v[0]] + [[v[tg]] * tg for tg in range(1, 10)]
    elif isinstance(v, (list, tuple)) and len(v) == 10:
        rows = v
    else:
        raise ValueError("expected 10 rows (target +0..+9; row 0 a float, row +tg has tg rates)")
    if isinstance(rows[0], bool) or not isinstance(rows[0], (int, float)):
        raise ValueError("row +0 must be a single rate")
    out = [float(rows[0])]
    if not 0.0 <= out[0] <= 1.0:
        raise ValueError(f"rate {out[0]} out of [0, 1]")
    for tg in range(1, 10):
        row = rows[tg]
        if not isinstance(row, (list, tuple)) or len(row) != tg:
            raise ValueError(f"row +{tg} must have {tg} rates (material +1..+{tg})")
        vals = []
        for x in row:
            r = float(x)
            if not 0.0 <= r <= 1.0:
                raise ValueError(f"rate {r} out of [0, 1]")
            vals.append(r)
        out.append(tuple(vals))
    return tuple(out)


def _int_tuple_dict(v):
    """{"2": [1,3]} -> {2: (1,3)} (injury rest ranges)."""
    return {int(k): tuple(int(x) for x in vv) for k, vv in v.items()}


def _int_int_dict(v):
    """{"5": 15} -> {5: 15} (condition grade weights)."""
    return {int(k): int(vv) for k, vv in v.items()}


def _opt_int(v):
    return None if v in (None, "") else int(v)


# name: (converter, default = value before the migration)
_SCHEMA = {
    "HALF_LENGTH": (_int, 20),
    "INJURY_ENABLED": (_bool, True),
    "STAMINA_ENABLED": (_bool, True),
    "LEAGUE_PLAYED_RECOVERY": (_float, 0.60),
    "LEAGUE_RESTED_RECOVERY": (_float, 0.80),
    "CUP_PLAYED_RECOVERY": (_float, 0.30),
    "CUP_RESTED_RECOVERY": (_float, 0.50),
    "INJURY_REST_MATCHES": (_int_tuple_dict, {0: (0, 0), 1: (0, 0), 2: (1, 3), 3: (4, 7)}),
    "STAMINA_REST_GAIN": (_float, 0.25),
    "CPU_STAMINA_MIN": (_float, 0.9),
    "CPU_STAMINA_MAX": (_float, 1.0),
    "CONDITION_GRADE_WEIGHTS": (_int_int_dict, {5: 15, 2: 20, 0: 30, -2: 20, -5: 15}),
    "CONDITION_GRADE_FIXED": (_opt_int, None),
    "PLAYER_SUB_EXP_FACTOR": (_float, 0.5),
    "PLAYER_RATING_BASE": (_float, 5.0),
    "ENHANCE_RATE": (_enhance_rate_matrix, _ENHANCE_DEFAULT),
    "ES_BOOST": (_float, 0.10),
    "ES_RESTORE": (_int, 3),
    "START_EP": (_int, 10000000000),
}

# config/game_settings.json is grouped; the module still exports flat constants.
_GROUPS = (
    ("Match", ("HALF_LENGTH",)),
    ("Player", ("INJURY_ENABLED", "STAMINA_ENABLED", "LEAGUE_PLAYED_RECOVERY",
                "LEAGUE_RESTED_RECOVERY", "CUP_PLAYED_RECOVERY", "CUP_RESTED_RECOVERY",
                "INJURY_REST_MATCHES", "STAMINA_REST_GAIN", "CPU_STAMINA_MIN",
                "CPU_STAMINA_MAX", "CONDITION_GRADE_WEIGHTS", "CONDITION_GRADE_FIXED")),
    ("Tournaments", ("PLAYER_SUB_EXP_FACTOR", "PLAYER_RATING_BASE")),
    ("Ehancement", ("ENHANCE_RATE", "ES_BOOST", "ES_RESTORE")),
    ("User", ("START_EP",)),
)
_KEY_ORDER = tuple(k for _, keys in _GROUPS for k in keys)
_GROUP_OF = {k: group for group, keys in _GROUPS for k in keys}
if len(_KEY_ORDER) != len(set(_KEY_ORDER)) or set(_KEY_ORDER) != set(_SCHEMA):
    raise RuntimeError("game_settings: _GROUPS must list each schema key exactly once")


def groups():
    """The file's section order and keys, for the admin page's grouping."""
    return [{"name": group, "keys": list(keys)} for group, keys in _GROUPS]


def flatten(raw):
    """Read nested sections (and the old flat layout) into one flat name -> value dict."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for name in _KEY_ORDER:
        section = raw.get(_GROUP_OF[name])
        if isinstance(section, dict) and name in section:
            out[name] = section[name]
        elif name in raw:  # pre-grouping file, still accepted
            out[name] = raw[name]
    return out


def read_file(quiet=False):
    """The raw JSON object on disk, or {} if missing/corrupt (never a converted copy)."""
    try:
        with open(_FILE, encoding="utf-8-sig") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("not a JSON object")
        return raw
    except (OSError, ValueError) as e:
        if not quiet:
            print(f"game_settings: {e!r}; using built-in defaults", flush=True)
        return {}


def _json_value(v):
    """A copy of a default/value as JSON writes it (tuples -> arrays, int keys -> strings)."""
    if isinstance(v, tuple):
        return [_json_value(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _json_value(x) for k, x in v.items()}
    return v


def defaults():
    """The built-in defaults, i.e. the values before the JSON migration, as JSON data."""
    return {name: _json_value(default) for name, (_, default) in _SCHEMA.items()}


def normalize(values):
    """Validate the given settings with the same converters as the startup loader.

    Returns only the known keys; callers merge with the file/defaults to get a full config.
    """
    if not isinstance(values, dict):
        raise ValueError("settings must be a JSON object")
    out = {}
    for name, (convert, _) in _SCHEMA.items():
        if name not in values:
            continue
        try:
            out[name] = convert(values[name])
        except (TypeError, ValueError) as e:
            raise ValueError(f"{name}={values[name]!r}: {e}") from e
    return out


def save(values=None):
    """Atomically write the grouped file; omitted keys (e.g. hidden admin fields) are kept."""
    cfg = flatten(read_file(quiet=True))  # preserve keys the admin page does not show
    cfg.update(normalize(values or {}))
    for name, (_, default) in _SCHEMA.items():
        cfg.setdefault(name, _json_value(default))
    nested = {group: {} for group, _ in _GROUPS}
    for name in _KEY_ORDER:
        nested[_GROUP_OF[name]][name] = _json_value(cfg[name])
    tmp = _FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(nested, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, _FILE)
    return {name: _json_value(cfg[name]) for name in _KEY_ORDER}


def _load():
    raw = flatten(read_file())
    out = {}
    for name, (convert, default) in _SCHEMA.items():
        try:
            out[name] = convert(raw[name]) if name in raw else default
        except (KeyError, TypeError, ValueError) as e:
            print(f"game_settings: bad {name}={raw.get(name)!r} ({e!r}); using {default!r}", flush=True)
            out[name] = default
    # Legacy env overrides, kept so existing deployments/tests still work.
    if os.environ.get("FO3_HALF_LENGTH"):
        try:
            out["HALF_LENGTH"] = _int(os.environ["FO3_HALF_LENGTH"])
        except ValueError:
            pass
    if os.environ.get("FO3_CONDITION_GRADE_FIXED"):
        try:
            out["CONDITION_GRADE_FIXED"] = _opt_int(os.environ["FO3_CONDITION_GRADE_FIXED"])
        except (TypeError, ValueError) as e:
            print(f"game_settings: bad FO3_CONDITION_GRADE_FIXED={os.environ['FO3_CONDITION_GRADE_FIXED']!r} "
                  f"({e!r}); using {out['CONDITION_GRADE_FIXED']!r}", flush=True)
    return out


_CFG = _load()

# Exported as module-level names; consumers import these directly and keep their
# own symbol names, so no call site has to change.
HALF_LENGTH = _CFG["HALF_LENGTH"]
INJURY_ENABLED = _CFG["INJURY_ENABLED"]
STAMINA_ENABLED = _CFG["STAMINA_ENABLED"]
LEAGUE_PLAYED_RECOVERY = _CFG["LEAGUE_PLAYED_RECOVERY"]
LEAGUE_RESTED_RECOVERY = _CFG["LEAGUE_RESTED_RECOVERY"]
CUP_PLAYED_RECOVERY = _CFG["CUP_PLAYED_RECOVERY"]
CUP_RESTED_RECOVERY = _CFG["CUP_RESTED_RECOVERY"]
INJURY_REST_MATCHES = _CFG["INJURY_REST_MATCHES"]
STAMINA_REST_GAIN = _CFG["STAMINA_REST_GAIN"]
CPU_STAMINA_MIN = _CFG["CPU_STAMINA_MIN"]
CPU_STAMINA_MAX = _CFG["CPU_STAMINA_MAX"]
CONDITION_GRADE_WEIGHTS = _CFG["CONDITION_GRADE_WEIGHTS"]
CONDITION_GRADE_FIXED = _CFG["CONDITION_GRADE_FIXED"]
PLAYER_SUB_EXP_FACTOR = _CFG["PLAYER_SUB_EXP_FACTOR"]
PLAYER_RATING_BASE = _CFG["PLAYER_RATING_BASE"]
ENHANCE_RATE = _CFG["ENHANCE_RATE"]
ES_BOOST = _CFG["ES_BOOST"]
ES_RESTORE = _CFG["ES_RESTORE"]
START_EP = _CFG["START_EP"]
