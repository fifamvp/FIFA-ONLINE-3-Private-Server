"""Server-side text localization.

Hardcoded UI strings in http_config.py (item names, descriptions, ...) live in
responses/localization.json, keyed by LANGUAGE and then a dotted path:
{"chi": {"ITEMS.501.name": "..."}}. The code keeps its literals as the fallback, so a missing key
or an empty file never changes the shipped game.

LANGUAGE is FO3_LANGUAGE (default "ind", Indonesian): /info/server/locale reports it and the client
picks externalAssets/language_<LANGUAGE>.big with it.

The table overlays at the bottom are called by http_config right after it builds ITEMS / PACKAGES /
MONTHLY / PACKS: the shop tables stay where the shop is, only their text comes from here.

LANGUAGESTRING.* keys are client UI labels (LoanSquadScreen etc.) read by AS3 from the
language BIG, not server responses; the language-patch registration at the very bottom
injects them into language_pack() so they share this same file as the source of truth.
"""
import json
import os

from modules import language_patches

# responses/ sits next to this package.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


LANGUAGE = os.environ.get("FO3_LANGUAGE", "ind")
LOCALIZATION_FILE = os.path.join(ROOT, "responses", "localization.json")
_LOCALIZATION = None


def is_chinese():
    """Whether FO3_LANGUAGE is a Chinese locale (chi/zh/sc/cn)."""
    lang = str(LANGUAGE).lower().replace("-", "_")
    return lang.startswith(("zh", "chi", "sc", "cn"))


def name_table():
    """fifadb player-name table for the server language (FO3_LANGUAGE).

    Chinese uses nameschi (the table `merge` maintains); every other locale uses
    the original Indonesian namesind.  Callers that need a jersey/short name must
    go through this instead of hardcoding namesind.
    """
    return "nameschi" if is_chinese() else "namesind"


def localization():
    """{language: {dotted_key: text}} from responses/localization.json (lazy, cached)."""
    global _LOCALIZATION
    if _LOCALIZATION is None:
        try:
            with open(LOCALIZATION_FILE, encoding="utf-8") as f:
                _LOCALIZATION = json.load(f) or {}
        except (OSError, ValueError):
            _LOCALIZATION = {}
    return _LOCALIZATION


def tr(key, default=None):
    """Translated text for `key` in the current LANGUAGE; `default` if absent."""
    return localization().get(LANGUAGE, {}).get(key, default)


def trf(key, default, **kw):
    """`tr()` with str.format placeholders, e.g. trf("TEAMCOLOR.season.description",
    "Pemain season {label}", label="07"). The literal default must carry the same names."""
    return tr(key, default).format(**kw)


# --- Table overlays: http_config calls these right after it builds ITEMS / PACKAGES / MONTHLY / PACKS


def localize_tuple_table(table, prefix, slots):
    """Overlay a table's tuple text fields from localization.json for the current LANGUAGE.

    Keys are "<prefix>.<row_id>.<field>" (e.g. "ITEMS.501.name"); `slots` maps a field
    name to its tuple index. Only fields present in the JSON are replaced, so every
    hardcoded literal stays as the fallback and the table's structure is untouched.
    """
    for key, text in localization().get(LANGUAGE, {}).items():
        parts = key.split(".")
        if len(parts) != 3 or parts[0] != prefix or parts[2] not in slots:
            continue
        try:
            row_id = int(parts[1])
        except ValueError:
            continue
        if row_id in table:
            row = list(table[row_id])
            row[slots[parts[2]]] = text
            table[row_id] = tuple(row)


def localize_pack_terms(packs, prefix="PACK_TERM."):
    """Translate recurring words inside pack names for the current LANGUAGE.

    Unlike whole-name overrides, this rewrites just the listed terms so a name like
    "World Legend Draft Pick 3" becomes "世界传奇 选秀 3" while numbers/grade suffixes
    survive. Keys are "<prefix><term>": "<translation>" in localization.json; terms are
    applied longest-first so overlapping phrases (e.g. "Team of the Season" vs "Season")
    resolve to the most specific one. `pool` (index 1) is never touched.
    """
    terms = {k[len(prefix):]: v for k, v in localization().get(LANGUAGE, {}).items()
             if k.startswith(prefix) and isinstance(v, str)}
    if not terms:
        return
    ordered = sorted(terms.items(), key=lambda kv: -len(kv[0]))  # longest phrase first
    for itemid, (name, pool) in list(packs.items()):
        new = name
        for term, zh in ordered:
            new = new.replace(term, zh)
        if new != name:
            packs[itemid] = (new, pool)


# --- Client UI labels: LANGUAGESTRING.* keys -> language_pack() -------------------------------
# These are read by AS3 (Localization.getLocalizedString) from the language BIG, not by tr()
# from a server response, so they need the language-patch path instead of the overlays above.
_UI_PREFIX = "LANGUAGESTRING."


def _ui_overrides():
    """{client UI key: text} for the current LANGUAGE, from localization.json."""
    return {k[len(_UI_PREFIX):]: v for k, v in localization().get(LANGUAGE, {}).items()
            if k.startswith(_UI_PREFIX) and isinstance(v, str)}


def language_overrides_key():
    """Cache-key fragment for the language pack: localization.json's mtime."""
    try:
        st = os.stat(LOCALIZATION_FILE)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def apply_language_overrides(raw):
    """Overlay localization.json's LANGUAGESTRING.* text into the LANGUAGESTRING JSON bytes."""
    names = _ui_overrides()
    if not raw or not names:
        return raw
    try:
        have = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        return raw
    if not isinstance(have, dict):
        return raw
    for k, want in names.items():
        got = have.get(k)
        if want == got:
            continue
        qk = json.dumps(k, ensure_ascii=False)
        qwant = json.dumps(want, ensure_ascii=False)
        for sep in (":", ": "):  # the client pack is compact; tolerate a spaced JSON too
            old = (qk + sep + json.dumps(got, ensure_ascii=False)).encode()
            if old in raw:
                raw = raw.replace(old, (qk + sep + qwant).encode(), 1)
                break
        else:
            # key absent from the pack: insert it (lang_missing may have added an Indonesian
            # value; this replaces it with the localized one)
            i = raw.index(b"{") + 1
            raw = raw[:i] + (qk + ":" + qwant).encode() + b"," + raw[i:]
    return raw


language_patches.register(apply_language_overrides, language_overrides_key)
