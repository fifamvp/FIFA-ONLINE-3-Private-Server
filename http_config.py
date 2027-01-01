"""HTTP config/publisher service stub for FO3ID.

The client requests these relative paths (found in client memory):
    /info/server/config        -> expected: server list / endpoints config
    /game/my/ipaddress         -> expected: client's public IP echo
    /publisher/garena/sign     -> publisher token sign/verify
    /publisher/nexon/2ndauth   -> secondary auth
    /telemetry/gameconnection  -> telemetry sink (can be a no-op)
    /shop/cash/charge/url, /shop/cash/history/url -> cash shop URLs

Phase 1: log every request (method, path, query, headers, body) and return a minimal
placeholder so we can see which endpoint the client hits first and what it expects.
The real response shapes are unknown until captured — every handler is a guess.

Usage: python -I http_config.py [port=8080] [--tls]
Default port 8080 to avoid colliding with a local Apache on :80.

--tls serves HTTPS with certs/server.pem. fifazf.exe calls a hardcoded
https://APSEODESK172 (port 443) for /info/server/locale etc. — no launch arg
overrides it — so run `http_config.py 443 --tls` and map APSEODESK172 to
127.0.0.1 in the hosts file.
"""
import bisect, calendar, collections, copy, functools, glob, gzip, hashlib, html, http.server, math, os, random, re, socket, sqlite3, ssl, statistics, struct, sys, threading, time, urllib.parse, zlib
from contextlib import closing

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # `python -I` leaves the script dir off sys.path
import gen_teams

# The code this fork adds lives in modules/ (see modules/__init__.py for what is where and why),
# imported here so every call site below reads as it did when it was inline. Inside those modules
# `hc` is this file, resolved on first use -- these imports are what makes that resolution work,
# and they do not depend on each other's order. Only the names the handlers below still call are
# listed; the cup engines are reached from the modules themselves, not from here.
from modules.cup_api import (cup_resources, ep_cup_leave, ep_cup_list, ep_cup_match, ep_cup_new,
                             ep_cup_next, ep_cup_record, ep_cup_resume)
# 更衣室（LOCKERROOMITEM / 造型 / 号码）相关功能已转由 modules/locker_room.py 实现；
# 下方 #region ... #endregion 里的旧实现仅作留档、不再生效。
from modules import ball_names as _ball_names  # registers ball-name language patch
from modules import game_settings as _gs
from modules import language_patches
from modules import team_colors as _tc_config
from modules.locker_room import (LR_TICKET_ITEM, ep_lockerroom_itemset, ep_lockerroom_jersey,
                                 lockerroom_items)
from modules.localization import (LANGUAGE, is_chinese, localize_pack_terms, localize_tuple_table,
                                  name_table as locale_name_table, tr, trf)
# re-exported here so the call sites below (and any tool importing http_config) still see the
# old names; the rules themselves live in the module.
from modules.player_status import (CONDITION_GRADE_FIXED, CONDITION_GRADE_WEIGHTS,
                                   FITNESS_PREFIXES, INJURY_ENABLED,
                                   INJURY_REST_MATCHES, SQUAD_CONDITION_DEFAULT,
                                   SQUAD_STAMINA_DEFAULT, STAMINA_ENABLED, STAMINA_REST_GAIN,
                                   apply_cup_kickoff_recovery, apply_fitness,
                                   apply_ladder_kickoff_recovery, apply_league_kickoff_recovery, condition_factor,
                                   cpu_card_form_score, randomize_cpu_fitness,
                                   select_cpu_lineup, match_condition_grade,
                                   PLAYER_MATCH_RATING, match_late_bonus, match_player_rating,
                                   match_rating_adjust, normalize_injury_flags,
                                   roll_match_conditions, store_match_fitness)
from modules.team_picker import (club_index, ep_authentic_team, ep_sortleague, ep_sortnation,
                                 ep_sortteam, _CLUB_POWER)
from modules.tournaments import (advance_es2_discipline, advance_ladder_discipline,
                                 advance_league_discipline, apply_es2_discipline,
                                 apply_ladder_discipline, apply_league_discipline,
                                 cup_lineup_side, cup_or_tournament_meta,
                                 discipline_suspended, es2_discipline_state,
                                 ladder_discipline_state, league_discipline_rule,
                                 store_league_discipline)


def cup_uses_own_club(cup):
    """Whether the side I coach in this cup is my OWN stored club. The decisive field is the
    meta's `teamselect`: "user" locks the coach's own club, while "authentic" / "nation" hands
    him a licensed (national) side built from the cup's card sources, with no stored instance in
    st.teams. `scope` only decides how the draw groups teams (clubs vs nations) and must NOT be
    used here: scope=club still means my own club only when teamselect is "user", and scope=nation
    never means my club. The cup instance copies scope/format but not teamselect, so resolve it
    through the meta (a plain club cup says "user")."""
    if not cup:
        return True  # not a cup: league / ranked / exhibition, decided by their own branches
    meta = cup_or_tournament_meta(cup.get("metaid")) or {}
    return meta.get("teamselect", "user") == "user"


TLS = "--tls" in sys.argv
_args = [a for a in sys.argv[1:] if a != "--tls"]
PORT = int(_args[0]) if _args and _args[0].isdigit() else 8080  # (imported by tools: their own args)
LOG = os.path.join(HERE, "captures", "http_config.log")
CERT = os.path.join(HERE, "certs", "server.pem")  # self-signed, CN/SAN APSEODESK172
# 运行期外部网络访问总开关：默认关闭，只有显式 FO3_EXTERNAL_NETWORK=1 才允许请求
# Google Trends/News、fut.gg、fifaaddict、FO4 CDN 等外部站点；关闭时功能优雅降级。
EXTERNAL_NETWORK = os.environ.get("FO3_EXTERNAL_NETWORK", "").strip().lower() in ("1", "true", "yes", "on")
os.makedirs(os.path.dirname(LOG), exist_ok=True)

import json

# Where this service tells the client the game servers live.
REDIR_HOST, REDIR_PORT = "127.0.0.1", 28000
NOTI_HOST, NOTI_PORT = "127.0.0.1", 28001

# --------------------------------------------------------------------------- #
# Endpoint bodies — TENTATIVE. The real response format (XML vs JSON, field
# names, the token/sign scheme) is unknown: the client has not been captured
# reaching these (XignCode blocks it earlier — see README). These return minimal
# plausible JSON so the client has *something* to parse; correct each shape from
# a capture. Every request is logged regardless, which is the point for now.
# --------------------------------------------------------------------------- #

def _json(obj):
    return ("application/json", json.dumps(obj).encode())


def ep_server_config(query, body):
    return _json({
        "redirector": {"host": REDIR_HOST, "port": REDIR_PORT},
        "notification": {"host": NOTI_HOST, "port": NOTI_PORT},
        "region": "ID",
        "status": "ok",
    })


def ep_locale(query, body):
    # First call fifazf.exe makes. Body "OK" -> JSON_PARSING_ERROR in-game; {"result": true}
    # passes. `language` must be a WebCache.setBaseUrl key (kor eng chi vie tha ind jpn,
    # default kor): "id" crashed the UI (the old black screen); "ind" = Indonesian, its
    # externalAssets/language_ind.big is in the client cache. Publisher (Garena) is chosen
    # by launch args `region id token <t>`, not by this response.
    # `url` = WebCache base for externalAssets (crests, uniforms, player cards...). Without
    # it the client uses the dead Garena CDN, every refresh fails and crests show
    # "PLACE HOLDER" even though the files sit in its own _cache. Served by cdn_file().
    return _json({"result": True, "language": LANGUAGE, "url": f"https://APSEODESK172/{CDN_PREFIX}"})


GAME = os.environ.get("FO3_GAME", r"D:\FO3ID\32795")  # the FO3 ID client install
# The client's own downloaded copy of the Garena CDN (externalAssets/...).
ASSETS = os.environ.get("FO3_ASSETS", os.path.join(GAME, "_cache", "games", "fo3id"))
CDN_PREFIX = "cdn/"


# The server's own images, served first: the draft pack icons (tools/draft_icons.py; the client
# cache has no draft pictures).
OWN_ASSETS = os.path.join(HERE, "assets")
# The login notice popup (issue #36: "upload, replace, or delete announcement images").
# StartupNoticeScreen.configUI shows it two ways: this client (LOCALE not KOR) GETs
# /game/inweburl/notice and opens its url in the popup's web renderer (LoadWebAddress); the url is
# the admin page's /notice, whose HTML is responses/notice.html (editable, text/picture/anything)
# and whose picture, when that HTML still shows one, is gamedata/notice.png at /notice.png. The
# Korean client loads externalAssets/notice/notice.png instead (stretched to 800x720), served from
# here too. The popup opens whenever notice.html exists — a text-only notice needs no picture.
NOTICE_IMAGE = os.path.join(HERE, "gamedata", "notice.png")
NOTICE_PAGE = os.path.join(HERE, "responses", "notice.html")  # same file admin.py serves at /notice
ADMIN_PORT = int(os.environ.get("FO3_ADMIN_PORT", "8088"))  # the admin page (admin.py); 0 = none


def notice_url():
    """The login notice popup's URL: the admin page whenever notice.html exists (or a picture does).
    The ?t= stamp is the newest of the HTML and the picture so editing either refreshes the popup."""
    if not ADMIN_PORT:
        return "about:blank"
    files = [f for f in (NOTICE_PAGE, NOTICE_IMAGE) if os.path.isfile(f)]
    if not files:
        return "about:blank"
    return f"http://127.0.0.1:{ADMIN_PORT}/notice?t={max(int(os.path.getmtime(f)) for f in files)}"


# Own player pictures (issue #36), the admin Database tab's uploads: FACES/p<id>.png, 128x128,
# served before the cache's. ExternalAssetLoaderUtil.loadExternalPlayerPicture asks for
# p<spid>.png for a card of any season but curseason's (season 0, a bare player id) and, when that
# fails, p<player id>.png: so p<spid> is one card's picture and p<player id> every card's.
FACES = os.path.join(HERE, "gamedata", "faces")


def asset_path(rel):
    """FACES' picture, OWN_ASSETS/rel or ASSETS/rel, whichever exists, else None. A club crest the cache lacks
    in one size is its other size (issue #29: the cache has 190 small crests but 49 large ones,
    and the cup screens ask for the large one: Napoli, Bayern, Man United showed none). A Rekrut
    pack tile (shop/<icon>, STAFF_PACKS) is its own picture when OWN_ASSETS has one (issue #41),
    else a staff's: the client has no staff pack art.
    Issue #36: the game setting screen's "Default ball" (ball 0) has no picture ("NOT FOUND"): it
    shows the plain EA SPORTS ball's (ball 6); a small flag (countries/smallFlags, none cached) is
    the nation's big one."""
    if rel == "externalAssets/notice/notice.png":
        return NOTICE_IMAGE if os.path.isfile(NOTICE_IMAGE) else None
    m = re.fullmatch(r"externalAssets/players/(p\d+\.png)", rel)
    if m and os.path.isfile(os.path.join(FACES, m[1])):
        return os.path.join(FACES, m[1])
    m = re.fullmatch(r"externalAssets/shop/(\w+)\.png", rel)
    staff = m and STAFF_PACK_PICTURES.get(m[1])
    rel = re.sub(r"^externalAssets/balls/ball_0\.png$", "externalAssets/balls/ball_6.png", rel)
    rel = re.sub(r"^externalAssets/countries/smallFlags/(\d+\.png)$", r"externalAssets/countries/\1", rel)
    other = re.sub(r"crests/(large|small)/", lambda m: f"crests/{'small' if m[1] == 'large' else 'large'}/", rel)
    for r in dict.fromkeys(x for x in (rel, other, staff and f"externalAssets/staffs/{staff}.png") if x):
        for root in (OWN_ASSETS, ASSETS):
            f = os.path.normpath(os.path.join(root, r))
            if f.startswith(os.path.normpath(root) + os.sep) and os.path.isfile(f):
                return f
    return None


# The Quest window's reward boxes (AchievementQuestRewardBox) stretch their picture to a 174 x 140 frame
# in a container scaled 0.977 wide, i.e. 170 x 140 on screen; Shop icons are 170 x 120 and came out
# 17% too tall (issue #44). gp_shop_list names them QUEST_ICON + icon, served padded to 170:140.
QUEST_ICON, QUEST_BOX = "quest_", 170 / 140


def pad_png(data, aspect):
    """data (a PNG) with transparent rows above and below up to width / height = aspect. Only 8-bit
    RGBA or gray+alpha, not interlaced (every Shop icon); anything else comes back as it is. Zero rows
    are transparent there, and the first row's filter read zeros above it anyway, so the image data
    stays byte for byte."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return data
    chunks, p = [], 8
    while p + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[p:p + 8])
        chunks.append((kind, data[p + 8:p + 8 + n])); p += 12 + n
    w, h, depth, ctype, _, _, inter = struct.unpack(">IIBBBBB", chunks[0][1])
    total = round(w / aspect)
    if depth != 8 or ctype not in (4, 6) or inter or total <= h:
        return data
    row = b"\0" * (1 + w * (4 if ctype == 6 else 2))  # filter byte 0 + transparent pixels
    top = (total - h) // 2
    raw = row * top + zlib.decompress(b"".join(c for k, c in chunks if k == b"IDAT")) + row * (total - h - top)
    chunk = lambda k, c: struct.pack(">I", len(c)) + k + c + struct.pack(">I", zlib.crc32(k + c))
    return (data[:8] + chunk(b"IHDR", struct.pack(">IIBBBBB", w, total, depth, ctype, 0, 0, 0))
            + b"".join(chunk(k, c) for k, c in chunks[1:] if k not in (b"IDAT", b"IEND"))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def cdn_file(rel):
    """(content-type, bytes) of an asset, or None (-> 404, client shows its default)."""
    m = re.fullmatch(r"externalAssets/shop/" + QUEST_ICON + r"(\w+)\.png", rel)
    if m:
        hit = cdn_file(f"externalAssets/shop/{m[1]}.png")
        return hit and (hit[0], pad_png(hit[1], QUEST_BOX))
    f = asset_path(rel)
    if f is None:
        return None
    if rel == LANG_PACK:  # with the game setting screens' labels fixed (issue #31)
        f = language_pack(f)
    ctype = {".png": "image/png", ".jpg": "image/jpeg", ".swf": "application/x-shockwave-flash"}
    with open(f, "rb") as fh:
        return (ctype.get(os.path.splitext(f)[1].lower(), "application/octet-stream"), fh.read())


def ep_server_time(query, body):
    # TimerUtil.getTime: retries every second (and holds the bootflow) until `timestamp`
    # (ms, fed to new Date()) is present. timezone guessed as JS getTimezoneOffset() for
    # WIB (UTC+7) — the backend looked like Node/Express.
    return _json({"timestamp": int(time.time() * 1000), "timezone": -420})


def ep_my_ip(query, body):
    # real HTTP PUT from the lobby; every reply is JSON-parsed
    return _json({"result": True, "ipaddress": "127.0.0.1"})


def ep_garena_sign(query, body):
    # Accept any token for local offline use; echo a success + a fake signed token.
    return _json({"result": "ok", "token": "LOCAL-SIGNED-TOKEN", "uid": 1})


def ep_nexon_2ndauth(query, body):
    return _json({"result": "ok", "passport": "LOCAL-PASSPORT"})


def ep_telemetry(query, body):
    # Client JSON-parses every reply; plain "OK" -> JSON_PARSING_ERROR in-game.
    return _json({"result": True})


# The starter song (music/starter.mp3) lives in the game's own EA Trax playlist as TrackID 1,
# put there by tools/eatrax_song.py; the server does not play music.


def ep_empty(query, body):
    return _json({})


def ep_shop_url(query, body):
    return _json({"url": "about:blank"})


# ponytail: one local account kept in a JSON file; a real multi-user store comes later.
STATE = os.path.join(HERE, "gamedata", "state.json")
# Handlers read-modify-write state.json; game requests and the admin page (admin.py) take this
# so one never reads a half-written file or overwrites the other's change.
STATE_LOCK = threading.Lock()


def _state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"coaches": [], "defaultcoachid": "", "teams": {}}
    except UnicodeDecodeError:  # a hand-edited / non-ASCII state.json: read it as UTF-8 instead.
        # _save() writes with json.dump's default ensure_ascii=True, so files this code writes are
        # pure ASCII and decode under any locale; a state.json with real UTF-8 text used to kill
        # every request with a 500 (the client then dies on the loading screen, 2026-11-23).
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)


def _save(st):
    """Write state.json whole or not at all (a temp file, then a rename): background writers
    (market_loop, the Rank timers) save while the user may close the server window."""
    fold_playtime(st)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    for _ in range(40):  # Windows: someone reading state.json blocks the rename for a moment
        try:
            return os.replace(tmp, STATE)
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, STATE)


def coach_id(slot):
    return f"{slot + 1:024x}"  # Mongo-style _id


def front_player(me):
    """coachlist[].frontplayer: the 3D player on the manager select screen. Native LoadFrontPlayers
    (0x9A09E0) reads staticdata.preferredposition1 (0 = goalie -> kit.goalie), kit.home|goalie.id,
    spid, id (asCString: a string) and jersey; with no frontplayer the game shows its own default
    (a Barcelona player). The club's most valuable player (user: "pemain yang muncul dengan harga
    tertinggi")."""
    team = me["team"]
    p = max(team["players"], key=lambda x: x.get("price", 0), default=None)
    if p is None:
        return None
    with closing(_db()) as c:
        row = c.execute("SELECT preferredposition1 FROM players WHERE spid = ?", (int(p["spid"]),)).fetchone()
    return {"id": str(p["_id"]), "spid": int(p["spid"]), "jersey": p.get("jersey", 0),
            "staticdata": {"preferredposition1": row[0] if row else 25},
            "kit": {"home": {"id": me["teamid"] << 5}, "goalie": {"id": me["teamid"] << 5 | 2}}}


def ep_coaches(query, body):
    # StartupCoachCreationScreen: coachlist entries need _id, slot, name, state "active"
    # ("postpone" = deleted, restorable until hideat; recoveryperiod s goes in the delete notice).
    # initializeMyCoach also shows team name/crest from summary and teamvalue.val, same
    # values as the lobby HUD (coach_me); native LoadFrontPlayers reads teamid + frontplayer.
    st = _state()
    if purge_deleted_coaches(st):
        _save(st)
    def entry(c):
        me = coach_me(st, c["slot"])
        fp = front_player(me)
        return dict(c, summary=me["summary"], teamvalue={"val": sum(p["price"] for p in me["team"]["players"])},
                    levelinfo=me["levelinfo"], teamid=me["teamid"], **({"frontplayer": fp} if fp else {}),
                    recoveryperiod=COACH_RECOVERY, **({"hideat": w3c(c["deleteat"])} if "deleteat" in c else {}))
    usable = {c["_id"] for c in st["coaches"] if c.get("state", "active") == "active"}
    return _json({"coachlist": [entry(c) for c in st["coaches"]],
                  "defaultcoachid": st["defaultcoachid"] if st["defaultcoachid"] in usable else ""})


def ep_new_team(slot, query, body):
    # POST /coach/<slot>/new/step/3 {"id": teamid, "spids": [...]}: the client passes this
    # body on as the new club and reads data.team.players ("could not take the random
    # players!" otherwise). Built from gen_teams.py's roster file for that team.
    req = json.loads(body or b"{}")
    teamid = int(req.get("id") or 0)
    # Compare as text: gen_teams numbers players/spids as ints and the canned responses files do
    # too, but a club with a hand-written lineup (config/squads.json, currently Real Madrid) gets
    # its squad.positions from modules.tournaments.apply_lineup, where every spid is a string. A
    # type-strict filter therefore dropped all 18 slots and the client threw AS3 #1010 in
    # PlayerListUtil.createPlayerList (new account -> quick creation -> Real Madrid, 2026-12-03).
    chosen = {str(s) for s in req.get("spids") or ()}
    team = roster(teamid)["team"]
    players = [p for p in team["players"] if str(p["spid"]) in chosen]
    positions = [p for p in team["squad"]["positions"] if str(p["spid"]) in chosen]
    if players and positions:
        team["players"] = players
        team["squad"]["positions"] = positions
    # else: the body named cards this club no longer fields -- keep the whole roster rather than an
    # XI-less squad, which the client draws with AS3 #1010
    fix_formation(team, teamid)
    st = _state(); st["teams"][str(slot)] = team; _save(st)
    return _json({"result": True, "team": team})


def ep_create_coach(slot, query, body):
    # POST /coach/<slot> {"id": teamid, "coachName"}: needs body.result
    req = json.loads(body or b"{}")
    st = _state()
    purge_deleted_coaches(st)
    st["coaches"] = [c for c in st["coaches"] if c["slot"] != slot] + [{
        "_id": coach_id(slot), "slot": slot, "name": req.get("coachName", ""), "state": "active",
        # StartupCoachCreationScreen.initializeMyCoach reads teamvalue.val, levelinfo.level, summary
        "teamid": req.get("id"), "teamvalue": {"val": 0}, "levelinfo": {"level": 1}, "summary": {},
        "appat": w3c(time.time()),  # coach_me career.appat: the manager's start date
        "ep": ECONOMY["start_ep"]}]  # (managers made before keep START_EP, the default for no "ep")
    _save(st)
    return _json({"result": True})


# Deleting a manager (StartupCoachCreationScreen > Delete): PUT /coach/<slot>/postponed puts it in
# state "postpone" until hideat; "Kembalikan manager" = DELETE /coach/<_id>/postponed undoes it.
# Once hideat has passed CoachUtil.shouldDeleteCoach shows the slot as free ("Buat manager baru").
COACH_RECOVERY = 300  # s a deleted manager can still be restored (the real game: 72 h)


def purge_deleted_coaches(st):
    """Drop managers whose restore time is over, with their club. The account-wide club data
    (league, cups, market offers, last match, trade) belongs to the default manager's club."""
    gone = [c for c in st["coaches"] if c.get("state") == "postpone" and c.get("deleteat", 0) <= time.time()]
    ds = _default_slot(st) if gone else 0  # Market offers are each manager's own (slot_offers)
    for c in gone:
        st["coaches"].remove(c)
        st["teams"].pop(str(c["slot"]), None)
        st["offers"] = [o for o in st.get("offers", []) if o.get("slot", ds) != c["slot"]]
        if c["_id"] == st["defaultcoachid"]:
            st["defaultcoachid"] = ""
            for k in ("league2", "cups", "match", "trade", "club"):
                st.pop(k, None)
    if not st.get("offers"):
        st.pop("offers", None)
    return gone


def ep_coach_postponed(key, query, body):
    """PUT /coach/<slot>/postponed: delete a manager; DELETE /coach/<_id>/postponed: restore it."""
    st = _state()
    purge_deleted_coaches(st)
    c = next((c for c in st["coaches"] if key in (str(c["slot"]), c["_id"])), None)
    if c is None:
        reply = {"result": False, "reason": "already removed"}  # restore: COACH_CREATION_RESTORE_ERROR
    elif json.loads(body or b"{}").get("_method") == "DELETE":
        c["state"] = "active"
        c.pop("deleteat", None)
        reply = {"result": True}
    else:
        c["state"] = "postpone"
        c["deleteat"] = time.time() + COACH_RECOVERY
        reply = {"result": True}
    _save(st)
    return _json(reply)


POS_SUB = 28  # Enums.PLAYERPOSITION: 0..27 pitch positions, 28 SUB, 29.. RESERVE


# OptionManager.applySoundSetting hands native volume * Master (each 0..10) for Commentary,
# PAVolume, PlayerCalls, SFX, Crowd and BGM; a missing key is NaN = silent (no music).
SOUND_DEFAULTS = {"Master": 10, "Commentary": 10, "PAVolume": 10, "PlayerCalls": 10, "SFX": 10, "Crowd": 10, "BGM": 10}

# Opsi > Kamera setting (OptionCameraSettingScreen) shows and steps OptionManager.cameraOption
# as-is: Camera 0..6 (F3..F9: TELE_BROADCAST, TELE, COOP, DYNAMIC, ENDTOEND, PRO, BROADCAST),
# CamDetail (Customise off/on), CamHeight/CamZoom (0..20, the custom gauges of every camera but Pro) and
# CamProZoom/CamProSpeed/CamProSwing (0..20, Pro only). OptionManager fills none of them: a
# missing key showed no value and could not be stepped (NaN + 1, issue #24). Defaults are
# OptionManager.OPTION_DEFAULT_CAM_* (10); Camera 0 = what native got from the missing key.
CAMERA_DEFAULTS = {"Camera": 0, "CamDetail": 0, "CamHeight": 10, "CamZoom": 10,
                   "CamProZoom": 10, "CamProSpeed": 10, "CamProSwing": 10}

# Opsi > Kontrol (OptionControlSettingScreen) edits OptionManager.controlOption in place and
# Konfirmasi applies it (applyControlSetting -> native onOptionControlSettingChanged) and sends it
# back. With no controlOption it edits a throwaway copy, so key changes were never applied or
# saved; with {} (no key lists) the native input thread crashes. So /account always carries a full
# one: the screen's own defaults (Controller 0 = keyboard; OptionManager.setDefaultControllerSetting,
# slots 5-8 copied from 1-4 like the screen does). Key codes are Flash keyCodes, 256-258 mouse.
_WASD = [87, 65, 68, 83, 81, 90, 67, 69]
_ARROWS = [38, 40, 37, 39, 256, 257, 258]
_KEY_ATT = (_WASD, _WASD, [69, 65, 68, 83, 81, 90, 67, 87], [80, 75, 186, 76, 73, 190, 191, 79])
_KEY_DEF = (_WASD, [87, 65, 83, 81, 68, 90, 67, 69], _KEY_ATT[2], _KEY_ATT[3],
            [87, 65, 68, 32, 81, 90, 67, 69], [87, 65, 83, 32, 68, 90, 67, 69],
            [69, 65, 68, 32, 81, 90, 67, 87], [80, 75, 186, 32, 73, 190, 191, 79])
_KEY_MOV = (_ARROWS, _ARROWS, _ARROWS, [87, 83, 65, 68, 256, 257, 258])
_JOY = ([4, 3, 2, 1, 5, 7, 6, 8], [4, 2, 3, 1, 5, 6, 8, 7], [4, 3, 2, 1, 5, 7, 6, 8])
_JOY_MOV = ([9, 11, 10], [9, 11, 10], [11, 9, 10])
CONTROL_DEFAULTS = {"Controller": 0, "Type": 0,
                    **{f"KeyAttType{i + 1}": _KEY_ATT[i % 4] for i in range(8)},
                    **{f"KeyDefType{i + 1}": _KEY_DEF[i] for i in range(8)},
                    **{f"KeyMovType{i + 1}": _KEY_MOV[i % 4] for i in range(8)},
                    **{f"Joy{k}Type{i + 1}": (_JOY_MOV if k == "Mov" else _JOY)[i] for k in ("Att", "Def", "Mov") for i in range(3)}}


# Each device's own preset (issue #32, user's report: keyboard "FO2 New", gamepad "Wing" kept
# resetting each other). controlOption holds ONE Type, the preset of the device in use: keyboard
# 0..7 (FO2, FO2 Baru, FO3, FO3 Tangan kiri; +4 = the same with "Pergantian pemain terpisah"),
# gamepad 0..2 (Default, Tipe W, DPAD). The Kontrol screen remembers the other device's preset
# only while it is open: its first device switch in a visit sets Type 0
# (OptionControlSettingScreen.onControllerSelectorChanged, _lastTypeChoice -1). So the server keeps
# st["controlType"] {device: last preset} and gives a device its preset back when a Konfirmasi
# switched to it with that reset (Type 0 and its preset-0 keys untouched), or with a Type out of
# its range (the beginner's guide flips Controller and keeps the other device's Type). The reply
# carries it into OptionManager (the screen shows it next time; native gets it at the next match
# start, ZoneManager.startBE -> applyControlSetting). controlOption itself keeps the client's shape:
# native onOptionControlSettingChanged gets the whole object (it ignores other fields).
# The reporter still saw the default after a switch (it only came back after Konfirmasi), so
# tools/control_presets.py patches the screen: a switch takes the new device's preset from
# controlOption.selectedIndex (keyboard) or .index (gamepad), leaves the old one's there and sets
# .selected; the server fills both from st["controlType"] and keeps what comes back. Those names
# are the screen's own (its constant pool has them), so the patch keeps the handler's length.
CONTROL_TYPE_MAX = {0: 7, 1: 2}
CONTROL_PRESET_FIELDS = {0: "selectedIndex", 1: "index"}
CONTROL_SWAPPED = "selected"  # set by the patched screen on a switch: its Type is the player's choice


def remember_control_type(st, ctl, prev, swapped=False):
    """ctl (a complete controlOption from the client) with this device's remembered preset when
    the screen reset it (see CONTROL_TYPE_MAX); prev = the controlOption saved before. A patched
    screen (swapped) never resets it, so its Type stays, preset 0 included."""
    types = st.setdefault("controlType", {})
    pc, pt = prev["Controller"], prev["Type"]
    for d in (pc, 1 - pc):  # a Type out of prev's range is the other device's (a guide flip)
        if 0 <= pt <= CONTROL_TYPE_MAX.get(d, 0):
            types.setdefault(str(d), pt)
            break
    c, t = ctl["Controller"], ctl["Type"]
    top = CONTROL_TYPE_MAX.get(c, 0)
    keys = lambda o: [o.get(f"{'Key' if c == 0 else 'Joy'}{k}Type1") for k in ("Att", "Def", "Mov")]
    # not a remap of preset 0: its keys as before, or as Initialize sets them (it leaves Type alone)
    reset = not swapped and c != prev["Controller"] and t == 0 and keys(ctl) in (keys(prev), keys(CONTROL_DEFAULTS))
    if reset or not 0 <= t <= top:
        t = types.get(str(c), 0)
    t = t if 0 <= t <= top else 0
    types[str(c)] = t
    return {**ctl, "Type": t}


def control_option_ok(c):
    """True if `c` has every controlOption field with the right shape (ints, non-empty int lists)."""
    def ok(v, want):
        if isinstance(want, list):
            return isinstance(v, list) and bool(v) and all(isinstance(x, int) for x in v)
        return isinstance(v, int)
    return isinstance(c, dict) and all(ok(c.get(k), v) for k, v in CONTROL_DEFAULTS.items())


def account_option():
    """The account's `option`: responses/account_base.json's, with the options the client saved
    through PUT /account/option layered over it."""
    with open(os.path.join(RESPONSES, "account_base.json"), encoding="utf-8") as f:
        opt = json.load(f)["option"]
    opt.update(_state().get("option", {}))
    opt["soundOption"] = {**SOUND_DEFAULTS, **(opt.get("soundOption") or {})}
    # a gauge stepped while it was NaN came back as null/NaN: such a value gets the default
    opt["cameraOption"] = {**CAMERA_DEFAULTS, **{k: v for k, v in (opt.get("cameraOption") or {}).items()
                                                 if isinstance(v, (int, float)) and math.isfinite(v)}}
    if not control_option_ok(opt.get("controlOption")):
        opt["controlOption"] = CONTROL_DEFAULTS
    c = opt["controlOption"]
    types = _state().get("controlType") or {}
    if not 0 <= c["Type"] <= CONTROL_TYPE_MAX.get(c["Controller"], 0):  # saved before issue #32's fix
        c = {**c, "Type": types.get(str(c["Controller"]), 0)}
    # each device's preset for the patched Kontrol screen (tools/control_presets.py)
    pick = lambda d: c["Type"] if d == c["Controller"] else types.get(str(d), 0)
    opt["controlOption"] = {**c, **{f: pick(d) if 0 <= pick(d) <= CONTROL_TYPE_MAX[d] else 0
                                    for d, f in CONTROL_PRESET_FIELDS.items()}}
    return opt


def ep_account(query, body):
    """GET /account (AccountProxy.accountData)."""
    with open(os.path.join(RESPONSES, "account_base.json"), encoding="utf-8") as f:
        acc = json.load(f)
    acc["option"] = account_option()
    if missions_cfg()["enabled"]:  # the Quest window's menu button (missions)
        acc["features"].setdefault("freeroambuttons", {})["quest"] = {}
    # Multiple > Persahabatan's buttons (MultiplayQuickMatchScreen.checkMatchFeature reads
    # featuresAt("/friendlymatch"); none = an empty screen): against AI, see room_kind
    acc["features"]["friendlymatch"] = {"quickmatch": {}, "randommatch": {}, "custommatch": {}}
    acc["features"].setdefault("esports", {})["regionalleague"] = {}  # King of the Hill (issue #36)
    acc["features"]["boxingday"] = {}  # the lobby's Arena and Survival buttons (MenuScreen.initBoxingday)
    if live_boost():  # Tim > Live Boost (the Team of the Week)
        acc["features"].setdefault("livecenter", {})["boost"] = {}
    # guides = the Beginner's Guide chapters done (BeginnersGuideManager.isChapterCompleted). Until
    # "setcontroller" is done MenuScreen.onFreeRoamLoadingFinished starts that guide instead of
    # attaching the chat window, so the top bar's chat button did nothing (user: "global chat belum
    # ada"); the controller is chosen in Opsi anyway
    acc["guides"] = sorted({*acc.get("guides", []), "setcontroller"})
    return _json(acc)


def ep_account_option(query, body):
    """PUT /account/option {soundOption, screenOption, controlOption, chatHotKeyOption, aiOption,
    cameraOption} (Opsi > Konfirmasi, leaving a match). A controlOption is kept only when it is
    complete (see CONTROL_DEFAULTS); otherwise the one saved before stays.
    The reply must carry the saved options as resources[0].body (AccountCommand.saveGameOption
    sets accountProxy.gameOptions from it, and that runs OptionManager.setOptions, which also
    takes the backup restoreOptions goes back to on every zone change). With no resources the
    callback threw TypeError #1010, so entering or leaving a match put back the options from
    login: keyboard instead of the gamepad, the old camera (issue #21)."""
    req = json.loads(body or b"{}")
    st = _state()
    old = st.get("option", {}).get("controlOption")
    st["option"] = {k: v for k, v in req.items() if k.endswith("Option") and k != "controlOption"}
    ctl = req.get("controlOption") if control_option_ok(req.get("controlOption")) else old
    if ctl is not old:  # a new one from the client: each device keeps its own preset (issue #32)
        extra = (*CONTROL_PRESET_FIELDS.values(), CONTROL_SWAPPED)
        sent = {k: ctl.get(k) for k in extra}
        ctl = {k: v for k, v in ctl.items() if k not in extra}  # account_option adds them again
        ctl = remember_control_type(st, ctl, old if control_option_ok(old) else CONTROL_DEFAULTS,
                                    sent[CONTROL_SWAPPED] is True)
        d = 1 - ctl["Controller"]  # the other device's preset as the screen left it
        v = sent[CONTROL_PRESET_FIELDS[d]]
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= CONTROL_TYPE_MAX[d]:
            st["controlType"][str(d)] = v
    if ctl:
        st["option"]["controlOption"] = ctl
    _save(st)
    return _json({"result": True, "resources": [{"uri": "/account/option", "body": account_option()}]})


def squad_captain(sq, players, requested=None):
    """The captain must be one of the 11 starters, like squad.kickers. PlayerListUtil's
    default selection (Formasi) and the Peran panel only match a captain inside the XI:
    a captain left on the bench leaves both with no selection.

    Keep an existing starter. Otherwise fall back to the best-rated outfield starter
    (gen_teams.compose's rows[0] default, never the keeper). `requested` is the id from
    a PUT; an id outside the XI is ignored instead of being stored.
    """
    slots = [(str(s.get("id") or s["spid"]), s.get("pos", POS_SUB))
             for s in sq.get("positions") or []]
    xi = [pid for pid, pos in slots if pos < POS_SUB]
    if not xi:
        return ""
    capt = str(requested) if requested is not None else str(sq.get("captain") or "")
    if capt in xi:
        return capt
    card = {iid(p): p for p in players}
    pool = [pid for pid, pos in slots if pos < POS_SUB and pos != 0] or xi
    return max(pool, key=lambda pid: player_ovr(card[pid]) if pid in card else -1)


def apply_squad(team, req):
    """Save a squad PUT {squad:{positions,formation,workrate}, kickers, captain} (instance ids)
    to a stored team. A client still holding old instance ids (e.g. from before a card
    migration) must not wipe the XI: False, team unchanged, unless it has 11 known starters."""
    sq = req.get("squad") or {}
    spid_of = {iid(p): p["spid"] for p in team["players"]}
    positions = [{"id": str(p["id"]), "spid": spid_of[str(p["id"])], "pos": p["pos"],
                  **({"starting": p["starting"]} if p.get("starting") else {})}
                 for p in sq.get("positions") or [] if str(p.get("id")) in spid_of and p.get("pos", 99) <= POS_SUB]
    if sum(p["pos"] < POS_SUB for p in positions) != 11:
        return False
    idx = req.get("presetidx")
    if isinstance(idx, int) and 0 <= idx < PRESET_SQUADS and idx != team.get("presetidx", 0):
        # a switch to another of Squad A / B / C (SquadScreenHandler sends the picked one with
        # its presetidx): the squad being left keeps its slot
        saved = (team.get("presets") or []) + [None] * PRESET_SQUADS
        saved[team.get("presetidx", 0)] = copy.deepcopy(team["squad"])
        team["presets"], team["presetidx"] = saved[:PRESET_SQUADS], idx
    team["squad"]["positions"] = positions
    for k in ("formation", "workrate"):
        if k in sq:
            team["squad"][k] = sq[k]
    # a captain outside the 18/11 (a stale save, or a client that sends the sub) would
    # leave Formasi's auto-selection and the Peran panel empty: keep it inside the XI
    team["squad"]["captain"] = squad_captain(team["squad"], team["players"], req.get("captain"))
    if req.get("kickers") and all(str(k) in spid_of for k in req["kickers"] if k):
        # a slot per KICKER_TYPES entry: dropping an empty one shifted the penalty taker (issue #8)
        team["squad"]["kickers"] = [str(k) if k else "" for k in req["kickers"]][:KICKERS]
    return True


def ep_coach_squad(query, body):
    """PUT /coach/me/squad {squad:{positions,formation,...}, kickers, captain} from Tim > Formasi."""
    st = _state(); slot = _default_slot(st); team = st["teams"].get(str(slot))
    if team is not None and apply_squad(team, json.loads(body or b"{}")):
        _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


def ep_match_squad(mid, side, query, body):
    """PUT /match/<id>/side/<side>/squad {squad, kickers, captain} from the pre-match squad screen
    (SquadScreenHandler.sendSquadToServer: a swap, a sub, a formation). It had no handler, so the
    generic {result: true} brought no new squad back and every change undid itself (issue #16).
    My side is rebuilt from the submitted squad and comes back in the match resource, which the
    screen reads (side.<mine>.team.squad). result false shows reason.

    A tweak to MY OWN club is for this match only: it is applied to a copy of the match side,
    never to st["teams"] (Tim > Formasi has its own PUT). Otherwise the league's pre-match screen
    silently overwrote the club's saved XI. A FIXED side has no stored club to fall back on, so
    its tweak is kept for the next round instead: a tournament nation on the cup
    (cup["lineup"], see stored_lineup), an exhibition's other club on the match side itself --
    otherwise the World Cup match started with my club's 4-4-2 (2026-11-26). A scope-"club" cup
    (a Champions League) coaches my own club, so it takes the same no-write branch as the league.
    """
    st = _state(); slot = _default_slot(st); match = st.get("match") or {}
    s = (match.get("side") or {}).get(side) if match.get("id") == mid else None
    if not s or not s["players"]:
        return _json({"result": False, "reason": "PLAYERLIST_CHANGEPLAYER_FAIL_POPUP_INFO_UNUSABLEPLAYER"})
    req = json.loads(body or b"{}")
    cp = st.get("cup_pending") or {}
    cup = (st.get("cups") or {}).get(cp.get("cupid") or "") if cp.get("id") == mid else None
    lp = st.get("ladder_pending") or {}
    ranked = lp.get("id") == mid
    is_ladder = ranked and lp.get("kind") == "ladder"
    is_koth = ranked and lp.get("kind") == "koth"
    exhibition = match.get("type") == "Exhibition_PvP"  # the club of that side, not mine
    if cup is not None:
        excl = discipline_suspended(cup)
    elif is_ladder:
        excl = discipline_suspended(ladder_discipline_state(st, "ladder_discipline"))
    elif is_koth:
        excl = discipline_suspended(es2_discipline_state(st))
    elif (match.get("type") or "").startswith("League"):
        excl = discipline_suspended((st.get("league2") or {}).get("discipline"))
    else:
        excl = set()
    # SquadScreenHandler.onSwapPlayers() sends the swapped instance ids straight to the server
    # without calling SquadUtil.isRejectedPlayer(), so a suspended or red-injured card in the
    # reserve list would otherwise silently replace a starter (and fill_squad's exclude then
    # shifted slots). Refuse the PUT so the client's own callback shows the native popup instead.
    # Keep the ledger in sync with ladder_match(): only ladder / koth use ranked / es2, while
    # friendly / vscom / quick / boxing matches built through ladder_pending use the bare ledger.
    injury_kind = "ranked" if is_ladder else "es2" if is_koth else "league"
    side_players = s["team"].get("players") or []
    bad = set(excl) | unusable_injury_spids(side_players, injury_kind)
    spid_of = {str(p.get("id")): str(p.get("spid")) for p in side_players}
    if bad and any(spid_of.get(str(p.get("id"))) in bad
                   for p in (req.get("squad") or {}).get("positions") or []):
        return _json({"result": False,
                      "reason": "PLAYERLIST_CHANGEPLAYER_FAIL_POPUP_INFO_UNUSABLEPLAYER"})
    if cup is not None and not cup_uses_own_club(cup):
        team = cup_lineup_side(cup, req, st)
        if team is None:
            return _json({"result": False,
                          "reason": "PLAYERLIST_CHANGEPLAYER_FAIL_POPUP_INFO_UNUSABLEPLAYER"})
    else:
        # My own club (league, club cup): copy the side so apply_squad's XI / captain / kickers
        # only live on this match. The saved club squad is left alone. An exhibition's side is
        # already a detached copy of the other club, so it can be edited in place.
        team = s["team"] if exhibition else copy.deepcopy(s["team"])
        if not exhibition:
            # owned_team() strips `team2` from the side's cards (the client identifies Tim
            # Cadangan by the absence of `state`). Rebuilding the already-converted side
            # through match_side() -> owned_team() would promote every Tim Cadangan card to
            # `state="first"`, so restore the stored flags before the rebuild.
            stored = (st.get("teams") or {}).get(str(slot)) or {}
            second = {iid(p) for p in stored.get("players") or [] if p.get("team2")}
            for p in team.get("players") or ():
                if iid(p) in second:
                    p["team2"] = True
        if team is None or not apply_squad(team, req):
            return _json({"result": False,
                          "reason": "PLAYERLIST_CHANGEPLAYER_FAIL_POPUP_INFO_UNUSABLEPLAYER"})
    # A pre-match swap/formation must not re-roll the whole XI's HUD condition. Every branch
    # above rebuilds the side (cup_lineup_side from the raw squad, a club from a deep copy) and
    # match_side()->roll_match_conditions() then randomises EVERY card.
    # Carry the already-rolled condition back by instance id as `conditiongrade` (roll_match_
    # conditions prefers `saved`), plus a condition-fix `buffs` marker if one was applied.
    prev = {iid(p): p for p in (s["team"].get("players") or ())}
    for p in team.get("players") or ():
        old = prev.get(iid(p))
        if old is None:
            continue
        if old.get("condition") is not None:
            p["conditiongrade"] = old["condition"]
        if "buffs" in old:
            p["buffs"] = old["buffs"]
    s.update(match_side(team, s["team"]["teamid"], s["players"][0], s["tactics"],
                        st=st, cup=cup, exclude_spids=bad, badge_trigger=cup is not None,
                        injury_kind=injury_kind),
             ready=s["ready"])
    if exhibition:
        s["team"]["teamcolors"] = []
    _save(st)
    return _json({"result": True, "resources": [{"uri": f"/match/{mid}", "body": match}] + coach_me_resources(st, slot)})


def ep_match_condition_fix(mid, itemid, query, body):
    """POST /match/<mid>/condition/<itemid>/use from SquadPlayerConditionFixPopup.

    The pre-match squad screen sends {"side": "left"|"right", "targetid": <card iid>}; itemid is
    the potion from STATICVALUES.condition_item_setting. It raises the target card's HUD-grade
    `condition` and/or `stamina` on the match side, consumes one copy of the potion from the
    coach's bag, and returns the before/after grades plus the running per-match use count that
    the popup displays (conditionFixCount vs limit.condition_item_limit).

    Only a side with real bag cards is editable: a fixed/system side (a tournament nation or an
    exhibition opponent) has no cards to change, so it is refused. Stored club cards are not
    touched -- like a squad tweak this is for this match only; the next kickoff rolls a fresh
    condition. A missing/invalid card or item returns result false with the client's own tooltip.
    """
    st = _state(); slot = _default_slot(st); coach = my_coach(st)
    match = st.get("match") or {}
    if match.get("id") != mid or int(itemid) not in CONDITION_ITEMS:
        return _json({"result": False, "message": "CONDITIONITEM_NOTUSED_TOOLTIP2"})
    req = json.loads(body or b"{}")
    side, target = req.get("side"), str(req.get("targetid") or "")
    if side not in ("left", "right") or not target:
        return _json({"result": False, "message": "CONDITIONITEM_NOTUSED_TOOLTIP3"})
    s = (match.get("side") or {}).get(side) or {}
    cards = (s.get("team") or {}).get("players") or []
    p = next((c for c in cards if iid(c) == target), None)
    if p is None:
        return _json({"result": False, "message": "CONDITIONITEM_NOTUSED_TOOLTIP3"})
    it = next((i for i in coach.get("items", []) if i["itemid"] == int(itemid) and i["remains"] > 0), None)
    if it is None:
        return _json({"result": False, "message": "CONDITIONITEM_NOTUSED_TOOLTIP2"})
    used = int((match.get("conditionfix") or {}).get("used") or 0)
    if used >= CONDITION_FIX_LIMIT:
        return _json({"result": False, "message": "CONDITIONITEM_NOTUSED_TOOLTIP1"})
    eff = ITEMS[int(itemid)][3]
    want = eff.get("condition")
    before = p.get("condition")
    if int(itemid) in CONDITION_POTION_ITEMS:
        want = roll_condition_grade(int(itemid), int(before or 0))
    elif want == "random":  # a random-grade potion: roll any of the five HUD grades
        want = random.choice(tuple(CONDITION_GRADE_WEIGHTS))
    if isinstance(want, int):
        cur = int(before or 0)
        if cur >= 5:  # already 极佳: no potion can improve the card
            return _json({"result": False, "message": "CONDITIONITEM_NOTUSED_TOOLTIP4"})
        p["condition"] = max(cur, want)  # never downgrade; the potion is consumed either way
        p.pop("conditiongrade", None)  # a fixed grade wins over the roll at the next rebuild
    after = p.get("condition")
    if "stamina" in eff:  # full bar, both the match HUD and the long-term value the client reports
        bar = round(max(0.0, min(1.0, float(eff["stamina"]))), 6)
        # An orange injury caps the playable bar at 50% for its whole duration.
        p["stamina"] = min(bar, 0.5) if STAMINA_ENABLED and int(p.get("injurytype") or 0) == 2 and p.get("injured") else bar
        p["longTermStamina"] = bar
    # PlayerListItemTeamColorRenderer.getConditionName() appends "_Buff" to the status frame
    # whenever `_data.buffs != null`. Only a potion that actually changes the HUD grade gets
    # this marker; a stamina-only item (6012) leaves the condition icon alone. Mark ONLY the
    # card used here -- match_side() must not set it on every card (that lit all 18).
    # Our potions are CONDITION_FIX, so the popup's other reader (Boolean(buffs) && type ==
    # CONDITION_RANDOM) does not disable anything.
    if "condition" in eff:
        p["buffs"] = []
    it["remains"] -= 1
    if not it["remains"]:
        coach["items"].remove(it)
    match.setdefault("conditionfix", {})["used"] = used + 1
    _save(st)
    # Reply with the full match, not push_match(): the latter trims team.players to the 18
    # squad slots to stay under the 64 KB push limit, which made the pre-match squad list
    # lose all reserve cards right after using a condition potion. Squad PUT returns the
    # full match too; only the actual messenger pushes need the trimmed copy.
    return _json({"result": True, "usedcount": used + 1,
                  "condition_before": before, "condition_after": after,
                  "resources": [{"uri": f"/match/{mid}", "body": match}] + coach_me_resources(st, slot)})


KICKERS = 5  # squad.kickers slots, Enums.KICKER_TYPES: left corner, right corner, free kick, penalty, free kick 2


def ep_team_role(kicker, query, body):
    """PUT /game/my/team/captain {id} and PUT /game/my/team/kickers/<KICKER_TYPES index> {id}
    from Tim > Peran (TeamManagementPlayerRolesTabPage.onPlayerSelect; issue #8: both were
    missing, so a new captain or penalty taker was never saved). id = a card instance of my club."""
    req = json.loads(body or b"{}")
    st = _state(); slot = _default_slot(st); team = st["teams"].get(str(slot))
    pid = str(req.get("id"))
    if team is None or pid not in {iid(p) for p in team["players"]}:
        return _json({"result": False})
    sq = team["squad"]
    if kicker is None:
        # the Peran picker must not make a bench card captain: Formasi's default
        # selection and the role screen read only the XI
        xi = {str(s.get("id") or s["spid"]) for s in sq["positions"] if s.get("pos", POS_SUB) < POS_SUB}
        if pid not in xi:
            return _json({"result": False})
        sq["captain"] = pid
    else:
        sq["kickers"] = ([str(k) for k in sq.get("kickers") or []] + [""] * KICKERS)[:KICKERS]
        sq["kickers"][kicker] = pid
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


def safe_lineup(team, rebuild):
    """Drop engine-less cards a hand-written lineup re-added (gen_teams.drop_unsafe_cards),
    then regenerate when fewer than eleven starters remain. Shared by roster() and the cup
    path so the XI floor is checked the same way in both."""
    gen_teams.drop_unsafe_cards(team)
    sq = team.get("squad") or {}
    if sum(1 for s in sq.get("positions", ()) if s.get("pos", 0) < POS_SUB) < 11:
        return rebuild()
    return team


def roster(teamid, min_players=0):
    """{summary, team} of a club: the gen_teams.py roster file if there is one (2017 squads, so
    not while 26 LIVE is the current season), else built the same way straight from fifadb.

    A national team id resolves here too, by nationality: a nation's cards are filed at its
    players' clubs, and the 14W set lost nationalteamid on 547 of 1040 cards (Italy keeps 4 of
    them), so the teamid lookup builds nothing at all -- Italy falls back here, and it is what
    the cup picker's wheel was missing Brazil for.

    A club is laid out in the shape the client gives it (club_formation) instead of the generated
    4-4-2, and one with a hand-written lineup in config/squads.json gets that too -- so a league AI
    side lines up like the club does, not 4-4-2 with the best-rated players wherever they fit."""
    from modules import tournaments  # local: the module imports this one
    sources = tournaments.league_card_sources(teamid)
    f = os.path.join(RESPONSES, f"static_info_authentic_team_all_{teamid}.json")
    canned = None
    # An explicit card_sources config must win over the canned 2017 roster file.
    if (not sources and os.path.isfile(f)
            and gen_teams.CURRENT_SEASON == gen_teams.LEGACY_SEASON):
        if not club_formation(teamid):
            with open(f) as fh:
                return json.load(fh)
        # A club with its own shape can do better than the canned 4-4-2 (same cards: identical for
        # Barcelona / Real Madrid / Juventus, 1-4 apart elsewhere): generate the squad instead, but
        # keep the file's summary -- its ovr / teamgrade are what the league screens show, and the
        # generated client-rating numbers are ~1.5 stars lower.
        canned = f
    with closing(_db()) as c:
        # The client's formations.json is the first choice for every side, club or nation; a team
        # with no row there falls back to the generated 4-4-2. A national side no longer gets a
        # forced 4-4-2 -- its formation (e.g. Germany 4-2-3-1(2)) is the shape its cards are laid
        # out in. apply_configured_lineup below still overrides it when squads.json has an entry.
        form = club_formation(teamid)
        t = (gen_teams.team(c, teamid, sources=sources, formation=form,
                            min_lines=formation_lines(form) if form else None)
             or gen_teams.team(c, teamid, sources=sources, national=True, by_nation=True))
        too_small = t is not None and min_players and len(t["team"].get("players") or []) < min_players
        if t is None or too_small:
            # A few clubs (e.g. Ajax 245) have fewer than 11 current-season cards after
            # de-duplication, so gen_teams.team returns None and the caller gets an empty
            # squad -- the exhibition picker's ExhibitionTeamSelectFormation.data() then
            # dereferences players[0] and throws #1010. Others (e.g. PSV 247) have just enough
            # for a XI: the formation renders, but ExhibitionPlayerdisplaylist pages a
            # five-slot substitute wheel over players[11..15], so a <16-man squad makes it
            # dereference an undefined player and throw #1010 there instead. Fall back to the
            # club's cards from every season (allseason), which fills a full bench; min_players
            # is opt-in so league AI / ladder / team-change callers keep their normal XI-size
            # roster and their current-season card purity. The explicit card-source config
            # still wins whenever it has enough cards of its own.
            # Drop EXCLUDED_SEASONS (the WC-2014 set): allseason would otherwise drag those
            # tournament cards into a club squad via the former-player career path. The list
            # is the one central constant in gen_teams; tournament card sources never opt in.
            fallback_src = [{"allseason": True, "exclude_seasons": gen_teams.EXCLUDED_SEASONS}]
            fallback = (gen_teams.team(c, teamid, sources=fallback_src, formation=form,
                                       min_lines=formation_lines(form) if form else None)
                        or gen_teams.team(c, teamid, sources=fallback_src))
            if fallback is not None:
                t = fallback
    if t and canned:
        try:
            with open(canned) as fh:
                t["summary"] = (json.load(fh) or {}).get("summary") or t["summary"]
        except (OSError, ValueError):
            pass
    if t:
        apply_configured_lineup(t["team"], teamid)  # gen_teams.team hands back {summary, team}

        def rebuild():
            with closing(_db()) as c:
                fresh = gen_teams.team(c, teamid, sources=sources)
            return (fresh["team"] if fresh and sum(1 for s in fresh["team"]["squad"]["positions"]
                                                  if s.get("pos", 0) < POS_SUB) >= 11
                    else t["team"])

        t["team"] = safe_lineup(t["team"], rebuild)
    return t or {"summary": {}, "team": {"players": [], "squad": {"positions": [], "kickers": []}}}


def apply_configured_lineup(team, teamid):
    """config/squads.json's formation / XI / bench / numbers on a club outside a cup (a league or
    friendly AI side). The file belongs to modules/tournaments, which imports this module, so the
    import stays local; a club without an entry keeps the generated squad untouched."""
    from modules import tournaments
    if not team or tournaments.lineup_entry(None, teamid) is None:
        return team
    return tournaments.apply_lineup(team, None, teamid)


def roster_team(teamid):
    """A club as a stored team, for AI opponents. Squad queries omit cards whose engine ng row is
    missing -- the client's getBestEleven() would otherwise dereference an empty player object
    (docs/NG数据库限制.md). The player's own team comes from stored state via owned_team(), so it
    is never filtered here."""
    return roster(teamid)["team"]


UNUSABLE_INJURY_TYPE = 3  # SquadUtil.isRejectedPlayer -> needToRejectInjury: injured && injurytype >= injury_red


def unusable_injury_spids(players, kind="league"):
    """Full spids of cards with a red injury, the only injury level the client's
    SquadUtil.isRejectedPlayer() refuses to field (orange/yellow can play with a stamina cap).
    `kind` picks the mode's own fitness ledger: "" (league/cup/other), "ranked", "es2"."""
    pre = {"ranked": "ranked", "es2": "es2"}.get(kind, "")
    typ, flag = pre + "injurytype", pre + "injured"
    return {str(p["spid"]) for p in players or ()
            if p.get("spid") is not None and p.get(flag)
            and int(p.get(typ) or 0) >= UNUSABLE_INJURY_TYPE}


def match_side(raw, teamid, user=None, tactics=None, colors=False, cpu_form=False,
               st=None, cup=None, exclude_spids=None, badge_trigger=False, injury_kind="league"):
    """match.side.<left|right>: PlayerListUtil.generateCaptainFromMatchInfo reads side.team
    {teamid, squad, players}, side.players (the users: id, name, levelinfo), MatchProxy
    fetchMatchSide* read squad, tactics, ready. tactics is the preset ARRAY (as
    /game/my/tactic/all): native 0x949170 iterates it ({id, bus, cc, def, teammentality}).

    `cpu_form` marks an AI side: roll its per-card condition/stamina BEFORE the XI is picked and
    re-pick the XI and bench by that form (see modules/player_status.select_cpu_lineup). Never
    pass it on the player's own side or on a cached roster object.
    `colors` gives an AI side the team colors its XI meets -- a Liga opponent plays with the same
    club / nation / grade bonuses my side gets (a tournament's CPU side takes them too, in
    modules/cup_api.ep_cup_match). It stays off by default because an AI side is a whole club, so
    its club color is +4 for free."""
    if cpu_form:  # roll the AI's form BEFORE the XI is picked, so selection uses the same grades
        randomize_cpu_fitness(raw, select=True)
    if user and raw and any(p.get("team2") for p in raw.get("players") or ()):
        # The pre-match squad screen renders every card in side.team.players without checking
        # `state` (PlayerListUtil.generateFormatedPlayerList / SquadScreenHandler), so Tim
        # Cadangan cards would show up as reserve players even though owned_team() marks them
        # without `state`. coach_me() still sends them for Skuad's Tim Cadangan tab; a match
        # side only carries Tim inti (keeping a team2 card that is somehow in the 18).
        in18spid = {str(s.get("spid")) for s in (raw.get("squad") or {}).get("positions") or []}
        raw = dict(raw, players=[p for p in raw["players"]
                                 if not p.get("team2") or str(p.get("spid")) in in18spid])
    ex = set(exclude_spids or ())
    if user:
        # A red injury is unusable exactly like a suspension (SquadUtil.isRejectedPlayer), but
        # lives in the fitness ledger, not discipline. Without this, fill_squad()'s spare picker
        # can auto-promote a red-injured reserve into the XI even when it was not in the saved
        # 18, and the pre-match swap PUT has to reject it separately.
        ex |= unusable_injury_spids((raw or {}).get("players"), injury_kind)
    team = owned_team(raw, cpu_card_form_score if cpu_form else None,
                      exclude_spids=ex if user else None)
    # HUD grades go on the match side only -- owned_team() (squad / market / pre-match
    # lists) keeps its float OVR multiplier. See modules/player_status.py.
    roll_match_conditions(team)
    # the 18 first, the reserves after: in a match native names a card by its player id and the
    # HUD's season badge takes the first card of that player here (tools/fo4_season.py's getSeason
    # patch), so a reserve 26 LIVE Mbappe came before the WC18 one on the pitch and showed 26 (user:
    # "Pada saat in game badge session pemain sudah sesuai?"). The pre-match screen still gets them all.
    in18 = {str(s.get("id") or s["spid"]) for s in team["squad"]["positions"]}
    team["players"].sort(key=lambda p: p["_id"] not in in18)
    # team color for the user's side always, for an AI side only when the caller asks (colors):
    # an AI side is a whole club, so its club color is +4 for free. teamid first, because
    # active_teamcolors lists the side's own club before the ones its cards came from.
    team["teamid"] = teamid
    team["teamcolors"] = active_teamcolors(team) if (user or colors) else []
    if user:  # my working staff: native boosts the players from these two lists
        team.update(staff_match(staff_team(raw)))
    # the pre-match screens' squad list (Attr) shows each rating without team color (card, grade,
    # level at his slot), so do their FW / MF / DF bars (user: "Hitungan stats home tidak sesuai
    # dengan skuad": 86 over a list of 79-83); the colors and staff still apply in the match
    team.update(teamid=teamid, summary=team_summary(dict(team, teamcolors=[], staffroles=[]), teamid), kit=team_kit(teamid))
    for p in team["players"]:  # "Pilihan terbaik" in a Rank squad screen: SquadUtil's best-XI filter
        # SquadUtil.best-XI reads rankedcards.red/.yellow (missing field = TypeError), while
        # PlayerListDetailsItemRenderer.setData() (pre-match "details" tab) checks
        # `data.rankedcards !== undefined` and then reads .red directly: a JSON null passes
        # that check and throws #1009 for every card. An empty ledger satisfies both.
        p["rankedcards"] = {"red": 0, "yellow": 0}
        # PlayerListItemTeamColorRenderer.isShowConditionFixButton() gates the little potion
        # button on data.__conditionFixButtonVisible. The client only ever reads this field
        # (nothing assigns it), so the pre-match side's card list has to carry it.
        p["__conditionFixButtonVisible"] = True
    if user and st is not None:
        # Suspended cards stay in players[] for the pre-match list's red-card badge; they were
        # kept out of the 18 slots by exclude_spids above.
        attach_discipline_cards(team, st, cup=cup, badge_trigger=badge_trigger,
                                include_cup=cup is not None)
    if user:  # the pre-match squad screen's formation list (side.<mine>.team.formations; was empty, issue #16)
        team["formations"] = team_formations(teamid)
    # ready: a user side starts unready -- MatchController.sendReady skips the PUT .../ready
    # (no kick-off) when isMySideReady is already true; AI sides are always ready.
    return {"team": team, "squad": team["squad"], "players": [user] if user else [],
            "tactics": tactics or [default_tactic(0)], "ready": user is None, "kit": team_kit(teamid),
            # the multiplay game setting screen sends club ? club.clubname : "" to native
            # PopulateGameSettings, which reads it back with asCString (a missing one crashes)
            "club": {"clubname": ""}}


# gamesettings.halfLength, in 1/10 minute per half (the game setting screen shows
# halfLength/10*2 "menit"): 30 = a 6-minute match. From config/game_settings.json;
# FO3_HALF_LENGTH in the environment still overrides it (handled in game_settings).
HALF_LENGTH = _gs.HALF_LENGTH

# Pre-match settings (issue #31): stadium, time of day, weather, match length. Native
# ApplyGameSettings / PopulateGameSettings read gamesettings stadium, tod, weather, halfLength as
# ints. Only Multiple > Rank's game setting screen has steppers for them (MultiplayGameSettingScreen,
# each enabled by gamesettings stadiumchange / timechange / weatherchange / matchtimechange; the
# stadium list is GET /stadium/list; a change is PUT /match/<id>/gamesettings); Liga and Cup show
# them as labels only, so there they come from the player's last choice (st["matchprefs"], also
# set on the admin page's Match tab). Values, from the client's archives and fifazf:
# - a stadium needs its model, day + night textures, crowd placement, a stadiumdb entry and a DB
#   row; native does not check the id (no DB row = light type 5, no files = a broken scene).
STADIUMS_SAFE = (1, 2, 5, 13, 14, 26, 28, 29, 30, 32, 33, 34, 35, 41, 100, 112, 113, 115, 116, 135, 137,
                 147, 149, 153, 156, 157, 158, 175, 176, 178, 179, 180, 181, 182, 183, 192, 193, 194, 195,
                 196, 197, 212, 228, 229, 246, 247, 248, 249, 261, 262, 264, 265, 326, 327, 329, 330, 331,
                 332, 333, 335, 336, 337, 341, 343, 344, 345, 347, 348, 349, 355)
STADIUM_DEFAULT = 112  # the lobby's stadium: what every match used before
# - tod picks the stadium's light set: 1 day, 3 night (every stadium has only these two; 0, 2, 4
#   render as day, 5 has no files). The client's labels: 1 "Waktu" (its COMMON_TIME_DAY), 3 "Malam".
TODS = (1, 3)
# - weather: 0 clear, 1 rain, 2 snow, 3 dusk (rendered as overcast by day, sunset/dusk at night).
#   Every stadium renders all four, but the client reliably hangs loading with tod=3 + weather=3
#   (verified across stadiums/teams). Rank's stepper can select weather 3, so a night request falls
#   back to day + dusk rather than dropping the player's dusk choice; Liga/Cup label 3 as "Salju".
WEATHERS = (0, 1, 2, 3)
WEATHERS_RANDOM = (0, 1, 3)  # "random": clear, rain or dusk (snow only when picked)
WEATHERS_NIGHT_SAFE = (0, 1)  # night "random" never rolls dusk
HALF_LENGTHS = (20, 30, 40, 50, 60)  # 4, 6, 8, 10, 12 minutes: the Rank stepper's list
# balls with a model (data_2.big ball_<id>.rx3; native plays ball 88 for a missing one), a name
# Ball ids offered in the pre-match picker. Each has a name (BALL_NAME_TYPE<id> in the
# language pack), a real pre-rendered PNG icon in assets/externalAssets/balls/ and a mesh/texture in the
# Indonesian data_2.big. 39 ids qualify; 133 more meshes have a name but no icon PNG
# and are intentionally left out (they would show "NOT FOUND").
# Names are dispatched from config/ball_names.json (Indonesian batch, matching the mesh),
# so the earlier name/mesh batch mismatch (e.g. id 25) no longer applies.
BALLS = (0, 2, 3, 6, 21, 22, 23, 30, 31, 34, 39, 40, 41,
         45, 48, 62, 66, 69, 169, 173, 179, 182, 187, 254,
         255, 256, 257)
MATCH_PREFS = {"stadium": STADIUMS_SAFE + ("home", "random"), "tod": TODS + ("random",),
               "weather": WEATHERS + ("random",), "halfLength": tuple(sorted({*HALF_LENGTHS, HALF_LENGTH})), "ball": BALLS}


def match_prefs(st):
    """The player's pre-match choices: stadium id | "home" (the home club's) | "random", tod |
    "random", weather | "random", halfLength, ball. Unset defaults: stadium 112, tod/weather random
    (day/night, clear/rain/overcast), HALF_LENGTH, ball 0."""
    p = {"stadium": STADIUM_DEFAULT, "tod": "random", "weather": "random", "halfLength": HALF_LENGTH, "ball": 0}
    p.update({k: v for k, v in (st.get("matchprefs") or {}).items()
              if not isinstance(v, bool) and v in MATCH_PREFS.get(k, ())})
    return p


def apply_prematch(st, match, rnd=random, *, fixed_half_length=False):
    """A new match's stadium / tod / weather / halfLength from match_prefs, and the Rank screen's
    steppers on. Call after gamesettings.home is set ("home" = the home side's club stadium).
    Night + dusk (tod=3, weather=3) hangs the client loading, so it falls back to day + dusk.
    fixed_half_length (Rank): leave matchtimechange False so Rank's length stepper is off;
    halfLength still comes from match_prefs (the admin page / last choice), like every mode."""
    p, gs = match_prefs(st), match["gamesettings"]
    stadium = p["stadium"]
    if stadium == "home":
        stadium = club_stadium(match["side"]["left" if gs.get("home", True) else "right"]["team"]["teamid"])
    elif stadium == "random":
        stadium = rnd.choice(STADIUMS_SAFE)
    pick = lambda v, opts: rnd.choice(opts) if v == "random" else v
    tod = pick(p["tod"], TODS)
    weather = pick(p["weather"], WEATHERS_NIGHT_SAFE if tod == 3 else WEATHERS_RANDOM)
    if tod == 3 and weather == 3:  # night + dusk crashes the client: keep dusk, move to daytime
        tod = 1
    gs.update(stadium=stadium if stadium in STADIUMS_SAFE else STADIUM_DEFAULT,
              tod=tod, weather=weather, halfLength=p["halfLength"],
              ball={"id": p["ball"], "availables": list(BALLS)},  # ints: MatchProxy maps each to BALL_NAME_TYPE<id>
              # a FO3_HALF_LENGTH off the stepper's list, or Rank's fixed length, keeps the length fixed
              stadiumchange=True, timechange=True, weatherchange=True,
              matchtimechange=not fixed_half_length and p["halfLength"] in HALF_LENGTHS)


def ep_stadium_list(query, body):
    """GET /stadium/list (MatchProxy.requestStadiumInfo, read once a session): the Rank stadium
    stepper's list, [{id, name, todWeatherAvailables {"<tod>": [weather...]}}] (labelField name;
    the tod and weather steppers are built from todWeatherAvailables)."""
    return _json(stadium_choices())


def stadium_choices():
    """[{id, name, todWeatherAvailables}] of STADIUMS_SAFE by name: the client's own names (what the
    Liga/Cup screen and the match intro show), else the DB's without its "(old name)" notes."""
    names, db = client_stadium_names(), stadium_table()[0]
    rows = [{"id": s, "name": names.get(str(s)) or re.sub(r"\s*\(.*\)$", "", (db.get(s) or {}).get("name") or f"Stadium {s}"),
             "todWeatherAvailables": {str(t): list(WEATHERS) for t in TODS}} for s in STADIUMS_SAFE]
    return sorted(rows, key=lambda r: r["name"].lower())


def client_big(path, name):
    """An entry of one of the client's BIg4 archives (tools/re/bigdir.py), or None (also for a
    damaged archive: bigdir asserts and unpacks)."""
    try:
        if os.path.join(HERE, "tools", "re") not in sys.path:
            sys.path.insert(0, os.path.join(HERE, "tools", "re"))
        import bigdir
        return bigdir.read(path, name)
    except Exception as e:
        print(f"client archive {name}: {e!r}", flush=True)
        return None


def client_json(path, name):
    """A JSON object entry of a client archive, {} when missing or unreadable."""
    raw = client_big(path, name)
    try:
        d = json.loads(raw.decode("utf-8-sig")) if raw else {}
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


@functools.lru_cache(maxsize=None)
def ball_names():
    """{ball id: the client's name (BALL_NAME_TYPE<id> in its language pack)} of BALLS."""
    src = asset_path(LANG_PACK)
    s = client_json(src, LANG_ENTRY) if src else {}
    return {b: s.get(f"BALL_NAME_TYPE{b}") or f"Ball {b}" for b in BALLS}


@functools.lru_cache(maxsize=None)
def client_stadium_names():
    """{"<id>": name} of data/ui/localization/STADIUMNAMES_IND.json (Localization.STADIUMNAME)."""
    return client_json(os.path.join(GAME, "data", "ui", "localization", "ind.big"), "data/ui/localization/STADIUMNAMES_IND.json")


# The client's Indonesian strings come from the server at every start (externalAssets/
# language_ind.big, one entry LANG_ENTRY). Two labels of the game setting screens are wrong there:
# COMMON_TIME_DAY reads "Waktu" ("time") for day, and COMMON_WEATHER_DUSK reads "Malam" for weather
# 3 (overcast by day, dusk by night). The server serves a copy with LANG_FIXES (built once, again
# when the original or LANG_FIXES change: LANG_FIXED + ".key"; only those two keys use them).
# Liga/Cup's screen still shows weather 3 as "Salju": its code reuses the snow label.
# Another language's pack (FO3_LANGUAGE; Localization.loadEx: language_<locale>.big, entry
# LANGUAGESTRING_<LOCALE>.json) gets the keys it lacks: LANG_ADD's, else the Indonesian pack's
# (issue #41: the Thai one has no names for Rekrut packs 11-13 and showed STAFFPACK_NAME_11).
LANG_PACK = f"externalAssets/language_{LANGUAGE}.big"
LANG_ENTRY = f"data/ui/external/LANGUAGESTRING_{LANGUAGE.upper()}.json"
LANG_IND = ("externalAssets/language_ind.big", "data/ui/external/LANGUAGESTRING_IND.json")
LANG_ADD = {"STAFFPACK_NAME_11": "Technical Director Pack<BR>(3.0~5.0 star)",
            "STAFFPACK_NAME_12": "Premium Staff Pack<BR>(3.0~5.0 star)",
            "STAFFPACK_NAME_13": "Premium Medical Pack<BR>(1.0~3.0 star)",
            "STAFFPACK_DESC_11": 'You can get 1 technical director.<br><br><FONT color="#d8a300">Grade: 3.0~5.0 star</font>',
            "STAFFPACK_DESC_12": 'You can get 1 premium staff.<br><br><FONT color="#d8a300">Staff: fitness coach, '
                                 'technical director, head coach<br>Grade: 3.0~5.0 star</font>',
            "STAFFPACK_DESC_13": 'You can get 1 fitness coach.<br><br><FONT color="#d8a300">Grade: 1.0~3.0 star</font>',
            # Kontrak pemain's preview (issue #44; the Indonesian pack has none): {0} pieces short, {1} the contract
            "CRAFTSYSTEM_NOTICE01": "Butuh {0} player piece lagi dan {1}.",
            "CRAFTSYSTEM_NOTICE02": "Butuh {0} player piece lagi.",
            "CRAFTSYSTEM_NOTICE03": "Butuh {0}.",
            # Skuad Pinjaman (LoanSquadScreen): the Indonesian pack has only some of its labels
            "RENTAL_SQUAD_FREEROM_TITLE": "Skuad Pinjaman",
            "RENTAL_SQUAD_FREEROM_SUB_TITLE": "Sewa 11 pemain bintang bulan ini dan pakai mereka bertanding.",
            "RENTAL_SQUAD_MAIN_TITLE": "Skuad Pinjaman",
            "RENTAL_SQUAD_MAIN_SUB_TITLE_05": "Poin transfer",  # beside my scout points
            "RENTAL_SQUAD_MAIN_SUB_TITLE_06": "Batas nilai",  # under "Nilai skuad"
            "RENTAL_SQUAD_MAIN_SUB_TITLE_07": "Pilih pemain pengganti",  # the candidates' list
            "RENTAL_SQUAD_MAIN_CONFIRM_BUTTON": "Konfirmasi sewa",
            "RENTAL_SQUAD_MAIN_LIST_TITLE_05": "Status",
            "RENTAL_SQUAD_MAIN_LIST_TEXT_01": "Transfer: {0} poin",  # a rented card's row; {0} = RENTAL_COST
            "RENTAL_SQUAD_POPUP_TITLE": "Transfer pemain",  # LoanTransferPopup
            "RENTAL_SQUAD_POPUP_TEXT_02": "{0} sekarang menjadi milik klubmu.",
            "RENTAL_SQUAD_POPUP_TEXT_03": "Transfer berhasil",
            "RENTAL_SQUAD_POPUP_TEXT_04": "Nilai pemain"}
LANG_FIXES = {b'"COMMON_TIME_DAY": "Waktu"': b'"COMMON_TIME_DAY": "Siang"',
              b'"COMMON_WEATHER_DUSK": "Malam"': b'"COMMON_WEATHER_DUSK": "Mendung"',
              # Live Boost's one group (LIVEBOOST_GROUP) is the Team of the Week
              b'"LIVEBOOST_CUSTOM_2900": "Europe Weekly Best"': b'"LIVEBOOST_CUSTOM_2900": "Team of the Week"',
              # Skuad Pinjaman's tooltip, as the server runs it (rental_expire, RENTAL_POINTS)
              b'"RENTAL_SQUAD_MAIN_SUB_TITLE_11": "Transfer semua pemain sebelum masa sewa berakhir.<Br>'
              b'Jika masa sewa selesai, pemain sewaan akan di-reset ke grade 0."':
              b'"RENTAL_SQUAD_MAIN_SUB_TITLE_11": "Pemain sewaan pulang saat masa sewa berakhir.<Br>'
              b'Poin transfer didapat dari pertandingan (menang 3, seri 1). Pemain yang ditransfer '
              b'menjadi milikmu, tetapi tidak bisa dijual atau ditukar."'}
LANG_FIXED = os.path.join(HERE, "gamedata", f"language_{LANGUAGE}.big")
LANG_LOCK = threading.Lock()

def lang_missing(raw):
    """raw (a LANGUAGESTRING json) with the keys it lacks put first: LANG_ADD's, else the Indonesian pack's."""
    have = json.loads(raw.decode("utf-8-sig"))
    ind = asset_path(LANG_IND[0])
    add = {k: v for k, v in {**(client_json(ind, LANG_IND[1]) if ind else {}), **LANG_ADD}.items() if k not in have}
    if not add:
        return raw
    i = raw.index(b"{") + 1
    return raw[:i] + b"".join(json.dumps({k: v}, ensure_ascii=False)[1:-1].encode() + b"," for k, v in add.items()) + raw[i:]


def language_pack(src):
    """The path to serve for the client's language pack at src: the fixed copy, or src itself
    when it needs no fix (or the copy cannot be made: the client gets its own pack, never no reply)."""
    try:
        s = os.stat(src)
        ind = asset_path(LANG_IND[0])
        si = os.stat(ind) if ind else None
        key = repr((os.path.abspath(src), s.st_size, s.st_mtime_ns, si and (si.st_size, si.st_mtime_ns),
                    language_patches.cache_key(), sorted(LANG_FIXES.items()), sorted(LANG_ADD.items()))).encode()
        with LANG_LOCK:
            if os.path.isfile(LANG_FIXED) and os.path.isfile(LANG_FIXED + ".key"):
                with open(LANG_FIXED + ".key", "rb") as f:
                    if f.read() == key:
                        return LANG_FIXED
            raw = client_big(src, LANG_ENTRY)
            fixed = lang_missing(raw) if raw else b""
            fixed = language_patches.apply_all(fixed)
            for old, new in LANG_FIXES.items():
                fixed = fixed.replace(old, new)
            if not raw or fixed == raw:
                return src
            import bigdir  # client_big put tools/re on the path
            tmp = LANG_FIXED + ".tmp"
            os.makedirs(os.path.dirname(LANG_FIXED), exist_ok=True)
            with open(src, "rb") as a, open(tmp, "wb") as b:
                b.write(a.read())
            bigdir.patch(tmp, {LANG_ENTRY: fixed})  # stored (not RefPacked), appended
            os.replace(tmp, LANG_FIXED)
            with open(LANG_FIXED + ".key", "wb") as f:
                f.write(key)
            return LANG_FIXED
    except Exception as e:
        print(f"language pack fix: {e!r}", flush=True)
        return src


def new_match(mtype, left, right, **extra):
    """A /match/<id> resource (MatchProxy, base uri /match). MatchController.onMatchChangeReceived
    runs processMatch* over: side.X {ready, club, players, squad, team{teamid, players, captain,
    kit, summary.league}}, elo.X.rating, gamesettings {kit, ball, stadium, tod, weather,
    halfLength, difficulty}, result, reward, boostweekid, stage (created|squad|playing|canceled).
    These run inside a native->AS3 callback: a TypeError there aborts the client (0xDEAD)."""
    mid = f"{int(time.time()):08x}{os.urandom(8).hex()}"  # Mongo-style id
    lt, rt = left["team"]["teamid"], right["team"]["teamid"]
    match = {"id": mid, "type": mtype, "created": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
             "stage": "created", "side": {"left": left, "right": right},
             "elo": {"left": {"rating": 1000}, "right": {"rating": 1000}},
             # SquadPlayerConditionFixPopup counts uses from MatchProxy.conditionFixCount, which
             # the client only learns after its own /condition/<item>/use reply. Seed the match
             # resource too: a stale client-side counter must not grey out a fresh match.
             "conditionfix": {"used": 0},
             "result": None, "reward": None, "boostweekid": live_boost_weekid(),  # the client's LIVEBOOST weekid
             # native ApplyGameSettings gets this object as-is.
             # kit: [left uniform id, right uniform id] as STRINGS: AS3 reads them in
             # processMatchSideStandingPlayerResource, native (0x9480D0) with asCString
             # home: Boolean (MatchProxy.isLeftTeamHome = gamesettings.home as Boolean)
        "gamesettings": {"home": True, "simulated": False, "canHaveReferee": False,
                              "stadiumchange": False, "timechange": False, "weatherchange": False,
                              "matchtimechange": False, "cardstrictness": 0, "foulstrictness": 0,
                              # kit: per side the KIT TYPE ("home"/"away"); native (0x948260) loads
                              # side kit.availables[<type>].id -- uniform ids here = checkerboard kits.
                              # ball.availables feeds MatchProxy.ballsDataProvider; empty -> the
                              # game setting screen's ball stepper reads item 0 = null (UI error).
                              # 0 = the ball the practice match loads (id -> db.ball model).
                              "kit": ["home", "away"],
                              "ball": {"id": 0, "availables": [{"id": 0}]},
                              # stadium 112 = the lobby stadium (data/sceneassets/stadium/stadium_112.rx3
                              # is known to load); null -> crash while loading the GAME scene
                              "stadium": 112, "tod": 0, "weather": 0, "difficulty": 0,
                              "halfLength": HALF_LENGTH,
                              # the rest is what native ApplyGameSettings (0x946FD0) reads; values are
                              # its own defaults (0x959050). Missing gameSpeed broke the match clock.
                              # officials: rows of the engine DB's referee table (ids 52..306;
                              # native falls back to 112 for the referee unless all three
                              # exist). Assistants 0 (no such row) were drawn from an all-zero
                              # record, with heads, hair and bodies that do not exist: the
                              # deformed officials at the line-up (issue #33)
                              "gameSpeed": 1, "crowd": 100, "pitchWear": 1, "refereeIdSelector": 112,
                              "subRefereeIds": [178, 157], "disableMomentum": False, "bookingsOn": True,
                              "offsidesOn": True, "injuriesOn": True, "foulsOn": True, "fatigueOn": True,
                              "subOnBench": 5, "availableSubs": 3, "drawMode": 0, "gameType": mtype,
                              "shootoutmode": False, "prevScore": {"home": 0, "away": 0}}}
    match.update(extra)
    return match


def ep_match_campaign(query, body):
    """POST /match/campaign (tutorial > Training Ground): MatchController
    .onMatchPracticeResponseReceived registers resources[] and fires ON_PRACTICE_STARTED with
    the match body -> ApplyGameSettings + StartSingleMatch (a local match in the client)."""
    st = _state(); slot = _default_slot(st); me = coach_me(st, slot)
    user = {"id": me["id"], "name": me["name"], "levelinfo": me["levelinfo"]}
    ai = 243 if me["teamid"] != 243 else 241
    # type must be a non-PvP one (MatchController.isPvPMatchType: League_league, Cup_PvE,
    # WorldCup_PvE, WorldCup_Live, League_2_league, League_2_league_MGR); anything else makes
    # stage "created" call connectToTheSession -> native LobbyManager::ConnectSession, which
    # needs relayServer.address (crash without it).
    match = new_match("League_league", match_side(st["teams"][str(slot)], me["teamid"], user, _tactics(st)[1]),
                      match_side(roster_team(ai), ai, cpu_form=True))
    return _json({"result": True, "resources": [{"uri": f"/match/{match['id']}", "body": match}]})


CHI_NAMES_FILE = os.path.join(HERE, "config", "chi_names.json")


@functools.lru_cache(maxsize=1)
def _chi_names_data():
    """config/chi_names.json, exported from the client's chi.big: teams / nations / stadiums."""
    try:
        with open(CHI_NAMES_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, ValueError):
        return {}


@functools.lru_cache(maxsize=1)
def chi_team_names():
    """{teamid: Chinese name} (2183 teams); the club detail screen's summary.name is the
    client's own hardcoded English text in gen_teams.TEAM_INFO (only 6 clubs), so every other
    team showed an empty name. rival/league/nation are left untouched."""
    raw = _chi_names_data().get("teams") or {}
    try:
        return {int(k): v for k, v in raw.items() if v}
    except (ValueError, TypeError):
        return {}


@functools.lru_cache(maxsize=1)
def chi_stadium_names():
    """{stadiumid: Chinese name} from STADIUMNAMES_CHI.json (106 stadiums in chi_names.json)."""
    raw = _chi_names_data().get("stadiums") or {}
    try:
        return {int(k): v for k, v in raw.items() if v}
    except (ValueError, TypeError):
        return {}


def _summary_zh_name(teamid, summary):
    """In a Chinese locale, override summary.name with chi_names.json's name if one exists.

    Non-Chinese locales keep the authored English name (TEAM_INFO), so switching FO3_LANGUAGE
    does not leak Chinese text into other clients. rival stays as authored in TEAM_INFO --
    the client shows it as-is and there is no source for a real derby mapping. All other
    fields (ovr, teamgrade, league...) are left untouched."""
    if not is_chinese():
        return summary
    zh = chi_team_names().get(int(teamid or 0))
    return dict(summary, name=zh) if zh else summary


def roster_summary(teamid):
    """Static team info (name, league, nation, rival) written by gen_teams.py."""
    s = roster(teamid).get("summary", {})
    out = {k: s[k] for k in ("name", "league", "nation", "rival") if k in s}
    return _summary_zh_name(teamid, out)


# --------------------------------------------------------------------------- #
# Player cards. Ratings come from the client's own fifadb, EP prices from fifaaddict.com's
# FO3 DB (Indonesia server, grade +1; gamedata/fa_prices.json, see tools/fa_sync.py).
# --------------------------------------------------------------------------- #
# all-attribute boost by grade +0..+10 (= responses/static_db_PLAYERGRADE.json): fifaaddict's
# playerEnchantList, e.g. World Best Neymar 83 base shows 88 at +1 and 93 at +5
GRADE_BOOST = (0, 5, 6, 7, 8, 10, 12, 14, 17, 20, 24)
# EP price of grade g relative to +1: geometric mean over 16 fifaaddict cards (Indonesia server)
GRADE_PRICE = (0, 1, 2.65, 7.1, 19.6, 53, 162, 420, 1090, 2680, 6290)
FA_PRICES = os.path.join(HERE, "gamedata", "fa_prices.json")
_FA = None
_OVR = {}


def fa_prices():
    """{spid: Indonesia-server EP price at +1 (0 = listed on fifaaddict without a price)};
    {} when the file is missing."""
    global _FA
    if _FA is None:
        try:
            with open(FA_PRICES) as f:
                _FA = {int(k): int(v) for k, v in json.load(f).items()}
        except OSError:
            _FA = {}
    return _FA


# The rating the client shows for a card ("Atribut"/OVR, as on fifaaddict) is Enums.calcPosOvr
# at its preferredposition1: floor(sum(stat * weight) / 100) with STAT_POSOVRS weights below
# (fifadb's overallrating column runs ~5 higher for 2017 cards). POS_ROLE[Enums.PLAYERPOSITION].
ROLE_WEIGHTS = {
    "GK": {"gkdiving": 21, "gkhandling": 21, "gkkicking": 5, "gkpositioning": 21, "gkreflexes": 21, "reactions": 11},
    "SW": {"aggression": 8, "ballcontrol": 5, "headingaccuracy": 10, "jumping": 4, "marking": 15, "reactions": 5,
           "shortpassing": 5, "slidingtackle": 15, "standingtackle": 15, "strength": 10, "interceptions": 8},
    "WB": {"acceleration": 4, "ballcontrol": 8, "crossing": 12, "dribbling": 4, "marking": 7, "reactions": 8, "shortpassing": 10,
           "slidingtackle": 11, "sprintspeed": 6, "stamina": 10, "standingtackle": 8, "interceptions": 12},
    "FB": {"acceleration": 5, "ballcontrol": 7, "crossing": 9, "headingaccuracy": 4, "marking": 8, "reactions": 8, "shortpassing": 7,
           "slidingtackle": 14, "sprintspeed": 7, "stamina": 8, "standingtackle": 11, "interceptions": 12},
    "CB": {"aggression": 7, "ballcontrol": 4, "headingaccuracy": 10, "jumping": 3, "marking": 14, "reactions": 5, "shortpassing": 5,
           "slidingtackle": 17, "sprintspeed": 2, "standingtackle": 10, "strength": 10, "interceptions": 13},
    "DM": {"aggression": 5, "ballcontrol": 10, "longpassing": 10, "marking": 9, "reactions": 7, "shortpassing": 14, "slidingtackle": 5,
           "stamina": 6, "standingtackle": 12, "strength": 4, "interceptions": 14, "vision": 4},
    "WM": {"acceleration": 7, "ballcontrol": 13, "crossing": 10, "dribbling": 15, "finishing": 6, "longpassing": 5, "positioning": 8,
           "reactions": 7, "shortpassing": 11, "sprintspeed": 6, "stamina": 5, "vision": 7},
    "CM": {"ballcontrol": 14, "dribbling": 7, "finishing": 2, "longpassing": 13, "longshots": 4, "positioning": 6, "reactions": 8,
           "shortpassing": 17, "stamina": 6, "standingtackle": 5, "interceptions": 5, "vision": 13},
    "AM": {"acceleration": 4, "agility": 3, "ballcontrol": 15, "dribbling": 13, "finishing": 7, "longpassing": 4, "longshots": 5,
           "positioning": 9, "reactions": 7, "shortpassing": 16, "sprintspeed": 3, "vision": 14},
    "CF": {"acceleration": 5, "ballcontrol": 15, "dribbling": 14, "finishing": 11, "headingaccuracy": 2, "longshots": 4, "positioning": 13,
           "reactions": 9, "shortpassing": 9, "shotpower": 5, "sprintspeed": 5, "vision": 8},
    "W": {"acceleration": 7, "agility": 3, "ballcontrol": 14, "crossing": 9, "dribbling": 16, "finishing": 10, "longshots": 4,
          "positioning": 9, "reactions": 7, "shortpassing": 9, "sprintspeed": 6, "vision": 6},
    "ST": {"acceleration": 4, "ballcontrol": 10, "dribbling": 7, "finishing": 18, "headingaccuracy": 10, "longshots": 3, "positioning": 13,
           "reactions": 8, "shortpassing": 5, "shotpower": 10, "sprintspeed": 5, "strength": 5, "volleys": 2},
}
POS_ROLE = "GK SW WB FB CB CB CB FB WB DM DM DM WM CM CM CM WM AM AM AM CF CF CF W ST ST ST W".split()
POSOVR = "(CASE p.preferredposition1 {} END)".format(" ".join(  # SQL: client rating of row p
    f"WHEN {i} THEN ({' + '.join(f'{w} * p.{k}' for k, w in ROLE_WEIGHTS[r].items())}) / 100" for i, r in enumerate(POS_ROLE)))


def card_ratings(spids):
    """{spid: (client rating, fifadb overallrating)} (cached)."""
    spids = [int(s) for s in spids]
    need = [s for s in set(spids) if s not in _OVR]
    if need:
        with closing(_db()) as c:
            for i in range(0, len(need), 500):
                chunk = need[i:i + 500]
                rows = {s: (o, d) for s, o, d in c.execute(
                    f"SELECT p.spid, {POSOVR}, p.overallrating FROM players p WHERE p.spid IN ({','.join('?' * len(chunk))})", chunk)}
                _OVR.update({s: rows.get(s, (0, 0)) for s in chunk})
    return {s: _OVR[s] for s in spids}


_CARD_POS = {}


def card_positions(spids):
    """{spid: (preferredposition1..4)} of each card (cached). Used when filling a vacant XI
    slot so a suspended defender is replaced by a defender instead of the best striker."""
    need = [s for s in {int(s) for s in spids} if s not in _CARD_POS]
    if need:
        with closing(_db()) as c:
            for i in range(0, len(need), 500):
                chunk = need[i:i + 500]
                rows = {r[0]: tuple(r[1:]) for r in c.execute(
                    f"SELECT spid, preferredposition1, preferredposition2, preferredposition3, "
                    f"preferredposition4 FROM players WHERE spid IN ({','.join('?' * len(chunk))})", chunk)}
                _CARD_POS.update({s: rows.get(s, (-1, -1, -1, -1)) for s in chunk})
    return {int(s): _CARD_POS[int(s)] for s in spids}


STAT_COLS = sorted(set().union(*ROLE_WEIGHTS.values()))
_STATS = {}


def card_stats(spids):
    """{spid: {stat: fifadb value}} of the stats any position rating uses (cached)."""
    need = [s for s in {int(s) for s in spids} if s not in _STATS]
    if need:
        with closing(_db()) as c:
            for i in range(0, len(need), 500):
                chunk = need[i:i + 500]
                rows = {r[0]: dict(zip(STAT_COLS, r[1:])) for r in c.execute(
                    f"SELECT spid, {', '.join(STAT_COLS)} FROM players WHERE spid IN ({','.join('?' * len(chunk))})", chunk)}
                _STATS.update({s: rows.get(s, dict.fromkeys(STAT_COLS, 0)) for s in chunk})
    return {int(s): _STATS[int(s)] for s in spids}


def card_ovrs(spids):
    """{spid: rating the client shows}."""
    return {s: r[0] for s, r in card_ratings(spids).items()}


def card_ovr(spid):
    return card_ovrs([spid])[int(spid)]


_BADGES = {}


def card_badges(spid):
    """17 ability-title indices for PlayerListUtil.checkBadges(): fifadb.players.badges is a
    bitmask, checkBadges expands it as `__badges = [i for i in 0..16 if badges & (1<<i)]`.
    PlayerDetailPopup.onAllBadgeMouseOver/onBadgeMouseOver read player.__badges and return
    immediately when it is undefined. Only the squad handlers call checkBadges(); every other
    panel (chat/market/scout/trade, and the detail popup itself) gets its player object through
    expandPlayerStaticData(), which fills staticdata but never touches __badges -> no titles.
    Pre-fill it server-side so all panels agree; updatePlayerBadges() only calls checkBadges()
    when __badges is undefined, so a preset value is used as-is. Keep the client's own rule:
    badges == 0 yields an empty array (checkBadges sets __badges = [] then returns)."""
    spid = int(spid)
    if spid not in _BADGES:
        with closing(_db()) as c:
            r = c.execute("SELECT badges FROM players WHERE spid = ?", (spid,)).fetchone()
        mask = int(r[0]) if r and r[0] else 0
        _BADGES[spid] = [i for i in range(17) if mask & (1 << i)]
    return list(_BADGES[spid])


def grade_of(p):
    """+0..+10. A club's starting players (stored without a grade) are +0: no market value
    (CoachProxy.expandTeam counts only grade > 0), not sellable; bought/packed cards start at +1."""
    return min(10, max(0, int(p.get("grade") or 0)))


def player_ovr(p):
    """Card rating plus its enhancement boost."""
    return card_ovr(p["spid"]) + GRADE_BOOST[grade_of(p)]


def sig3(x):
    x = int(x)
    return round(x, 2 - len(str(x))) if x >= 1000 else x


def price_formula(ovr):
    """Fallback without gamedata/fa_prices.json: an early least-squares fit of fifaaddict's
    Indonesia-server prices on the client rating: exp(2.53 + 0.1113 * ovr), 65 ~ 17k, 85 ~ 160k."""
    return sig3(max(1000, math.exp(2.53 + 0.1113 * ovr)))


def name_table():
    """Player-name table for the server language (FO3_LANGUAGE); delegates to
    localization.name_table() so gen_teams.jersey_name() uses the same rule.  The
    Chinese table is maintained by `merge`, so new cards enter the Market without
    hand-editing namesind."""
    return locale_name_table()


@functools.lru_cache(maxsize=None)
def market_spids():
    """Every tradeable card (Market, packs, trades): a card with a name in the server
    language's table (name_table(): nameschi in Chinese, namesind otherwise; season 0 = engine
    cards) or one fifaaddict lists, AND marked transferable in permid. fifaaddict alone left out
    6,599 cards, 4,313 of them '17 (user: "jangan sampai ada pemain yang tidak ada di pack, trade,
    dan market"), so the name table is the wider source; but the name table alone also admits
    FO3's untradeable event cards (permid.transferable = 0: Cafu's legends, season 26, and the
    1,175 migrated '79 World Cup cards), which then showed up in /transfer/top/50 and the packs
    (user: "session special tidak ada dimarket pack dan trading sepeti cafu"). The client's BIG
    marks those 0 too, so check the same flag here. Prices come from the rating either way
    (card_price). In the classic world none of the added seasons (user: "Jika classic tidak ada
    session tambahan di pack market trading"): only the admin page gives them."""
    with closing(_db()) as c:
        own = {s for (s,) in c.execute("""SELECT p.spid FROM players p
            JOIN permid m ON m.spid = p.spid
            WHERE p.spid >= 1000000 AND m.transferable = 1
              AND p.playerid IN (SELECT playerid FROM %s)""" % name_table())}
        tradeable = {s for (s,) in c.execute("SELECT spid FROM permid WHERE transferable = 1")}
    added = ADDED_SEASONS if gen_teams.WORLD == "classic" else ()
    return frozenset(s for s in own | (set(fa_prices()) & tradeable) if s // 1000000 not in added)


def on_market(spid):
    return int(spid) in market_spids()


@functools.lru_cache(maxsize=None)
def rating_prices():
    """{client rating: EP price at +1}: the median fifaaddict price of all listed cards with that
    rating (ratings with 5+ priced cards), each at least 5% above the rating below; {} without
    fa_prices.json."""
    fa = fa_prices()
    by = {}
    for s, o in card_ovrs([s for s, p in fa.items() if p]).items():
        if o:
            by.setdefault(o, []).append(fa[s])
    med = {o: statistics.median(v) for o, v in by.items() if len(v) >= 5}
    table, top = {}, 0
    for o in range(min(med), max(med) + 1) if med else ():
        top = max(top * 1.05, med.get(o, 0))
        table[o] = top
    return table


def stat_price(ovr):
    """EP price at +1 of a card rated ovr."""
    t = rating_prices()
    if len(t) < 6:
        return price_formula(ovr)
    lo, hi = min(t), max(t)
    if ovr > hi:  # above every listed rating: keep the top five ratings' growth per point
        return t[hi] * (t[hi] / t[hi - 5]) ** ((ovr - hi) / 5)
    return t[max(lo, ovr)]


def card_price(spid, grade=1):
    """EP value from the card's rating and grade only (user: "fix harga yang tidak sesua
    statsnya"): fifaaddict's own prices put scarce seasons (Legend, EL, UL, WL, CC, LP...) at up
    to 50,000x a card of the same rating, and some '17 cards rated 76 at 1,000 EP. Times the admin
    page's player price setting (ECONOMY "players")."""
    return sig3(stat_price(card_ovr(spid)) * GRADE_PRICE[min(10, max(0, int(grade)))] * ECONOMY["players"])  # +0 = 0 EP


def iid(p):
    """Player instance id: str(spid) for squads made by gen_teams, a hex id for cards bought,
    opened or upgraded here (so two cards of one player can coexist, e.g. for upgrades)."""
    return str(p.get("_id") or p["spid"])


def new_iid():
    return os.urandom(12).hex()  # Mongo-style


# Levels (user: "akun dan pemain belum bisa dilevel up"). Both levelinfo = {level, exp within
# the level, to = exp the level needs}. Players: the client adds level - 1 to every attribute
# (PlayerListUtil.fillPlayerStaticData: totalBonus = level - 1 + grade boost; fifaaddict lists
# LV.1-23); EXPPLAYER {level: {requiredplayerexp}}, max level = rows - 1 (getMaxLevel). Coach:
# EXPCOACH {level: {totalexp}} = exp to finish levels 1..level (TeamManagementCoachExpScreen),
# max from STATICVALUES/max_coachlevel. The original tables were server data; curves made up.
PLAYER_MAX_LEVEL, COACH_MAX_LEVEL = 23, 100


def player_need(level):
    return 100 * level


def coach_need(level):
    return 500 + 100 * (level - 1)


EXPPLAYER = {str(lv): {"requiredplayerexp": player_need(lv)} for lv in range(1, PLAYER_MAX_LEVEL + 2)}
EXPCOACH = {str(lv): {"totalexp": sum(coach_need(k) for k in range(1, lv + 1))} for lv in range(1, COACH_MAX_LEVEL + 1)}


def make_levelinfo(info, need, top):
    level = min(top, max(1, int((info or {}).get("level") or 1)))
    return {"level": level, "exp": 0 if level >= top else int((info or {}).get("exp") or 0), "to": need(level)}


def player_levelinfo(p):
    return make_levelinfo(p.get("levelinfo"), player_need, PLAYER_MAX_LEVEL)


def coach_levelinfo(coach):
    return make_levelinfo(coach.get("levelinfo"), coach_need, COACH_MAX_LEVEL)


def gain_exp(owner, n, need, top):
    """Add n exp to owner["levelinfo"] (levels up, stops at top); (prev, current) levelinfo."""
    prev = make_levelinfo(owner.get("levelinfo"), need, top)
    level, exp = prev["level"], prev["exp"] + n
    while level < top and exp >= need(level):
        exp -= need(level)
        level += 1
    owner["levelinfo"] = {"level": level, "exp": 0 if level >= top else exp}
    return prev, make_levelinfo(owner["levelinfo"], need, top)


# --------------------------------------------------------------------------- #
# Player Growth ("Perkembangan", Tim > Manajemen pemain; user: "...fo3player_growth.php?id=88020801
# apakah fitur ini bisa diaktifkan kembali", "jangan lupa implementasikan untuk virtual manager juga").
# The client's page (TeamManagementPlayerGrowthExpansionTabPage, feature
# teammanagement.playermanagement.expansion) lists max-level cards (STATICVALUES max_playerlevel); each
# +1 step of a stat costs tactic points ("poin taktik", coach sp) by the tier of the stat's value v =
# fifadb base + GROWTH_BASE + the card's growth so far (PlayerListUtil.convertStatValueForPlayerGrowth:
# re-based to max level and grade +1), GROWTH_TIERS = fifaaddict's FO3 growth simulator table, one
# group for every stat; a card takes GROWTH_PLAYER_LIMIT points at most. A card's growth is
# sp {used, stats {stat: +n}}: with the feature on the client adds sp.stats to the stats it shows and
# hands the match engine (staticdata.statusAttribute), so a grown card plays grown. Tactic points
# come from live matches' records (growth_after_match), GROWTH_CONVERSION exp a point, until
# GROWTH_COACH_LIMIT have been earned; a PLAYER_GROWTH_RESET item gives a card's points back.
GROWTH_STATS = ("strength stamina acceleration sprintspeed jumping agility balance slidingtackle dribbling ballcontrol "
                "marking standingtackle crossing shortpassing finishing longpassing shotpower headingaccuracy longshots "
                "volleys curve freekickaccuracy penalties interceptions positioning vision reactions aggression gkkicking "
                "gkdiving gkhandling gkpositioning gkreflexes").split()  # PlayerListUtil.PLAYER_STATS
GROWTH_TIERS = ((0, 59, 4), (60, 79, 5), (80, 89, 7), (90, 99, 10), (100, 109, 12), (110, 119, 15),
                (120, 129, 20), (130, 139, 30), (140, 9999, 60))  # (lowest v, highest v, points for +1)
GROWTH_BASE = PLAYER_MAX_LEVEL - 1 + GRADE_BOOST[1]  # v = fifadb value + this + growth
GROWTH_PLAYER_LIMIT, GROWTH_COACH_LIMIT, GROWTH_CONVERSION, GROWTH_MATCH_LIMIT = 60, 1200, 500, 1000
GROWTH_IGR = GROWTH_VIP = 1.1  # x the exp of a match, for a warnet player and a VIP (always both here)
# record of the match stats: (its name, exp each); the records are capped at GROWTH_MATCH_LIMIT a
# match (the client caps at 1000 too), the result's exp comes on top
GROWTH_RECORDS = {"score": ("PGE_RECORD_GOALS", 100), "assists": ("PGE_RECORD_ASSISTS", 80),
                  "passes_inbox": ("PGE_RECORD_CREATE_CHANCE", 40), "intercepts_inbox": ("PGE_RECORD_KEY_CUT", 40),
                  "saves": ("PGE_RECORD_SAVE", 40), "shotsOnGoal": ("PGE_RECORD_SHOTONTARGET", 25),
                  "dribble_inbox": ("PGE_RECORD_KEY_DRIBBLE", 25), "tackles_inbox": ("PGE_RECORD_KEY_TACKLE", 25),
                  "tackles": ("PGE_RECORD_TACKLE_SUCCESS", 8), "shotAttempt": ("PGE_RECORD_SHOOTING", 5),
                  "passes": ("PGE_RECORD_PASS_SUCCESS", 2), "dribbles": ("PGE_RECORD_DRIBBLE_SUCCESS", 4),
                  "intercepts": ("PGE_RECORD_CUT_SUCCESS", 8)}
GROWTH_RESULTS = {"win": ("PGE_RECORD_WIN", 300), "draw": ("PGE_RECORD_DRAW", 150), "lose": ("PGE_RECORD_LOSE", 60)}


def growth_db():
    """/static/db/PLAYER_EXTRA_GROWTH: StaticData reads it at every login and hands it to native
    SetPlayerGrowthExtData (an object: [] crashed the client, null stalls the login). Page:
    config.point player_limit, statgroups, growth tiers (numbers); post-match: conversion; the match
    HUD: match_limit, records (names start PGE_), record.show_*. Not config.show_attainment (the
    HUD's "x%" steps): the client quit at login with it, as ints or as strings (tried live)."""
    return {"config": {"point": {"coach_limit": GROWTH_COACH_LIMIT, "player_limit": GROWTH_PLAYER_LIMIT,
                                 "conversion": GROWTH_CONVERSION, "match_limit": GROWTH_MATCH_LIMIT,
                                 "igr": GROWTH_IGR, "vip": GROWTH_VIP},
                       "record": {"show_time_growth": 2, "show_limit_growth": 25}},
            "records": {k: {"name": name, "standard": exp, "3on3": exp} for k, (name, exp) in {**GROWTH_RECORDS, **GROWTH_RESULTS}.items()},
            "statgroups": dict.fromkeys(GROWTH_STATS, 1),
            "growth": {"1": [{"min": lo, "max": hi, "require": n} for lo, hi, n in GROWTH_TIERS]}}


def growth_cost(v):
    """Points for +1 of a stat whose value is v (GROWTH_BASE in)."""
    return next(n for lo, hi, n in GROWTH_TIERS if lo <= v <= hi)


@functools.lru_cache(maxsize=4096)
def growth_base(spid):
    """{stat: fifadb value} of a card, all GROWTH_STATS."""
    with closing(_db()) as c:
        r = c.execute(f"SELECT {', '.join(GROWTH_STATS)} FROM players WHERE spid = ?", (int(spid),)).fetchone()
    return dict(zip(GROWTH_STATS, r)) if r else dict.fromkeys(GROWTH_STATS, 0)


def growth_add(spid, sp, steps, budget):
    """Put +1 steps on a card's sp {used, stats} in order (steps: [stat, ...]) while the next one
    costs no more than budget (and the card's limit) allows; (points spent, {stat: steps taken})."""
    base, spent, done = growth_base(spid), 0, {}
    stats = sp.setdefault("stats", {})
    for k in steps:
        cost = growth_cost(base[k] + GROWTH_BASE + stats.get(k, 0))
        if spent + cost > budget or sp.get("used", 0) + cost > GROWTH_PLAYER_LIMIT:
            continue
        stats[k] = stats.get(k, 0) + 1
        sp["used"] = sp.get("used", 0) + cost
        spent += cost
        done[k] = done.get(k, 0) + 1
    return spent, done


def coach_sp(coach):
    """My tactic points: {total earned, used (on the cards), exp toward the next}."""
    sp = coach.setdefault("growth", {})
    for k in ("total", "used", "exp"):
        sp.setdefault(k, 0)
    return sp


def coach_sp_out(coach):
    """/coach/me sp (CoachProxy.fetchCoachMeSPResource): total, used, exp."""
    sp = coach.get("growth") or {}
    return {"total": int(sp.get("total", 0)), "used": int(sp.get("used", 0)), "exp": int(sp.get("exp", 0))}


def match_outcome(stats):
    """1 won, 0 drawn, -1 lost for my side of matchStats; a penalty shootout decides a level score."""
    k = lambda s: tuple(int((stats.get(s) or {}).get(f) or 0) for f in ("score", "shootout"))
    me, opp = k(stats.get("myTeam", "home")), k(stats.get("opponentTeam", "away"))
    return (me > opp) - (me < opp)


def growth_after_match(st, stats, played=True):
    """match.reward.sp (PostMatchReward setCoachSP: descriptions {record: {count, exp}}, prev and
    current {total, exp}; without it the screen broke with the feature on) and the exp it gives:
    my side's records (count x exp, capped at GROWTH_MATCH_LIMIT) plus the result's, x the warnet and
    VIP bonus, until GROWTH_COACH_LIMIT points were earned. Not played (an exhibition of another's
    side): nothing gained."""
    sp = coach_sp(my_coach(st))
    prev = {"total": sp["total"], "exp": sp["exp"]}
    me, opp = stats.get("myTeam", "home"), stats.get("opponentTeam", "away")
    side = stats.get(me) or {}
    count = lambda v: int(v[0] if isinstance(v, list) and v else v or 0)  # [succeeded, tried] or a count
    desc = {k: {"count": count(side.get(k)), "exp": count(side.get(k)) * e} for k, (_, e) in GROWTH_RECORDS.items()
            if count(side.get(k)) > 0} if played else {}
    result = ("lose", "draw", "win")[match_outcome(stats) + 1]
    if played:
        desc[result] = {"count": 1, "exp": GROWTH_RESULTS[result][1]}
    gain = min(GROWTH_MATCH_LIMIT, sum(d["exp"] for k, d in desc.items() if k in GROWTH_RECORDS)) + \
        sum(d["exp"] for k, d in desc.items() if k in GROWTH_RESULTS)
    if sp["total"] < GROWTH_COACH_LIMIT:
        sp["exp"] += round(gain * GROWTH_IGR * GROWTH_VIP)
        sp["total"] = min(GROWTH_COACH_LIMIT, sp["total"] + sp["exp"] // GROWTH_CONVERSION)
        sp["exp"] = sp["exp"] % GROWTH_CONVERSION if sp["total"] < GROWTH_COACH_LIMIT else 0
    return {"descriptions": desc, "prev": prev, "current": {"total": sp["total"], "exp": sp["exp"]}}


def ep_player_growth(card_id, query, body):
    """PUT /player/<id>/extra/growth {stats: {stat: +n}} (the Growth button; a POST with _method
    PUT): the steps a max-level card of mine can still take within my free points and its limit.
    The page always says "Pemain X sudah berkembang" and redraws from the pushed /coach/me only, so
    a refused step simply does not show."""
    req = json.loads(body or b"{}")
    st = _state(); slot = _default_slot(st); coach = my_coach(st)
    p = next((p for p in st["teams"][str(slot)]["players"] if iid(p) == card_id), None)
    spent, done = 0, {}
    if p is not None and player_levelinfo(p)["level"] >= PLAYER_MAX_LEVEL:
        sp, csp = p.get("sp") or {"used": 0, "stats": {}}, coach_sp(coach)
        steps = [k for k, n in (req.get("stats") or {}).items() if k in GROWTH_STATS and isinstance(n, int) and n > 0
                 for _ in range(min(n, 99))]
        spent, done = growth_add(p["spid"], sp, steps, csp["total"] - csp["used"])
        if spent:
            p["sp"] = sp
            csp["used"] += spent
            _save(st)
    return _json({"result": True, "usedsp": {"point": spent, "detail": done}, "resources": coach_me_resources(st, slot)})


@functools.lru_cache(maxsize=4096)
def card_role(spid):
    """The rating role (POS_ROLE) of a card's own position."""
    with closing(_db()) as c:
        r = c.execute("SELECT preferredposition1 FROM players WHERE spid = ?", (int(spid),)).fetchone()
    return POS_ROLE[r[0]] if r and 0 <= r[0] < len(POS_ROLE) else "CM"


def vm_growth(vid, spid, role, budget):
    """A virtual manager's card's growth (user: "jangan lupa implementasikan untuk virtual manager
    juga"): budget points, each +1 on a stat of the card's role drawn by its weight in the rating
    (seeded by the manager and the card), as a manager grows his own; None for no budget."""
    if budget <= 0:
        return None
    r = random.Random(vmseed(f"{vid}/growth/{spid}"))
    w = ROLE_WEIGHTS[role]
    sp = {"used": 0, "stats": {}}
    growth_add(spid, sp, r.choices(list(w), list(w.values()), k=60), budget)
    return sp if sp["used"] else None


# Tim > Formasi combobox = coach team.formations (SquadScreenHandler.initializeFormationComboBox:
# entry 0 is shown with the club's name; picking one runs changeFormation: positions[i] -> squad
# slot i, offsets[i] -> starting x/y, then SquadUtil.getBestSquadPositions). Entries come from the
# client's own formations table (data_0.big data/db/fifa_ng_db.db): teamid 1 holds the 33 common
# shapes (their sweeper variants left out, like FORMATIONS_COMMON_WITHOUT_SWEEPER), other teams
# their own. That table numbers positions without SW: client Enums.PLAYERPOSITION = code + 1 (GK 0).
#
# Its teamid is NOT the id the rest of the game uses: that table keys a club by the row's own
# 0-based primary key, two below the id on the squad, fifadb and /static/info. Barcelona is teamid
# 241 everywhere else (241 & 0x7FFFFFFF in the client's teams table, 241 in fifadb, "FC Barcelona"
# in gen_teams.TEAM_INFO) but formations.teamid 243 -- hence the shift. Measured on the 26 client:
# 623 of 733 teams rows have a formation under it, and 423 of the 526 clubs with a stadium
# (stadiums.json holds the real ids) line up; the missing ones are clubs EA gave no shape at all.
# The same +2 holds in the pristine data_0.big.origin.bak (549 of 551 teams, other offsets < 210),
# so it is the table's own numbering, not something a patched archive introduced.
FORMATION_TEAMID_SHIFT = -2
FORMATIONS_VERSION = 3
FORMATIONS_CACHE = os.path.join(HERE, "gamedata", "formations.json")
_FORMATIONS = None


def formation_table():
    """{"common": [entry], "teams": {teamid: entry}}; entry = {formationid, formationname,
    positions, offsets, raw} (`raw` = the client's own formations.teamid). Read once from the
    client, then cached in gamedata/formations.json; a cache from another FORMATIONS_VERSION is
    rebuilt, so a changed shift or entry layout never survives an upgrade."""
    global _FORMATIONS
    if _FORMATIONS is None:
        try:
            with open(FORMATIONS_CACHE) as f:
                _FORMATIONS = json.load(f)
            if _FORMATIONS.get("_version") != FORMATIONS_VERSION:
                raise ValueError("formation cache v%s" % _FORMATIONS.get("_version"))
        except (OSError, ValueError):
            _FORMATIONS = {"_version": FORMATIONS_VERSION, "common": [], "teams": {}}
            try:
                sys.path.insert(0, os.path.join(HERE, "tools", "re"))
                import bigdir, eadb
                big = os.path.join(GAME, "data", "data_0.big")
                rows = eadb.rows(bigdir.read(big, "data/db/fifa_ng_db.db"),
                                 bigdir.read(big, "data/db/fifa_ng_db-meta.xml").decode("utf-8", "replace"), "formations")
            except (OSError, KeyError, ImportError) as e:
                print("formations unavailable:", e, flush=True)
                return _FORMATIONS
            entry = lambda r: {"formationid": r["formationid"], "formationname": r["formationname"],
                               "positions": [r[f"position{i}"] + (r[f"position{i}"] > 0) for i in range(11)],
                               "offsets": [{"x": round(r[f"offset{i}x"], 4), "y": round(r[f"offset{i}y"], 4)} for i in range(11)],
                               "raw": r["teamid"]}
            _FORMATIONS["common"] = sorted((entry(r) for r in rows if r["teamid"] == 1 and not r["issweeper"]),
                                           key=lambda e: e["formationname"])
            # A club may carry more than one row (60 of them in the 26 client: a 4-2-3-1(1) and a
            # 3-4-2-1 for Torino, say). The FIRST row is the club's own shape -- 58 of those 60
            # agree with the single row the pristine archive has for that club, the last row only
            # 24 -- so the later rows (alternates) must not overwrite it.
            teams = {}
            for r in rows:
                if r["teamid"] != 1 and not r["issweeper"]:
                    teams.setdefault(str(r["teamid"] + FORMATION_TEAMID_SHIFT), entry(r))
            _FORMATIONS["teams"] = teams
            # Guard: the club ids must line up with the ones stadiums.json uses (a different table,
            # its own key), else the shift is wrong and every side would line up in another club's
            # shape -- the silent bug this shift fixed. Loud, but still serves the plain 4-4-2.
            known = {t for t in stadium_table()[1] if t > 0}
            if known:
                hit = len({int(k) for k in _FORMATIONS["teams"]} & known)
                print("formations: %d of %d clubs with a stadium share their teamid (shift %d)"
                      % (hit, len(known), FORMATION_TEAMID_SHIFT), flush=True)
                if hit * 2 < len(known):
                    print("formations: WARNING only %d club ids match -- check "
                          "FORMATION_TEAMID_SHIFT, the shapes are probably another club's"
                          % hit, flush=True)
            os.makedirs(os.path.dirname(FORMATIONS_CACHE), exist_ok=True)
            with open(FORMATIONS_CACHE, "w") as f:
                json.dump(_FORMATIONS, f)
    return _FORMATIONS


STADIUMS_CACHE = os.path.join(HERE, "gamedata", "stadiums.json")


@functools.lru_cache(maxsize=None)
def stadium_table():
    """({stadium id: {name, yearbuilt, capacity}}, {club teamid: stadium id}) from the client's
    own fifa_ng_db, cached in gamedata/stadiums.json. stadiums.yearbuilt counts years after 1800
    (Bernabeu 147 = 1947), a "_" name is a generic stadium (an unlicensed club's); a club's
    stadium is the one with its hometeamid, else its teamstadiumlinks row (teamid there = real - 1)."""
    try:
        with open(STADIUMS_CACHE, encoding="utf-8") as f:
            t = json.load(f)
    except OSError:
        try:
            sys.path.insert(0, os.path.join(HERE, "tools", "re"))
            import bigdir, eadb
            big = os.path.join(GAME, "data", "data_0.big")
            db = bigdir.read(big, "data/db/fifa_ng_db.db")
            meta = bigdir.read(big, "data/db/fifa_ng_db-meta.xml").decode("utf-8", "replace")
            rows, links = eadb.rows(db, meta, "stadiums"), eadb.rows(db, meta, "teamstadiumlinks")
        except (OSError, KeyError, ImportError) as e:
            print("stadiums unavailable:", e, flush=True)
            return {}, {}
        t = {"stadiums": {str(r["stadiumid"]): {"name": r["name"].lstrip("_"), "yearbuilt": 1800 + r["yearbuilt"],
                                                "capacity": r["capacity"]} for r in rows},
             "teams": {**{str(r["teamid"] + 1): r["stadiumid"] for r in links},
                       **{str(r["hometeamid"]): r["stadiumid"] for r in rows if r["hometeamid"]}}}
        os.makedirs(os.path.dirname(STADIUMS_CACHE), exist_ok=True)
        with open(STADIUMS_CACHE, "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False)
    return {int(k): v for k, v in t["stadiums"].items()}, {int(k): v for k, v in t["teams"].items()}


def club_stadium(teamid):
    """A club's home stadium id (0: none in the client's database, e.g. a national team)."""
    return stadium_table()[1].get(int(teamid or 0), 0)


def ep_stadium(sid, query, body):
    """GET /stadium/<id> (TeamStaticInfo.onStadiumChanged via StaticData.getData): the home
    stadium's name and "yearbuilt / capacity" line in Tim > Klub > Informasi tim (issue #9)."""
    return _json(stadium_info(sid))


def stadium_info(sid):
    """GET /stadium/<id> + club detail's home stadium: Chinese name in a Chinese locale.

    The DB's stadiums.json has English names only; STADIUMNAMES_CHI.json (chi_names.json's
    "stadiums") is the client's own Chinese table. Other locales keep the English name, and
    yearbuilt/capacity are untouched. The match settings' /stadium/list is a separate path.
    """
    sid = int(sid)
    out = {"id": sid, **(stadium_table()[0].get(sid) or {"name": "-", "yearbuilt": "-", "capacity": "-"})}
    if is_chinese():
        zh = chi_stadium_names().get(sid)
        if zh:
            out["name"] = zh
    return out


def ep_team_summary(teamid, query, body):
    """GET /static/info/team/summary/<id> {summary, stadium, kit}: Item > Ganti tim
    (TeamChangeScreenSelectPage.onReceivedTeamInfo) shows summary name, league.id, rival.name and
    the stadium's name and "yearbuilt / capacity", and dresses its 3D player in kit.availables
    (no kit = no 3D player, birth date, height or weight; issue #23). The Cup and Boxing Day club
    pickers read summary.league from the same body."""
    t = int(teamid)
    return _json({"id": t, "summary": _summary_zh_name(t, roster(t)["summary"]),
                  "stadium": stadium_info(club_stadium(t)), "kit": team_kit(t)})


def team_formations(teamid):
    """The club's own formation first (the client's table, keyed by FORMATION_TEAMID_SHIFT; else
    4-4-2(1)), then the common ones."""
    t = formation_table()
    own = t["teams"].get(str(teamid)) or next((e for e in t["common"] if e["formationname"] == "4-4-2(1)"), None)
    return ([own] if own else []) + [e for e in t["common"] if own is None or e["formationid"] != own["formationid"]]


def default_formation(teamid):
    """The common 4-4-2(1) entry -- the shape gen_teams lays an XI out in (see fix_formation), and
    what a team that arrives without any formation is given."""
    forms = team_formations(teamid)
    return next((f for f in forms if f["formationname"] == "4-4-2(1)"), (forms or [None])[0])


def club_formation(teamid):
    """The shape the client itself gives this club (its own `formations` row), or None when it has
    none -- a national side, a club EA left without one, a teamid of 0. gen_teams.team(formation=)
    lays an AI side out in it, so CPU clubs play their real formation instead of every one of them
    4-4-2; None keeps the generated 4-4-2. modules/tournaments.club_formation wraps this with the
    common 4-4-2(1) fallback a cup wants."""
    return (formation_table().get("teams") or {}).get(str(int(teamid or 0)))


def formation_lines(form):
    """{"GK": 1, "DF": 4, "MF": 3, "FW": 3} -- the per-line floor a squad needs to fill `form`,
    read off its slots (gen_teams.player_line). It is the `min_lines` of a side whose shape is not
    the generated 4-4-2: a 4-2-4 without four forwards would field midfielders up front."""
    out = {}
    for pos in (form or {}).get("positions") or ():
        ln = gen_teams.player_line(int(pos))
        out[ln] = out.get(ln, 0) + 1
    return out or None


def fix_formation(team, teamid):
    """A stored team built by gen_teams carries formations = [its 4-4-2, id 1] and squad
    .formation 1, which is 3-4-1-2 in the client's table: point it at 4-4-2(1), the common shape
    that matches the 11 slots the XI was generated in. Not at the club's own entry, although
    team_formations lists that one first: the players are still laid out 4-4-2, and a cup side
    takes the club's real shape from modules/tournaments.club_formation instead."""
    if team.pop("formations", None) is not None and team["squad"].get("formation") in (None, 1):
        shape = default_formation(teamid)
        if shape:
            team["squad"]["formation"] = shape["formationid"]


# Team color (user: "belum ada bonus stats pada saat memenuhi syarat tim/negara/ sesion").
# TeamColorController (data/ui/libs/Module.big) runs only with features.teamcolor
# (responses/account_base.json) and GET /static/info/teamcolor {teamColors, teamColorSpecials}.
# A color: {teamcolorid, type club|nation|special, name, description (both go through
# getLocalizedString, which returns an unknown key as-is), teamid (-1 = any club/nation),
# boostgroups [{count_min, count_max, boosts [{type "ovr" = every attribute, amount}]}]}.
# The server picks the colors the starting XI meets: team.teamcolors [{teamcolorid, boostindex,
# teamid}] in coach/me and the user's match side (isValidTeamData needs the array). The client
# then boosts the XI players that fit (availableTeamColor: club = staticdata.teamid or a club in
# clubhistory, nation = nationality, special = spid in teamColorSpecials[teamid]); per player only
# the best of club / nation / special applies, they do not stack. 17 and 131 are the client's own
# "Single team" / "Satu Negara" (LANGUAGESTRING TEAMCOLOR_ATTRIBUTES_TEAM<id>).
TC_CLUB, TC_NATION, TC_SEASON = 17, 131, 50000  # a season color is 50000 + its first season code


def _tc_groups(*tiers):
    return [{"count_min": lo, "count_max": hi, "boosts": [{"type": "ovr", "amount": n}]} for lo, hi, n in tiers]


TC_CLUB_GROUPS = _tc_groups((4, 5, 1), (6, 7, 2), (8, 9, 3), (10, 11, 4))
TC_GROUPS = _tc_groups((5, 6, 1), (7, 8, 2), (9, 11, 3))  # nation, season
# Upgrade colors (user: "tambah tim color untuk upgrade"): type "grade" = XI cards of at least
# that grade (availableTeamColor: player.grade >= color.grade; native 0x94EB70 reads color.grade
# as an int, no teamid). Names are the client's own; the boosts are ours.
TC_GRADE = (  # (teamcolorid, grade, name key, boostgroups)
    (10002, 2, "TEAMCOLOR_ATTRIBUTES_EVOLVE24", TC_GROUPS),
    (10005, 5, "TEAMCOLOR_ATTRIBUTES_EVOLVE10011", _tc_groups((5, 6, 2), (7, 8, 3), (9, 11, 4))),
    (10008, 8, "TEAMCOLOR_ATTRIBUTES_EVOLVE810", _tc_groups((5, 6, 3), (7, 8, 4), (9, 11, 5))),
)
# The client's single-grade colors (user: "Grade +3…+10 dulu", then "Bonus kecilkan dulu"):
# "+3 club" … "+10 Golden summit", all 11 starters at that grade or higher; one bonus per name
# tier (club / silver / Golden passion / Golden summit). A player gets only his best grade color
# (ChooseTeamColorBoostsPerPlayer keeps one __gradeTeamColor, added to his best club / nation /
# season color), so each tier tops the range color above it at 9-11 starters (+3 / +4 / +5).
TC_GRADE += tuple((10100 + g, g, f"TEAMCOLOR_ATTRIBUTES_EVOLVE{g}", _tc_groups((11, 11, n)))
                  for g, n in ((3, 4), (4, 4), (5, 5), (6, 5), (7, 5), (8, 6), (9, 6), (10, 7)))


def tc_seasons():
    """(label, card season codes) of every season color: fifaaddict's seasons and '07."""
    return (("07", (7,)),) + tuple((label, codes) for label, codes, _ in FA_SEASONS)


def tc_season_of(code):
    """Season color id of a card season code (None: no color, e.g. engine cards)."""
    return next((TC_SEASON + codes[0] for _, codes in tc_seasons() if code in codes), None)


# The client's own named colors (user: "pakai semua team color yang belum masuk"): names are its
# LANGUAGESTRING TEAMCOLOR_ATTRIBUTES_TEAM<id>. Their boosts and player lists were server data
# and are gone; what the client still has is one line per color, TOOLTIP<id>, so each named
# color gets our base tiers plus that boost and beats the generic color it overlaps (a player
# gets his best club / nation / special color: getBoostStatPoint sums the boosts that fit his
# position, an OVR one counting once per stat). A boost {type, amount, target} adds amount to that
# stat (type "ovr": every stat) of players in that position group (target fw/mf/df/gk, none = all;
# ApplyTeamColorBoostStat); the native half-time recheck (0x94EB70) reads only type, teamid,
# season, grade and __teamid, never boosts. Boosts are (target, stat, amount); "Grade +N" and
# "{0} +{1}" tooltips (stat not known) count as OVR. Left out: the [Test] colors 70000-70015,
# "Upgraded team (+2~7)" (the same as +2~4), "14 WC Single Nation" (the 14 WC nations cover it)
# and the newer copies of Atletico, Roma, Napoli and Monaco (20055-20058).
TC_NAMED_CLUBS = (  # (TEAM<id>, club teamid; a player counts for his club now or in his history)
    (1, 243, ("fw", "sprintspeed", 2)), (2, 241, ("mf", "agility", 3)), (3, 9, ("fw", "balance", 1)),
    (4, 10, ("fw", "longpassing", 2)), (5, 11, ("fw", "reactions", 2)), (6, 1, ("mf", "stamina", 2)),
    (7, 5, ("mf", "dribbling", 1)), (8, 18, ("mf", "acceleration", 2)), (9, 22, ("mf", "positioning", 2)),
    (10, 32, ("fw", "sprintspeed", 8)), (11, 21, ("mf", "finishing", 2)), (12, 47, ("fw", "positioning", 1)),
    (13, 45, ("df", "stamina", 2)), (14, 44, ("fw", "dribbling", 1)), (15, 73, ("fw", "ballcontrol", 2)),
    (16, 982, ("mf", "stamina", 12)), (43, 240, ("", "ovr", 1)), (44, 52, ("", "ovr", 1)),
    (45, 236, ("", "ballcontrol", 3)), (46, 69, ("", "stamina", 2)), (47, 110374, ("", "positioning", 3)),
    (48, 48, ("", "dribbling", 2)), (146, 981, ("", "ovr", 1)), (885, 110955, ("", "headingaccuracy", 4)),
    (20054, 112172, ("", "ovr", 1)), (20059, 72, ("", "ovr", 1)), (20060, 1477, ("", "ovr", 1)),
)
TC_NAMED_NATIONS = (  # (TEAM<id>, nationality)
    (101, 45, ("mf", "ballcontrol", 2)), (102, 21, ("fw", "positioning", 3)), (103, 54, ("fw", "dribbling", 2)),
    (104, 38, ("fw", "dribbling", 2)), (105, 52, ("fw", "balance", 2)), (106, 60, ("fw", "agility", 2)),
    (107, 56, ("mf", "shotpower", 3)), (108, 27, ("mf", "shortpassing", 3)), (109, 14, ("mf", "stamina", 1)),
    (110, 7, ("mf", "ballcontrol", 2)), (111, 95, ("fw", "jumping", 2)), (112, 34, ("fw", "reactions", 1)),
    (113, 18, ("fw", "positioning", 2)), (114, 10, ("fw", "headingaccuracy", 2)), (115, 40, ("fw", "ballcontrol", 2)),
    (116, 83, ("fw", "reactions", 2)), (117, 108, ("mf", "reactions", 2)), (118, 117, ("mf", "shortpassing", 2)),
    (119, 167, ("mf", "aggression", 2)), (120, 163, ("mf", "shortpassing", 2)), (121, 195, ("fw", "positioning", 2)),
    (122, 55, ("fw", "sprintspeed", 2)), (123, 49, ("fw", "finishing", 1)), (124, 50, ("fw", "reactions", 2)),
    (125, 46, ("fw", "shotpower", 2)), (126, 13, ("fw", "headingaccuracy", 2)), (127, 51, ("fw", "jumping", 2)),
    (128, 103, ("fw", "acceleration", 2)), (129, 133, ("fw", "sprintspeed", 1)), (130, 12, ("fw", "positioning", 2)),
)
# season colors the client names: card season code -> (TEAM<id> or a name of ours, boost); a season
# color keeps at least its +3 (2002 Legends, '16 Europe/Copa and EU Legends say +1). A name the
# client has no string for shows as given (Localization.getLocalizedString returns such a key itself).
# String names are client LANGUAGESTRING keys: TEAMCOLOR_ATTRIBUTES_EVOLVE34xxx for the CN season
# cards (see FA_SEASONS). Season 78 is "19欧冠" (TEAMCOLOR_ATTRIBUTES_EVOLVE34031), not WC18 --
# the earlier "2018 WC All-Star" label was a misread of the language pack (user: 78 应该是19欧冠).
# Its boost follows the client's TOOLTIP34031 (ovr+3), like every other CN season color.
TC_SEASON_NAMES = {91: (18, ("", "ovr", 5)), 93: (100, ("", "ovr", 3)), 95: (19, ("", "ovr", 3)),
                   77: (42, ("", "reactions", 1)), 65: (140, ("", "ovr", 3)), 53: (141, ("", "ovr", 3)),
                   47: (142, ("", "ovr", 3)), 63: (143, ("", "ovr", 3)), 69: (137, ("", "ovr", 3)),
                   67: (138, ("", "ovr", 3)), 35: (145, ("", "ovr", 3)), 27: (20044, ("", "ovr", 3)),
                   22: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34022", ("", "ovr", 3)),  # 队长赛季
                   23: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34001", ("", "ovr", 3)),  # 忠诚赛季
                   24: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34023", ("", "ovr", 3)),  # 冠军赛季
                   78: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34031", ("", "ovr", 3)),
                   40: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34025", ("", "ovr", 3)),
                   66: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34029", ("", "ovr", 3)),
                   34: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34030", ("", "ovr", 3)),
                   70: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34034", ("", "ovr", 3)),
                   74: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34026", ("", "ovr", 3)),
                   75: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34027", ("", "ovr", 3)),
                   60: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34028", ("", "ovr", 3)),
                   58: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34035", ("", "ovr", 3)),
                   52: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34036", ("", "ovr", 3)),
                   25: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34037", ("", "ovr", 3)),
                   50: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34038", ("", "ovr", 3)),
                   18: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34040", ("", "ovr", 3)),
                   13: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34041", ("", "ovr", 3)),
                   5: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34042", ("", "ovr", 3)),
                   4: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34043", ("", "ovr", 3)),
                   3: ("TEAMCOLOR_ATTRIBUTES_EVOLVE34044", ("", "ovr", 3))}
# WC18's nations, named as FO3's "14 WC <nation>" colors (TEAM20..39, their spelling where they have
# one): color 60000 + EA nation id (below the client's [Test] colors at 70000), the nation's WC18
# cards, OVR +1 / +2 / +3 at 5-6 / 7-8 / 9-11 (a nation with fewer cards: all of them, +3)
TC_WC18_NATIONS = {45: "Spain", 21: "Germany", 54: "Brazil", 38: "Portugal", 52: "Argentina", 60: "Uruguay",
                   56: "Colombia", 14: "England", 7: "Belgium", 18: "Perancis", 10: "Kroasia", 40: "Russia",
                   83: "Mexico", 167: "Korea Selatan", 163: "Japan", 13: "Denmark", 37: "Poland", 47: "Switzerland",
                   46: "Sweden", 129: "Morocco", 24: "Iceland", 136: "Senegal", 51: "Serbia", 111: "Egypt",
                   72: "Costa Rica", 133: "Nigeria", 161: "Iran", 59: "Peru", 145: "Tunisia", 195: "Australia",
                   183: "Saudi Arabia", 87: "Panama"}
TC_WC18 = 60000
TC_LEGENDS = (93, 30, 27, 71, 51, 61, 89, 48, 55, 49, 39, 70)  # WL UL EL ML TL VL CL MUL MUA TCO92 02CL ICONS
TC_YEARS = (6, 7, 8, 9, 10, 11, 14, 15, 16, 17, 88)
# Seasons that have their own client name (TEAMCOLOR_ATTRIBUTES_EVOLVE34xxx) but are not in
# FA_SEASONS, so they have no base season color: stage-2 config recreates them as feature
# colors. Excluding them from _SPECIAL keeps 132/40003 from counting their cards as "special"
# (user: 赛季色归赛季自己). Codes matched from CHATTING_SEASON_HEADER / TRANSFERMARKET_SEASON.
# 34032/34033 (+9/+10 upgrade) are not seasons; 34039 BEST赛季成员 has no season code;
# 34045 21TOTY球员组合 shares season 4 with 34043.
TC_NOTSPECIAL = (23, 22, 24, 40, 74, 75, 60, 66, 34, 78, 70, 58, 52, 25, 50, 18, 13, 5, 4, 3)
TC_IGNORE = (79,)

def _in(ids):
    return ",".join(map(str, ids))


def _S(*codes):  # card season
    return f"p.spid / 1000000 IN ({_in(codes)})"


def _CLUB(*ids):  # club now or in the player's history
    return f"(p.teamid IN ({_in(ids)}) OR p.playerid IN (SELECT playerid FROM playerhistory WHERE teamid IN ({_in(ids)})))"


def _PIDS(*ids):  # these players, any card
    return f"p.playerid IN ({_in(ids)})"


_SPECIAL = f"p.spid >= 1000000 AND p.spid / 1000000 NOT IN ({_in(TC_YEARS + TC_LEGENDS + TC_IGNORE + TC_NOTSPECIAL)})"  # special seasons


_TC_OVR = ("", "ovr", 3)
TC_NAMED_SPECIALS = (  # (TEAM<id>, description, SQL condition on players p, boost, best N Market cards)
    *((tid, "Pemain 14 WC dari negara ini", f"{_S(77)} AND p.nationality = {n}", b, None) for tid, n, b in (
        (20, 45, ("", "ovr", 2)), (21, 21, ("", "ovr", 3)), (22, 54, ("", "ballcontrol", 2)),
        (23, 38, ("", "positioning", 2)), (24, 52, ("", "dribbling", 2)), (25, 60, ("fw", "longshots", 3)),
        (26, 56, ("", "strength", 1)), (27, 27, ("", "agility", 2)), (28, 14, ("", "longpassing", 2)),
        (29, 7, ("", "shortpassing", 2)), (30, 95, ("mf", "stamina", 2)), (31, 34, ("", "ballcontrol", 2)),
        (32, 18, ("", "strength", 1)), (33, 10, ("fw", "acceleration", 2)), (34, 40, ("", "positioning", 2)),
        (35, 83, ("", "headingaccuracy", 2)), (36, 108, ("", "marking", 3)), (37, 117, ("", "reactions", 2)),
        (38, 167, ("", "reactions", 2)), (39, 163, ("", "shortpassing", 2)))),
    # *((TC_WC18 + n, "Pemain WC18 dari negara ini", f"{_S(78)} AND p.nationality = {n}", _TC_OVR, None) for n in TC_WC18_NATIONS), # TODO: 隐藏18WC
    *((tid, "50 kartu terbaik negara ini", f"p.nationality = {n}", _TC_OVR, 50) for tid, n in (
        (20007, 21), (20008, 45), (20009, 18), (20010, 27), (20011, 14), (20012, 54), (20013, 52),
        (20014, 7), (20015, 38), (20016, 56), (20017, 60))),
    *((tid, "Pemain EC / Copa dari negara ini", f"{_S(35, 24)} AND p.nationality = {n}", _TC_OVR, None) for tid, n in (
        (20018, 21), (20019, 45), (20020, 18), (20021, 27), (20022, 14), (20023, 54), (20024, 52),
        (20025, 7), (20026, 38), (20027, 56))),
    *((tid, "Pemain season '10 klub ini", f"{_S(10)} AND {_CLUB(club)}", b, None) for tid, club, b in (
        (133, 241, ("fw", "positioning", 5)), (134, 47, ("fw", "sprintspeed", 5)),
        (135, 22, ("mf", "aggression", 5)), (136, 240, ("mf", "vision", 5)))),
    (132, "Pemain season spesial (bukan tahunan, bukan legenda)", _SPECIAL, ("", "ovr", 2), None),
    (139, "Juara liga 2016/17 (season '17)", f"{_S(88)} AND p.teamid IN (5, 243, 21, 45, 69)", ("", "ovr", 3), None),
    (41, "30 kartu terbaik", "1", ("", "shortpassing", 2), 30),
    (2014, "Kartu OVR 95 ke atas", f"{POSOVR} >= 95", ("", "ovr", 3), None),
    (886, "Pemain legenda dari China", f"p.nationality = 155 AND {_S(*TC_LEGENDS)}", ("", "ovr", 3), None),
    # MSN / BBC are also implemented as the CN feature colors 34013 / 34012 in
    # config/team_colors.json, with the same 74/75-card sets but a localizationkey and the
    # tooltip's stat boosts. Keep only the feature version: two ids for one combination split
    # the client's teamColorSpecials and give the player two conflicting boosts to pick from.
    # (20002, "Messi, Suarez, Neymar", _PIDS(158023, 176580, 190871), _TC_OVR, None),
    # (20003, "Bale, Benzema, Cristiano Ronaldo", _PIDS(173731, 165153, 20801), _TC_OVR, None),
    (3059, "Messi dan Cristiano Ronaldo", _PIDS(158023, 20801), _TC_OVR, None),
    (3060, "Ramos, Pepe, Marcelo, Carvajal, Varane, Navas", _PIDS(155862, 120533, 176676, 204963, 201535, 193041), _TC_OVR, None),
    (3058, "Leicester City juara 2015/16", _PIDS(208830, 204485, 215914, 186132, 136113, 137785, 163587, 183130,
                                                 194365, 169600, 139313), _TC_OVR, None),
    (3064, "Pemain AC Milan dan Inter", _CLUB(47, 44), _TC_OVR, None),
    (34024, "Pemain AC Milan (rossoneri)", _CLUB(47), _TC_OVR, None),
    (20030, "Arsenal 2003/04 tak terkalahkan", _PIDS(805, 388, 119152, 34079, 6975, 1419, 1605, 4000, 1625,
                                                      140526, 111093), _TC_OVR, None),
    (20031, "Shevchenko dan Kaka", _PIDS(13128, 138449), _TC_OVR, None),
    (20032, "Terry, Lampard, Drogba, Cech", _PIDS(13732, 5471, 31432, 48940), _TC_OVR, None),
    (20033, "Figo, Ronaldo, Beckham, Raul, Roberto Carlos, Casillas", _PIDS(5589, 37576, 250, 45661, 1040, 5479), _TC_OVR, None),
    # "Red Day Boost (Current / All Seasons)", the Thai pack's "Red Devil": Manchester United (issue #44:
    # as "'17 cards" and "any card" every club had them)
    (20028, "Pemain Manchester United season '17", f"{_S(88)} AND p.teamid = 11", _TC_OVR, None),
    (20029, "Pemain Manchester United (sekarang atau dulu)", _CLUB(11), _TC_OVR, None),
    (20043, "Pemain season legenda", _S(*TC_LEGENDS), ("", "ovr", 4), None),
    (40001, "50 kartu terbaik", "1", _TC_OVR, 50),
    (40002, "100 kartu terbaik", "1", _TC_OVR, 100),
    (40003, "100 kartu terbaik season spesial", _SPECIAL, _TC_OVR, 100),
    (40004, "100 kartu terbaik season '17", _S(88), _TC_OVR, 100),
    (40005, "100 kartu terbaik season legenda", _S(*TC_LEGENDS), _TC_OVR, 100),
    (20063, "Pemain Brasil skill 4 bintang ke atas", "p.nationality = 54 AND p.skillmoves >= 3", ("", "ballcontrol", 5), None),
    (20064, "Short pass dan vision 85 ke atas", "p.shortpassing >= 85 AND p.vision >= 85", ("", "shortpassing", 5), None),
    (20065, "Pemain Real Madrid dan Barcelona", _CLUB(243, 241), ("", "dribbling", 5), None),
    (20066, "Tackle 85 ke atas", "p.standingtackle >= 85", ("", "aggression", 5), None),
    (20067, "Work rate menyerang dan bertahan tinggi", "p.attackingworkrate = 2 AND p.defensiveworkrate = 2",
     ("", "positioning", 5), None),
    (20068, "Bek tinggi 188 cm ke atas", "p.height >= 188 AND p.preferredposition1 BETWEEN 1 AND 8", ("", "strength", 5), None),
    (20069, "Lahir 1995 ke atas", "CAST(substr(p.birthdate, instr(p.birthdate, ' ') - 4, 4) AS INTEGER) >= 1995",
     ("", "longshots", 5), None),
    (20070, "Heading 85 ke atas", "p.headingaccuracy >= 85", ("", "strength", 5), None),
    (20071, "Reputasi internasional 5 bintang ke atas", "p.internationalrep >= 5", ("", "ovr", 4), None),
)
# TC_KEYS = {34024: "TEAMCOLOR_ATTRIBUTES_EVOLVE34024",  # every other name is TEAMCOLOR_ATTRIBUTES_TEAM<id>
#            **{TC_WC18 + n: f"18 WC {name}" for n, name in TC_WC18_NATIONS.items()}}  # names of ours, shown as given
TC_KEYS = {34024: "TEAMCOLOR_ATTRIBUTES_EVOLVE34024"}  # TODO：隐藏18WC
# The admin page's own colors (user: "bisa tambahkan team color baru"): gamedata/teamcolors.json,
# [{id (TC_CUSTOM + n), name, desc, seasons, clubs, nations, players (player ids), min_ovr, best,
# target (fw/mf/df/gk, "" = all), stat ("ovr" or a stat), amount}]; a card belongs when it meets
# every filter given (best N: of the Market cards, by rating), its tiers are a named special's
# (_tc_special_groups). A new or changed one counts from the next login.
CUSTOM_COLORS = os.path.join(HERE, "gamedata", "teamcolors.json")
TC_CUSTOM = 81000


def tc_condition(c):
    """SQL on players p of an own color's filters (all must hold; none = every card)."""
    ints = lambda k: [int(x) for x in c.get(k) or ()]
    parts = ([_S(*ints("seasons"))] if ints("seasons") else []) + ([_CLUB(*ints("clubs"))] if ints("clubs") else [])
    parts += [f"p.nationality IN ({_in(ints('nations'))})"] if ints("nations") else []
    parts += [_PIDS(*ints("players"))] if ints("players") else []
    parts += [f"{POSOVR} >= {int(c['min_ovr'])}"] if c.get("min_ovr") else []
    return " AND ".join(parts) or "1"


def tc_custom():
    """[(id, name, description, SQL condition, boost, best N)] of the admin page's colors."""
    try:
        with open(CUSTOM_COLORS, encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for c in rows if isinstance(rows, list) else ():
        try:
            out.append((int(c["id"]), str(c["name"]), str(c.get("desc") or c["name"]), tc_condition(c),
                        (str(c.get("target") or ""), str(c["stat"]), int(c["amount"])), int(c.get("best") or 0) or None))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def tc_specials():
    """TC_NAMED_SPECIALS and the admin page's colors: (id, description, condition, boost, best N).
    A description is its own key in responses/localization.json (a missing one keeps the Indonesian
    literal below, so the defaults never change). The admin page's own descriptions are as given."""
    return (tuple((cid, tr(desc, desc), cond, b, best) for cid, desc, cond, b, best in TC_NAMED_SPECIALS)
            + tuple((cid, desc, cond, b, best) for cid, _, desc, cond, b, best in tc_custom()))


def _tc_boost(groups, boost):
    """groups with a TOOLTIP boost (target, stat, amount) added to every tier."""
    target, stat, n = boost
    extra = {"type": stat, "amount": n, **({"target": target} if target else {})}
    return [dict(g, boosts=g["boosts"] + [extra]) for g in groups]


def _tc_special_groups(boost, players=5):
    """A special color's tiers: 5-6 / 7-8 / 9-11 players, OVR up to the tooltip's OVR (else +3,
    with a stat tooltip on top). A set of fewer than 5 players has one tier: all of them."""
    target, stat, n = boost
    top = n if stat == "ovr" else 3
    groups = (_tc_groups((players, 11, top)) if players < 5
              else _tc_groups((5, 6, max(1, top - 2)), (7, 8, max(1, top - 1)), (9, 11, top)))
    return groups if stat == "ovr" else _tc_boost(groups, boost)


_TC_BUILD = None
_TC_STAMP = None
# Config filters are turned into SQL, so only known columns are accepted.
TC_MATCH_STATS = set(STAT_COLS) | {"skillmoves", "internationalrep", "height",
                                   "preferredposition1", "attackingworkrate", "defensiveworkrate"}


def _tc_group_tuples(groups):
    """[{count_min,count_max,boosts}] -> [(lo,hi,ovr amount)] for the overlay's tiers format."""
    return [(g["count_min"], g["count_max"], g["boosts"][0]["amount"]) for g in groups]


def _tc_boosts(boost):
    """One (target, stat, amount) tuple / dict / list of them -> list of boost dicts."""
    if not boost:
        return []
    items = boost if isinstance(boost, list) else [boost]
    out = []
    for b in items:
        if isinstance(b, dict):
            out.append({"target": b.get("target", ""), "stat": b.get("stat", "ovr"),
                        "amount": int(b.get("amount", 0))})
        else:
            out.append({"target": b[0], "stat": b[1], "amount": int(b[2])})
    return [b for b in out if b["amount"]]


def _tc_record(cid, ctype, teamid, name, description, tiers=None, boosts=(), source="code",
               sql=None, match=None, best=0, grade=None, lockey=None):
    return {"teamcolorid": cid, "type": ctype, "teamid": teamid, "name": name,
            "description": description, "boostgroups": [], **({"grade": grade} if grade is not None else {}),
            "_tiers": list(tiers) if tiers else None, "_boosts": _tc_boosts(boosts),
            "_sql": sql, "_match": match, "_best": best, "source": source, "_lockey": lockey}


def _tc_base_records():
    """Layer 1: the current constants, normalized into one record shape."""
    key = lambda cid: TC_KEYS.get(cid, f"TEAMCOLOR_ATTRIBUTES_TEAM{cid}")
    out = [
        _tc_record(TC_CLUB, "club", -1, key(TC_CLUB),
                   trf("TEAMCOLOR.club.description", "Pemain dari klub yang sama"),
                   _tc_group_tuples(TC_CLUB_GROUPS), match={"any_club": True}),
        _tc_record(TC_NATION, "nation", -1, key(TC_NATION),
                   trf("TEAMCOLOR.nation.description", "Pemain dari negara yang sama"),
                   _tc_group_tuples(TC_GROUPS), match={"any_nation": True}),
    ]
    for cid, g, name, groups in TC_GRADE:
        out.append(_tc_record(cid, "grade", -1, name,
                              trf("TEAMCOLOR.grade.description", "Pemain grade +{g} ke atas", g=g),
                              _tc_group_tuples(groups), grade=g, match={"grade": g}))
    for cid, t, b in TC_NAMED_CLUBS:
        out.append(_tc_record(cid, "club", t, key(cid),
                              trf("TEAMCOLOR.namedclub.description", "Pemain klub ini (sekarang atau dulu)"),
                              _tc_group_tuples(TC_CLUB_GROUPS), b, match={"clubs": [t], "history": True}))
    for cid, n, b in TC_NAMED_NATIONS:
        out.append(_tc_record(cid, "nation", n, key(cid),
                              trf("TEAMCOLOR.namednation.description", "Pemain dari negara ini"),
                              _tc_group_tuples(TC_GROUPS), b, match={"nations": [n]}))
    for label, codes in tc_seasons():
        cid = TC_SEASON + codes[0]
        tid, b = TC_SEASON_NAMES.get(codes[0], (None, None))
        name = tid if isinstance(tid, str) else key(tid) if tid else f"Season {label}"
        groups = _tc_special_groups(b) if b else TC_GROUPS  # seasons always use 5-player tiers
        out.append(_tc_record(cid, "special", str(cid), name,
                              trf("TEAMCOLOR.season.description", "Pemain season {label}", label=label),
                              _tc_group_tuples(groups), b, match={"seasons": list(codes)}))
    for cid, desc, cond, b, best in TC_NAMED_SPECIALS:
        out.append(_tc_record(cid, "special", str(cid), key(cid), tr(desc, desc),
                              boosts=b, sql=cond, best=best,
                              match={"seasons": None} if cid in (132, 139) else None))
    return out


def _tc_custom_records():
    """Layer 3: colors made in admin, still read from hc.CUSTOM_COLORS (unchanged format)."""
    return [_tc_record(cid, "special", str(cid), name, desc, boosts=b, sql=cond, best=best,
                       source="custom", match={"seasons": None})
            for cid, name, desc, cond, b, best in tc_custom()]


def tc_match_condition(m):
    """Structured filters from config/team_colors.json -> SQL on players p. No raw SQL."""
    m = m or {}
    parts = []
    ints = lambda k: [int(x) for x in (m.get(k) or ())]
    if m.get("seasons"):
        parts.append(_S(*ints("seasons")))
    if m.get("clubs"):
        clubs = ints("clubs")
        parts.append(_CLUB(*clubs) if m.get("history", True) else f"p.teamid IN ({_in(clubs)})")
    if m.get("nations"):
        parts.append(f"p.nationality IN ({_in(ints('nations'))})")
    if m.get("players"):
        parts.append(_PIDS(*ints("players")))
    if m.get("min_ovr"):
        parts.append(f"{POSOVR} >= {int(m['min_ovr'])}")
    for stat, minimum in (m.get("stats") or {}).items():
        if stat in TC_MATCH_STATS:
            parts.append(f"p.{stat} >= {int(minimum)}")
    if m.get("special_seasons"):
        parts.append(_SPECIAL)
    return " AND ".join(parts) or "1"


def _tc_normalize(cid, ctype, teamid, m):
    """Resolve club/nation teamid from match filters; force special/feature to the color id.

    Config ``add`` entries and ``overrides`` must agree here: a single-club / single-nation
    color carries that integer id (the client rechecks it at half time), anything broader
    becomes a special color whose teamid is the color id string. Feature colors are keyed
    by color id in teamColorSpecials too, so their teamid is never hand-editable.
    """
    if ctype in ("club", "nation"):
        field = "clubs" if ctype == "club" else "nations"
        single = m.get(field) or []
        other = (any(m.get(k) for k in ("seasons", "players", "clubs" if field == "nations" else "nations"))
                 or bool(m.get("min_ovr")) or bool(m.get("stats")) or bool(m.get("special_seasons")))
        if single and len(single) == 1 and not other:
            return ctype, int(single[0])
        if single or other:
            return "special", str(cid)
        return ctype, teamid
    if ctype in ("special", "feature"):
        return ctype, str(cid)
    return ctype, teamid


def _tc_apply_patch(rec, patch):
    cid = rec["teamcolorid"]
    if patch.get("enabled") is False:
        return None
    rec["source"] = "config"
    for src, dst in (("label", "name"), ("name", "name"), ("description", "description")):
        if src in patch:
            rec[dst] = str(patch[src])
    if "localizationkey" in patch:
        rec["_lockey"] = str(patch["localizationkey"])
    if "grade" in patch:
        rec["grade"] = int(patch["grade"])
    if "teamid" in patch:
        rec["teamid"] = patch["teamid"]
    if "type" in patch:
        rec["type"] = str(patch["type"])
    if "tiers" in patch:
        rec["_tiers"] = [tuple(t) for t in patch["tiers"]]
    boosts = patch.get("boosts") or ([patch["boost"]] if patch.get("boost") else None)
    if boosts is not None:
        rec["_boosts"] = _tc_boosts(boosts)
    if "match" in patch:
        m = dict(patch["match"])
        rec["_match"] = m
        rec["_sql"] = None
    # The client rechecks club/nation colors by a single integer teamid. A multi-team
    # filter (or one mixing seasons / players) must become a special color with a string
    # teamid, or native would count a different club at half time. Config entries that
    # hand-type a teamid are normalized here so two colors can never share one key.
    rec["type"], rec["teamid"] = _tc_normalize(
        cid, rec["type"], rec["teamid"], rec.get("_match") or {})
    return rec


def _tc_new_record(p):
    cid = int(p["id"])
    ctype = str(p.get("type") or "special")
    m = dict(p.get("match") or {})
    # teamid is derived from type + match, never trusted from the form: a nation with a
    # single id gets that integer, special/feature get the color id as a string. This is
    # what used to send 80001 as teamid=-1 when the field was left blank.
    ctype, teamid = _tc_normalize(cid, ctype, p.get("teamid") if "teamid" in p else -1, m)
    return _tc_record(cid, ctype, teamid,
                      str(p.get("label") or p.get("name") or f"Team color {cid}"),
                      str(p.get("description") or p.get("label") or p.get("name") or f"Team color {cid}"),
                      p.get("tiers"), p.get("boosts") or p.get("boost") or (), source="config",
                      match=m, best=int((m.get("best") or 0)), grade=p.get("grade"),
                      lockey=p.get("localizationkey"))


def _tc_merged_records():
    raw = _tc_config.read()
    records = _tc_base_records() + _tc_custom_records()
    # Add config records before overrides so an override can patch an add-only id (e.g. a
    # 34xxx feature color) instead of disabling it as "missing".
    for p in raw.get("add") or ():
        rec = _tc_new_record(p)
        # A config add may reuse a client id that already exists as a built-in color (e.g. 885
        # 上海申花 in TC_NAMED_CLUBS). Drop the built-in row so the config version fully replaces
        # it instead of emitting two records with the same teamcolorid.
        records = [r for r in records if r["teamcolorid"] != rec["teamcolorid"]]
        records.append(rec)
    by = {r["teamcolorid"]: r for r in records}
    disabled = set(int(c) for c in raw.get("disabled") or ())
    for cid, patch in (raw.get("overrides") or {}).items():
        cid = int(cid)
        if cid in disabled:
            continue
        rec = _tc_apply_patch(by.get(cid), patch) if cid in by else None
        if rec is None:
            disabled.add(cid)
        elif rec is not by.get(cid):
            by[cid] = rec
            records = [rec if r["teamcolorid"] == cid else r for r in records]
    return [r for r in records if r["teamcolorid"] in by and r["teamcolorid"] not in disabled]


def _tc_stamp():
    def stamp(path):
        try:
            s = os.stat(path)
            return (os.path.abspath(path), s.st_mtime_ns, s.st_size)
        except OSError:
            return (os.path.abspath(path), None, None)
    return (stamp(_tc_config.FILE), stamp(CUSTOM_COLORS))


def tc_build():
    """The one place where the three layers become colors + card sets."""
    global _TC_BUILD, _TC_STAMP
    stamp = _tc_stamp()
    if _TC_BUILD is not None and stamp == _TC_STAMP:
        return _TC_BUILD
    defs = _tc_merged_records()
    sets = {}
    # A special is matched by the client with `teamColorSpecials[teamid].indexOf(spid)`, so its
    # teamid is the key of that map and must be unique. Config entries may carry a hand-typed
    # teamid (the admin form used to default it to the color id); two specials sharing one string
    # would silently overwrite each other in the payload. The id is authoritative.
    for r in defs:
        if r["type"] in ("special", "feature"):
            r["teamid"] = str(r["teamcolorid"])
    with closing(_db()) as c:
        for r in defs:
            if r["type"] not in ("special", "feature"):
                continue
            cid = r["teamcolorid"]
            cond = r.get("_sql") or tc_match_condition(r.get("_match"))
            got = c.execute(f"SELECT p.spid, p.playerid FROM players p WHERE {cond} ORDER BY {POSOVR} DESC").fetchall()
            best = int(r.get("_best") or (r.get("_match") or {}).get("best") or 0)
            if best:
                got = [x for x in got if on_market(x[0])][:best]
            sets[cid] = (frozenset(s for s, _ in got), len({p for _, p in got}))
    for r in defs:
        boosts = r.get("_boosts") or []
        if r["type"] in ("special", "feature"):
            # A special's first boost sets the OVR top (_tc_special_groups); adding it again
            # would double the OVR bonus. Extra non-OVR boosts are the tooltip stats.
            if r.get("_tiers"):
                groups = _tc_groups(*r["_tiers"])
            elif boosts:
                b = boosts[0]
                groups = _tc_special_groups((b["target"], b["stat"], b["amount"]),
                                            min(5, sets.get(r["teamcolorid"], ((), 0))[1]))
                boosts = boosts[1:]
            else:
                groups = TC_GROUPS
            for b in boosts:
                if b["stat"] != "ovr":
                    groups = _tc_boost(groups, (b["target"], b["stat"], b["amount"]))
        else:
            groups = _tc_groups(*(r.get("_tiers") or _tc_group_tuples(TC_GROUPS)))
            for b in boosts:
                groups = _tc_boost(groups, (b["target"], b["stat"], b["amount"]))
        r["boostgroups"] = groups
    _TC_BUILD, _TC_STAMP = {"defs": defs, "sets": sets}, stamp
    return _TC_BUILD


def invalidate_team_colors():
    global _TC_BUILD, _TC_STAMP
    _TC_BUILD, _TC_STAMP = None, None


def tc_defs():
    """Normalized effective records, including private _match/_boosts/source fields."""
    return tc_build()["defs"]


def tc_special_sets():
    """{special color id: (frozenset of spids, distinct player count)} after all three layers."""
    return tc_build()["sets"]


def tc_colors():
    """Client payload from the effective table: only the fields TeamColorController reads.
    Named specials (including admin ones) with no card are left out, as before; season colors
    are always listed."""
    seasons = {TC_SEASON + codes[0] for _, codes in tc_seasons()}
    sets = tc_special_sets()
    out = []
    for r in tc_defs():
        cid = r["teamcolorid"]
        if r["type"] in ("special", "feature") and cid not in seasons and not sets.get(cid, ((), 0))[1]:
            continue
        rec = {k: v for k, v in r.items() if not k.startswith("_") and k != "source"}
        # A config color may carry the client's own LANGUAGESTRING key: send that as the name
        # so getLocalizedString resolves it (e.g. TEAMCOLOR_ATTRIBUTES_EVOLVE34002 -> 绿军归来)
        # instead of showing a literal label in every locale.
        if r.get("_lockey"):
            rec["name"] = r["_lockey"]
        out.append(rec)
    return out


# admin.save_colors() and the old tests still call .cache_clear() on these; keep the hook.
tc_special_sets.cache_clear = invalidate_team_colors
tc_colors.cache_clear = invalidate_team_colors


def ep_teamcolor(query, body):
    """GET /static/info/teamcolor (once per login). A special color lists its cards by spid.
    The client matches `teamColorSpecials[teamid].indexOf(card.spid)` (TeamColorController,
    availableTeamColor), so a card absent from the list can never activate the color.

    Config-layer specials (80000-80999) are matched by bare playerid across *all* seasons, and
    the cards a user actually fields in a national/tournament cup are system cards that are never
    in `owned`: sending only the owned intersection made every configured player combination
    silently do nothing there. Their sets are small (tens to ~1k spids), so send them whole.
    Built-in sets can hold 65k spids each (2 MB for all of them) and keep the owned-only filter:
    a card bought later counts on the server at once and gets its boost from the next login."""
    st = _state()
    owned = {int(p["spid"]) for p in st["teams"].get(str(_default_slot(st)), {}).get("players", [])}
    sets = tc_special_sets()
    # Send the whole set for config-layer colors (config/team_colors.json). They match by bare
    # playerid across seasons, and the cards used in national/tournament cups are system cards
    # that are never in `owned`; filtering by owned made every configured combination silently
    # do nothing there. Built-in and admin-custom colors keep the owned-only filter (a card
    # bought later counts from the next login). Use the record's source, not the id range: a
    # config feature color now also lives in the client's 34001-34045 range.
    whole = {r["teamcolorid"] for r in tc_defs() if r["source"] == "config"}
    specials = {}
    for c in tc_colors():
        if c["type"] not in ("special", "feature"):
            continue
        cid = c["teamcolorid"]
        spids = sets.get(cid, ((), 0))[0]
        specials[c["teamid"]] = sorted(spids if cid in whole else (owned & spids))
    return _json({"teamColors": tc_colors(), "teamColorSpecials": specials})


CLUB_HISTORY = os.path.join(HERE, "gamedata", "club_history.json")  # tools/club_history.py's careers


@functools.lru_cache(maxsize=None)
def tc_static():
    """({spid: (playerid, teamid, nationality)}, {playerid: {former club ids}}) from fifadb. A
    player's former clubs are his career in CLUB_HISTORY where it has him (up to the running season,
    PR #39), else FO3's own playerhistory (up to 2017): what install puts in the client's
    clubhistory, which TeamColorController counts on the squad screen (user: "apakah karir klub
    sudah mempengaruhi team color?": the server still counted FO3's)."""
    with closing(_db()) as c:
        cards = {s: (p, t, n) for s, p, t, n in c.execute("SELECT spid, playerid, teamid, nationality FROM players")}
        hist = {}
        for p, t in c.execute("SELECT playerid, teamid FROM playerhistory"):
            hist.setdefault(p, set()).add(t)
    try:
        with open(CLUB_HISTORY, encoding="utf-8") as f:
            hist.update({int(p): {r[0] for r in rs} for p, rs in (json.load(f).get("players") or {}).items()})
    except (OSError, ValueError, AttributeError):
        pass
    return cards, hist


def _tc_tier(groups, n):
    return next((i for i, g in enumerate(groups) if g["count_min"] <= n <= g["count_max"]), None)


def tc_fits(rec, spid, pid, club, nation, hist, sets):
    """Whether one card counts for a non-generic color after all three layers."""
    cid, ctype = rec["teamcolorid"], rec["type"]
    if ctype in ("special", "feature"):
        return spid in sets.get(cid, ((), 0))[0]
    m = rec.get("_match") or {}
    if ctype == "club":
        clubs = m.get("clubs") or ([int(rec["teamid"])] if rec["teamid"] not in (-1, None) else [])
        if not clubs:
            return False
        return club in clubs or (m.get("history", True) and any(c in clubs for c in hist.get(pid, ())))
    if ctype == "nation":
        nations = m.get("nations") or ([int(rec["teamid"])] if rec["teamid"] not in (-1, None) else [])
        return nation in nations
    return False


def active_teamcolors(team):
    """team.teamcolors: the colors the starting XI meets, with enough distinct players (as
    TeamColorController.updatePlayerCount counts them): one generic club / nation color per club
    and nation, the named ones, the specials and the upgrade colors."""
    cards, hist = tc_static()
    defs = tc_defs()
    sets = tc_special_sets()
    generic = {r["teamcolorid"]: r for r in defs if r["teamcolorid"] in (TC_CLUB, TC_NATION)}
    counts, seen, xi = {}, set(), []
    for p in team["squad"]["positions"]:
        c = cards.get(int(p["spid"])) if p.get("pos", POS_SUB) < POS_SUB else None
        if c is None or c[0] in seen:
            continue
        seen.add(c[0])
        pid, teamid, nation = c
        spid = int(p["spid"])
        xi.append((spid, pid, teamid, nation))
        keys = [(TC_CLUB, t) for t in {teamid} | hist.get(pid, set())] + [(TC_NATION, nation)]
        keys += [("special", cid) for cid, (spids, _) in sets.items() if spid in spids]
        for k in keys:
            counts[k] = counts.get(k, 0) + 1
    out = []
    # the side's own club first, then the other clubs its cards came from (a loaned player keeps a
    # color for the club on his card and for the ones he played for before). teamid ascending was
    # the rule before, which put Real Madrid before Real Sociedad just because 243 < 457 (a Liga
    # side's team colors then read as somebody else's club).
    own = int(team.get("teamid") or 0)
    for (cid, teamid), n in sorted(((k, n) for k, n in counts.items() if k[0] != "special"),
                                   key=lambda kn: (kn[0][0], kn[0][1] != own, kn[0][1])):
        rec = generic.get(cid)
        i = _tc_tier(rec["boostgroups"], n) if rec else None
        if i is not None and teamid > 0:
            out.append({"teamcolorid": cid, "boostindex": i, "teamid": teamid})
    for r in defs:
        cid, ctype = r["teamcolorid"], r["type"]
        if ctype == "grade" or (r.get("_match") or {}).get("any_club") or (r.get("_match") or {}).get("any_nation"):
            continue
        n = (counts.get(("special", cid), 0) if ctype in ("special", "feature") else
             sum(tc_fits(r, s, pid, club, nation, hist, sets) for s, pid, club, nation in xi))
        i = _tc_tier(r["boostgroups"], n)
        if i is not None:
            # special colors carry their teamid as a string, like tc_colors()
            out.append({"teamcolorid": cid, "boostindex": i, "teamid": r["teamid"]})
    grade = {iid(p): grade_of(p) for p in team["players"]}
    xi_grade = [grade.get(str(p.get("id") or p["spid"]), 0)
                for p in team["squad"]["positions"] if p.get("pos", POS_SUB) < POS_SUB]
    for r in defs:
        if r["type"] != "grade":
            continue
        i = _tc_tier(r["boostgroups"], sum(x >= int(r["grade"]) for x in xi_grade))
        if i is not None:
            out.append({"teamcolorid": r["teamcolorid"], "boostindex": i, "teamid": -1})
    return out


def fill_squad(sq, players, score=None, exclude=None):
    """11 starters + 7 subs (Enums.PLAYERPOSITION "SUB"; without a bench the squad screen says
    "Tidak cukup pemain"). A hole in the XI (a suspended / red-injured card excluded from the
    18 slots, or issue #7: an upgrade of two starters of one player) takes the best-fitting sub:
    natural position for that slot first, then same line (GK/DF/MF/FW), then rating. The bench
    is topped up with the best Tim inti cards. One card per player in the 18, like the client
    (PLAYERLIST_CHANGEPLAYER_FAIL_POPUP_INFO_DUPLICATIONPLAYER). `score` overrides the card
    rating (CPU sides pass their condition/stamina-weighted score). `exclude` is a set of full
    spids (serving a suspension) that stay in players[] for the pre-match list's red-card badge
    but may never occupy one of the 18 slots."""
    exclude = exclude or set()
    pos = sq["positions"]
    card = {p["id"]: p for p in players}
    rating = lambda p: score(p) if score else player_ovr(p)
    best = lambda ps: sorted(ps, key=lambda p: -rating(card.get(p["id"], p)))
    taken = {int(s["spid"]) % 1000000 for s in pos if str(s.get("spid")) not in exclude}
    spare = []
    for p in best(p for p in players if p.get("state") == "first" and str(p.get("spid")) not in exclude):  # Tim inti only
        if int(p["spid"]) % 1000000 not in taken:
            taken.add(int(p["spid"]) % 1000000)
            spare.append({"spid": p["spid"], "pos": POS_SUB, "id": p["id"]})
    forms = formation_table()
    form = next((f for f in forms["common"] + list(forms["teams"].values()) if f["formationid"] == sq.get("formation")),
                {"positions": [f[0] for f in gen_teams.FORMATION], "offsets": [{"x": f[1], "y": f[2]} for f in gen_teams.FORMATION]})
    shape = form["positions"]
    used = {s["pos"] for s in pos if s["pos"] < POS_SUB}
    holes = [x for x in shape if x not in used][:max(0, 11 - len(used))]
    pool = [s for s in pos if s["pos"] == POS_SUB and str(s.get("spid")) not in exclude] + spare
    pref = card_positions([card[s["id"]]["spid"] for s in pool if s["id"] in card])

    def fit(hole, s):
        """3 = preferredposition1 fits the slot, 2 = a secondary position fits, 1 = same line,
        0 = neither. gen_teams.FITS keeps LB/RB and LM/RM on their own side."""
        pp = pref.get(int(card[s["id"]]["spid"])) if s["id"] in card else None
        if not pp:
            return 0
        fits = gen_teams.FITS.get(int(hole)) or ()
        if pp[0] in fits:
            return 3
        if any(x in fits for x in pp if x >= 0):
            return 2
        if pp[0] >= 0 and gen_teams.player_line(pp[0]) == gen_teams.player_line(int(hole)):
            return 1
        return 0

    for hole in holes:
        if not pool:
            break
        s = max(pool, key=lambda s: (fit(hole, s), rating(card.get(s["id"], s))))
        pool.remove(s)
        s["pos"] = hole
        s.pop("starting", None)
        if s not in pos:
            pos.append(s)
    pos += [s for s in pool if s not in pos][:max(0, 7 - sum(s["pos"] == POS_SUB for s in pos))]
    # a starter needs starting [attacking, defensive participation, x, y]: without it the client
    # moves him to the bench (PlayerListUtil, issue #7 again: filled holes had none, and Formasi
    # then saved them without it). x/y = his slot in the formation.
    spot = dict(zip(shape, form["offsets"]))
    for s in pos:
        if s["pos"] < POS_SUB and len(s.get("starting") or []) < 4:
            xy = spot.get(s["pos"], {"x": 0.5, "y": 0.5})
            s["starting"] = [gen_teams.PARTICIPATION, gen_teams.PARTICIPATION, xy["x"], xy["y"]]


# Formasi's squad picker (SquadScreenHandler, issue #20: it was an empty box): STATICVALUES
# limit.preset_squad_count entries named MULTIPLE_SQUAD_SLOT1.. = Squad A, B, C; a slot i is
# locked below coach level limit["preset_squad_level<i>"] (none = open). Picking one sends
# PUT /coach/me/squad {squad, kickers, captain, presetidx} (apply_squad).
PRESET_SQUADS = 3


def preset_squads(team):
    """coach.teamsquadlist.preset of an owned team (owned_team): one squad per slot. The slot in
    use (presetidx) is the squad itself; the others as they were left, without cards that are
    gone and topped up like the squad (a slot never used starts as a copy of the squad)."""
    # like selectPresetSquad, which keeps only Tim inti cards
    saved, ids, out = team.get("presets") or [], {p["id"] for p in team["players"] if p.get("state") == "first"}, []
    for i in range(PRESET_SQUADS):
        if i == team.get("presetidx", 0) or i >= len(saved) or not saved[i]:
            out.append(team["squad"])
            continue
        sq = copy.deepcopy(saved[i])
        sq["positions"] = [s for s in sq["positions"] if str(s.get("id")) in ids]
        fill_squad(sq, team["players"])
        sq["captain"] = squad_captain(sq, team["players"])
        out.append(sq)
    return out


# Form (issue #44: "Player form showing arrow in front of player name"): a card's condition, the arrow
# the squad lists put before the name (PlayerListItemTeamColorRenderer.getConditionName: <= -5 worst,
# <= -2 bad, 0 normal, <= 2 good, more best; no condition, no arrow). Each card's form is drawn anew
# every day at 00:00 WIB, mostly normal. Not verified: what native does with it in a match.
FORMS = ((-5, 1), (-2, 3), (0, 8), (2, 3), (5, 1))  # (condition, weight)


def player_form(card_id, day=None):
    roll = int.from_bytes(hashlib.sha1(f"{day or today_wib()}:{card_id}".encode()).digest()[:4], "big")
    roll %= sum(w for _, w in FORMS)
    for form, w in FORMS:
        if roll < w:
            return form
        roll -= w


def attach_discipline_cards(team, st, cup=None, badge_trigger=False, include_cup=True):
    """Attach the client's native per-mode card ledgers to an owned club's cards so a
    suspended player stays visible in the squad lists with a red-card badge / tooltip
    instead of vanishing. `red` = an active suspension, `yellow` = accumulated cautions
    in that mode's ledger; the client checks `red > 0 || yellow >= 5` for the icon and
    best-XI filter, and `MATCH_RULES.cards.<mode>.yellow_max` for item-use rejection.
    The server keeps suspended cards out of the 18 squad slots (owned_team's `exclude`),
    so this is display-only and cannot let a banned card play.

    `cupcards` has no cup id in the client protocol, so it mirrors the cup referenced by
    `cup` (when building a cup match) or `st["cup_pending"]` (the one the player is in).
    `badge_trigger` is set on cup pre-match sides: SquadAssets' PlayerListItemTeamColorRenderer
    only checks seasoncards/rankedcards/es2cards under the ZONE_LEAGUE/LADDER/REGIONAL_LEAGUE
    branches (the cupcards branch is in an else that requires `condition === undefined`, which
    never happens on a match side). Its zone-independent trigger is `pdragon` as a status name,
    so a cup suspension sets `pdragon="redCard"` to show the badge; cupcards still carries the
    real ledger for SquadUtil's rejection, and seasoncards[0].red is set for the tooltip text.
    """
    if not team or not st:
        return team
    lg = st.get("league2") or {}
    leagueid = lg.get("leagueid")
    league_cards = ((lg.get("discipline") or {}).get("cards") or {})
    ladder_cards = ((st.get("ladder_discipline") or {}).get("cards") or {})
    es2_cards = ((st.get("es2_discipline") or {}).get("cards") or {})
    if cup is None:
        cp = st.get("cup_pending") or {}
        cups = st.get("cups") or {}
        cup = cups.get(cp.get("cupid")) or {}
        if not cup.get("discipline"):
            # No pending fixture: fall back to the most recently added cup with a card ledger.
            cup = next((v for v in reversed(list(cups.values()))
                        if (v.get("discipline") or {}).get("cards")), {})
    cup_cards = ((cup.get("discipline") or {}).get("cards") or {}) if include_cup else {}

    def pair(rec):
        rec = rec or {}
        return {"red": 1 if int(rec.get("suspended") or 0) > 0 else 0,
                "yellow": int(rec.get("yellow") or 0)}

    for p in team.get("players") or []:
        spid = str(p.get("spid") or "")
        if not spid:
            continue
        lr = pair(league_cards.get(spid))
        if leagueid is not None and (lr["red"] or lr["yellow"]):
            p["seasoncards"] = [dict(lr, leagueid=leagueid)]
        rr = pair(ladder_cards.get(spid))
        if rr["red"] or rr["yellow"]:
            p["rankedcards"] = rr
        er = pair(es2_cards.get(spid))
        if er["red"] or er["yellow"]:
            p["es2cards"] = er
        cr = pair(cup_cards.get(spid))
        if cr["red"] or cr["yellow"]:
            p["cupcards"] = cr
        if badge_trigger and cr["red"]:
            p["pdragon"] = "redCard"  # PlayerListItemTeamColorRenderer.setPlayerStatus(status)
            if leagueid is not None:
                cards = p.get("seasoncards") or []
                match = next((c for c in cards if c.get("leagueid") == leagueid), None)
                if match is None:
                    match = {"red": 0, "yellow": 0, "leagueid": leagueid}
                    cards.append(match)
                match["red"] = 1
                p["seasoncards"] = cards
    return team


def owned_team(raw, score=None, st=None, exclude_spids=None):
    """A stored team ({players:[{spid,...}], squad:{positions,captain,kickers,...}}) in the
    shape the client expects for a club it can show and play with (coach.team, match side.team).
    `score` is passed to fill_squad() to rank spare/bench cards (CPU form selection).
    `exclude_spids` are cards serving a suspension: they remain in players[] for the pre-match
    list's red-card badge but are never placed in the 18 squad slots or the kickers."""
    team = dict(raw)
    # An owned club refers to player *instances*: PlayerListUtil.getBestEleven maps
    # squad.positions[].id -> players[]._id (spid alone gives an empty XI -> null -> the
    # MenuScreen constructor throws = black FREEROAM).
    # CoachProxy.expandTeam: teamvalue = sum(price) of players with state "first" and grade > 0
    # getBestEleven matches positions[].id on players[]._id, attachSquadInfo and
    # generateFormatedPlayerList (Tim > Formasi / Peran pemain) on players[].id: send both.
    # Instance defaults: life = remaining contract matches (SquadUtil.needToReject drops <= 0),
    # levelinfo.level (FirstTeamInfo.updateAvgInfo average level). price = EP market value.
    # state "first" = Tim inti; no state = Tim Cadangan (Enums.getPlayerState: undefined ->
    # SECONDTEAM), set by /player/<id>/move/secondteam (stored as team2); Tukar Scout only
    # lists Tim Cadangan cards. A card in the 18 is always Tim inti (Formasi hides the others;
    # a state.json from before 5ffbfd8 can hold such a card, issue #7).
    # stamina 0..1: Liga's player lists draw it as a bar (PlayerListItemTeamColorRenderer in
    # ZONE_LEAGUE; without it the bar was empty, issue #16) and SquadUtil.getPositionScore weighs
    # it for the best XI. ponytail: always full, no fatigue kept between Liga matches.
    # condition 0..1: SquadUtil.getPositionScore multiplies calcPosOvr by it when present; with it
    # undefined the client skips the condition factor. Default to 1.0 (no state), stored overrides win.
    # The 5 match-HUD grades are applied later by match_side() only; this squad-side field stays a
    # float so the client's best-XI / team-rating math is not wrecked by an integer grade code.
    in18 = {str(s.get("id") or s["spid"]) for s in team["squad"]["positions"]}
    # Normalise against the stored instance BEFORE the `_`-prefixed rest counters are
    # stripped below, so a ranked/es2 injury keeps its exact remaining-match count.
    for p in team["players"]:
        normalize_injury_flags(p)
    team["players"] = [{**({} if p.get("team2") and iid(p) not in in18 else {"state": "first"}), "grade": 0, "life": 100,
                        "stamina": SQUAD_STAMINA_DEFAULT, "condition": SQUAD_CONDITION_DEFAULT,
                        **{k: v for k, v in p.items() if k != "team2" and not k.startswith("_")},
                        "levelinfo": player_levelinfo(p),
                        "__badges": card_badges(p["spid"]),
                        "_id": iid(p), "id": iid(p), "price": card_price(p["spid"], grade_of(p))}
                       for p in team["players"]]
    if STAMINA_ENABLED:
        # Orange injury: can still play, but its stamina bar is capped at 50% for the whole
        # injury (store_match_fitness applies the same cap when the injury is recorded). Clamp
        # on output too so coach / match sides never show a full bar for a manually seeded or
        # restored orange-injury card, nor after a kickoff recovery / stamina potion.
        for p in team["players"]:
            for tkey, fkey, skey in (("injurytype", "injured", "stamina"),
                                     ("rankedinjurytype", "rankedinjured", "rankedstamina"),
                                     ("es2injurytype", "es2injured", "es2stamina")):
                if int(p.get(tkey) or 0) == 2 and p.get(fkey):
                    try:
                        p[skey] = min(float(p[skey]), 0.5)
                    except (TypeError, ValueError, KeyError):
                        pass
    exclude = {str(s) for s in (exclude_spids or ())}
    sq = dict(team["squad"])
    sq["positions"] = [dict(p, id=str(p.get("id") or p["spid"])) for p in sq["positions"]
                       if str(p.get("spid")) not in exclude]
    fill_squad(sq, team["players"], score, exclude=exclude)
    # like the kickers below: a captain outside the XI (a stale/old save, or one moved
    # to the bench) would leave Formasi's default selection and the Peran panel empty
    sq["captain"] = squad_captain(sq, team["players"])
    # all KICKER_TYPES slots, each a starter: an empty or stale one (saves before issue #8 dropped
    # empty slots; a kicker moved to the bench) takes gen_teams' default, the last 5 starters
    xi = [s["id"] for s in sq["positions"] if s["pos"] < POS_SUB]
    kick = ([str(k) for k in sq.get("kickers") or []] + [""] * KICKERS)[:KICKERS]
    sq["kickers"] = [k if k in xi or not xi else xi[-KICKERS:][i % len(xi[-KICKERS:])] for i, k in enumerate(kick)]
    team["squad"] = sq
    team.update({"staffs": [], "staffroles": [], "staffroleidx": 1, "maxstaff": 0, "staffsmc": 0})  # mine: staff_team
    # PlayerListUtil.generateCaptainFromCoachInfo (Tim > Formasi) reads these at team level
    team.update({"captain": sq["captain"], "kickers": sq["kickers"], "presetidx": team.get("presetidx", 0)})
    team.setdefault("formations", [])
    if st is not None:
        attach_discipline_cards(team, st)
    return team


def xi_ratings(team):
    """{player id: rating} of an owned_team's XI as the squad lists show it (PlayerListUtil __ovr):
    Enums.calcPosOvr at his slot, on stats + grade boost + level - 1 (fillPlayerStaticData) +
    his team color boosts (TeamColorController over team.teamcolors: the best club / nation /
    special color by getBoostStatPoint plus the best grade color; "ovr" = every stat, a boost
    with a target only in that position group) + the boosts of the working staff of his group or
    of every group (applyStaffBoostStat)."""
    card = {iid(p): p for p in team["players"]}
    staff = [(s["position"], staff_stat(s)) for s in staff_working(team)]
    xi = [(str(s.get("id") or s["spid"]), s["pos"]) for s in team["squad"]["positions"]
          if s.get("pos", POS_SUB) < POS_SUB and str(s.get("id") or s["spid"]) in card]
    stats = card_stats([card[i]["spid"] for i, _ in xi])
    colors = {c["teamcolorid"]: c for c in tc_defs()}
    cards, hist = tc_static()
    sets = tc_special_sets()
    out = {}
    for i, pos in xi:
        p = card[i]
        spid, grp = int(p["spid"]), "gk" if pos == 0 else "df" if pos <= 8 else "mf" if pos <= 19 else "fw"
        pid, club, nation = cards.get(spid, (None, None, None))
        def fits(e, c):
            if c["type"] == "grade":
                return grade_of(p) >= int(c["grade"])
            if (c.get("_match") or {}).get("any_club"):
                return e["teamid"] in {club} | hist.get(pid, set())
            if (c.get("_match") or {}).get("any_nation"):
                return e["teamid"] == nation
            return tc_fits(c, spid, pid, club, nation, hist, sets)
        best = {}  # "base" / "grade": (point, boosts)
        for e in team.get("teamcolors") or []:
            c = colors[e["teamcolorid"]]
            if fits(e, c):
                bs = [b for b in c["boostgroups"][e["boostindex"]]["boosts"] if b.get("target", grp) == grp]
                point = sum(b["amount"] * (len(STAT_COLS) if b["type"] == "ovr" else 1) for b in bs)
                kind = "grade" if c["type"] == "grade" else "base"
                if point > best.get(kind, (0,))[0]:
                    best[kind] = (point, bs)
        add = dict.fromkeys(STAT_COLS, GRADE_BOOST[grade_of(p)] + player_levelinfo(p)["level"] - 1)
        for k, n in ((p.get("sp") or {}).get("stats") or {}).items():  # his growth (checkGrowthBoostPlayer)
            if k in add:
                add[k] += int(n)
        boosts = [(b["type"], b["amount"]) for _, bs in best.values() for b in bs] + \
                 [kn for kind, stat in staff if kind in STAFF_FIT or kind == grp.upper() for kn in stat.items()]
        for kind, n in boosts:
            for k in (STAT_COLS if kind == "ovr" else [kind] if kind in add else []):
                add[k] += n
        w = ROLE_WEIGHTS[POS_ROLE[pos]]
        out[i] = sum(n * (stats[spid][k] + add[k]) for k, n in w.items()) // 100
    return out


def team_summary(team, teamid):
    # MenuScreen TeamInfoNew.setData: TEAMNAME(summary.id) + loadTeamCrest(summary.id), setOVR(ovr);
    # TeamStaticInfo (Tim > Klub) also reads name, league.id, nation{id,name}, rival.name.
    # TeamInfoNew.setOVR reads ovr.FW/MF/DF (rating bars) as sent: the average of the ratings the
    # squad list shows (issue #18: card ratings alone, without level, slot and team color, ran
    # ~12 under them). Enums.PLAYERPOSITION index ranges.
    ovr = xi_ratings(team)
    lines = {k: r for k, r in LINES.items() if k != "GK"}
    def line_ovr(r):
        v = [ovr.get(str(p.get("id") or p["spid"]), 0) for p in team["squad"]["positions"] if p.get("pos") in r]
        return round(sum(v) / len(v)) if v else 0
    return dict(roster_summary(teamid), id=teamid, ovr={k: line_ovr(r) for k, r in lines.items()})


def team_kit(teamid):
    # kit ids go to native as-is (freeroam kicker, 3D previews, match sides); {} = default goalie kit.
    # kit id = teamid << 5 | kittype (0 home, 1 away, 2 goalie): the match side reader (0x9480D0)
    # builds that itself for a side with no kit id, and the kit loader splits id >> 5 / id & 31 into
    # teamkits (teamtechid, teamkittypetechid) -> data/sceneassets/kit/kit_<team>_<type>_0.rx3.
    # teamid << 10 only looked right in FREEROAM (that path takes the team from elsewhere); in a
    # match it pointed at team (teamid << 5) = a checkerboard (GitHub issue #3).
    return {"availables": {k: {"id": teamid << 5 | t} for k, t in (("home", 0), ("away", 1), ("goalie", 2))}}


START_EP = _gs.START_EP  # 起步资金, from config/game_settings.json

# The economy (issue #30, the reporter: "make player prices and player card packs more expensive
# and realistic ... configurable through the GM Admin Panel"). gamedata/economy.json, set on the
# admin page's Ekonomi tab; the default is the easy game this server always had:
#   players   x on every card's value (card_price: the Market, selling, team value, Tukar, packs)
#   packs     x on the Shop's pack prices (when the Shop is not free: the Shop tab's switch)
#   start_ep  the EP a new manager starts with
#   dynamic   the Market moves (market_value): a card's price drifts day by day, managers list
#             bargains and you may ask up to MARKET_ASK_MAX of the price, so buying low and selling
#             high pays; off = a fixed Market where nothing is gained by trading back and forth
# A Shop that costs EP (SHOP_FREE off) sells at worth, rounded up (product_price; packs at their
# cards' dearest swing: pack_worth).
#   strict    with a paid Shop, nothing turns EP into more EP (strict_economy, Sulit): an Upgrade costs
#             at least what it adds (enhance_cost; a restore costs EP), a Tukar v2 or Scout offer is
#             worth at most the cards given (trade_cap). Off (Santai, Realistis): the game's own
#             rules, a 2% Upgrade fee, a restore for upgrade points, offers without a cap (user:
#             "harga upgrade pemain terlalu mahal", "ikuti aturan game aslinya saja untuk Realistis")
ECONOMY_FILE = os.path.join(HERE, "gamedata", "economy.json")
ECONOMY_DEFAULT = {"players": 1.0, "packs": 1.0, "start_ep": START_EP, "dynamic": False, "strict": False}


def economy_clean(cfg):
    """cfg's valid settings over ECONOMY_DEFAULT."""
    out = dict(ECONOMY_DEFAULT)
    for k in ("players", "packs"):
        v = cfg.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0.1 <= v <= 100:
            out[k] = float(v)
    v = cfg.get("start_ep")
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10 ** 12:
        out["start_ep"] = v
    for k in ("dynamic", "strict"):
        if isinstance(cfg.get(k), bool):
            out[k] = cfg[k]
    return out


def strict_economy():
    """The strict rules (ECONOMY_DEFAULT): on and a Shop that costs EP."""
    return ECONOMY["strict"] and not SHOP_FREE


def load_economy():
    try:
        with open(ECONOMY_FILE, encoding="utf-8") as f:
            return economy_clean(json.load(f))
    except (OSError, ValueError, AttributeError):
        return dict(ECONOMY_DEFAULT)


ECONOMY = load_economy()


def set_economy(cfg):
    """Save and apply new economy settings; the prices cached at the old ones are dropped."""
    global ECONOMY
    new = economy_clean(cfg)
    os.makedirs(os.path.dirname(ECONOMY_FILE), exist_ok=True)
    with open(ECONOMY_FILE, "w", encoding="utf-8") as f:
        json.dump(new, f, indent=1)
    ECONOMY = new
    pack_ev.cache_clear()
    vm_value.cache_clear()
    trade2_pool.cache_clear()
    _T3_POOL.clear()
    return new


# Enums.VIP_DETAIL_*: NONE 0, VIP 1<<1, VVIP 1<<2, VVIP_SEA 1<<4
VIP_DETAIL = 2
VIP_UNTIL = 2051222400000  # 2035-01-01, ms


def add_ep(st, n):
    """Credit match/season/cup EP to the active coach (shown by /coach/me money.ep)."""
    coach = next(c for c in st["coaches"] if c["slot"] == _default_slot(st))
    coach["ep"] = coach.get("ep", START_EP) + int(n)


# Manager > Info Manager (issue #33: its Jum.Rekor tab showed only "-"). CoachTotalRecordTabPage
# draws once /coach/me has all of createdat (W3C), playtime (s), career and statistics, and reads
# statistics .league, .friendly (with its custom/quick/vscom rows), .simulation, .club and
# .ladder.highrecords {count, rank [i], winningstreak [i]} without guards: one missing stops the
# rest. coach["record"] keeps what this server can count (league, cup and Rank matches, league
# titles and best level, cups, the Market); friendlies, simulations and clubs do not exist here.
CUP_LEVELS = 5  # statistics.cup.cupwins [AI level 0..4]


def coach_record(coach, part):
    """A coach's record of one kind (league, cup, ladder, market), created empty."""
    return coach.setdefault("record", {}).setdefault(part, {})


def record_match(st, part, gf, ga):
    """A finished league or cup match of mine (my goals gf, theirs ga)."""
    r = coach_record(my_coach(st), part)
    for k in ("wins", "draws", "losses", "goals", "goalsconceded", "streak", "maxstreak"):
        r.setdefault(k, 0)
    res = "wins" if gf > ga else "losses" if gf < ga else "draws"
    r[res] += 1
    r["goals"] += gf
    r["goalsconceded"] += ga
    r["streak"] = r["streak"] + 1 if res == "wins" else 0
    r["maxstreak"] = max(r["maxstreak"], r["streak"])


def record_trade(coach, kind, spid, amount, now=None):
    """A card bought (kind "buy") or sold ("sell") on the Market: the count and the dearest."""
    r = coach_record(coach, "market")
    r[kind] = r.get(kind, 0) + 1
    top = r.get("max" + kind)
    if not top or amount > top["amount"]:
        r["max" + kind] = {"amount": int(amount), "spid": int(spid), "name": card_name(spid),
                           "date": w3c(time.time() if now is None else now)}


def coach_statistics(st, coach, slot):
    """/coach/me statistics: Rank (ladder_statistics plus the record's count, best rank and best
    win streak per ladder), league, cup, and the empty friendly / simulation / club records."""
    rec = coach.get("record", {})
    lg, cup, lad = rec.get("league", {}), rec.get("cup", {}), rec.get("ladder", {})
    ladder = (ladder_statistics(st)[0] if slot == _default_slot(st) else
              {"seasons": [], "highrecords": {"elo": [LADDER_START] * LADDER_COUNT, "division": [None] * LADDER_COUNT}})
    ladder["highrecords"].update(count=lad.get("count", 0), rank=lad.get("rank", [0] * LADDER_COUNT),
                                 winningstreak=lad.get("winningstreak", [0] * LADDER_COUNT))
    rows = lambda: {k: [0] * 5 for k in ("wins", "draws", "losses")}  # 1 vs 1 .. 5 vs 5
    fr = coach.get("record", {}).get("friendly", {})  # friendly_record
    frows = lambda k: {**rows(), **fr.get(k, {})}
    return {"ladder": ladder,
            # noramlbest (sic) / ultimatebest: the level shown is it - 10 / - 20; leaguewins: an
            # array the titles count sums (shown only when not empty)
            "league": {**{k: lg.get(k, 0) for k in ("wins", "draws", "losses", "goals", "goalsconceded", "normalwins",
                                                    "noramlbest", "ultimatewins", "ultimatebest")},
                       "winningstreak": {"max": lg.get("maxstreak", 0)}, "leaguewins": [0]},
            "friendly": {"custom": frows("custom"), "quick": {**frows("quick"), "winningstreak": {"max": [fr.get("best", 0)]}},
                         "vscom": frows("vscom")},
            "simulation": {k: {"wins": 0, "draws": 0, "losses": 0} for k in ("custom", "quick", "vscom")},
            "winstreak": [], "club": {}, "esports2": koth_statistics(st, coach), "boxingday": arena_statistics(coach),
            "cup": {**{k: cup.get(k, 0) for k in ("wins", "draws", "losses", "abandonments")},
                    "cupwins": cup.get("cupwins", [0] * CUP_LEVELS), **({"highrecords": cup["best"]} if cup.get("best") else {})}}


def coach_career(coach, team):
    m = coach.get("record", {}).get("market", {})
    return {"appat": coach.setdefault("appat", w3c(time.time())), "clubs": 1, "maxplayers": len(team["players"]),
            "buyplayers": m.get("buy", 0), "sellplayers": m.get("sell", 0),
            **{k: m[k] for k in ("maxbuy", "maxsell") if k in m}}  # none = "Tidak ada pertukaran"


# Play time (Info Manager's "Waktu bermain"): the gaps between the game's requests, up to
# PLAYTIME_GAP (a whole match sends nothing for its length); a longer silence is time away. Kept
# in memory and added to the active coach whenever the state is saved.
PLAYTIME_GAP = 1200
PLAYTIME = {"last": 0.0, "pending": 0.0}


def note_activity(now=None):
    now = time.time() if now is None else now
    if 0 < now - PLAYTIME["last"] <= PLAYTIME_GAP:
        PLAYTIME["pending"] += now - PLAYTIME["last"]
    PLAYTIME["last"] = now


def fold_playtime(st):
    if PLAYTIME["pending"] >= 1 and st.get("coaches"):
        coach = my_coach(st)
        coach["playtime"] = coach.get("playtime", 0) + int(PLAYTIME["pending"])
        PLAYTIME["pending"] -= int(PLAYTIME["pending"])


def coach_me(st, slot):
    """Body of the /coach/me resource (CoachProxy). Field paths are the ones its
    fetchCoach* methods read; values are a fresh account. startFreeRoam waits for this
    resource to validate before signing on."""
    coach = next(c for c in st["coaches"] if c["slot"] == slot)
    raw = st["teams"].get(str(slot), {"squad": {"positions": [], "kickers": []}, "players": []})
    # /coach/me is also called for non-default managers (ep_coaches): their club data is parked
    # in coach["clubdata"], so read discipline / cups / club through their own view.
    own = manager_data(st, slot)
    view = st if own is st else {**st, **{k: own[k] for k in CLUB_DATA if k in own}}
    team = owned_team(raw, st=view)
    team.update(staff_team(raw))  # Tim > Manajemen Staff; summary.ovr below counts the working ones
    teamid = coach["teamid"]
    team["formations"] = team_formations(teamid)
    team["teamcolors"] = active_teamcolors(team)
    shape = default_formation(teamid)  # a team that came back without one: the shape its slots are
    if shape and team["squad"].get("formation") is None:
        team["squad"]["formation"] = shape["formationid"]
    return {
        # _id: the Peringkat manajer tab finds my own row by it; hiderank: its "hide me" box
        "id": coach["_id"], "_id": coach["_id"], "hiderank": coach.get("hiderank", False),
        "name": coach["name"], "slot": slot, "teamid": coach["teamid"], "team": team,
        # CoachProxy.expandMoney parses money.mpdata.until as a W3C date; an exception there
        # silently aborts onChangeCoachMeResource before squad/players are read.
        "money": {"ep": coach.get("ep", START_EP), "es": coach.get("es", 0), "cash": 0, "mp": 0, "useable_mp": 0,
                  "mpdata": {"point": 0, "until": "2030-01-01T00:00:00.000Z"}},
        # always a VIP member playing from an official PC warnet (IGR / GCA): CoachProxy.igr,
        # isVip() = vipDetail > 0 and vipExpireAt in the future; vipStatus.VIP1 = VIP expiry
        # after a VVIP period (updateVipExpireAt)
        "igr": True, "vipDetail": VIP_DETAIL, "vipExpireAt": VIP_UNTIL, "vipStatus": {"VIP1": VIP_UNTIL},
        # the Quest window's GP (this week's; CoachProxy.expandMoney: money.gp = gpdata.point, cleared
        # once until passes) and the achievement badges (missions)
        "sp": {"point": 0, **coach_sp_out(coach)}, "gpdata": {"point": mission_gp(coach), "until": w3c(week_end())},
        "badges": coach.get("missions", {}).get("badges", []), "currentbadge": coach.get("missions", {}).get("currentbadge", 0),
        # league.leagueid -> CoachProxy.leagueId: Single > Liga builds the league from it
        # statistics.ladder: Multiple > Rank's record tab (LadderMatchController.rebuildLadderRecordInfo
        # reads seasons [{sid, ...}] and highrecords {elo [i], division [i]}, i = ladder index;
        # without it the screen stopped on a UI error): my ladder record (ladder_statistics)
        "levelinfo": coach_levelinfo(coach),
        # Manager > Info Manager (issue #33): createdat + playtime + career + statistics (see
        # coach_statistics); profile {description, picture, views} for its Summary tab
        "statistics": coach_statistics(st, coach, slot),
        "createdat": coach.setdefault("appat", w3c(time.time())), "playtime": int(coach.get("playtime", 0)),
        "profile": {"description": "", "views": 0, **coach.get("profile", {})},
        "league": {"leagueid": roster_summary(teamid).get("league", {}).get("id", 0)},
        # limits.cups -> CupProxy.playMax (cups you can run at once); limits.players/baseplayers
        # -> the market's player-slot check (TransferPurchaseTabPage._limitPlayerCount)
        # limits.firstTeam: Skuad tab moveToFirstTeam reads it first and silently gives up when
        # it is missing, so Tim Cadangan cards (packs, trades) could never reach Tim inti/Formasi
        "club": {"clubid": club_id(view)}, "uimode": 0, "limits": {"cups": 3, "players": MAX_PLAYERS, "baseplayers": MAX_PLAYERS,
                                             "firstTeam": FIRST_TEAM_MAX},
        # CoachProxy.favorite: the Market's favorite list ({spid, grade} rows, POST
        # /transfer/favorites). The Favorit tab (TransferPurchaseFavoriteTabPage) expands them
        # through staticdata, and every row's star reads isFavoritePlayer() against it, so an
        # empty list here made the star a no-op.
        "transferfavorites": coach_favorites(coach), "currdivision": "",
        # Manager > Info Manager > "Hasil tanding multiplayer": my Rank matches (ladder_record)
        "multiplay": coach.get("multiplay", []),
        # playlimit {modeid: {playcount}}: Liga's Mulai/Simulasi buttons compare playcount with
        # PLAYLIMIT.maxplay; without the key playcount stays undefined and they stay disabled
        "playlimit": {},
        "kit": team_kit(teamid), "summary": team_summary(team, teamid),
        # Tim > Klub > Informasi tim (issue #9): TeamStaticInfo reads career.appat (start date,
        # W3C; a manager from before this field gets the day it is first sent) and stadium {id};
        # TeamManagementTeamInfoTabPage draws its player panel only once stadium is defined
        "career": coach_career(coach, team),
        "stadium": {"id": club_stadium(teamid)},
        # cups -> CupProxy.cupPlayList: {metaid, cupid} of cups not left yet (front screen resumes
        # them; an ended one shows its won/eliminated screen with the reward button -> /leave)
        "items": coach_items(st, slot), "matchstats": [], "scouters": coach_scouters(st, slot),
        "cups": [{"metaid": c["metaid"], "cupid": c["_id"]} for c in (view.get("cups") or {}).values()],
        # SquadScreenHandler: formation combobox reads /coach/me?path=formations
        "formations": team["formations"],
        # Formasi opens preset squad team.presetidx (STATICVALUES has `limit`): generateCaptainFrom
        # CoachInfo copies THIS coach-level teamsquadlist into its team and SquadUtil.selectPresetSquad
        # reads .preset[i] {formation, positions, kickers, captain}; none (was []) = "Tidak cukup
        # pemain". The client re-fills holes / bench and saves it.
        "teamsquadlist": {"preset": preset_squads(team)},
    }


def coach_me_resources(st, slot):
    """The /coach/me resource for a reply's `resources`. CoachProxy's fetchCoach* read
    getData("/coach/me?path=X"), which NetEvent.getDataEx resolves by walking this body; pushing
    every ?path= part too re-ran onChangeCoachMeResource per part and nested the client's
    resource chain until AS3 "Error #1023: Stack overflow" at login.

    `resource` as well as `uri`: CupProxy.onCupCreateReceived walks a reply's resources and reads
    _loc2_.resource.substr(0, 4) on EVERY entry (CupProxy.as:860), so an entry carrying only `uri`
    throws "TypeError: Error #1010: A term is undefined" and the cup screen never opens -- the
    crash seen right after POST /cup/new once this /coach/me resource was pushed there (2026-11-26).
    FeedResource itself only reads `uri`, so both keys point at the same thing."""
    return [{"resource": "/coach/me", "uri": "/coach/me", "body": coach_me(st, slot)}]


def _default_slot(st):
    return next((c["slot"] for c in st["coaches"] if c["_id"] == st["defaultcoachid"]),
                st["coaches"][0]["slot"] if st["coaches"] else 0)  # default manager deleted: the other one


def ep_coach_me(query, body):
    st = _state()
    return _json(coach_me(st, _default_slot(st)))


def ep_coach_onready(query, body):
    # POST /coach/me/onready comes right after CoachProxy.invalidate() -> reset() (which nulls
    # _squad); without /coach/me in this reply the menu is built with squad null (black FREEROAM).
    # /inbox/my/notifications (an Array) readies SystemMessageProxy, its only feed: until then
    # MenuScreenMediator.onReady never runs, so the Messenger screen is never attached and the
    # Messenger button does nothing (issue #30, presence). It carries the login notice of the
    # original game (CoachProxy.checkTransfermarketOfferList, unused in this build) while a sold
    # offer waits to be collected: "Seorang pemain telah dijual di bursa transfer."
    st = _state()
    if settle_offers(st):  # sold while I was away
        _save(st)
    notes = [note("transfermarket", "list", {"title": "TRANSFERMARKET_LOGIN_ALARM"})
             for _ in range(any(o["status"] == "sold" for o in slot_offers(st)))]
    return _json({"result": True, "resources": coach_me_resources(st, _default_slot(st))
                  + [{"uri": "/inbox/my/notifications", "body": notes}]})


# The manager-scoped club data is the default manager's while he is active, and travels with
# him on PUT /coach/<slot>/default. Issue #40 ("Can't play league match when using team in other
# league than la liga"): a second manager got the first one's Liga, his own club missing from it.
# The Rank / KOTH card ledgers, pre-match preferences and a pending enhance restore belong to
# the manager too -- keeping them at the top level let manager A's suspensions and settings leak
# into manager B (and let B consume A's suspension matches). An in-progress room / match result
# is a session, not club data: it is dropped on switch so B never inherits A's room or pending
# fixture.
CLUB_DATA = ("league2", "cups", "match", "trade", "club",
             "ladder_discipline", "es2_discipline", "matchprefs", "enhance_restore")
SESSION_DATA = ("room", "ladder_pending", "cup_pending")


def manager_data(st, slot):
    """Read-only view of the club-scoped state for `slot` (active manager: top-level `st`)."""
    if slot == _default_slot(st):
        return st
    coach = next((c for c in st["coaches"] if c["slot"] == slot), None)
    return (coach or {}).get("clubdata", {})


def switch_default_coach(st, cid):
    old = next((c for c in st["coaches"] if c["_id"] == st.get("defaultcoachid")), None)
    if old is None or old["_id"] != cid:
        if old is not None:
            old.setdefault("clubdata", {}).update({k: st.pop(k) for k in CLUB_DATA if k in st})
        for k in SESSION_DATA:
            st.pop(k, None)
        new = next((c for c in st["coaches"] if c["_id"] == cid), {})
        st.update(new.pop("clubdata", {}))
    st["defaultcoachid"] = cid


def ep_default_coach(slot, query, body):
    # PUT /coach/<slot>/default: the client calls setLocalCoachId(body.resources[0].body.id);
    # resources are also fed to cached resources, so /coach/me (CoachProxy) goes first.
    st = _state(); switch_default_coach(st, coach_id(slot))
    daily_login(st)  # first login of the day: today's reward goes to the Bag
    rental_expire(st)  # Skuad Pinjaman: last month's rented cards leave
    if str(slot) in st["teams"]:
        balance_first_team(st["teams"][str(slot)])
        fix_formation(st["teams"][str(slot)], next(c["teamid"] for c in st["coaches"] if c["slot"] == slot))
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


TACTIC_SLOTS = 6


def default_tactic(i):
    # TacticsController.setCurrentTactics fields; sliders 1..100, teammentality 1..5,
    # positioning (1 organised, 2 free form) / defenderline (1 cover, 2 offside trap) are 1|2
    # radios (TwoRadioButton value = index + 1; native stores value - 1, so 0 was 0xFF).
    # name "" -> client fills the localized preset name.
    return {"id": i, "name": "", "teammentality": 3,
            "bus": {"buildupspeed": 50, "passing": 50, "positioning": 1},
            "cc": {"passing": 50, "crossing": 50, "shooting": 50, "positioning": 1},
            "def": {"mentality": 50, "aggression": 50, "teamwidth": 50, "defenderline": 1}}


def fix_radios(t):
    """A tactic with its 1|2 radios in range (ones saved before the fix hold 0)."""
    for part, key in (("bus", "positioning"), ("cc", "positioning"), ("def", "defenderline")):
        if isinstance(t.get(part), dict):
            t[part][key] = min(2, max(1, int(t[part].get(key) or 1)))
    return t


def _tactics(st):
    slot = str(_default_slot(st))
    saved = st.setdefault("tactics", {}).setdefault(slot, {})
    return saved, [fix_radios(saved.get(str(i)) or default_tactic(i)) for i in range(TACTIC_SLOTS)]


def ep_tactic_all(query, body):
    # GET /game/my/tactic/all -> Array of 6 tactics (TeamManagementTeamTacticsTabPage.onReceived)
    return _json(_tactics(_state())[1])


def ep_tactic(i, query, body):
    """Save (PUT, body = tactic), reset (DELETE -> {result, resources:[{body: default}]}), or GET:
    the in-match tactic manager's "Reset" takes the whole reply as the tactic to apply (it used to
    land in the reset branch, wiping the saved slot and sending {result, resources})."""
    req = json.loads(body or b"{}")
    st = _state(); saved, tactics = _tactics(st)
    if "bus" in req:
        saved[str(i)] = fix_radios(dict({k: v for k, v in req.items() if k != "_method"}, id=i))
        _save(st)
        return _json({"result": True})
    if req.get("_method") == "DELETE":
        saved.pop(str(i), None); _save(st)
        return _json({"result": True, "resources": [{"uri": f"/game/my/tactic/{i}", "body": default_tactic(i)}]})
    return _json(tactics[int(i)] if 0 <= int(i) < TACTIC_SLOTS else default_tactic(int(i)))


# --------------------------------------------------------------------------- #
# Single > Liga (League 2.0). LeagueCupProxy builds the whole calendar client-side from
# /league2/me: league.teams + openingday, one match per round from createSchedule (ported
# below as league_round). The server keeps results and the table:
#   creation screen: GET /league2/me (difficultybest/difficultyselect), /league2/reward,
#     POST /league2/sponsor/<difficulty>, POST /league2/calendar {difficulty, sponsor}
#   a round: POST /league2/match (-> /match/<id> resource, stage created) ->
#     PUT /match/<id>/side/<s>/ready (-> stage playing -> StartSingleMatch) ->
#     PUT /match/<id>/end {home:{id,score}, away:{id,score}} -> leagueparam + /league2/me
#   or POST /league2/match/sim (no play), POST /league2/sleep (bye round)
# laststatus "league:<round>" tells the client which day it is (LeagueCupProxy.setToday).
# --------------------------------------------------------------------------- #
LEAGUE_SIZE = 10  # the reference size a season's EP is set for (the creation screen shows 10 crests)
# Issue #40 follow-up ("how to get full team in league table (not 10 team) and full match
# schedule"; user: "Sesuaikan dengan jumlah klub di liga tersebut"): a season has every club of my
# league with a full squad (Premier League 20 -> 38 rounds; at most LEAGUE_MAX). The client builds
# any size (createSchedule, monthly calendars, scrolling tables; the creation screen shows 10 of
# the crests). A season's EP and EXP by place are scaled to the size, the winner's as with 10.
LEAGUE_MAX = 24


def _db():
    c = sqlite3.connect(gen_teams.DB); c.row_factory = sqlite3.Row
    return c


@functools.lru_cache(maxsize=1)
def kit_teams():
    """teamids with a kit in the client (data/sceneassets/kit/kit_<id>_*.rx3 in a data_*.big),
    or None when the client cannot be read. A match against a kit-less club crashed the game
    before it loaded (upstream a135d79: Ansan Greeners and five other K League Challenge clubs)."""
    try:
        if os.path.join(HERE, "tools", "re") not in sys.path:
            sys.path.insert(0, os.path.join(HERE, "tools", "re"))
        import bigdir
        kits = {int(m.group(1)) for big in glob.glob(os.path.join(GAME, "data", "data_*.big"))
                for n, *_ in bigdir.entries(big) if (m := re.match(r"data/sceneassets/kit/kit_(\d+)_", n))}
    except Exception as e:
        print(f"client kits: {e!r}", flush=True)
        return None
    return kits or None


def has_kit(teamid):
    kits = kit_teams()
    return kits is None or int(teamid) in kits


def all_clubs():
    """Upstream's full club list (the clubs club_index is built from). Our club list lives in
    modules/team_picker.py with the NG-blocked / nation-wheel customizations, so reuse it here;
    _CLUB_POWER is filled by that same build for the Arena's star grades."""
    return club_index()


def league_teams(leagueid, mine):
    """My club + the other clubs of its league with a full squad, strongest first: the club picker's
    current-season list (club_index), plus -- when the league's card_sources is wider than current
    (allseason / a seasons list) -- any club of that league whose current-season cards fall short
    but that the source CAN field. So an allseason Liga can seat a club like AC Milan (47) whose
    current cards are too few; the opponent list matches the card source `roster()` builds them
    from (league_card_sources)."""
    from modules import tournaments  # local: the module imports this one
    teams = next((ts for _, leagues in club_index() for lid, ts in leagues if lid == leagueid), [])
    # The league-level source (via any of its clubs; per-team overrides are the exception, and a
    # club whose own override changes its pool is still listed if the league source fields it).
    src = None
    for tid in ([mine] + teams):
        sources = tournaments.league_card_sources(tid)
        if sources:
            src = next((s for s in sources if s.get("allseason") or s.get("seasons")), None)
            if src:
                break
    if src:
        from modules.team_picker import team_league
        have = set(teams)
        with closing(_db()) as c:
            for tid in (team_league().get(str(leagueid)) or {}).get("teamids", ()):
                tid = int(tid)
                if tid in have or tid == mine:
                    continue
                if gen_teams.can_field(c, tid, src):
                    teams.append(tid)
    return [mine] + [t for t in teams if t != mine][:LEAGUE_MAX - 1]

#region 联赛难度调整
# CPU squads are boosted by the league difficulty (difficultyselect = LEAGUE2_DIFFICULTY_<difficulty - 9>):
#   normal 10-19 = 普通1..普通10: cards stay +0, the EXP level rises evenly from LV.1 to LV.23
#                                 (1..PLAYER_MAX_LEVEL spread over the 10 tiers, 普通1 = LV.1,
#                                  普通10 = LV.23)
#   master 20-24 = 大师级 +1..+5: cards get +1/+3/+5/+8/+10 (the grade boost cap) and every
#                                 one of them plays at max level
# Grade and level are exactly what PlayerListUtil.fillPlayerStaticData calls totalBonus
# (level - 1 + GRADE_BOOST[grade]): owned_team() shows "+N / LV.<level>" cards, player_ovr /
# team_summary score them with it, and team_strength() applies the same to simulated fixtures,
# so a simulated and a played match rate the CPU identically.
MASTER_CPU_GRADE = {20: 1, 21: 3, 22: 5, 23: 8, 24: 10}
# 1 + round((PLAYER_MAX_LEVEL - 1) * (n - 1) / 9) for n = 1..10, integer math (round half up):
# 普通1..普通10 -> LV.1/3/6/8/11/13/16/18/21/23
NORMAL_CPU_LEVEL = {9 + n: 1 + (2 * (PLAYER_MAX_LEVEL - 1) * (n - 1) + 9) // 18
                    for n in range(1, 11)}


def cpu_grade(difficulty):
    """Grade forced onto every CPU card at this league difficulty (0 = normal league, +0 cards)."""
    return MASTER_CPU_GRADE.get(int(difficulty or 10), 0)


def cpu_level(difficulty):
    """EXP level forced onto every CPU card at this league difficulty (0 = leave the roster's LV.1)."""
    d = int(difficulty or 10)
    if d in MASTER_CPU_GRADE:
        return PLAYER_MAX_LEVEL
    return NORMAL_CPU_LEVEL.get(d, 0)


def graded_roster_team(teamid, grade, level=0):
    """A CPU club's roster with every player's grade and EXP level set, for a league match side.
    The roster files/gen_teams carry neither field (so a normal club plays +0, LV.1 cards);
    setting them here makes owned_team() show +N / LV.<level> cards and player_ovr/team_summary
    score them with GRADE_BOOST[grade] + level - 1. Level 0 leaves levelinfo untouched."""
    team = roster_team(teamid)
    if grade or level:
        players = []
        for p in team["players"]:
            q = dict(p)
            if grade:
                q["grade"] = grade
            if level:
                q["levelinfo"] = {"level": level, "exp": 0}
            players.append(q)
        team = dict(team, players=players)
    return team
#endregion

def league_round(teams, rnd):
    """Fixtures [(home, away)] of round rnd: LeagueCupProxy.createSchedule/getRotatedIndexAt
    (circle method; second half swaps home/away). None = bye (odd team count)."""
    n = len(teams); size = n + n % 2; per = size - 1
    flip, r = (rnd // per) % 2 == 1, rnd % per

    def rot(i):
        k = 0 if i == 0 else (i - 1 + r) % per + 1
        return teams[k] if k < n else None
    pairs = []
    for k in range(size // 2):
        a, b = rot(k), rot(size - 1 - k)
        f = (not flip) if (k == 0 and r % 4 > 1) else flip
        pairs.append((b, a) if f else (a, b))
    return pairs


def _poisson(rng, lam):
    lim, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= lim:
            return k
        k += 1


def team_strength(st, teamid, grade=0, level=0, roster=None):
    """Average rating (+ grade boost + level - 1) of the best 11. `grade`/`level` (the league CPU
    boost for this difficulty) are applied to a simulated opponent so sim and played matches rate
    them the same; my own club is always read from its stored cards and never boosted. `roster`
    lets league_play_round reuse the roster it already built for the fixture's simulated stats."""
    mine = teamid == my_teamid(st)
    raw = st["teams"].get(str(_default_slot(st))) if mine else None
    roster = roster or (graded_roster_team(teamid, grade, level) if ((grade or level) and not mine) else (raw or roster_team(teamid)))
    ovrs = sorted((player_ovr(p) + max(0, level - 1) for p in roster["players"]), reverse=True)[:11]
    return sum(ovrs) / len(ovrs) if ovrs else 60


def sim_score(rng, home, away):
    """ponytail: Poisson goals from the rating gap (+3 home edge); no match engine."""
    d = (home + 3 - away) / 10
    return _poisson(rng, max(0.3, 1.4 + 0.6 * d)), _poisson(rng, max(0.2, 1.1 - 0.6 * d))


def league_stats(teams, records, prev=None):
    """league.statistics {teamid: {wins, draws, losses, goals, goalsconceded, awaygoals,
    point, rank, before{rank, point}}} (LeagueCupProxy.makeLeagueRanking)."""
    s = {str(t): {"wins": 0, "draws": 0, "losses": 0, "goals": 0, "goalsconceded": 0,
                  "awaygoals": 0, "point": 0} for t in teams}
    for m in records:
        h, a = s[str(m["home"])], s[str(m["away"])]
        gh, ga = m["goals"]["home"], m["goals"]["away"]
        h["goals"] += gh; h["goalsconceded"] += ga
        a["goals"] += ga; a["goalsconceded"] += gh; a["awaygoals"] += ga
        if gh != ga:
            win, lose = (h, a) if gh > ga else (a, h)
            win["wins"] += 1; win["point"] += 3; lose["losses"] += 1
        else:
            h["draws"] += 1; a["draws"] += 1; h["point"] += 1; a["point"] += 1
    order = sorted(teams, key=lambda t: tuple(-v for v in (
        s[str(t)]["point"], s[str(t)]["goals"] - s[str(t)]["goalsconceded"], s[str(t)]["goals"], s[str(t)]["awaygoals"])))
    for i, t in enumerate(order):
        s[str(t)]["rank"] = i + 1
    for t, v in s.items():
        p = (prev or {}).get(t) or v
        v["before"] = {"rank": p["rank"], "point": p["point"]}
    return s


def my_teamid(st):
    return next(c["teamid"] for c in st["coaches"] if c["slot"] == _default_slot(st))


def l2_me(st):
    """GET /league2/me body; LeagueCupProxy.fetch* read each key as a path."""
    teamid = my_teamid(st)
    lg = st.get("league2") or {}
    if lg.get("league") and teamid not in lg["league"]["teams"]:  # another club's (saved before issue #40)
        lg = {"difficultyselect": lg.get("difficultyselect", 10)}
    me = {"teamid": teamid, "leagueid": lg.get("leagueid") or roster_summary(teamid).get("league", {}).get("id", 0),
          # creation screen: selectable = difficultybest - 10 (24 unlocks all 10 normal + 5
          # ultimate levels), preselected = difficultyselect - 10
          "difficultybest": 24, "difficultyselect": lg.get("difficultyselect", 10),
          # no cupqualifier/cupfinal keys: any object there makes fetchCupQualifier build
          # cup groups (makeLeagueCupGroupTeams -> TypeError on missing teamgroups)
          "laststatus": lg.get("laststatus", ""), "cupinfo": {"entered": False},
          "leader": {"league": {}, "cup": {}},
          # MenuScreen: season.status started/finished -> league front, else creation
          "sponsoroffice": lg.get("sponsoroffice", {"season": {"status": "none"}})}
    if lg.get("league"):
        me.update(openingday=lg["openingday"], league=lg["league"])
    return me


def l2_resources(st):
    return [{"uri": "/league2/me", "body": l2_me(st)}]


def ep_l2_me(query, body):
    return _json(l2_me(_state()))


def ep_l2_reward(query, body):
    # LeagueCupCreationScreen.onCalendarRewardsResourceReceived: Array indexed by difficulty
    # level (0-9 normal, 10-14 ultimate) of {ep, items[]}
    return _json([{"ep": 20000 * L2_REWARD_SCALE * (i + 1), "items": []} for i in range(15)])


# sponsorid -> its mission id; LEAGUE2SPONSOR.mission[mid] = League2_sponsor_title_<mid> with
# the target in "lv1": 2 = finish in the top N, 3 = N wins in a row, 4 = N clean sheets in a row
SPONSORS = {"1": "2", "2": "3", "3": "4"}
MISSION_TARGET = {"2": 3, "3": 3, "4": 2}  # keep in sync with LEAGUE2SPONSOR lv1


def ep_l2_sponsor(difficulty, query, body):
    """POST /league2/sponsor/<difficulty>: offers. OnReceivedSponsorList reads level, maxround
    and sponsors[] {_id, sponsorid, missions[{mid}]} (names/logos/goals from LEAGUE2SPONSOR)."""
    st = _state(); teamid = my_teamid(st)
    n = len(league_teams(roster_summary(teamid).get("league", {}).get("id", 0), teamid))
    return _json({"result": True, "level": 1, "maxround": 2 * (n - 1) - 1,
                  "sponsors": [{"_id": sid, "sponsorid": sid, "missions": [{"mid": mid}]} for sid, mid in SPONSORS.items()]})


def mission_progress(st, mid):
    """(progress args, achieved) of a sponsor mission from my league results so far."""
    lg = st.get("league2") or {}; league = lg.get("league") or {}
    me = my_teamid(st)
    mine = sorted((m for m in league.get("matchrecords", []) if me in (m["home"], m["away"])), key=lambda m: m["round"])
    goals = [(m["goals"]["home"], m["goals"]["away"]) if m["home"] == me else (m["goals"]["away"], m["goals"]["home"]) for m in mine]

    def best_run(ok):
        best = run = 0
        for g in goals:
            run = run + 1 if ok(g) else 0; best = max(best, run)
        return best
    target = MISSION_TARGET.get(mid, 1)
    if mid == "2":
        rank = league.get("statistics", {}).get(str(me), {}).get("rank", 0)
        done = len(mine) > league.get("maxround", 0)  # season over
        return [rank], done and 0 < rank <= target
    value = best_run((lambda g: g[0] > g[1]) if mid == "3" else (lambda g: g[1] == 0))
    return [value], value >= target


def ep_l2_achievement(query, body):
    """PUT /league2/sponsor/achievement -> the chosen sponsor's goals for the calendar tab
    (setSponsorGoalList: missions[{mid, achievement, progress[args]}]; getProgressString fills
    LEAGUE2SPONSOR.mission[mid].progress with progress)."""
    st = _state(); lg = st.get("league2") or {}
    mid = SPONSORS.get(str(lg.get("sponsor")), "2")
    progress, done = mission_progress(st, mid)
    return _json({"result": True, "level": 1, "missions": [{"mid": mid, "achievement": done, "progress": progress}]})


def ep_recommendation(query, body):
    """/static/info/authentic/team/recommendation: the six quick-creation clubs, built from
    fifadb (responses/'s gen_teams.py file serves them while 2017 is the current season)."""
    with closing(_db()) as c:
        return _json([t for t in (gen_teams.team(c, i) for i in gen_teams.DEFAULT_TEAMS) if t])


def ep_l2_calendar(query, body):
    """POST /league2/calendar {difficulty, sponsor}: start a season."""
    req = json.loads(body or b"{}")
    st = _state(); teamid = my_teamid(st)
    lid = roster_summary(teamid).get("league", {}).get("id", 0)
    teams = league_teams(lid, teamid)
    day = int(time.time() // 86400 * 86400 * 1000)  # today 00:00 UTC, ms
    rule = league_discipline_rule(lid)
    st["league2"] = {"leagueid": lid, "difficultyselect": int(req.get("difficulty") or 10),
                     "sponsor": req.get("sponsor"), "laststatus": "opening", "openingday": day,
                     "sponsoroffice": {"season": {"status": "started"}},
                     "discipline": {"rule": copy.deepcopy(rule) if rule else {}, "cards": {}, "cleared": []},
                     "league": {"teams": teams, "maxround": 2 * (len(teams) - 1) - 1, "nextround": 0,
                                "matchrecords": [], "statistics": league_stats(teams, [])}}
    _save(st)
    return _json({"result": True, "resources": l2_resources(st)})


def league_play_round(st, rnd, mine=None, seed=None):
    """Play league round rnd: my fixture gets `mine` (home, away goals) or is simulated,
    the rest is simulated. Updates table + laststatus, returns the client's leagueparam.
    Every simulated fixture also gets a simulated match report whose player stats go into the
    season records (see league_record), so the league's leaderboards cover the CPU clubs too;
    my fixture is recorded by the caller (ep_match_end from the real report, ep_l2_match's sim
    from its sim_result) and is skipped here."""
    lg = st["league2"]; league = lg["league"]
    if any(m["round"] == rnd for m in league["matchrecords"]):
        return {"matchtype": "league", "round": rnd, "leaguematches": [m for m in league["matchrecords"] if m["round"] == rnd]}
    rng = random.Random(seed)
    me = my_teamid(st); played = []
    grade = cpu_grade(lg.get("difficultyselect", 10))  # CPU cards are boosted by league difficulty,
    level = cpu_level(lg.get("difficultyselect", 10))  # in simulated fixtures just like in played ones
    rosters = {}

    def roster_of(tid):  # one build per club per round: strength and simulated stats share it
        if tid not in rosters:
            mine_t = tid == me
            rosters[tid] = (st["teams"].get(str(_default_slot(st))) or roster_team(tid)) if mine_t \
                else graded_roster_team(tid, grade, level)
        return rosters[tid]

    for h, a in league_round(league["teams"], rnd):
        if h is None or a is None:
            continue
        if mine is not None and me in (h, a):
            gh, ga = mine
        else:
            gh, ga = sim_score(rng, team_strength(st, h, grade, level, roster_of(h)),
                               team_strength(st, a, grade, level, roster_of(a)))
        if me in (h, a):
            record_match(st, "league", *((gh, ga) if h == me else (ga, gh)))  # Info Manager's record
        else:
            sim_fixture_records(st, roster_of(h), roster_of(a), gh, ga, rng)
        played.append({"type": "league", "matchtype": "league", "round": rnd, "home": h, "away": a,
                       "goals": {"home": gh, "away": ga}})
    league["matchrecords"] += played
    league["statistics"] = league_stats(league["teams"], league["matchrecords"], league["statistics"])
    league["nextround"] = rnd + 1
    lg["laststatus"] = f"league:{rnd}"
    advance_league_discipline(st, rnd)
    return {"matchtype": "league", "round": rnd, "leaguematches": played}


def league_match_body(st, req, playtype):
    me = coach_me(st, _default_slot(st)); teamid = me["teamid"]
    opp = req["away"] if req["home"] == teamid else req["home"]
    user = {"id": me["id"], "name": me["name"], "levelinfo": me["levelinfo"]}
    lg = st["league2"]
    # Recover the stored club's stamina for THIS kickoff (60% played / 80% rested). Doing it here
    # rather than at the previous match's end means an abandoned match (no /match/<id>/end) still
    # gets its recovery before the next round.
    apply_league_kickoff_recovery(st)
    grade = cpu_grade(lg.get("difficultyselect", 10))  # normal: +0 cards at LV.1..23 (rising per tier)
    level = cpu_level(lg.get("difficultyselect", 10))  # master: +N cards, every one at LV.23
    # No CPU fitness is persisted: the server only sees matches I actually play, so an AI
    # club's other fixtures cannot be tracked. match_side(cpu_form=True) rolls a fresh
    # condition + 0.9..1.0 bar and re-picks the XI on this private copy, so a cached roster
    # object never gets mutated.
    cpu_raw = copy.deepcopy(graded_roster_team(opp, grade, level))
    # Suspended cards stay on a copy of my stored club for the pre-match list's red-card badge
    # (seasoncards from attach_discipline_cards); owned_team/fill_squad keeps them out of the 18
    # slots, and the saved squad is untouched.
    my_raw = copy.deepcopy(st["teams"][str(_default_slot(st))])
    apply_league_discipline(my_raw, st, remove=False)
    excl = discipline_suspended(lg.get("discipline")) or set()
    match = new_match("League_2_league_MGR" if playtype == "mgr" else "League_2_league",
                      match_side(my_raw, teamid, user, _tactics(st)[1],
                                 st=st, exclude_spids=excl),
                      # colors=True: the CPU club plays with the club / nation / grade bonuses its
                      # XI meets, the way my side does (it used to play with none at all)
                      match_side(cpu_raw, opp, colors=True, cpu_form=True))
    gs = match["gamesettings"]
    gs["home"] = req["home"] == teamid  # I am always the left side
    gs["kit"] = ["home", "away"] if gs["home"] else ["away", "home"]
    apply_prematch(st, match)
    # league level 10..24: the in-match overlay shows LEAGUE2_DIFFICULTY_<difficulty - 9>
    gs["difficulty"] = lg.get("difficultyselect", 10)
    # MatchProxy.leagueparam: LeagueCupGameSettingScreen.onPlaying reads leagueparam.matchtype
    # unguarded (`p != null && t == "cupqualifier" || p.matchtype == "cupfinal"`) -> required
    match["leagueparam"] = {"matchtype": req.get("matchtype", "league"), "round": req.get("round", 0),
                            "home": req["home"], "away": req["away"], "leagueid": lg.get("leagueid")}
    return match


def sim_events(match, mine, opp, rng=random):
    """eventlist for Liga's simulation screen (LeagueCupFrontScreenSimulation.rebuildSimulationEvent):
    [{time 1..90, team 0 = mine / 1, player = a starter's spid, event}] in time order. GOAL_EVENT
    adds to the score it shows, so there is one per goal of the result (an ASSIST_EVENT before
    some); SHOT_ON_GOAL_EVENT is a miss unless the keeper's SAVE_EVENT follows; a second
    YELLOW_CARD_EVENT for a player shows red. The screen adds kick-off, half time and full time.
    It was sent empty, so a simulated match showed 0-0 and no play whatever the result."""
    xi = [[(int(p["spid"]), p["pos"]) for p in match["side"][s]["team"]["squad"]["positions"] if p["pos"] < POS_SUB]
          for s in ("left", "right")]
    keeper = [next((s for s, pos in x if pos == 0), x[0][0]) for x in xi]
    def outfield(t, w=(1, 3, 6)):  # DF / MF / FW: forwards score and shoot most
        field = [(s, w[0] if pos <= 8 else w[1] if pos <= 19 else w[2]) for s, pos in xi[t] if pos]
        return rng.choices([s for s, _ in field], [n for _, n in field])[0]
    ev = []
    for t, goals in ((0, mine), (1, opp)):
        for _ in range(goals):
            minute, scorer = rng.randint(1, 90), outfield(t)
            if rng.random() < 0.6:
                ev.append({"time": minute, "team": t, "player": outfield(t, (2, 4, 2)), "event": "ASSIST_EVENT"})
            ev.append({"time": minute, "team": t, "player": scorer, "event": "GOAL_EVENT"})
    for _ in range(rng.randint(3, 7)):
        t, minute = rng.randint(0, 1), rng.randint(1, 90)
        ev.append({"time": minute, "team": t, "player": outfield(t), "event": "SHOT_ON_GOAL_EVENT"})
        if rng.random() < 0.6:
            ev.append({"time": minute, "team": 1 - t, "player": keeper[1 - t], "event": "SAVE_EVENT"})
    for _ in range(rng.randint(0, 3)):
        t = rng.randint(0, 1)
        ev.append({"time": rng.randint(1, 90), "team": t, "player": outfield(t, (4, 3, 1)), "event": "YELLOW_CARD_EVENT"})
    return sorted(ev, key=lambda e: e["time"])  # stable: an assist stays before its goal, a save after its shot


def sim_result(match, events, my_home, rng=random):
    """match.result for a simulated Liga match, shaped like the report a played match posts at
    /match/<id>/end, which PostMatchResultDefaultScene.onResultReceived reads (scores, the
    formation's player stats, possession, attack direction, MOTM). Built from the simulation's
    events; it was missing, so the result screen after a simulation stayed blank. id/dbid are
    player ids (spid % 1e6) as in the client's own report, spid the card's (fill_players); y counts
    from the far goal (keeper at 0.98)."""
    pair = lambda lo, hi, rate: (lambda n: [round(n * rate), n])(rng.randint(lo, hi))
    teams = []
    for t, s in ((0, "left"), (1, "right")):
        pos = match["side"][s]["team"]["squad"]["positions"]
        players = []
        for p in (p for p in pos if p["pos"] < POS_SUB):
            mine = [e["event"] for e in events if e["team"] == t and e["player"] == int(p["spid"])]
            goals, assists, shots = mine.count("GOAL_EVENT"), mine.count("ASSIST_EVENT"), mine.count("SHOT_ON_GOAL_EVENT")
            saves, yellow = mine.count("SAVE_EVENT"), mine.count("YELLOW_CARD_EVENT")
            pid, start = int(p["spid"]) % 1000000, p.get("starting") or [1, 1, 0.5, 0.5]
            players.append({
                # role = the squad position (0 = keeper put every player at the goal) and spid = the
                # card's, whose season the labels show (issue #26); id/dbid stay the player id
                "id": str(pid), "spid": int(p["spid"]), "dbid": pid, "role": p["pos"], "x": start[2], "y": round(1 - start[3], 4),
                "rating": round(min(PLAYER_MATCH_RATING["max"], max(PLAYER_MATCH_RATING["min"],
                                    PLAYER_MATCH_RATING["base"] + goals + PLAYER_MATCH_RATING["goal_extra"] * max(0, goals - 1)
                                    + PLAYER_MATCH_RATING["assist"] * assists
                                    + PLAYER_MATCH_RATING["assist_extra"] * max(0, assists - 1)
                                    + PLAYER_MATCH_RATING["save"] * saves + PLAYER_MATCH_RATING["yellow"] * yellow
                                    + rng.uniform(*PLAYER_MATCH_RATING["noise"]))), 1),
                "goals": goals, "assists": assists, "saves": saves, "shotsOnGoal": goals + shots,
                "shotAttempt": goals + shots + rng.randint(0, 1) * bool(p["pos"]),
                "passes": pair(20, 50, rng.uniform(0.7, 0.92)) if p["pos"] else pair(5, 15, 0.8),
                "dribbles": pair(0, 6, 0.6), "tackles": pair(0, 5, 0.6) if p["pos"] else [0, 0],
                "cards": [min(yellow, 1), int(yellow >= 2)], "injure": [0, 0],
                "runDistanceMeter": round(rng.uniform(8000, 12000) if p["pos"] else rng.uniform(3000, 5000), 1),
                "longTermStamina": 1})
        total = lambda k: sum(p[k] for p in players)
        sums = lambda k: [sum(p[k][0] for p in players), sum(p[k][1] for p in players)]
        teams.append({
            "id": match["side"][s]["team"]["teamid"], "score": total("goals"), "goals": total("goals"),
            "assists": total("assists"), "saves": total("saves"), "shotsOnGoal": total("shotsOnGoal"),
            "shotAttempt": total("shotAttempt"), "passes": sums("passes"), "dribbles": sums("dribbles"),
            "tackles": sums("tackles"), "cards": sums("cards"), "crossPasses": pair(5, 20, 0.35),
            "throughPasses": pair(2, 10, 0.4), "blocks": pair(0, 5, 0.5), "fouls": sums("cards")[0] + rng.randint(2, 8),
            "offsides": rng.randint(0, 3), "clearances": rng.randint(5, 20), "intercepts": rng.randint(5, 20),
            "tackles_inbox": 0, "passes_inbox": 0, "intercepts_inbox": 0, "dribble_inbox": 0,
            "rating": round(sum(p["rating"] for p in players) / len(players), 2), "runDistanceKm": round(total("runDistanceMeter") / 1000, 1),
            "players": players, "substitutes": [], "users": [], "shootout": 0, "injuredPlayers": 0,
            "reserved": [{"id": str(int(p["spid"]) % 1000000), "rating": 0, "dbid": int(p["spid"]) % 1000000}
                         for p in pos if p["pos"] == POS_SUB]})
    mine_poss = rng.randint(40, 60)  # possession totals add up to 100; left / center / right likewise
    for team, share in zip(teams, (mine_poss, 100 - mine_poss)):
        left = rng.randint(15, 45); center = rng.randint(20, 100 - left - 10)
        team["possession"] = {"total": share, "left": left, "center": center, "right": 100 - left - center,
                              "df": rng.randint(10, 30), "mf": rng.randint(40, 60), "fw": rng.randint(10, 30)}
    me, opp = ("home", "away") if my_home else ("away", "home")
    side = {me: teams[0], opp: teams[1]}
    result = {"myTeam": me, "opponentTeam": opp, "home": side["home"], "away": side["away"], "matchFinishedTime": 5400,
              "forfeits": 0, "motm": {}}
    return match_rating_adjust(result, events=events)


def ep_l2_match(query, body, sim=False):
    """POST /league2/match {matchtype, playtype, round, home, away, date} -> a /match/<id>
    resource (MatchProxy.registerByResource). /match/sim plays the round right away."""
    req = json.loads(body or b"{}")
    st = _state(); lg = st.get("league2")
    if not lg or not lg.get("league"):
        return _json({"result": False, "reason": "LEAGUE_FAIL"})
    coupon = None
    if sim:  # one League Simulation coupon (any item of that type, as the client counts them)
        coupon = next((i for i in my_coach(st).get("items", []) if i["remains"] > 0 and i["itemid"] in ITEMS
                       and ITEMS[i["itemid"]][2] == "LEAGUE_SIMULATION"), None)
        if coupon is None:
            return _json({"result": False, "reason": "NOT_ENOUGH_ITEM"})
        coupon["remains"] -= 1
        my_coach(st)["items"] = [i for i in my_coach(st)["items"] if i["remains"] > 0]
    match = league_match_body(st, req, req.get("playtype"))
    st["match"] = match
    lg["pending"] = {"id": match["id"], "round": req.get("round", 0), "home": req["home"], "away": req["away"]}
    out = {"result": True}
    if sim:
        rnd = req.get("round", 0)
        fresh = not any(m["round"] == rnd for m in lg["league"]["matchrecords"])
        param = league_play_round(st, rnd)
        mine = next((m for m in param["leaguematches"] if my_teamid(st) in (m["home"], m["away"])), None)
        match.update(stage="closed", simulated=True)
        match["gamesettings"]["simulated"] = True
        g = mine["goals"] if mine else {"home": 0, "away": 0}
        mine_g, opp_g = (g["home"], g["away"]) if mine and mine["home"] == my_teamid(st) else (g["away"], g["home"])
        events = sim_events(match, mine_g, opp_g)
        match["result"] = sim_result(match, events, match["gamesettings"]["home"])  # the result screen after it
        if fresh:  # the simulated round's stats, my XI and the CPU side, from the same result
            league_record(st, match["result"])
        # The simulated match's result carries the same per-player `cards` as a played report,
        # so a simulated round feeds the season's discipline state just like a real one.
        store_league_discipline(st, match, match["result"])
        # then the reward screen: EXP and EP as after a played match (without it the screen stayed
        # empty and the way back to the Liga menu stopped there)
        match["reward"] = match_reward(st, match["result"], live=False)  # no tactic points for a simulation
        add_ep(st, match["reward"]["money"]["reward"]["total"])
        lg.pop("pending", None)  # the round is played already
        out.update(leagueparam=param, eventlist=events, score=mine and mine["goals"])
    _save(st)
    out["resources"] = ([{"uri": f"/match/{match['id']}", "body": match}]
                        + (l2_resources(st) + coach_me_resources(st, _default_slot(st)) if sim else []))  # coupon count
    return _json(out)


def ep_l2_sleep(query, body):
    """POST /league2/sleep {matchtype, round}: my bye round; the others still play."""
    req = json.loads(body or b"{}")
    st = _state(); lg = st.get("league2")
    param = league_play_round(st, req.get("round", 0)) if lg and lg.get("league") else {}
    _save(st)
    return _json({"result": True, "leagueparam": param, "resources": l2_resources(st)})


def ep_l2_finish(query, body):
    """PUT /league2/abandon: give up the season (back to the creation screen)."""
    st = _state()
    lg = st.get("league2") or {}
    st["league2"] = {"difficultyselect": lg.get("difficultyselect", 10)}
    _save(st)
    return _json({"result": True, "resources": l2_resources(st)})


LINES = {"GK": range(0, 1), "DF": range(1, 9), "MF": range(9, 20), "FW": range(20, 28)}  # Enums.PLAYERPOSITION
STAT_LEADERS = 3  # players per stat on the Rekor gabungan tab


def _record_add(recs, key, spid, teamid, role, s):
    """Add one player's matchStats row to the season records (st.league2.playerrecords): a regular
    report row or a simulated fixture row (same fields). Unused subs have no rating; passes and
    tackles are [done, tried] in matchStats; role = the position he played."""
    r = recs.setdefault(key, dict.fromkeys(("matches", "ratings", "goals", "assists", "passes",
                                             "passtries", "tackles", "saves"), 0))
    pair = lambda k: (list(s.get(k) or []) + [0, 0])[:2]
    r.update(id=key, spid=int(spid), teamid=int(teamid), role=int(role or 0))
    r["matches"] += 1
    r["ratings"] = round(r["ratings"] + float(s["rating"]), 2)
    for k in ("goals", "assists", "saves"):
        r[k] += int(s.get(k) or 0)
    r["passes"] += int(pair("passes")[0]); r["passtries"] += int(pair("passes")[1])
    r["tackles"] += int(pair("tackles")[0])


def league_record(st, stats, mine=True):
    """Add a league match to the season records (st.league2.playerrecords, reset by a new season):
    my XI under their card _id (what Rekor liga > Rekorku shows) and the other clubs' players from
    the opponent side under "cpu:<teamid>:<spid>", so Rekor gabungan (leaders, best XI, season
    rewards) covers the whole table instead of only my club. `mine=False`: a simulated fixture
    between two CPU clubs -- neither side is mine. Forfeits / unused subs have no rating, skipped."""
    recs = st["league2"].setdefault("playerrecords", {})
    me = my_teamid(st)
    if mine:
        my_side = stats.get("myTeam") if stats.get("myTeam") in ("home", "away") else "home"
        for p, s in match_cards(st, stats):
            if s.get("rating"):
                _record_add(recs, iid(p), p["spid"], me, s.get("role"), s)
        sides = ("away" if my_side == "home" else "home",)
    else:
        sides = ("home", "away")
    for side in sides:
        opp = stats.get(side) or {}
        tid = int(opp.get("id") or 0)
        if not tid or tid == me:
            continue
        for s in opp.get("players") or []:
            spid = int(s.get("spid") or 0)
            if spid and s.get("rating"):
                _record_add(recs, "cpu:%d:%d" % (tid, spid), spid, tid, s.get("role"), s)


def sim_fixture_records(st, home, away, gh, ga, rng):
    """A simulated CPU-vs-CPU fixture's players' season records, from a simulated match report
    (sim_events + sim_result: goals, assists, ratings, passes, tackles, saves) shaped like a
    played match report. Reuses the rosters league_play_round already built for the fixture."""
    fake = {"side": {"left": {"team": home}, "right": {"team": away}}}
    res = sim_result(fake, sim_events(fake, gh, ga, rng=rng), True, rng=rng)
    league_record(st, res, mine=False)


def ep_l2_history_players(query, body):
    """GET /league2/history/players/league: [{id: card _id, teamid, matches, ratings (sum), goals,
    assists, passes, tackles, saves}] (LeagueCupRecordTabPage.joinPlayerData; a card with none
    shows 0). Only my club's cards: the page joins these onto my squad by card _id, so the CPU
    sides' rows in playerrecords are left out here (they feed the leaders / season rewards)."""
    st = _state(); me = my_teamid(st)
    recs = ((st.get("league2") or {}).get("playerrecords") or {}).values()
    return _json([r for r in recs if int(r.get("teamid") or me) == me])


def ep_l2_leaders(query, body):
    """PUT /league2/leader/league -> Rekor gabungan (LeagueCupTotalRecordTabPage): best XI by line
    (my formation's slots, best average rating of the players who played there) and the top
    players per stat, each {spid, teamid, value}, from every club's season records (mine and the
    CPU sides). The page joins every key of the reply into one player list, so it holds nothing
    else, and it reads the best XI by index 0..10: once there is any record the lines must hold
    11 entries in all (a short XI throws on undefined)."""
    st = _state(); me = my_teamid(st)
    recs = [r for r in ((st.get("league2") or {}).get("playerrecords") or {}).values() if r["matches"]]
    avg = lambda r: round(r["ratings"] / r["matches"], 1)
    entry = lambda r, v: {"spid": int(r["spid"]), "teamid": int(r.get("teamid") or me), "value": v}
    squad = (st["teams"].get(str(_default_slot(st))) or {"squad": {"positions": []}})["squad"]["positions"]
    out, taken = {}, set()
    for line, rng in LINES.items():
        slots = sum(s["pos"] in rng for s in squad)
        picks = sorted((r for r in recs if r["role"] in rng and r["id"] not in taken),
                       key=avg, reverse=True)[:slots]
        out[line] = [entry(r, avg(r)) for r in picks]
        taken.update(r["id"] for r in picks)
    total = sum(len(out[l]) for l in LINES)
    for r in sorted((r for r in recs if r["id"] not in taken), key=avg, reverse=True):  # top up a short XI
        if total >= 11 or not recs:
            break
        out[next(l for l, rng in LINES.items() if r["role"] in rng)].append(entry(r, avg(r)))
        total += 1
    if 0 < total < 11:  # too few records to fill the XI: pad with my squad's cards, never a short list
        team = owned_team(st["teams"].get(str(_default_slot(st))) or {"players": []})
        rating = {int(p["spid"]): player_ovr(p) for p in team["players"]}
        used = {e["spid"] for l in LINES for e in out[l]}
        for slot in squad:
            if total >= 11:
                break
            spid = int(slot.get("spid") or 0)
            if not spid or spid in used:
                continue
            used.add(spid)
            line = next((l for l, rng in LINES.items() if slot.get("pos") in rng), "MF")
            out[line].append({"spid": spid, "teamid": me,
                              "value": round(min(9.9, 6 + (rating.get(spid, 80) - 80) / 25), 1)})
            total += 1
    stat = {"ratings": avg, "goals": lambda r: r["goals"], "assists": lambda r: r["assists"],
            "tackles": lambda r: r["tackles"], "saves": lambda r: r["saves"],
            "passes": lambda r: round(r["passes"] / r["passtries"], 2) if r["passtries"] else 0}  # success rate
    for k, f in stat.items():
        out[k] = [entry(r, f(r)) for r in sorted(recs, key=f, reverse=True) if f(r)][:STAT_LEADERS]
    return _json(out)


def season_leaders(st, me, rank, goals):
    """leaderRewards for LeagueCupLeagueRewardScreen: best XI by line (FW/MF/DF/GK, 11 in
    all) + one leader per stat. Reads the season's player records (my players and the CPU
    sides, see league_record) so the best XI and stat leaders are the league's own; a season
    without match data falls back to my own squad's card ratings and team figures."""
    team = owned_team(st["teams"][str(_default_slot(st))])
    rating = {int(p["spid"]): player_ovr(p) for p in team["players"]}
    starters = [p for p in team["squad"]["positions"] if p["pos"] < POS_SUB]
    entry = lambda spid, value, ep=0, teamid=me: {"spid": spid, "teamid": teamid, "value": value,
                                                  "reward": {"count": ep * L2_REWARD_SCALE}}
    played, ep = 2 * (len(((st.get("league2") or {}).get("league") or {}).get("teams") or [0] * LEAGUE_SIZE) - 1), LEADER_EP
    card_value = lambda spid: round(min(9.9, 6 + (rating.get(int(spid), 80) - 80) / 25), 1)
    base = {line: [entry(int(p["spid"]), card_value(p["spid"])) for p in starters if p["pos"] in rng]
            for line, rng in LINES.items()}
    best = lambda line: max((p["spid"] for p in starters if p["pos"] in LINES[line]),
                            key=lambda s: rating.get(int(s), 0), default=0)
    synth = dict(base,
        ratings=[entry(best("FW"), 7.5, ep["ratings"])], goals=[entry(best("FW"), max(1, goals // 2), ep["goals"])],
        assists=[entry(best("MF"), max(1, goals // 3), ep["assists"])], tackles=[entry(best("DF"), played * 3, ep["tackles"])],
        passes=[entry(best("MF"), 0.85, ep["passes"])],  # pass success rate; the UI shows value*100 %
        saves=[entry(best("GK"), played * 2, ep["saves"])])
    recs = [r for r in ((st.get("league2") or {}).get("playerrecords") or {}).values() if r["matches"]]
    if not recs:
        return synth
    avg = lambda r: round(r["ratings"] / r["matches"], 1)
    slots = {line: len(v) for line, v in base.items()}
    seen, out = set(), {line: [] for line in LINES}
    for line, rng in LINES.items():
        for r in sorted((r for r in recs if r["role"] in rng), key=avg, reverse=True):
            if len(out[line]) >= slots[line]:
                break
            if int(r["spid"]) in seen:
                continue
            seen.add(int(r["spid"]))
            out[line].append(entry(int(r["spid"]), avg(r), 0, int(r.get("teamid") or me)))
    total = sum(len(v) for v in out.values())
    for p in starters:  # top up lines the records leave short with my XI's cards
        line = next((l for l, rng in LINES.items() if p["pos"] in rng), None)
        if line is None or len(out[line]) >= slots[line] or int(p["spid"]) in seen:
            continue
        seen.add(int(p["spid"]))
        out[line].append(entry(int(p["spid"]), card_value(p["spid"])))
        total += 1
    for p in starters:  # never fewer than the 11 the reward screen indexes
        if total >= 11:
            break
        line = next((l for l, rng in LINES.items() if p["pos"] in rng), "MF")
        out[line].append(entry(int(p["spid"]), card_value(p["spid"])))
        total += 1
    stat = {"ratings": avg, "goals": lambda r: r["goals"], "assists": lambda r: r["assists"],
            "tackles": lambda r: r["tackles"], "saves": lambda r: r["saves"],
            "passes": lambda r: round(r["passes"] / r["passtries"], 2) if r["passtries"] else 0}
    for k, f in stat.items():
        top = max((r for r in recs if f(r)), key=f, default=None)
        out[k] = [entry(int(top["spid"]), f(top), ep[k], int(top.get("teamid") or me))] if top else synth[k]
    return out


# like the cups' 100x prize: every league season EP payout (creation-screen display, place,
# sponsor, stat leaders) scales together. Static tables / base numbers stay as they are; the
# multiplier lives here so the whole scale can be reverted in one place.
L2_REWARD_SCALE = 100
LEADER_EP = {"ratings": 3000, "goals": 3000, "assists": 2000, "tackles": 2000, "passes": 1000, "saves": 1000}
PLACE_EP = 2000  # a season's EP per place above the bottom one (ep_l2_end)


def season_top_ep():
    """The most EP a League season's end pays (ep_l2_end): 1st place, the top sponsor reward and
    every stat leader's."""
    with open(os.path.join(RESPONSES, "static_db_LEAGUE2REWARD.json")) as f:
        sponsor = max((v.get("count", 0) for m in json.load(f)["sponsor"].values() for v in m.values()
                       if isinstance(v, dict)), default=0)
    return (LEAGUE_SIZE * PLACE_EP + sponsor + sum(LEADER_EP.values())) * L2_REWARD_SCALE


def league_promote(difficulty):
    """{promote_rank, demote_rank} of a league level: how many clubs go up / down at season end.
    /static/db/LEAGUE2DIFFICULTY: league2difficulty {level: {groupId}} + league2promote {groupId:
    ...}; the standings tab (LeagueCupRankTabPage) colours its rows by it and threw on a missing
    league2difficulty, leaving the table empty (issue #19). Normal 10-19 only go up (19 is the
    top), ultimate 20-24 also go down."""
    with open(os.path.join(RESPONSES, "static_db_LEAGUE2DIFFICULTY.json")) as f:
        t = json.load(f)
    group = t["league2difficulty"].get(str(difficulty), {}).get("groupId")
    return t["league2promote"].get(str(group), {"promote_rank": 0, "demote_rank": 0})


def ep_l2_end(query, body):
    """PUT /league2/end (closing day): season result for LeagueCupLeagueRewardScreen
    {promotion{current,next}, rewards{coach,money.reward{total,detail}}, sponsorRewards,
    leaderRewards, seasonRewards{items}}. The season stays (the reward screen reads it) but
    is marked finished: back on the front, the closing day then has seasonoff -> ON_CLOSED
    -> the creation screen, whose POST /league2/calendar starts the next season."""
    st = _state(); lg = st.get("league2") or {}; league = lg.get("league")
    if not league:
        return _json({"result": False, "reason": "LEAGUE_FAIL"})
    me = my_teamid(st); stats = league["statistics"][str(me)]; rank = stats["rank"]
    cur = lg.get("difficultyselect", 10)
    rule = league_promote(cur)
    nxt = cur + 1 if rank <= rule["promote_rank"] else cur - 1 if rank > len(league["teams"]) - rule["demote_rank"] else cur
    mid = SPONSORS.get(str(lg.get("sponsor")), "2")
    progress, done = mission_progress(st, mid)
    with open(os.path.join(RESPONSES, "static_db_LEAGUE2REWARD.json")) as f:
        sponsor_ep = json.load(f)["sponsor"].get(str(int(mid) - 1), {}).get(str(cur), {}).get("count", 0) * L2_REWARD_SCALE if done else 0
    leaders = season_leaders(st, me, rank, stats["goals"])
    leader_ep = sum(e["reward"]["count"] for k in ("ratings", "goals", "assists", "tackles", "passes", "saves")
                    for e in leaders[k])
    share = (len(league["teams"]) - rank + 1) * LEAGUE_SIZE / len(league["teams"])  # 1st: as in a 10-club league
    base_ep = round(share * PLACE_EP * L2_REWARD_SCALE)
    season_exp = round(share * 100)
    cprev, ccur = coach_gain_exp(st, season_exp)
    out = {"result": True, "promotion": {"current": cur, "next": nxt},
           # setRewardRankExp: coach.prev/current/reward.total; setRewardRankEP: money.prev +
           # reward.detail.season; the sponsor/leader scenes read detail.sponsor/.leader
           "rewards": {"coach": {"prev": cprev, "current": ccur, "reward": {"total": season_exp}},
                       "money": {"prev": coach_me(st, _default_slot(st))["money"]["ep"],
                                 "reward": {"total": base_ep + sponsor_ep + leader_ep,
                                            "detail": {"season": base_ep, "sponsor": sponsor_ep, "leader": leader_ep}}}},
           "sponsorRewards": {"sponsorid": str(lg.get("sponsor")), "level": 1, "achievement": done,
                              "missions": [{"mid": mid, "achievement": done, "progress": progress}]},
           "leaderRewards": leaders, "seasonRewards": {"items": []}}
    if (lg.get("sponsoroffice") or {}).get("season", {}).get("status") != "finished":  # once a season
        r = coach_record(my_coach(st), "league")
        track, best = ("ultimate", "ultimatebest") if cur >= 20 else ("normal", "noramlbest")
        r[track + "wins"] = r.get(track + "wins", 0) + (rank == 1)
        r[best] = max(r.get(best, 0), max(cur, nxt) + 1)  # Info Manager shows it - 10 / - 20: the level's number
    lg.update(difficultyselect=nxt, sponsoroffice={"season": {"status": "finished"}})
    add_ep(st, out["rewards"]["money"]["reward"]["total"])
    _save(st)
    out["resources"] = l2_resources(st)
    return _json(out)


def _refresh_unsafe_vm_side(st, match):
    """A ladder match saved before the NG gap list was widened can still carry an opponent card
    whose bare has no engine row -- restarting the server alone will not rewrite that stored
    side. Rebuild only that VM side at kickoff, from the same day-seeded squad but with the new
    card pool, at the matched ladder slot's rating. My own cards are never filtered; an
    exhibition borrows a real club instead."""
    lp = st.get("ladder_pending") or {}
    if lp.get("id") != match.get("id") or not lp.get("opponent") or lp.get("kind") == "exhibition":
        return
    blocked = gen_teams.ng_blocked_bares()
    if not blocked:
        return
    cards = (((match.get("side") or {}).get("right") or {}).get("team") or {}).get("players") or []
    if not any(int(c.get("spid") or 0) % 1000000 in blocked for c in cards):
        return
    vm = vm_by_id(lp["opponent"])
    if vm is None:
        return
    fresh = vm_side(vm, vm["elo"][lp["index"]])
    fresh["ready"] = ((match.get("side") or {}).get("right") or {}).get("ready", False)
    match["side"]["right"] = fresh


def match_step(mid, body, step):
    """Apply step(match, request) to the live league match (state["match"]) and answer with
    the updated /match/<id> resource; MatchController re-runs processMatchStageResource."""
    req = json.loads(body or b"{}")
    st = _state(); match = st.get("match")
    if not match or match["id"] != mid:
        return _json({"result": False})
    step(match, req)
    if match.get("stage") == "playing":
        _refresh_unsafe_vm_side(st, match)
    _save(st)
    return _json({"result": True, "resources": [{"uri": f"/match/{mid}", "body": match}]})


def _side_ready(side):
    def step(match, req):
        if side in match["side"]:
            match["side"][side]["ready"] = bool(req.get("ready", True))
        if req.get("ready", True):
            match["stage"] = "playing"
    return step


def ep_match_ready(mid, side, query, body):
    """PUT /match/<id>/side/<side>/ready {ready, stage}: single-player, so the match starts
    (stage playing -> LeagueCupGameSettingScreen.onPlaying -> StartSingleMatch). A Rank match is
    PvP: the multiplay game setting screen first (stage setting), then playing."""
    ladder = (_state().get("ladder_pending") or {}).get("id") == mid
    return match_step(mid, body, _pvp_side_ready(side) if ladder else _side_ready(side))


def _pvp_side_ready(side):
    """squad -> setting (my ready cleared: MatchController.sendReady skips a side already
    ready, so the setting screen could not send its own), setting -> playing."""
    def step(match, req):
        ready = bool(req.get("ready", True))
        match["side"][side]["ready"] = ready
        if ready and match["stage"] == "squad":
            match["stage"] = "setting"
            match["side"][side]["ready"] = False
        elif ready and match["stage"] == "setting":
            match["stage"] = "playing"
    return step


NEXT_STAGE = {"created": "squad", "squad": "setting"}


def _player_ready(match, req):
    if req.get("ready", True) and req.get("stage", match["stage"]) == match["stage"]:
        match["stage"] = NEXT_STAGE.get(match["stage"], match["stage"])


def ep_match_player_ready(mid, query, body):
    """PUT /match/<id>/player/ready {ready, stage}: created -> squad (ON_SQUADING: squad screen),
    squad -> setting (LeagueCupSquadSettingHandler.updateStage: game setting screen)."""
    return match_step(mid, body, _player_ready)


def my_side_is_own_club(st, mid):
    """Whether the side I coach in match <mid> is my OWN stored club (league, ranked, a
    scope-"club" cup). False for a fixed / system side: a wcpve national team (the draw gives me
    a country, its cards are generated by tournament_squad() with no stored instance) and an
    exhibition's borrowed club. In those the eleven that played are not cards from st.teams, so
    no card of mine may gain player exp or SP from the result -- matching by player id would
    credit my club's card of the same player (e.g. the WC '79 Messi levelling my '17 Messi).
    EP, coach exp and the reward card are unaffected: those are awarded for playing the match."""
    cp = st.get("cup_pending") or {}
    cup = (st.get("cups") or {}).get(cp.get("cupid") or "") if cp.get("id") == mid else None
    if cup is not None and not cup_uses_own_club(cup):
        return False
    match = st.get("match") or {}
    if match.get("id") == mid and match.get("type") == "Exhibition_PvP":
        return False
    lp = st.get("ladder_pending") or {}
    return not (lp.get("id") == mid and lp.get("kind") == "exhibition")


def match_cards(st, stats, squad=False):
    """[(my card, its matchStats player)] for my side's reported players. `squad=True` also reads
    the substitutes list (for the 18-man reward); the default stays players-only so league season
    records keep counting only men who actually took the pitch.

    fill_players() normalises each report spid to the FULL card number of the card that actually
    played, so match on that first: a bare-playerid fallback alone credits a DIFFERENT season's
    card of the same player -- the generated World Cup national side has no stored instances, yet
    its '79 Messi (79158023) levelled up my club's '17 Messi (88158023). Only a genuinely bare spid
    (an old client, or a caller that never ran fill_players) falls back to playerid; a card in the
    squad still wins over another copy of the same card."""
    team, done, out = st["teams"].get(str(_default_slot(st))) or {"players": []}, set(), []
    side = stats.get(stats.get("myTeam", "home")) or {}
    entries = list(side.get("players") or [])
    if squad:
        entries += list(side.get("substitutes") or [])
    for s in entries:
        spid = int(s.get("spid") or 0)
        if not spid:
            continue
        if spid >= 1000000:
            mine = [p for p in team["players"] if int(p["spid"]) == spid and iid(p) not in done]
        else:  # a bare player id: no season to disambiguate, keep the old fallback
            mine = [p for p in team["players"] if int(p["spid"]) % 1000000 == spid and iid(p) not in done]
        p = next((p for p in mine if in_squad(team, p)), mine[0] if mine else None)
        if p is not None:
            done.add(iid(p))
            out.append((p, s))
    return out


def match_squad_cards(st, stats):
    """[(my card, its matchStats row or None, starter)] for all 18 men on the team sheet.

    Subs who never came on have no matchStats row, but still earn a reduced share of the base
    player exp. `squad.positions` is the source of truth (11 pitch slots + 7 at POS_SUB), so
    reserves outside the 18 get nothing and a duplicate card in two slots is credited once.
    """
    team = st["teams"].get(str(_default_slot(st))) or {"players": []}
    cards = {iid(p): p for p in team.get("players") or []}
    reports = {iid(p): s for p, s in match_cards(st, stats, squad=True)}
    out, seen = [], set()
    for slot in (team.get("squad") or {}).get("positions") or []:
        pid = str(slot.get("id") or slot.get("spid") or "")
        p = cards.get(pid)
        if p is None or pid in seen:
            continue
        seen.add(pid)
        try:
            starter = int(slot.get("pos", POS_SUB)) < POS_SUB
        except (TypeError, ValueError):
            starter = False
        out.append((p, reports.get(pid), starter))
    return out


# Post-match reward cards (issue #26): PostMatchRewardDefaultScene deals cards 1-3 ("normal";
# card 4 is the PC-bang one) and turns no request on a click: the pick is the server's. The
# clicked card shows extra.availables[extra.selected.normal[0]] (RewardCardFront.setItemData:
# staticdata name/unit/itemicon, count) and openRestCards shows the others on the rest; the
# top-level selected {type: [index]} takes the picked ones out of that rest.
# The admin page edits all of it (gamedata/match_rewards.json): EP and exp (coach, each of my
# players) by result, and the cards [[weight, itemid | {"ep": amount}]] as in shop.json's boxes.
MATCH_REWARD_FILE = os.path.join(HERE, "gamedata", "match_rewards.json")
MATCH_REWARD_DEFAULT = {
    "result": {"win": {"ep": 200000, "coach": 300, "player": 150}, "draw": {"ep": 100000, "coach": 200, "player": 100},
               "loss": {"ep": 50000, "coach": 100, "player": 60}},
    "cards": [[30, {"ep": 100000}], [25, {"ep": 300000}], [15, {"ep": 500000}], [8, {"ep": 1000000}],
              [10, 92000000], [7, 92000014], [5, 501]]}  # Semua Pemain, '14 Top 200, Lucky EP
# Player exp: everyone in the 18-man squad gets a share. Unused subs get half the base result exp;
# starters get 0.5 + rating/10 (rating 5 = baseline, 10 = 1.5x), plus goals/assists.
# From config/game_settings.json.
PLAYER_SUB_EXP_FACTOR = _gs.PLAYER_SUB_EXP_FACTOR
PLAYER_RATING_BASE = _gs.PLAYER_RATING_BASE


def player_exp_factor(report, starter):
    """Multiplier on the result's base player exp for one of the 18 men on the team sheet."""
    if not starter:
        return PLAYER_SUB_EXP_FACTOR
    try:
        rating = float((report or {}).get("rating") or PLAYER_RATING_BASE)
    except (TypeError, ValueError):
        rating = PLAYER_RATING_BASE
    return max(0.5, min(1.5, 0.5 + rating / 10.0))


def match_reward_cfg():
    try:
        with open(MATCH_REWARD_FILE, encoding="utf-8") as f:
            return {**MATCH_REWARD_DEFAULT, **json.load(f)}
    except (OSError, ValueError):
        return MATCH_REWARD_DEFAULT


def match_cards_reward(st):
    """extra/selected of match.reward: three cards, the first is mine (credited here). A card
    whose product is gone from the Shop is skipped (its staticdata would fail)."""
    pool = [(w, ("ep", p["ep"]) if isinstance(p, dict) else p) for w, p in match_reward_cfg()["cards"]
            if isinstance(p, dict) or p in ITEMS or p in PACKS]
    if not pool:
        return {"extra": {"selected": {}, "availables": []}, "selected": {}}
    cards = random.choices([p for _, p in pool], [w for w, _ in pool], k=3)
    if isinstance(cards[0], tuple):
        add_ep(st, cards[0][1])
    else:
        inventory_add(my_coach(st), cards[0], 1)
    pick = {"normal": [0]}
    return {"extra": {"selected": pick, "availables": [prize_item(p) for p in cards]}, "selected": pick}


def match_reward(st, stats, own=True, live=True):
    """match.reward for PostMatchRewardDefaultScene.onRewardReceived (paths it reads) and its
    player list (PlayerRewardListItemRenderer: id, spid, prev, current, reward.detail.extra).
    Credits EP, coach exp and exp for all 18 men on my team sheet (unused subs included), plus a
    reward card and the tactic points of a live match of my own side (growth_after_match).
    ponytail: flat exp by result, halved for subs, rating-weighted for starters, plus goals/assists."""
    me, opp = stats.get("myTeam", "home"), stats.get("opponentTeam", "away")
    g = lambda s: int((stats.get(s) or {}).get("score") or 0)
    won, drew = g(me) > g(opp), g(me) == g(opp)
    r = match_reward_cfg()["result"]["win" if won else "draw" if drew else "loss"]
    ep, cexp, pexp = r["ep"], r["coach"], r["player"]
    boost = club_boosts(st)  # my club's points of this week (issue #36)
    reward = lambda n, kind: {"total": n + round(n * boost.get(kind, 0)), "detail": {"base": n, "extra": round(n * boost.get(kind, 0))}}
    coach = reward(cexp, "MATCH_PLUS_COACHEXP")
    prev, cur = coach_gain_exp(st, coach["total"])
    if own and live:
        rental_match(st, match_outcome(stats))  # Skuad Pinjaman's scout points
    players = []
    for p, s, starter in match_squad_cards(st, stats) if own else ():
        s = s or {}
        base = round(pexp * player_exp_factor(s, starter))
        n = reward(base + 20 * int(s.get("goals") or 0) + 10 * int(s.get("assists") or 0),
                   "MATCH_PLUS_PLAYEREXP_ALL")
        pprev, pcur = gain_exp(p, n["total"], player_need, PLAYER_MAX_LEVEL)
        players.append({"id": iid(p), "spid": p["spid"], "prev": pprev, "current": pcur, "reward": n})
    return {"matchRewardBackType": 0, **match_cards_reward(st),
            "coach": {"reward": coach, "prev": prev, "current": cur},
            "money": {"reward": reward(ep, "MATCH_PLUS_GAMEMONEY")},
            "players": players, "missions": [], "exptankinfo": {}, "sp": growth_after_match(st, stats, played=own and live)}


def ep_match_get(mid, query, body):
    """GET /match/<id>: the post-match screens re-read result/reward from the match."""
    match = _state().get("match") or {}
    return _json(match if match.get("id") == mid else {})


def ep_match_gamesettings(mid, query, body):
    """PUT /match/<id>/gamesettings from the game setting screen: {kit: home|away, side: 0 left|1
    right} (the kit buttons; gamesettings.kit is [left, right], MatchController
    .processMatchGamesettingsKitResource: mine = kit[mySide == left ? 0 : 1]), and on Rank's screen
    {stadium}, {tod}, {weather}, {halfLength}, {ball: {id}} (its steppers; queued requests to one uri
    merge, so one body can carry several). The steppers move only when the updated match resource
    comes back; native uses gamesettings at kick-off. A stadium / tod / weather / length chosen here
    is the player's choice for the next matches too (match_prefs, issue #31)."""
    req = json.loads(body or b"{}")
    st = _state(); match = st.get("match") or {}
    if match.get("id") != mid:  # e.g. a Training Ground match (not stored): as before
        return _json({"result": True})
    gs = match["gamesettings"]
    if req.get("kit") in ("home", "away") and req.get("side") in (0, 1):
        gs["kit"][req["side"]] = req["kit"]
    for key, ok in (("stadium", STADIUMS_SAFE), ("tod", TODS), ("weather", WEATHERS), ("halfLength", HALF_LENGTHS)):
        v = req.get(key)
        v = int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) or str(v).isdigit() else None
        if v in ok:
            gs[key] = st.setdefault("matchprefs", {})[key] = v
    if gs.get("tod") == 3 and gs.get("weather") == 3:  # Rank steppers: keep dusk, move to daytime
        gs["tod"] = st.setdefault("matchprefs", {})["tod"] = 1
    ball = req.get("ball").get("id") if isinstance(req.get("ball"), dict) else None
    if not isinstance(ball, bool) and ball in [b.get("id") if isinstance(b, dict) else b for b in gs["ball"]["availables"]]:
        gs["ball"]["id"] = ball
        if ball in BALLS:
            st.setdefault("matchprefs", {})["ball"] = ball
    _save(st)
    return _json({"result": True, "resources": [{"uri": f"/match/{mid}", "body": match}]})


def fill_players(match, stats):
    """The game sends matchStats players with role 0 and the player id (spid % 1e6) as spid,
    though x/y are right. The result screen's pitch (GameResultPlayerInfo) puts role 0 = GK at
    the goal, so all eleven were stacked there, and its labels take the season from the spid
    (SeasonIcon.setSeasonBySpid), so every card showed the current season (issue #26).
    players[i] is squad slot i: role = that slot's pos; spid = the card's full spid (players,
    substitutes, MOTM)."""
    sides = match.get("side") or {}
    if not sides:
        return
    for key, default in (("home", "left"), ("away", "right")):
        t = stats.get(key) or {}
        hits = [s for s in sides if str(sides[s]["team"]["teamid"]) == str(t.get("id"))]
        pos = sides[hits[0] if len(hits) == 1 else default]["squad"]["positions"]
        for p, slot in zip(t.get("players") or [], pos):
            if not p.get("role"):
                p["role"] = slot["pos"]
        full = {int(s["spid"]) % 1000000: int(s["spid"]) for s in pos}
        mine = (t.get("players") or []) + (t.get("substitutes") or [])
        if (stats.get("motm") or {}).get("team") == key:
            mine.append(stats["motm"])
        for e in mine:
            if isinstance(e, dict) and e.get("spid"):
                e["spid"] = full.get(int(e["spid"]) % 1000000, e["spid"])


def ep_match_end(mid, query, body):
    """PUT /match/<id>/end matchStats {home:{id, score, players...}, away:{...}, myTeam,
    opponentTeam, motm, ...}. It comes back as match.result (PostMatchResultDefaultScene
    .onResultReceived reads exactly these fields) plus a match.reward."""
    req = json.loads(body or b"{}")
    st = _state(); lg = st.get("league2") or {}; p = lg.get("pending")
    match = st.get("match") if (st.get("match") or {}).get("id") == mid else None
    out = {"result": True}
    # 放弃比赛 leaves "forfeits": 1 in matchStats and 0-0 on the board; the score fields are
    # patched below (after the raw body is stashed in match.result) so the reward, the missions,
    # the club record, the league round and the cup round all see a 0-3 loss instead of a draw.
    forfeit = int(req.get("forfeits") or 0)
    if match is not None and match.get("stage") != "closed":  # credit once
        fill_players(match, req)
        # The cup is still pending here (it is popped below): a fixed/system side has no stored
        # instances, so its fitness is written to cup["fitness"] instead of st.teams.
        cp = st.get("cup_pending") or {}
        cup = (st.get("cups") or {}).get(cp.get("cupid") or "") if cp.get("id") == mid else None
        store_match_fitness(st, match, req, cup=cup)
        if p and p.get("id") == mid and not forfeit:  # real league round: shared rating formula
            match_rating_adjust(req)
        match["result"] = {k: v for k, v in req.items() if k != "_method"}
        if forfeit:
            mine_side = req.get("myTeam") if req.get("myTeam") in ("home", "away") else "home"
            # gamedata/debug.json can turn this forfeit into a win / a draw / any score (see
            # debug_forfeit): the cup round, the league round and the record all read these
            # numbers, so a debug win really advances the cup.
            forced = debug_forfeit()
            mine_goals, opp_goals, my_pens, their_pens = forced or (0, FORFEIT_GOALS, 0, 0)
            if forced:
                print("[debug] forfeit -> %d-%d%s" % (mine_goals, opp_goals,
                                                      " pens %d-%d" % (my_pens, their_pens) if my_pens or their_pens else ""))
            for side, goals, pens in ((mine_side, mine_goals, my_pens),
                                      ("away" if mine_side == "home" else "home", opp_goals, their_pens)):
                if isinstance(req.get(side), dict):
                    req[side]["score"] = goals
                    req[side]["shootout"] = pens
        # No player exp / SP when the side I coached was not my stored club: a wcpve national
        # team (system squad) or an exhibition's borrowed club. EP / coach exp /卡片奖励照常。
        match["reward"] = match_reward(st, req, own=my_side_is_own_club(st, mid))
        add_ep(st, match["reward"]["money"]["reward"]["total"])
        staff_after_match(st)
        ladder_result(st, mid, req)
        score = lambda side: int((req.get(side) or {}).get("score") or 0)  # missions count it
        gf = score(req.get("myTeam", "home"))
        rank, won = str(match.get("type", "")).startswith("Ladder"), match_outcome(req)
        mission_event(st, match=1, win=int(won > 0), goal=gf, rank=int(rank), rankwin=int(rank and won > 0))
        mtype = str(match.get("type", ""))
        club_after_match(st, won, "RANKED" if rank or mtype == "Regional_League" else "FRIENDLY" if mtype.startswith("Friendly")
                         else "CUP" if (st.get("cup_pending") or {}).get("id") == mid else "LEAGUE")
    cp = st.get("cup_pending") or {}
    if cp.get("id") == mid and cp.get("cupid") in (st.get("cups") or {}):
        h, a = req.get("home") or {}, req.get("away") or {}
        gh, ga = int(h.get("score") or 0), int(a.get("score") or 0)
        sh, sa = int(h.get("shootout") or 0), int(a.get("shootout") or 0)
        if str(h.get("id")) == str(cp["away"]):
            gh, ga, sh, sa = ga, gh, sa, sh
        st["cups"][cp["cupid"]]["_mine"] = (gh, ga, sh, sa)  # applied by PUT /cup/<id>/next
        st.pop("cup_pending")
    if p and p["id"] == mid:
        h, a = req.get("home") or {}, req.get("away") or {}
        gh, ga = int(h.get("score") or 0), int(a.get("score") or 0)
        if str(h.get("id")) == str(p["away"]):  # matchStats home/away are match sides
            gh, ga = ga, gh
        out["leagueparam"] = league_play_round(st, p["round"], (gh, ga))
        league_record(st, req)
        lg.pop("pending", None)
        out["resources"] = l2_resources(st)
    if match is not None:
        match["stage"] = "closed"
        out["resources"] = [{"uri": f"/match/{mid}", "body": match}] + out.get("resources", []) + achievement_resources(st)
    _save(st)
    return _json(out)


# --------------------------------------------------------------------------- #
# Single > Cup (PvE cups; also the "Eropa/Amerika Selatan" shortcut). CupProxy/CupController.
#   GET /cup/list -> metas the front screen lists; GET /cup/record -> my cup records.
# --------------------------------------------------------------------------- #
def cup_meta(metaid, name, trophy, quality, matchcount, teams, reward):
    """A /cup/list entry: CupFrontScreen.onCupDetailInternal + CupProxy.onCupListReceived
    fields. difficulty = minimum AI level index (0 amateur .. 4 legendary)."""
    # visible: Boolean (isVisibleValue indexes it per condition otherwise); joinable.allteams
    # skips the teamids/leagueids whitelist ("Tim ini tidak dapat bergabung")
    return {"metaid": metaid, "_id": str(metaid), "name": name, "type": "pve", "teamselect": "user", "visible": True,
            "difficulty": 0, "quality": quality, "matchcount": matchcount, "teamcount_desc": teams,
            "proviso_desc": "PVECUP_INFO_OPTION_NO", "trophy": trophy, "skin": "120223",#change to default instead of str(metaid)
            # onCupDetailInternal sums bestrewards[-1][*].count where itemid == 1 (EP)
            "bestrewards": [[{"itemid": 1, "count": reward}]],
            "startat": "2020-01-01T00:00:00.000Z", "endat": "2030-12-31T00:00:00.000Z",
            "joinable": {"fee": 0, "igr": False, "vip": 0, "allteams": True, "dayofweek": [1, 1, 1, 1, 1, 1, 1]}}


# The cup tile prints the client's own PVE_CUP_MATCH_TITLE_<metaid>, but the name in the body of
# /cup/list is server text, so it follows the server language like the other hardcoded strings.
# The Chinese values are the client's own titles for metaid 1 and 2 (13/14 欧冠 / 欧洲大师赛).
CUPS = [cup_meta(1, tr("CUPS.1.name", "European Champions Cup"), "66", 4, 6, 16, 6000000),  # 3 group + QF/SF/F
        cup_meta(2, tr("CUPS.2.name", "South American Cup"), "300000", 3, 6, 16, 4000000)]

# Cup AI sides field +1 cards. An AI squad is built straight from fifadb (gen_teams), and a raw
# card list carries no grade, which the client reads as +0 -- an unenhanced card with no boost.
# The player's own club-cup side is his stored team (it keeps whatever grade he gave those cards);
# a tournament side is generated on both ends, so both take the event's boost instead: card_grade
# here is only the fallback, config/tournaments.json `cpu_difficulty` maps the cup's AI level to a
# (grade, level) pair (modules/tournaments.tournament_cpu_boost).
CUP_AI_GRADE = 1

# 放弃比赛 (the in-match forfeit) ends the match with "forfeits": 1 in matchStats while every
# score is still 0-0 -- the same body a real goalless draw posts. A forfeit is a 0-3 loss here,
# otherwise the cup table and the record count it as a draw.
FORFEIT_GOALS = 3

# Testing switch (user: "一个 debug 功能，来控制认输时的结果 ... 便于我快速推进比赛测试流程"):
# gamedata/debug.json {"forfeit": "win" | "draw" | "loss" | "3-0" | "1-1:4-3"} replaces the 0-3
# a forfeit gives me, so a cup round can be advanced in seconds instead of played. Read on every
# match end (no restart, edit the file and forfeit again), and only for a forfeit -- a match
# actually played keeps its own score. "1-1:4-3" = 1-1 with a 4-3 shootout for me (knock-out ties:
# the second leg / aggregate can be tested without playing to a draw first).
DEBUG_FILE = os.path.join(HERE, "gamedata", "debug.json")


def debug_forfeit():
    """(my goals, theirs, my pens, their pens) forced on a forfeit, or None.

    Keys: "win" 3-0, "draw" 1-1, "loss" 0-3, "<n>-<n>" that score, "<n>-<n>:<n>-<n>" that score
    plus a shootout. Anything else (or no file) = the normal 0-3 forfeit loss."""
    try:
        with open(DEBUG_FILE, encoding="utf-8") as fh:
            spec = json.load(fh).get("forfeit")
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(spec, (list, tuple)) and len(spec) == 2:  # [2, 1] / [[1, 1], [4, 3]]
        first = spec[0]
        if isinstance(first, (list, tuple)) and len(first) == 2:
            return int(first[0]), int(first[1]), int(spec[1][0]), int(spec[1][1])
        return int(first), int(spec[1]), 0, 0
    s = str(spec or "").strip().lower().replace("：", ":")
    fixed = {"win": (3, 0, 0, 0), "draw": (1, 1, 0, 0), "loss": (0, 3, 0, 0)}
    if s in fixed:
        return fixed[s]
    try:
        score, _, pens = s.partition(":")
        mine, _, theirs = score.partition("-")
        out = [int(mine), int(theirs)]
        if pens:
            pm, _, pt = pens.partition("-")
            out += [int(pm), int(pt)]
        return tuple(out) if len(out) == 4 else (out[0], out[1], 0, 0)
    except ValueError:
        return None


def set_card_grade(team, grade, level=0):
    """A copy of a generated squad with every card at grade +N (and, when `level` is given, at
    that EXP level), made before owned_team copies it into the match side: the pre-match squad
    list (Attr), the card price and the native boost all read it. A copy, because tournament
    squads are cached and shared between matches.

    grade and level are the same two knobs a league opponent gets (graded_roster_team, from
    cpu_grade / cpu_level); a tournament reads them off its `cpu_difficulty` table."""
    grade, level = max(0, int(grade or 0)), max(0, int(level or 0))
    if not (team and (grade or level)):
        return team
    players = []
    for p in team.get("players") or ():
        q = dict(p, grade=grade)
        if level:
            q["levelinfo"] = {"level": level, "exp": 0}
        players.append(q)
    return dict(team, players=players)


_CUP_CLUB_IDS_CACHE = {}
_CUP_CLUB_IDS_MTIME = None


def cup_club_ids(min_players=16, src=None):
    """Club teamids that can field a starting XI under a card source, strongest first.

    The gate is "can field 11 (with a goalkeeper) AFTER the NG-engine filter" -- the same test the
    draw's squad check uses, so a club the pool admits can never come back empty and throw AS3
    #1010 (docs/NG数据库限制.md). National teams are excluded: they also carry licensed cards under
    their own id, and a cup is a club cup.

    `src` is a card source ({"current": True} / {"allseason": True} / {"seasons": [...]}).
    None / {"current": True} keeps the old current-season SQL (plus the NG filter). An allseason /
    multi-season source adds the clubs whose current-season cards fall short but that the source
    CAN field -- e.g. AC Milan (47) has only 10 current cards after the NG filter yet 300+ under
    allseason's player-history pool. Route B re-checks those clubs in one batch via
    gen_teams.can_field_batch(), and the whole result is cached by (min_players, src, DB mtime)
    so repeated draws in one process do not re-scan the DB."""
    global _CUP_CLUB_IDS_MTIME
    try:
        mtime = os.stat(gen_teams.DB).st_mtime_ns
    except OSError:
        mtime = None
    if mtime != _CUP_CLUB_IDS_MTIME:
        _CUP_CLUB_IDS_CACHE.clear()
        _CUP_CLUB_IDS_MTIME = mtime
    key = (int(min_players), json.dumps(src or {}, sort_keys=True, default=str))
    hit = _CUP_CLUB_IDS_CACHE.get(key)
    if hit is not None:
        return list(hit)
    blocked = gen_teams.ng_blocked_teams()
    with closing(_db()) as c:
        rows = c.execute(f"""SELECT p.teamid FROM players p
                            JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                            WHERE p.spid / 1000000 = ?{gen_teams._ng_sql()}
                              AND p.teamid NOT IN (SELECT DISTINCT nationalteamid FROM players
                                                   WHERE nationalteamid > 0 AND nationalteamid < 900000)
                            GROUP BY p.teamid HAVING COUNT(*) >= ?
                            ORDER BY MAX(p.overallrating) DESC, p.teamid""",
                         (gen_teams.CURRENT_SEASON, min_players)).fetchall()
        ids = [r[0] for r in rows if r[0] not in blocked]
        if not (src and (src.get("allseason") or src.get("seasons"))):
            result = tuple(ids)
            _CUP_CLUB_IDS_CACHE[key] = result
            return list(result)
        # The source is wider than current: add any club the current pool missed but the source can
        # field, in one batch instead of one full-table query per club.
        have = set(ids)
        todo = [tid for tid in _cup_candidate_teamids(c)
                if tid not in have and tid not in blocked]
        ok = gen_teams.can_field_batch(c, todo, src)
        ids.extend(tid for tid in todo if tid in ok)
    result = tuple(ids)
    _CUP_CLUB_IDS_CACHE[key] = result
    return list(result)


def _cup_candidate_teamids(c):
    """Every club teamid a cup could draw (a licensed card filed at it), for the wider card-source
    re-check. National-team ids (>= 900000 range is not used; a nationalteamid < 900000 is a nation)
    are excluded by the caller's blocked set where relevant."""
    return [r[0] for r in c.execute("""SELECT DISTINCT p.teamid FROM players p
                                       JOIN permid m ON m.spid = p.spid AND m.licensed = 1
                                       WHERE p.teamid > 0""").fetchall()]


def cup_pool(metaid, mine):
    """15 AI clubs: the strongest clubs in fifadb (cup 1) or the next tier (cup 2)."""
    ids = [t for t in cup_club_ids() if t != mine]
    return ids[:15] if metaid == 1 else ids[15:30]


def cup_team(st, teamid, mine_id=None):
    me = my_teamid(st) if mine_id is None else mine_id
    return {"teamid": teamid, "coach": coach_id(_default_slot(st)) if teamid == me else None}


def cup_side_teamid(cup):
    """The teamid the cup's draw has me coaching: a tournament keeps it in `nation` (a national
    team, or my club for a scope-"club" cup like the Champions League), a club cup only on the one
    team whose `coach` is me. None when the cup names no side of mine."""
    if cup.get("nation") is not None:
        return int(cup["nation"])
    return next((int(t["teamid"]) for t in cup.get("teams") or () if t.get("coach")), None)


def new_cup(st, meta, difficulty):
    """A cup instance (CupProxy.updateCurrentCupData): 16 clubs, 4 round-robin groups of 4
    (3 rounds), then an 8-club knock-out. pairs[].legs[leg] = {homeidx, awayidx, score?,
    shootout?} index into that group's teams; rounds[].shuffle -> the draw screen."""
    me = my_teamid(st)
    teams = [me] + cup_pool(meta["metaid"], me)
    if len(teams) < 16:  # never leave a group empty: the client's group page indexes it (#1010)
        teams += [t for t in cup_club_ids(11) if t not in teams][:16 - len(teams)]
    random.shuffle(teams)
    groups = [{"teams": [cup_team(st, t) for t in teams[g * 4:g * 4 + 4]],
               "rounds": [{"shuffle": r == 0, "pairs": [{"legs": [{"homeidx": h, "awayidx": a}]}
                                                         for h, a in league_round([0, 1, 2, 3], r)]}
                          for r in range(3)]} for g in range(4)]
    cupid = f"{int(time.time()):08x}{os.urandom(8).hex()}"
    # phase.name is a LOCALIZATION KEY, not a label: CupMainStandingTabPage.makeTab does
    # Localization.getLocalizedString(phase.name) for its tab labels and shows the string as-is
    # when the key is unknown (upstream shipped "Fase grup" in Indonesian, which is why the
    # client displayed "Fase grup" no matter the language). PVECUP_PROG_LEAGUE = 小组赛,
    # MODENAME_MULTI_TOUNAMENT = 淘汰赛.
    cup = {"_id": cupid, "metaid": meta["metaid"], "name": meta["name"], "type": "pve",
           "difficulty": difficulty, "current": {"phase": 0, "round": 0, "leg": 0},
           "phases": [{"system": "round-robin", "name": "PVECUP_PROG_LEAGUE", "maxrounds": 3, "groups": groups}],
           "coaches": [{"_id": coach_id(_default_slot(st)), "state": "playing"}],
           "teams": [cup_team(st, t) for t in teams]}
    cup_refresh_stats(cup)
    return cup


def cup_my_pair(cup):
    """(group, leg) of my fixture in the current round, or (None, None)."""
    cur = cup["current"]
    for g in cup["phases"][cur["phase"]]["groups"]:
        for pair in g["rounds"][cur["round"]]["pairs"]:
            leg = pair["legs"][cur["leg"]]
            idx = [leg.get("homeidx"), leg.get("awayidx")]
            if any(i is not None and g["teams"][i]["coach"] for i in idx):
                return g, leg
    return None, None


def group_table(g):
    """[(team index, points, goal diff, goals)] best first."""
    t = {i: [0, 0, 0] for i in range(len(g["teams"]))}
    for rnd in g["rounds"]:
        for pair in rnd["pairs"]:
            leg = pair["legs"][0]
            if "score" not in leg:
                continue
            gh, ga = leg["score"]["home"], leg["score"]["away"]
            for i, f, a in ((leg["homeidx"], gh, ga), (leg["awayidx"], ga, gh)):
                t[i][0] += 3 if f > a else 1 if f == a else 0
                t[i][1] += f - a; t[i][2] += f
    return sorted(t, key=lambda i: tuple(-v for v in t[i]))


def cup_refresh_stats(cup):
    """Per-team W/D/L/goals/points/rank on every team object of a round-robin phase: the group
    table ("Grup C - Peringkat <rank>"), the "Juara - <rank> (W/D/L)" next-match panel, and
    CupGroupRankListItemRenderer, which prints win/draw/lose, goals, goalsconceded, computes
    point = win*3 + draw itself and sorts the rows by `rank`.

    Everything is PER PHASE, and only a round-robin phase writes it: the knock-out phase reuses
    the very same team dicts (tournament_qualifiers puts them straight into the bracket), so
    counting its matches here — or stamping its bracket order into `rank` — turned the group tab
    into "bracket position + cup-wide score", which is what made the table look unsorted.
    """
    for phase in cup["phases"]:
        if phase["system"] != "round-robin":
            continue
        for g in phase["groups"]:
            s = {i: [0, 0, 0, 0, 0] for i in range(len(g["teams"]))}  # w, d, l, goals, conceded
            for rnd in g["rounds"]:
                for pair in rnd["pairs"]:
                    leg = pair["legs"][0]
                    if "score" not in leg or leg.get("homeidx") is None:
                        continue
                    for i, f, a in ((leg["homeidx"], leg["score"]["home"], leg["score"]["away"]),
                                    (leg["awayidx"], leg["score"]["away"], leg["score"]["home"])):
                        r = s[i]
                        r[0 if f > a else 1 if f == a else 2] += 1
                        r[3] += f
                        r[4] += a
            for rank, i in enumerate(group_table(g)):
                w, d, l, gf, ga = s[i]
                g["teams"][i].update(win=w, draw=d, lose=l, goals=gf, goalsconceded=ga,
                                     point=3 * w + d, rank=rank + 1)


def cup_play_round(st, cup, mine=None):
    """Play the current round (my fixture = `mine` (home, away) if given, the rest simulated),
    then advance current / build the knock-out / settle my state."""
    cur = cup["current"]; phase = cup["phases"][cur["phase"]]; ko = phase["system"] == "knock-out"
    rng = random.Random()
    for g in phase["groups"]:
        for pair in g["rounds"][cur["round"]]["pairs"]:
            leg = pair["legs"][cur["leg"]]
            if "score" in leg or leg.get("homeidx") is None:
                continue
            h, a = g["teams"][leg["homeidx"]], g["teams"][leg["awayidx"]]
            played = mine is not None and (h["coach"] or a["coach"])
            if played:
                gh, ga = mine[:2]
            else:
                gh, ga = sim_score(rng, team_strength(st, h["teamid"]), team_strength(st, a["teamid"]))
            leg["score"] = {"home": gh, "away": ga}
            if h["coach"] or a["coach"]:  # Info Manager's cup record
                record_match(st, "cup", *((gh, ga) if h["coach"] else (ga, gh)))
            if ko and gh == ga and played and len(mine) > 3 and mine[2] != mine[3]:  # shootout played in game
                leg["shootout"] = {"home": mine[2], "away": mine[3]}
            elif ko and gh == ga:  # penalties
                ph = rng.randint(3, 5); pa = ph + rng.choice((-1, 1)) if ph < 5 else ph - 1
                leg["shootout"] = {"home": ph, "away": pa}
    me_state = cup["coaches"][0]
    if not ko:
        if cur["round"] + 1 < len(phase["groups"][0]["rounds"]):
            cur["round"] += 1
            return
        # groups done: A1-B2, B1-A2, C1-D2, D1-C2
        tables = [group_table(g) for g in phase["groups"]]
        qual = []
        for x, y in ((0, 1), (2, 3)):
            qual += [phase["groups"][x]["teams"][tables[x][0]], phase["groups"][y]["teams"][tables[y][1]],
                     phase["groups"][y]["teams"][tables[y][0]], phase["groups"][x]["teams"][tables[x][1]]]
        cup["phases"].append({"system": "knock-out", "name": "MODENAME_MULTI_TOUNAMENT", "maxrounds": 3, "groups": [{"teams": qual, "rounds": [
            {"shuffle": True, "pairs": [{"legs": [{"homeidx": i, "awayidx": i + 1}]} for i in range(0, 8, 2)]},
            {"pairs": [{"legs": [{}]} for _ in range(2)]}, {"pairs": [{"legs": [{}]}]}]}]})
        cup.update(current={"phase": cur["phase"] + 1, "round": 0, "leg": 0})
        if not any(t["coach"] for t in qual):
            me_state["state"] = "eliminated"
        return
    g = phase["groups"][0]
    winners = []
    for pair in g["rounds"][cur["round"]]["pairs"]:
        leg = pair["legs"][0]; s = leg.get("shootout") or leg["score"]
        winners.append(leg["homeidx"] if s["home"] > s["away"] else leg["awayidx"])
    my_idx = next(i for i, t in enumerate(g["teams"]) if t["coach"]) if any(t["coach"] for t in g["teams"]) else None
    if my_idx is not None and me_state["state"] == "playing" and my_idx not in winners and \
            any(my_idx in (p["legs"][0].get("homeidx"), p["legs"][0].get("awayidx")) for p in g["rounds"][cur["round"]]["pairs"]):
        me_state["state"] = "eliminated"
    if cur["round"] + 1 < len(g["rounds"]):
        for k, pair in enumerate(g["rounds"][cur["round"] + 1]["pairs"]):
            pair["legs"][0] = {"homeidx": winners[2 * k], "awayidx": winners[2 * k + 1]}
        cur["round"] += 1
    else:  # final played
        cup["finished"] = True
        if me_state["state"] == "playing":
            me_state["state"] = "won" if my_idx in winners else "eliminated"  # CupMainScreen._cupState


# --------------------------------------------------------------------------- #
# Market (Bursa transfer): an NPC market over the cards fifaaddict lists, at their Indonesia-
# server prices (card_price). Offer rows are {spid, expandme: "player", grade, price, count};
# the client fills staticdata (names, position, ratings) from its own DB via `expandme`.
# --------------------------------------------------------------------------- #
LINES = {"GK": range(0, 1), "DF": range(1, 9), "MF": range(9, 20), "FW": range(20, 28)}  # Enums.PLAYERPOSITION
MAX_PLAYERS = 200  # coach.limits.players (squad size; user: "max skuad naikan", was 60)
# Tim inti (player state "first": Formasi lists only these) holds 36 ("Tim inti x/36" in Skuad);
# the rest wait in Tim Cadangan, which Tukar Scout trades from. Skuad's Tim column shows MAIN/SUB
# for the 18 of the squad, a green RES button for the rest of Tim inti and "-" for Tim Cadangan.
# Login (ep_default_coach -> balance_first_team) moves the cheapest non-squad cards back to Tim
# Cadangan until the club is within the cap; ep_player_move refuses to promote past it and new
# cards go straight to Tim Cadangan (add_player).
FIRST_TEAM_MAX = 36


def first_team_count(team):
    return sum(1 for p in team["players"] if not p.get("team2"))


def balance_first_team(team):
    """Tim inti over FIRST_TEAM_MAX (clubs from before the cap): the least valuable cards outside
    the 18 of the squad move to Tim Cadangan."""
    extra = first_team_count(team) - FIRST_TEAM_MAX
    spare = [p for p in team["players"] if not p.get("team2") and not in_squad(team, p)]
    for p in sorted(spare, key=lambda p: card_price(p["spid"], grade_of(p)))[:max(0, extra)]:
        p["team2"] = True


# The virtual managers trade on it (issue #30, stage 3; user: "manajer market virtual berjalan").
# Client shapes (TransferMarketProxy and the Transfer* screens): every element of a search / top
# list is its own row (several prices and grades of one card are fine), "Kuantitas" = count, and a
# purchase posts that row's spid / grade / price. Rows: the stock at the market price
# (MARKET_STOCK an hour, never sold out) in every grade of MARKET_STOCK_GRADES (user: "saya mau
# grade +1 sampai +8 ada semua" -- a card's whole upgrade range on sale, not just +1..+3, so one
# search shows what an Upgrade needs), plus the managers' own listings of the hour (VM_LIST_ROWS,
# grades VM_LIST_GRADES) a little under the market price (market_factor; never below 0.96 of it,
# so buying there and selling back at the market price gains nothing after the fee). What I buy
# comes off the hour's counts (MARKET_BOUGHT, kept in memory).
MARKET_STOCK = (3, 30)
MARKET_STOCK_GRADES = (1, 2, 3, 4, 5, 6, 7, 8)  # +1..+8 always on sale; +9/+10 only by upgrading
VM_LIST_ROWS = (0, 0, 1, 1, 2, 3)  # one is drawn per card and hour
VM_LIST_GRADES = (1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 7, 8)
MARKET_BOUGHT = {}  # (spid, grade, price, hour key) -> cards bought from that row this hour


def nice_price(x):
    """EP rounded to 3 significant digits (46,300; 1,230,000)."""
    x = int(x)
    return round(x, 3 - len(str(x))) if x >= 1000 else x


def nice_floor(x):
    """EP rounded down to 3 significant digits (a cap nice_price could round over)."""
    x = int(x)
    k = 10 ** max(0, len(str(x)) - 3)
    return x // k * k


def nice_ceil(x):
    """EP rounded up to 3 significant digits (a price that must not fall short of x)."""
    x = math.ceil(x)
    k = 10 ** max(0, len(str(abs(x))) - 3)
    return -(-x // k) * k


def market_factor(spid, grade, day):
    """The virtual market's price of a card on crowd day `day`, as a share of its market value:
    a slow seeded wave between about 0.955 and 0.995 (the price graph, the managers' listings)."""
    r = random.Random(f"price/{spid}/{grade}")
    p1, p2, a, b = r.uniform(9, 23), r.uniform(3, 7), r.uniform(0, 2 * math.pi), r.uniform(0, 2 * math.pi)
    noise = random.Random(f"price/{spid}/{grade}/{day}").uniform(-0.003, 0.003)
    return 0.975 + 0.012 * math.sin(2 * math.pi * day / p1 + a) + 0.006 * math.sin(2 * math.pi * day / p2 + b) + noise


# The dynamic Market (ECONOMY "dynamic", the admin page's Ekonomi tab; the reporter of issue #30:
# "buy players at lower prices and resell them for a profit"): a player's price drifts day by day
# (market_swing, the same for everyone), the managers' listings go from bargains to a little over
# it (MARKET_BARGAIN), and a seller may ask up to MARKET_ASK_MAX of it, waiting longer for a buyer
# (vm_buyer). The fee (sale_net: 5% with the PC warnet and VIP discounts) takes that premium back,
# so a card bought from the stock, which never runs out, cannot be resold at a profit: only a
# bargain or a cheaper day can. Off, the Market stays as described above.
MARKET_SWING = 0.12
MARKET_SWING_MAX = 1 + MARKET_SWING + 0.01  # the most market_swing gives (both waves at their top, the noise too)
MARKET_BARGAIN = (0.86, 1.02)
MARKET_ASK_MAX = 1.05


def market_swing(spid, day):
    """A player's dynamic Market price on crowd day `day`, as a share of his cards' value: a slow
    seeded wave of about +-MARKET_SWING (every grade of him moves together)."""
    r = random.Random(f"swing/{spid}")
    p1, p2, a, b = r.uniform(12, 30), r.uniform(4, 9), r.uniform(0, 2 * math.pi), r.uniform(0, 2 * math.pi)
    noise = random.Random(f"swing/{spid}/{day}").uniform(-0.01, 0.01)
    return 1 + MARKET_SWING * (0.7 * math.sin(2 * math.pi * day / p1 + a) + 0.3 * math.sin(2 * math.pi * day / p2 + b)) + noise


def market_value(spid, grade, t=None):
    """A card's Market price now (or at t): its value (card_price), moved by market_swing when
    the dynamic Market is on."""
    p = card_price(spid, grade)
    if not ECONOMY["dynamic"] or not p:
        return p
    return nice_price(p * market_swing(spid, vm_day(time.time() if t is None else t)))


def sell_band(spid, grade):
    """(lower, upper, Market price) of what a listing of this card may ask now (Jual's band)."""
    v = market_value(spid, grade)
    return v * 8 // 10, nice_floor(v * MARKET_ASK_MAX) if ECONOMY["dynamic"] else v, v


def market_rows(spid, t=None):
    """The Market's rows of one card now: [{spid, expandme, grade, price, count}], the stock
    (+1..+8, MARKET_STOCK_GRADES) first; [] if it is not tradeable."""
    if not on_market(spid):
        return []
    now = time.time() if t is None else t
    day, key = vm_day(now), f"{vm_day(now)}/{time.gmtime(now).tm_hour}"
    r = random.Random(f"market/{spid}/{key}")
    rows = {(g, market_value(spid, g, now)): r.randint(*MARKET_STOCK) for g in MARKET_STOCK_GRADES}
    for _ in range(r.choice(VM_LIST_ROWS)):
        g = r.choice(VM_LIST_GRADES)
        p = card_price(spid, g)
        if ECONOMY["dynamic"]:  # from bargains to a little over the day's price
            price = nice_price(market_value(spid, g, now) * r.uniform(*MARKET_BARGAIN))
        else:
            price = min(p, max(nice_price(0.96 * p), nice_price(p * market_factor(spid, g, day) * r.uniform(0.99, 1.01))))
        rows[g, price] = rows.get((g, price), 0) + r.choice((1, 1, 1, 2, 3))
    out = []
    for (g, price), n in rows.items():
        n -= MARKET_BOUGHT.get((spid, g, price, key), 0)
        stock = g in MARKET_STOCK_GRADES and price == market_value(spid, g, now)
        if n > 0 or stock:
            out.append({"spid": spid, "expandme": "player", "grade": g, "price": price, "count": max(1, n),
                        "__badges": card_badges(spid)})
    return out


def market_buy(spid, grade, price, t=None):
    """The row I buy from: (price paid, row) or None when no such row is left this hour (a stock
    grade, MARKET_STOCK_GRADES, at the market price always is)."""
    now = time.time() if t is None else t
    key = f"{vm_day(now)}/{time.gmtime(now).tm_hour}"
    row = next((r for r in market_rows(spid, now) if r["grade"] == grade and r["price"] == price), None)
    if row is None and on_market(spid) and grade in MARKET_STOCK_GRADES and price == market_value(spid, grade, now):
        row = {"grade": grade, "price": price}  # the stock, seen in an older list (the client caches 30 s)
    if row is None:
        return None
    for k in [k for k in MARKET_BOUGHT if k[3] != key]:
        del MARKET_BOUGHT[k]  # past hours
    MARKET_BOUGHT[spid, grade, price, key] = MARKET_BOUGHT.get((spid, grade, price, key), 0) + 1
    return row["price"]


def ep_transfer_top(position, query, body):
    """GET /transfer/top/50[/position/<GK|DF|MF|FW>]: the 50 priciest tradeable cards (their +1
    row)."""
    rng = LINES.get(str(position or "").upper())
    where = f"AND p.preferredposition1 BETWEEN {rng.start} AND {rng.stop - 1}" if rng else ""
    with closing(_db()) as c:
        both = c.execute(f"""SELECT p.spid, {POSOVR}, p.overallrating FROM players p
                             WHERE 1 {where}""").fetchall()  # every Market card, licensed or not
    _OVR.update((s, (o, d)) for s, o, d in both)
    rows = [(s, o) for s, o, _ in both]
    spids = [s for s, ovr in sorted((r for r in rows if on_market(r[0])), key=lambda r: (-r[1], r[0]))[:50]]
    return _json([market_rows(s)[0] for s in spids])


def ep_transfer_search(spid, query, body):
    """GET /transfer/search/<spid>: that card's rows (market_rows); [] if not tradeable."""
    return _json(market_rows(int(spid)))


FAVORITE_MAX = 30  # TransferUtil.MAX_FAVORITE_LIMIT, the Favorit tab's "/ 30"


def coach_favorites(coach):
    """The manager's Market favorites: [{spid, grade}], the shape CoachProxy.favorite holds and
    the Favorit tab (TransferPurchaseFavoriteTabPage) expands through PlayerListUtil.
    expandPlayersStaticData: it only reads spid (static data) and grade (the +N badge)."""
    return coach.setdefault("transferfavorites", [])


def ep_transfer_favorites(query, body):
    """POST /transfer/favorites {add|remove: [[spid, grade]]}: the star of a Market row
    (TransferUtil.sendFavorites -> addFavorites / removeFavorites; grade is already ||= 1).
    The list is kept on the coach and goes back out in /coach/me's transferfavorites; the reply
    carries /coach/me so the stars and the Favorit tab see it at once (that post's own callback
    only re-enables the checkbox, it never invalidates). GET /transfer/favorites -> the list.
    Past the 30-card limit: {reason: "exceed favorites limit"}, the one failure the client knows
    (EXCEED_FAVORITES_LIMIT); the row is left out and the rest still applies."""
    st = _state()
    slot = _default_slot(st)
    favs = coach_favorites(next(c for c in st["coaches"] if c["slot"] == slot))
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        req = {}
    changed = False
    ops = (("remove", req.get("remove")), ("add", req.get("add"))) if isinstance(req, dict) else ()
    for op, rows in ops:
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, list) or not row:
                continue
            key = (int(row[0]), int(row[1]) if len(row) > 1 and row[1] else 1)
            hit = next((f for f in favs if (f["spid"], f["grade"]) == key), None)
            if op == "remove":
                if hit is not None:
                    favs.remove(hit)
                    changed = True
            elif hit is None:
                if len(favs) >= FAVORITE_MAX:
                    if changed:
                        _save(st)
                    return _json({"result": False, "reason": "exceed favorites limit"})
                favs.append({"spid": key[0], "grade": key[1]})
                changed = True
    if changed:
        _save(st)
    if not (body or b"").strip():  # a GET, not one of the two writes
        return _json(favs)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


def add_player(team, spid, grade=1, level=1):
    """A new card instance in my club, in Tim Cadangan ("-" in Skuad, ready for Tukar Scout; user:
    "neymar baru di pack harusnya jangan masuk res"): packs, trades, the Market, Bag gifts and the
    admin page all add through here. Returns it."""
    with closing(_db()) as c:
        r = c.execute("SELECT playerid FROM players WHERE spid = ?", (int(spid),)).fetchone()
        name = gen_teams.jersey_name(c, r[0], spid) if r else ""
    used = {p.get("jersey") for p in team["players"]}
    p = {"_id": new_iid(), "spid": int(spid), "expandme": "player", "grade": int(grade),
         "__badges": card_badges(spid),
         "jersey": next((n for n in range(12, 100) if n not in used), 99), "jerseyname": name, "team2": True}
    if int(level) != 1:
        p["levelinfo"] = {"level": int(level), "exp": 0}
    team["players"].append(p)
    return p


def remove_player(team, p):
    """Drop a card instance from my club and from the squad, captain and kickers."""
    team["players"].remove(p)
    sq, pid = team["squad"], iid(p)
    sq["positions"] = [s for s in sq["positions"] if str(s.get("id") or s["spid"]) != pid]
    sq["kickers"] = ["" if str(k) == pid else k for k in sq.get("kickers", [])]  # slots stay in place
    if str(sq.get("captain")) == pid:
        sq["captain"] = squad_captain(sq, team["players"])


def is_starter(team, p):
    return any(str(s.get("id") or s["spid"]) == iid(p) and s["pos"] < POS_SUB for s in team["squad"]["positions"])


def in_squad(team, p):
    """Starter or sub (the 18 on the team sheet); reserves are not."""
    return any(str(s.get("id") or s["spid"]) == iid(p) for s in team["squad"]["positions"])


def ep_transfer_purchase(spid, grade, price, query, body):
    """POST /transfer/purchase/<spid>/<grade>/<price>/purchase: buy from the row the path names
    (market_buy: its price) and add a new instance of the card to my players (reserves). A row
    gone since the list was fetched is NO_SUCH_OFFER ("Pemain tidak ada."; the client refreshes)."""
    spid, grade, price = int(spid), int(grade), int(price)
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    if len(team["players"]) >= MAX_PLAYERS:
        return _json({"result": False, "reason": "Exceed plyer limit"})
    if coach_me(st, slot)["money"]["ep"] < price:
        return _json({"result": False, "reason": "NOT_ENOUGH_EP"})
    cost = market_buy(spid, grade, price)
    if cost is None:
        return _json({"result": False, "reason": "NO_SUCH_OFFER"})
    add_ep(st, -cost)
    add_player(team, spid, grade)
    record_trade(my_coach(st), "buy", spid, cost)
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


# Selling: a listing waits ("waiting" = Dijual; the client knows no other word for it) until a
# virtual manager buys it, sooner the cheaper it is (VM_SALE: at 80% of the market price .. at
# 100%), then shows as "sold" (Terjual) in Daftar jual saya until its EP is collected (price
# minus SALE_FEE). The sale is pushed to the game: the list (the open tab redraws) and a
# notification (toast "<card> terjual seharga <price> EP." and an entry naming the buyer); both
# go out from market_loop, or from the next request that touches the offers. Batal takes a
# waiting card back, Ulang lists it again at a new price. Asking more than the market price (the
# dynamic Market: than MARKET_ASK_MAX of it) is refused, so buying back is never cheaper than selling.
SALE_FEE = 0.10
VM_SALE = (20, 300)
VM_SALE_SLOW = 48  # dynamic Market: asking MARKET_ASK_MAX waits 48 x 300 s = 4 h for a buyer
# listings a manager can hold (waiting + sold, not collected); more is the client's own
# TRANSFERMARKET_MAX_REGISTERED ("Silahkan hapus daftar penjualan"). Keeps the pushed list (about
# 270 bytes an offer) far under the 64 KB a messenger push can carry.
OFFERS_MAX = 100
OFFER_PRIVATE = ("card", "buyat", "buyer", "slot")  # the card, when and who buys it, whose club: not sent
# transfer-fee discounts (TransferMarketProxy.modifyOffersFee: floor(factor * completefee.base)):
# PC warnet (IGR) 20%, VIP 30% -- fifaaddict's FO3 tax calculator; both always active here
NO_BOOST = {"igr": 0.2, "vip": 0.3, "event": 0, "item": 0, "discountlimit": 0}


def sale_net(o):
    fee = o["completefee"]["base"]
    return o["price"] - fee + int(NO_BOOST["igr"] * fee) + int(NO_BOOST["vip"] * fee)


def slot_offers(st):
    """The default manager's offers: each manager lists, sells and collects for his own club (an
    offer from before slots were kept is his)."""
    slot = _default_slot(st)
    return [o for o in st.get("offers", []) if o.get("slot", slot) == slot]


def offer_list(st):
    """/transfer/my/offer/list (TransferMarketProxy.fetch*): offers[] {_id, status
    waiting|sold|expired, issuedat (W3C), completefee.base (fee in EP), spid, grade, price}."""
    return {"offerexpireoffset": 86400000, "boost": NO_BOOST,
            "offers": [{**{k: v for k, v in o.items() if k not in OFFER_PRIVATE},
                        "__badges": card_badges(o["spid"])} for o in slot_offers(st)]}


def offer_resources(st):
    return [{"uri": "/transfer/my/offer/list", "body": offer_list(st)}] + coach_me_resources(st, _default_slot(st))


def ep_transfer_price(spid, grade, query, body):
    """GET /transfer/price/<spid>/<grade>: the Jual tab's price band and default; lowest = the
    cheapest row of that grade on the Market now ("Harga terendah di bursa transfer adalah ..."),
    0 if none ("Tidak ada pemain yang dijual")."""
    g = int(grade)
    lower, upper, p = sell_band(int(spid), g)
    lowest = min((r["price"] for r in market_rows(int(spid)) if r["grade"] == g), default=0)
    return _json({"lower": lower, "upper": upper, "default": p, "lowest": lowest, "registrationFee": 0})


def vm_buyer(o, now):
    """Pick the manager who buys offer o and when (buyat, s): VM_SALE by its price against the
    Market's; one asking more (the dynamic Market) waits up to VM_SALE_SLOW times longer, at
    MARKET_ASK_MAX."""
    r = random.Random(f"{o['_id']}/{o['price']}")
    share = o["price"] / max(1, market_value(o["spid"], o["grade"], now))
    lo, hi = VM_SALE
    wait = (lo + (hi - lo) * min(1, max(0, (share - 0.8) / 0.2)) ** 2 if share <= 1
            else hi * VM_SALE_SLOW ** ((share - 1) / (MARKET_ASK_MAX - 1)))
    o["buyat"] = now + wait * r.uniform(0.6, 1.4)
    o["buyer"] = r.choice(virtual_managers())["_id"]


def settle_offers(st, now=None):
    """The waiting offers whose buyer has come are sold: [those offers]."""
    now = time.time() if now is None else now
    sold = [o for o in st.get("offers", []) if o["status"] == "waiting" and o.get("buyat", 0) <= now]
    for o in sold:
        o["status"], o["soldat"] = "sold", w3c(now)
        seller = next((c for c in st["coaches"] if c["slot"] == o.get("slot", _default_slot(st))), None)
        if seller:  # its manager's Info Manager: cards sold, the dearest
            record_trade(seller, "sell", o["spid"], o["price"], now)
    return sold


@functools.lru_cache(maxsize=4096)
def card_name(spid):
    """The card's short name in the server language (name_table()), as the client shows it."""
    table = name_table()
    with closing(_db()) as c:
        r = c.execute(f"SELECT n.short FROM players p JOIN {table} n ON n.playerid = p.playerid WHERE p.spid = ?",
                      (int(spid),)).fetchone()
    return r[0] if r else str(spid)


NOTE_MS = [0]  # the last notification's time: AlarmWindow drops one not later than the last


def note(category, kind, details, now=None):
    """A system notification (SystemMessageProxy: /inbox/my/notifications[/latest]); dates
    strictly increase. details.title is the dropdown entry's text (a localization key or text)."""
    ms = NOTE_MS[0] = max(int((time.time() if now is None else now) * 1000), NOTE_MS[0] + 1)
    date = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"
    return {"_id": new_iid(), "category": category, "type": kind, "date": date, "details": details}


def announce_sales(st, sold):
    """Tell the game about the playing manager's offers just sold: the new list and one
    notification each. stackable: SystemMessageProxy.appendNotification keeps any other category
    than bag / boxingday in the dropdown only with it (else just the toast shows)."""
    slot = _default_slot(st)
    sold = [o for o in sold if o.get("slot", slot) == slot]
    if not sold:
        return
    messenger_push("/transfer/my/offer/list", offer_list(st))
    for o in sold:  # price as text: the toast prints it as given (TRANSFERMARKET_LIVE_ALARM)
        vm = vm_by_id(o.get("buyer")) or {"name": "?"}
        messenger_push("/inbox/my/notifications/latest", {**note("transfermarket", "sold", {
            "spid": o["spid"], "expandme": "player", "grade": o["grade"], "price": f"{o['price']:,}",
            "__badges": card_badges(o["spid"]),
            "title": f"{card_name(o['spid'])} terjual ke {vm['name']}"}), "stackable": True})


def my_offers(st):
    """The playing manager's offers after the sales due by now (every manager's are settled;
    state saved, his pushed to the game)."""
    sold = settle_offers(st)
    if sold:
        _save(st)
        announce_sales(st, sold)
    return slot_offers(st)


def market_loop():
    """The server's thread: sells the waiting offers when their buyer comes (every 5 s)."""
    while True:
        time.sleep(5)
        try:
            with STATE_LOCK:
                my_offers(_state())
        except Exception as e:  # a bad state file must not end the market
            print(f"market loop: {e!r}", flush=True)


def ep_offer_list(query, body):
    st = _state()
    my_offers(st)
    return _json(offer_list(st))


def ep_transfer_offer(query, body):
    """POST /transfer/offer {playerobjectid, price}: list one of my players (not a starter)."""
    req = json.loads(body or b"{}")
    st = _state(); team = st["teams"][str(_default_slot(st))]
    pid = str(req.get("playerobjectid"))
    p = next((p for p in team["players"] if iid(p) == pid), None)
    price = int(req.get("price") or 0)
    if p is None or is_starter(team, p) or card_bound(p) or not rental_keeps(team):  # Skuad Pinjaman
        return _json({"result": False, "reason": "TRANSFERMARKET_SELECT_SELLABLE_PLAYER"})
    if not 0 < price <= sell_band(p["spid"], grade_of(p))[1]:
        return _json({"result": False, "reason": "TRANSFERMARKET_LOWERLIMIT"})
    if len(slot_offers(st)) >= OFFERS_MAX:
        return _json({"result": False, "reason": "TRANSFERMARKET_MAX_REGISTERED"})
    remove_player(team, p)
    now = time.time()
    o = {"_id": f"{int(now):08x}{os.urandom(8).hex()}", "status": "waiting", "issuedat": w3c(now),
         "spid": p["spid"], "expandme": "player", "grade": grade_of(p), "price": price,
         "playerobjectid": pid, "completefee": {"base": int(price * SALE_FEE)}, "card": p,
         "slot": _default_slot(st)}
    vm_buyer(o, now)
    st.setdefault("offers", []).append(o)
    _save(st)
    return _json({"result": True, "resources": offer_resources(st)})


def ep_offer_cancel(status, offerid, query, body):
    """DELETE /transfer/my/offer/<waiting|expired>/<id> (Batal): the card comes back (Tim
    Cadangan) unless the club is full ("Exceed plyer limit" = TRANSFERMARKET_FULLSLOT_DESC, as
    for a purchase). Bought meanwhile: OFFER_NOT_EXIST_ERROR (the client reloads the list)."""
    st = _state()
    o = next((o for o in my_offers(st) if o["_id"] == offerid and o["status"] in ("waiting", "expired")), None)
    if o is None:
        return _json({"result": False, "reason": "OFFER_NOT_EXIST_ERROR"})
    team = st["teams"][str(_default_slot(st))]
    if len(team["players"]) >= MAX_PLAYERS:
        return _json({"result": False, "reason": "Exceed plyer limit"})
    if o.get("card"):
        team["players"].append(o["card"])
    else:
        add_player(team, o["spid"], o["grade"])
    st["offers"].remove(o)
    _save(st)
    return _json({"result": True, "resources": offer_resources(st)})


def ep_offer_reoffer(offerid, query, body):
    """POST /transfer/offer/from/<id> {price} (Ulang): the waiting card at a new price."""
    req = json.loads(body or b"{}")
    st = _state()
    o = next((o for o in my_offers(st) if o["_id"] == offerid and o["status"] in ("waiting", "expired")), None)
    if o is None:
        return _json({"result": False, "reason": "OFFER_NOT_EXIST_ERROR"})
    price = int(req.get("price") or 0)
    if not 0 < price <= sell_band(o["spid"], o["grade"])[1]:
        return _json({"result": False, "reason": "TRANSFERMARKET_LOWERLIMIT"})
    now = time.time()
    o.update(status="waiting", issuedat=w3c(now), price=price, completefee={"base": int(price * SALE_FEE)})
    vm_buyer(o, now)
    _save(st)
    return _json({"result": True, "resources": offer_resources(st)})


def ep_transfer_detail(spid, grade, query, body):
    """GET /transfer/<spid>/<grade>/detail: the card window's Market price graph
    (PlayerDetailPopup, features.transfermarket.playerpricegraph): {history {basePrice, startat,
    endat, data [[time ms, price > 0]]}}, one point a day for PRICE_DAYS days: the dynamic Market's
    price of each day (market_value), else the managers' listings under the fixed price
    (market_factor)."""
    spid, grade = int(spid), max(1, int(grade))
    p, today = market_value(spid, grade), vm_day()
    days = range(today - PRICE_DAYS + 1, today + 1)
    at = lambda d: VM_EPOCH + d * 86400
    day_price = (lambda d: market_value(spid, grade, at(d) + 43200)) if ECONOMY["dynamic"] else \
        (lambda d: nice_price(p * market_factor(spid, grade, d)))
    data = [[at(d) * 1000, max(1, day_price(d))] for d in days]
    return _json({"history": {"basePrice": p, "startat": w3c(at(days[0])), "endat": w3c(at(today)), "data": data}})


PRICE_DAYS = 31  # the graph labels endat and every 5 days back to 30 days before it, startat first


def ep_offer_collect(offerid, coupon, query, body):
    """DELETE /transfer/my/offer/completed/<id|all>[/<coupon>]: collect sold offers' EP."""
    st = _state(); offers = my_offers(st)
    done = [o for o in offers if o["status"] == "sold" and offerid in ("all", o["_id"])]
    if not done:
        return _json({"result": False, "reason": "NO_SUCH_TRANSFERRED_OFFER_ERROR"})
    ep = sum(sale_net(o) for o in done)
    add_ep(st, ep)
    st["offers"] = [o for o in st["offers"] if o not in done]  # the other manager's stay
    _save(st)
    return _json({"result": True, "ep": ep, "resources": offer_resources(st)})


# --------------------------------------------------------------------------- #
# Tim > Manajemen pemain > Upgrade (enhancement v1, TeamManagementPlayerEnhancementOldTabPage
# + TeamManagementPlayerEnhancingPopupScreen): two cards of the same player, the lower-grade
# one (material) is consumed. Buy a second copy on the Market to have a pair.
# --------------------------------------------------------------------------- #
ENHANCE_RATE = _gs.ENHANCE_RATE  # 10 rows by target +0..+9: [0] float, [tg] = rates for material +1..+tg
ENHANCE_DROP_FROM = 5  # a failed upgrade from +5 or higher drops one grade


def enhance_pair(team, a, b):
    pa = next((p for p in team["players"] if iid(p) == str(a)), None)
    pb = next((p for p in team["players"] if iid(p) == str(b)), None)
    if pa is None or pb is None or pa is pb or pa["spid"] != pb["spid"]:
        return None, None
    if pa.get("contracttype") == "rental" or card_bound(pb) or not rental_keeps(team):  # Skuad Pinjaman
        return None, None
    if grade_of(pa) >= 10 and grade_of(pb) > 0:  # a +10 may take only a +0 (onListItemClick)
        return None, None
    return pa, pb


def enhance_grade(target, material):
    """Grade after a successful upgrade: a +0 material (a club's own card) adds none (issue #5)."""
    return grade_of(target) + (grade_of(material) > 0)


def enhance_rate(target, material):
    """Final base chance for the (material+tg) pair from ENHANCE_RATE[tg]
    (row 0 = +0 -> +1; row tg = material +1..+tg). The material-grade
    differentiation lives in the table itself, so what the admin edits is what
    the game uses -- no extra "Rasio bonus keberhasilan" multiplier on top.
    A +0 material keeps the grade, so it always succeeds. Only mg <= tg is a legal
    upgrade pair; an out-of-range mg falls back to the row's highest material rate."""
    tg, mg = grade_of(target), grade_of(material)
    if mg == 0:
        return 1.0
    if tg == 0:
        return min(1.0, ENHANCE_RATE[0])
    row = ENHANCE_RATE[min(tg, len(ENHANCE_RATE) - 1)]
    return min(1.0, row[max(0, min(mg, len(row)) - 1)])


def enhance_cost(target, material, rate):
    """EP for one try: 2% of the target's value (at least 1,000). With the strict rules (Sulit) at
    least what the try adds to the card's Market value on average at its odds (rate, boosts
    included): else the +1..+3 stock, which never runs out, makes EP (a +3 tried with a cheap +1 at
    74% doubled its money; free boosts did more), as in the game itself."""
    g = grade_of(target)
    base = max(1000, sig3(card_price(target["spid"], g) // 50))
    if not strict_economy():
        return base
    v = lambda x: market_value(target["spid"], x)  # the material is the same player
    fail = g - 1 if g >= ENHANCE_DROP_FROM else g
    return max(base, nice_ceil(rate * v(enhance_grade(target, material)) + (1 - rate) * v(fail) - v(g) - v(grade_of(material))))


def merge_into(team, keep, gone):
    """The consumed card's squad slot (starter > sub) passes to the kept card of the same
    player, so an upgrade never leaves a hole in the XI; then the consumed card goes."""
    sq, k, g = team["squad"], iid(keep), iid(gone)
    slot = {str(s.get("id") or s["spid"]): s for s in sq["positions"]}
    if g in slot and (k not in slot or slot[g]["pos"] < POS_SUB <= slot[k]["pos"]):
        if k in slot:
            sq["positions"].remove(slot[k])
        slot[g]["id"] = k
        keep.pop("team2", None)  # the 18 of the squad stay in Tim inti (ep_player_move)
        if str(sq.get("captain")) == g:
            sq["captain"] = k
        sq["kickers"] = [k if str(x) == g else x for x in sq.get("kickers", [])]
    remove_player(team, gone)


def ep_enhance_preview(a, b, query, body):
    """GET /player/<target>/enhance/<material>/preview -> {grade, levelinfo, price, enhancepay}."""
    st = _state(); team = st["teams"][str(_default_slot(st))]
    pa, pb = enhance_pair(team, a, b)
    if pa is None:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    g, rate = enhance_grade(pa, pb), enhance_rate(pa, pb)
    return _json({"result": True, "grade": g, "levelinfo": pa.get("levelinfo", {"level": 1, "exp": 0}),
                  "price": card_price(pa["spid"], g), "enhancepay": enhance_cost(pa, pb, rate),
                  "probability": round(rate * 100)})


def ep_enhance(a, b, boost, guard, query, body):
    """PUT /player/<target>/enhance/<material>[/<boostitem>/<guarditem>] -> {success, grade,
    rgrade, rprice, attribPlus} (TeamManagementPlayerEnhancingPopupScreen.onEnhanceComplete)."""
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    pa, pb = enhance_pair(team, a, b)
    if pa is None:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    rate = enhance_rate(pa, pb)
    cost = enhance_cost(pa, pb, rate)
    if coach_me(st, slot)["money"]["ep"] < cost:
        return _json({"result": False, "reason": "Invalid target ep price"})
    add_ep(st, -cost)
    before = grade_of(pa)
    success = random.random() < rate
    after = enhance_grade(pa, pb) if success else before - 1 if before >= ENHANCE_DROP_FROM else before
    pa["grade"] = after
    merge_into(team, pa, pb)
    mission_event(st, upgrade=int(after > before))  # a grade up (a +0 material adds none)
    _save(st)
    return _json({"result": True, "success": success, "grade": after, "rgrade": after,
                  "rprice": card_price(pa["spid"], after), "attribPlus": GRADE_BOOST[after] - GRADE_BOOST[before],
                  "resources": coach_me_resources(st, slot) + achievement_resources(st)})


# --------------------------------------------------------------------------- #
# Upgrade 2.5 (features.teammanagement.playermanagement.enhancement.v2_5 ->
# TeamManagementPlayerEnhancement2_5TabPage: EnhanceControlPanel, EnhancementInfoPanel, popup
# version "v2_5"). Same pairs, grades and drop as v1, plus (user: "di upgrade belum ada tambahan
# item dan point upgrade"):
#   upgrade points (money.es): a failed upgrade grants enhance_es(target) points; "Gunakan poin"
#     spends that many for +ES_BOOST chance (PE2STATICVALUES bonus.use = ES_BOOST in 1/100 %);
#   boost items (coach items of type ENHANCEMENT_BOOST, sent by itemid): +their chance, one used;
#   a failure that dropped a grade shows "Coba pengembalian lagi": PUT /player/enhance2.5/restore
#     gives the grade back for usepoint.price points; when EP is scarce for EP, the Market value it
#     gives back (usepoint.currency "EP": the popup checks money.ep then; points are free in the Shop).
# The original numbers were server data; these are ours.
# --------------------------------------------------------------------------- #
ES_BOOST = _gs.ES_BOOST
ES_RESTORE = _gs.ES_RESTORE  # restoring a dropped grade costs the points of this many failures
# GET /static/db/PE2STATICVALUES. The popup's constructor reads all three keys (a missing one
# threw #1010 there, so the popup came up half-built with dead buttons): bonus.use = the point
# boost in 1/100 %; simplify_step.use = cards cheaper than this restore without the button
# (isSimplify; 0 = never); effect_price {0..4} = EP thresholds, highest first, for the card
# glow effect6..effect2 (setPlayerCardBackEffect; below the last one = effect1).
PE2STATICVALUES = {"bonus": {"use": round(ES_BOOST * 10000)}, "simplify_step": {"use": 0},
                   "effect_price": {str(i): v for i, v in enumerate((10 ** 10, 10 ** 9, 10 ** 8, 10 ** 7, 10 ** 6))}}
# A never-ending Upgrade event (user: "aktifkan terus event upgrade"), GET /events for
# InGameEventProxy. InGameEventController keeps an event whose condition.type is "enhance" and
# that is active with no reason; condition.timeset dates are YYYYMMDD, times HHMM;
# targetuser_igr 255 = every user; enhance.season [] = every season. reward is a list of lists
# of {boosts} (getEnhanceGradeRange types each entry as Array: a flat list raised #1034 and
# stopped the preview); boost key BOOST_PLUS_ENHANCE without a grade suffix = targets +1..+9.
# The panel then sends its eventid with the upgrade.
EVENT_BOOST = 0.10
ENHANCE_EVENT = {
    "eventid": 1001, "active": True, "reason": [],
    "condition": {"type": "enhance", "enhance": {"season": []},
                  "timeset": {"startdate": "20140101", "enddate": "20351231", "starttime": "0000", "endtime": "2359"},
                  "targetuser": {"targetuser_igr": 255, "targetuser_vip": 255}},
    "reward": [[{"boosts": {"BOOST_PLUS_ENHANCE": round(EVENT_BOOST * 100)}}]],
    "messages": {"main": {"name": "Event Upgrade", "description": "Peluang sukses upgrade +10% untuk target +1 sampai +9."}},
}


def enhance_es(target):
    """Points a failed upgrade of this card grants, and what "Gunakan poin" costs on it."""
    return 10 * (grade_of(target) + 1)


def add_es(st, n):
    coach = my_coach(st)
    coach["es"] = coach.get("es", 0) + int(n)


def boost_stack(st, itemid):
    """The coach's stack of that boost item, or None (-1 = none chosen, or not owned)."""
    return next((i for i in my_coach(st).get("items", []) if str(i["itemid"]) == str(itemid) and i["remains"] > 0
                 and i["itemid"] in ITEMS and ITEMS[i["itemid"]][2] == "ENHANCEMENT_BOOST"), None)


def enhance25_rate(pa, pb, use_point, item, eventid):
    rate = enhance_rate(pa, pb)
    if grade_of(pb) > 0:  # a +0 material always succeeds: nothing to boost
        event = eventid == str(ENHANCE_EVENT["eventid"]) and 1 <= grade_of(pa) <= 9
        rate += ES_BOOST * use_point + (ITEMS[item["itemid"]][3]["boost"] if item else 0) + EVENT_BOOST * event
    return min(1.0, rate)


def ep_enhance25_preview(a, b, use_point, itemid, event, query, body):
    """GET /player/<target>/enhance2.5/<material>/preview/<usePoint 0|1>/<boost itemid|-1>/<eventid|-1>
    -> {grade, levelinfo, price, probability, enhancepay, needes} (EnhanceControlPanel.requestPreview)."""
    st = _state(); team = st["teams"][str(_default_slot(st))]
    pa, pb = enhance_pair(team, a, b)
    if pa is None:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    g = enhance_grade(pa, pb)
    rate = enhance25_rate(pa, pb, use_point == "1", boost_stack(st, itemid), event)
    return _json({"result": True, "grade": g, "levelinfo": player_levelinfo(pa), "price": card_price(pa["spid"], g),
                  "probability": round(rate * 100), "enhancepay": enhance_cost(pa, pb, rate), "needes": enhance_es(pa)})


def enhance25_result(st, slot, p, success, before, grant, usepoint):
    """Popup v2_5 reply: on a failure it shows the card broken, then restores it to rgrade
    (grade after a restore); grantes = points earned, usepoint = what a restore costs."""
    g = grade_of(p)
    return _json({"result": True, "success": success, "grade": g, "rgrade": g, "rprice": card_price(p["spid"], g),
                  "attribPlus": GRADE_BOOST[g] - GRADE_BOOST[before], "grantes": grant,
                  "usepoint": usepoint, "getitems": [], "resources": coach_me_resources(st, slot) + achievement_resources(st)})


def ep_enhance25(a, b, use_point, itemid, event, query, body):
    """PUT /player/<target>/enhance2.5/<material>/<usePoint 0|1>/<boost itemid|-1>/<eventid|-1>."""
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    pa, pb = enhance_pair(team, a, b)
    if pa is None:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    boostable = grade_of(pb) > 0
    use_point = use_point == "1" and boostable
    item = boost_stack(st, itemid) if boostable else None
    if boostable and itemid != "-1" and item is None:
        return _json({"result": False, "reason": "expired item"})  # popup: ENHANCEMENT_25_ERROR_ITEM01
    rate = enhance25_rate(pa, pb, use_point, item, event)
    cost, need = enhance_cost(pa, pb, rate), enhance_es(pa)
    if coach_me(st, slot)["money"]["ep"] < cost:
        return _json({"result": False, "reason": "Invalid target ep price"})
    if use_point and my_coach(st).get("es", 0) < need:
        return _json({"result": False, "reason": "NOT_ENOUGH_ES"})
    add_ep(st, -cost)
    add_es(st, -need if use_point else 0)
    if item:
        item["remains"] -= 1
        if not item["remains"]:
            my_coach(st)["items"].remove(item)
    before = grade_of(pa)
    success = random.random() < rate
    pa["grade"] = enhance_grade(pa, pb) if success else before - 1 if before >= ENHANCE_DROP_FROM else before
    merge_into(team, pa, pb)
    mission_event(st, upgrade=int(grade_of(pa) > before))
    grant = 0 if success else need
    add_es(st, grant)
    st.pop("enhance_restore", None)
    usepoint = {"currency": "ES", "price": ES_RESTORE * need}
    if grade_of(pa) < before:
        if strict_economy():  # the game's own: upgrade points
            usepoint = {"currency": "EP", "price": nice_ceil(market_value(pa["spid"], before) - market_value(pa["spid"], grade_of(pa)))}
        st["enhance_restore"] = {"id": iid(pa), "grade": before, **usepoint}
    _save(st)
    return enhance25_result(st, slot, pa, success, before, grant, usepoint)


def ep_enhance25_restore(query, body):
    """PUT /player/enhance2.5/restore ("Coba pengembalian lagi" after a failure that dropped a
    grade): pay the points, the card gets that grade back. The popup reads it as another failed
    result whose grade is the restored one."""
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    r = st.get("enhance_restore")
    p = next((x for x in team["players"] if r and iid(x) == r["id"]), None)
    if p is None:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    ep = r.get("currency") == "EP"
    if (coach_me(st, slot)["money"]["ep"] if ep else my_coach(st).get("es", 0)) < r["price"]:
        return _json({"result": False, "reason": "NOT_ENOUGH_EP" if ep else "NOT_ENOUGH_ES"})
    (add_ep if ep else add_es)(st, -r["price"])
    before, p["grade"] = grade_of(p), r["grade"]
    del st["enhance_restore"]
    _save(st)
    return enhance25_result(st, slot, p, False, before, 0, {"currency": "EP" if ep else "ES", "price": r["price"]})


# --------------------------------------------------------------------------- #
# Tim > Manajemen pemain > Tukar (player trade v1, TeamManagementPlayerRecycleTabPage +
# TeamManagementPlayerRecyclePopupScreen). Give 2..10 reserves; clubs offer Market cards
# rated at least avg(card OVR) + playertrade_cardovrbonus[n] (the tab's "expected OVR"):
# playertrade_normal[n] offers plus one each for PC warnet and VIP (the popup has 5 slots).
# An offer is a card, a card plus EP, or EP only (no spid). Tables: static_db_STATICVALUES.json.
# --------------------------------------------------------------------------- #
_TRADE_POOL = {}


def static_values():
    with open(os.path.join(RESPONSES, "static_db_STATICVALUES.json"), encoding="utf-8") as f:
        return json.load(f)


def trade_grades(gsum):
    """PLAYERTRADE.playergrade[sum of the given cards' grades] -> {grade: weight}: +1 always,
    one more possible grade per 8 grade points traded (the tab shows its first..last key)."""
    return {str(g): 0.5 ** (g - 1) for g in range(1, min(10, 1 + int(gsum) // 8) + 1)}


def trade_pool():
    """{client rating: [(spid, teamid)]} of every Market card, any season (cached). It used to
    take only cards licensed for the ID region, which left out most old and special seasons
    (user: "trading munculkan semua playernya")."""
    if not _TRADE_POOL:
        with closing(_db()) as c:
            for s, t, o in c.execute(f"SELECT p.spid, p.teamid, {POSOVR} FROM players p"):
                if on_market(s):
                    _TRADE_POOL.setdefault(o, []).append((s, t))
    return _TRADE_POOL


def trade_props(give, rng):
    sv = static_values()
    lim, n = sv["playertrade_limit"], len(give)
    avg = sum(card_ovr(p["spid"]) for p in give) / n
    lo = int(min(max(avg + sv["playertrade_cardovrbonus"][str(n)], lim["CardMinValue"]), lim["CardMaxValue"]))
    total = sum(card_price(p["spid"], grade_of(p)) for p in give)
    weights = trade_grades(sum(grade_of(p) for p in give))
    pool = trade_pool()
    props = []
    for i, boost in enumerate([None] * int(sv["playertrade_normal"][str(n)]) + ["igr", "vip"]):
        ovr = lo
        while ovr < min(lo + 8, lim["CardMaxValue"]) and rng.random() < 0.55:  # sometimes better
            ovr += 1
        s, t = rng.choice(pool[min(pool, key=lambda r: (abs(r - ovr), -r))])
        if i == 1 and boost is None:  # a club buys the lot for EP
            props.append({"teamid": t, "ep": sig3(total * rng.uniform(0.9, 1.15))})
            continue
        g = int(rng.choices(list(weights), list(weights.values()))[0])
        offer = {"spid": s, "grade": g, "teamid": t, "price": card_price(s, g)}
        if i == 2 and boost is None:  # card plus a top-up
            offer["ep"] = sig3(total * rng.uniform(0.05, 0.2))
        if boost:
            offer["boost"] = boost  # always a PC warnet + VIP coach here
        props.append(offer)
    return props


def trade_proposal(body, make_props):
    """{players: [iid...]} -> {result, props}: Tukar v1 and v2 share the checks."""
    req = json.loads(body or b"{}")
    st = _state(); team = st["teams"][str(_default_slot(st))]
    ids = [str(i) for i in req.get("players") or []]
    give = [p for p in team["players"] if iid(p) in ids]
    if not 2 <= len(give) <= 10 or len(give) != len(set(ids)) or any(in_squad(team, p) for p in give):
        return _json({"result": False, "reason": "invalid playerid"})  # the tab lists reserves only
    if any(card_bound(p) for p in give) or not rental_keeps(team, len(give)):  # Skuad Pinjaman
        return _json({"result": False, "reason": "invalid playerid"})
    props = make_props(give, random.Random())
    st["trade"] = {"players": ids, "props": props}
    _save(st)
    return _json({"result": True, "props": props})


def ep_trade_proposal(query, body):
    """POST /players/trade/proposal {players: [iid...]} -> {result, props}."""
    return trade_proposal(body, trade_props)


def ep_trade_contract(query, body):
    """POST /players/trade/contract {select: offer index}: the given players leave, the
    offer's card and/or EP arrive. With the trade3 feature on, the popup (shared with the
    Scout tab) posts /trade3/contract {slotnum, selectnum} instead, also for this tab."""
    req = json.loads(body or b"{}")
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    tr = st.get("trade") or {}
    props, ids = tr.get("props") or [], tr.get("players") or []
    sel = int(req.get("select", req.get("selectnum", -1)))
    give = [p for p in team["players"] if iid(p) in ids]
    if not 0 <= sel < len(props) or len(give) != len(ids):
        return _json({"result": False, "reason": "invalid playerid"})
    for p in give:
        remove_player(team, p)
    offer = props[sel]
    if "spid" in offer:
        add_player(team, offer["spid"], offer["grade"])
    add_ep(st, offer.get("ep", 0))
    st.pop("trade")
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


# --------------------------------------------------------------------------- #
# Tim > Manajemen pemain > Tukar #2 (trade3 "Scout": TeamManagementPlayerTrade3TabPage +
# ScouterController). Pick a scout, give 2..10 reserves: offers are Market cards worth about
# their total value (fifaaddict prices) times the scout's range. Scouts (coach/me `scouters`)
# differ in range and cooldown; meeting a scout's quest shifts the range up (when EP is scarce,
# up to the given cards' worth: trade_cap). Same popup and /trade3/contract as Tukar v1 (the
# shared popup runs in trade3 mode while the feature is on).
# --------------------------------------------------------------------------- #
NO_LIMIT = 9_000_000_000_000_000  # "unlimited": below 2^53, so exact as an AS3 Number
TRADE3_STATIC = {  # GET /trade3/staticvalues -> ScouterController.staticvalues
    # total EP given / reward cap; user: "buat tidak terbatas" (was 30 / 10 billion EP: the tab
    # warned "Hanya dapat memperoleh pemain maximum 10,000,000,000 EP")
    "playertrade3_limit": {"max_trade": NO_LIMIT, "max": NO_LIMIT},
    "vvip_playertrade3_limit": {"max_trade": NO_LIMIT, "max": NO_LIMIT},
    "playertrade3_normal": {str(n): 1 + (n >= 4) + (n >= 7) for n in range(2, 11)},  # offers by #players
    "playertrade3_effect_price": [10_000_000, 3_000_000, 1_000_000],  # popup premium effect tiers
}
LEGEND_SEASONS = (93, 30, 27, 71, 51, 61, 89, 48, 31, 33)  # WL UL EL ML TL VL CL MUL CEL
SCOUTS = (  # (key = scoutid, string id, cooldown s, offer value x total, quest); always PC + VIP here
    # no cooldowns (user: "buat scout tidak ada reset"; were 1 day / 1 hour / 1 hour)
    # At most 5: the list shows 5 rows and, once it scrolls, updateQuestAchievePossibility lights
    # getRendererAt(selected index) without the scroll offset (another scout's or none). Scout
    # Amatir ("default_A01", no quest, 0.8-1.1) left for the two below; Profesional covers it.
    ("default_B01", "STR_SCOUTER_KR_DEFAULT_B01", 0, (0.9, 1.3), {"require_value": 100000}),
    ("igr", "STR_SCOUTER_KR_IGR_A01", 0, (0.9, 1.4), {"require_grade": 2, "require_grade_count": 2}),
    ("vip", "STR_SCOUTER_KR_VIP_A01", 0, (1.0, 1.5), {"require_season": "88", "require_season_count": 2}),
    # the client's other two (user: "Ya, tambahkan"); ScouterSelectedItemRenderer picks the
    # portrait from the key (scouter_event.png / scouter_vvip.png are not in the client cache:
    # it shows its default), an id with "vvip" uses vvip_playertrade3_limit
    ("event", "STR_SCOUTER_KR_EVENT_A01", 0, (1.0, 1.5),
     {"require_season": ",".join(map(str, LEGEND_SEASONS)), "require_season_count": 2}),
    ("vvip", "STR_SCOUTER_KR_VVIP_A01", 0, (1.1, 1.6), {"require_value": 1_000_000_000}),
)
QUEST_BONUS = 0.2  # quest met: the offer value range moves up by this x total
_T3_POOL = []


def w3c(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def coach_scouters(st, slot):
    """coach/me `scouters` (CoachProxy.tradeScouters): a scout on cooldown is locked and carries
    `cooltime` (W3C) for the countdown (ScouterController re-asks /trade3/info when it ends)."""
    used, now = next(c for c in st["coaches"] if c["slot"] == slot).get("scout_used", {}), time.time()
    out = []
    for key, sid, cool, _, quest in SCOUTS:
        until = used.get(key, 0) + cool
        out.append({"key": key, "scoutid": key, "scoutername": sid + "_NAME", "scouterdesc": sid + "_DESC",
                    "lock": until > now, **({"cooltime": w3c(until)} if until > now else {}),
                    **({"quest": quest} if quest else {})})
    return out


def quest_met(quest, give):
    """The tab's quest checks: total value, cards of grade >= G, cards of the listed seasons."""
    if not quest:
        return False
    if sum(card_price(p["spid"], grade_of(p)) for p in give) < quest.get("require_value", 0):
        return False
    if "require_grade" in quest and sum(grade_of(p) >= quest["require_grade"] for p in give) < quest["require_grade_count"]:
        return False
    seasons = {int(s) for s in str(quest.get("require_season", "")).split(",") if s}
    return not seasons or sum(int(p["spid"]) // 1000000 in seasons for p in give) >= quest["require_season_count"]


def trade3_pool():
    """[(price, spid, teamid, grade)] of Market cards at every grade +1..+10, cheapest first
    (cached). Grade +1 only capped an offer at the dearest +1 card (~20 billion EP), so a trade
    of ~71 billion got far less back (user: "pertukaran tidak sebanding dengan nilai yang diawal")."""
    if not _T3_POOL:
        rows = [r for o in trade_pool().values() for r in o]
        card_ovrs([s for s, _ in rows])  # one bulk query instead of one per unpriced card
        _T3_POOL.extend(sorted((card_price(s, g), s, t, g) for s, t in rows for g in range(1, 11)))
    return _T3_POOL


def trade_cap(give):
    """With the strict rules (Sulit), the most a Tukar v2 or Scout offer may be worth, (value,
    Market value): the given cards' own. Their bonuses and ranges gave back up to about twice, and
    the best of the offers could be asked again without end. None = no cap (the game's own)."""
    if not strict_economy():
        return None
    return (sum(card_price(p["spid"], grade_of(p)) for p in give), sum(market_value(p["spid"], grade_of(p)) for p in give))


def trade_fit(pool, j, cap, ep=0):
    """pool[j] (a trade pool row, cheapest first), or under a cap the dearest row up to it that
    fits with ep EP on top. ponytail: none fits (a lot of the club's own +0 cards, worth 0): the
    cheapest card still comes."""
    if cap is None:
        return pool[j]
    j = min(j, bisect.bisect_right(pool, (min(cap) - ep, math.inf)) - 1)
    while j > 0 and market_value(pool[j][1], pool[j][3]) + ep > cap[1]:
        j -= 1
    return pool[max(0, j)]


def trade3_props(give, scout, rng):
    """playertrade3_normal[n] cards worth total x the scout's range (capped at the reward max and
    trade_cap; the last of them adds an EP top-up) + PC warnet and VIP extras."""
    lo, hi = scout[3]
    if quest_met(scout[4], give):
        lo, hi = lo + QUEST_BONUS, hi + QUEST_BONUS
    total = sum(card_price(p["spid"], grade_of(p)) for p in give)
    pool, normal, cap = trade3_pool(), TRADE3_STATIC["playertrade3_normal"][str(len(give))], trade_cap(give)
    props = []
    for i, boost in enumerate([None] * normal + ["igr", "vip"]):
        target = min(TRADE3_STATIC["playertrade3_limit"]["max"], total * rng.uniform(lo, hi))
        k = bisect.bisect_left(pool, (target,))
        j = rng.randrange(max(0, k - 10), min(len(pool), k + 10))  # one of the 20 cards nearest in value
        ep = sig3(max(1000, total * rng.uniform(0.05, 0.15))) if i == normal - 1 and normal > 1 else 0
        price, s, t, gr = trade_fit(pool, j, cap, ep)
        if cap:  # the top-up shrinks to what the cap leaves
            ep = max(0, min(ep, cap[0] - price, cap[1] - market_value(s, gr)))
        offer = {"spid": s, "grade": gr, "teamid": t, "price": price}
        if ep:
            offer["ep"] = ep
        if boost:
            offer["boost"] = boost
        props.append(offer)
    return props


def ep_trade3_proposal(query, body):
    """POST /trade3/proposal {id: scout key, slotnum, playerids: [{id, spid, grade, price}]}
    -> {result, props} (tab.onResponseRecycle opens the popup; it posts /trade3/contract)."""
    req = json.loads(body or b"{}")
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]; coach = my_coach(st)
    scout = next((s for s in SCOUTS if s[0] == req.get("id")), None)
    sent = {str(p.get("id")): p for p in req.get("playerids") or []}
    give = [p for p in team["players"] if iid(p) in sent]
    if (scout is None or not 2 <= len(give) <= 10 or len(give) != len(sent)
            or any(in_squad(team, p) or not p.get("team2") for p in give)  # Tim Cadangan only
            or any(card_bound(p) for p in give) or not rental_keeps(team, len(give))):  # Skuad Pinjaman
        return _json({"result": False, "reason": "invalid playerid"})
    if any(int(sent[iid(p)].get("price") or 0) != card_price(p["spid"], grade_of(p)) for p in give):
        return _json({"result": False, "reason": "TRADE3_NOTICE_PLAYERPRICE03"})  # client shows a recheck notice
    used = coach.setdefault("scout_used", {})
    if used.get(scout[0], 0) + scout[2] > time.time():
        return _json({"result": False, "reason": "TRADE2_ERROR_TOO_MANY_TRY"})  # still cooling down
    if sum(card_price(p["spid"], grade_of(p)) for p in give) >= TRADE3_STATIC["playertrade3_limit"]["max_trade"]:
        return _json({"result": False, "reason": "invalid playerid"})  # the tab blocks this first
    props = trade3_props(give, scout, random.Random())
    if scout[2]:
        used[scout[0]] = time.time()  # a negotiation uses the scout, picked or not
    st["trade"] = {"players": [iid(p) for p in give], "props": props}
    _save(st)
    return _json({"result": True, "props": props, "resources": coach_me_resources(st, slot)})


# --------------------------------------------------------------------------- #
# Tim > Manajemen pemain > Tukar v2 (features.teammanagement.playermanagement.trade2; same
# TeamManagementPlayerRecycleTabPage and popup; user: "Ya, buat trade2"). The tab rates the
# chosen reserves by TP = sum(card price, x bonusplayergroup.bonus for a special card of at
# least that grade) x playertrade2_bonus[n] x IGR x VIP, then shows from GET /static/db/TRADE
# the level (tp: minimum TP -> possible offer grades, highest level = 15) and the number of
# offers, and from GET /players/trade2/info what another manager got "yesterday" at that TP
# (TRADE2_ESTIMATE "{0} merekrut {1} kemarin."). Special cards (/static/cache/
# TRADE_SPECIALPLAYERS, {spid: 1}) are the legend seasons' cards. Offers are cards worth about
# the TP, graded up to the level's maximum. No daily limit (usage maxcount 0) and no value cap,
# but when EP is scarce no offer is worth more than the given cards (trade_cap).
# The original numbers were server data; these are ours.
# --------------------------------------------------------------------------- #
TRADE2_LEVELS = (0, 10 ** 6, 3 * 10 ** 6, 10 ** 7, 3 * 10 ** 7, 10 ** 8, 3 * 10 ** 8, 10 ** 9, 2 * 10 ** 9,
                 4 * 10 ** 9, 8 * 10 ** 9, 15 * 10 ** 9, 30 * 10 ** 9, 60 * 10 ** 9, 120 * 10 ** 9)  # levels 1..15
TRADE2_TABLE = {
    "bonusplayergroup": {"bonus": 1.5, "grade": 1},
    "playertrade2_bonus": {**{str(n): round(1 + 0.02 * (n - 2), 2) for n in range(2, 11)}, "IGR": 1.05, "VIP": 1.05},
    "legendgroup": list(LEGEND_SEASONS),
    "playertrade2_normal": {str(n): 1 + (n >= 4) + (n >= 7) for n in range(2, 11)},  # + PC warnet and VIP offers
    "tp": {str(tp): {"value": list(range(1, 2 + round(9 * i / 14)))} for i, tp in enumerate(TRADE2_LEVELS)},
    "trade2_limit": {"max": NO_LIMIT, "max_trade": NO_LIMIT},
    "trade_effect_price": [10 ** 10, 10 ** 9, 10 ** 8],  # popup premium effect tiers
}
TRADE2_MANAGERS = ("Budi", "Andi", "Rizky", "Dimas", "Fajar", "Yoga", "Agus", "Hendra", "Bayu", "Eko")


@functools.lru_cache(maxsize=None)
def trade2_special():
    return {str(s): 1 for rows in trade_pool().values() for s, _ in rows if s // 1000000 in LEGEND_SEASONS}


def trade2_tp(give):
    w, b = TRADE2_TABLE["bonusplayergroup"], TRADE2_TABLE["playertrade2_bonus"]
    tp = sum(card_price(p["spid"], grade_of(p)) * (w["bonus"] if str(p["spid"]) in trade2_special()
                                                    and grade_of(p) >= w["grade"] else 1) for p in give)
    return tp * b.get(str(len(give)), 1) * b["IGR"] * b["VIP"]  # always a PC warnet + VIP coach here


def trade2_max_grade(tp):
    level = TRADE2_LEVELS[max(0, bisect.bisect_right(TRADE2_LEVELS, tp) - 1)]
    return TRADE2_TABLE["tp"][str(level)]["value"][-1]


@functools.lru_cache(maxsize=None)
def trade2_pool(max_grade):
    return [r for r in trade3_pool() if r[3] <= max_grade]


def trade2_pick(target, max_grade, rng, cap=None):
    """(price, spid, teamid, grade): a card of at most that grade worth within 25% of the
    target, else the nearest one (low values come in sparse steps, so "the 20 nearest in the
    list" could be worth twice the target); within cap (trade_fit)."""
    pool = trade2_pool(max_grade)
    lo, hi = bisect.bisect_left(pool, (target / 1.25,)), bisect.bisect_right(pool, (target * 1.25, math.inf))
    k = bisect.bisect_left(pool, (target,))
    j = rng.randrange(lo, hi) if lo < hi else rng.randrange(max(0, k - 1), min(len(pool), k + 1))
    return trade_fit(pool, j, cap)


def trade2_props(give, rng):
    tp, cap = trade2_tp(give), trade_cap(give)
    props = []
    for boost in [None] * TRADE2_TABLE["playertrade2_normal"][str(len(give))] + ["igr", "vip"]:
        price, s, t, g = trade2_pick(tp * rng.uniform(0.85, 1.15), trade2_max_grade(tp), rng, cap)
        props.append({"spid": s, "grade": g, "teamid": t, "price": price, **({"boost": boost} if boost else {})})
    return props


def ep_trade2_info(query, body):
    """GET /players/trade2/info {minimum TP: a card a manager got at that level "yesterday"}
    (the same for the whole day; expandme lets the client fill its staticdata)."""
    rng = random.Random(time.strftime("%Y%m%d"))
    out = {}
    for tp in TRADE2_LEVELS[1:]:
        price, s, _, g = trade2_pick(tp * 1.1, trade2_max_grade(tp), rng)
        out[str(tp)] = {"spid": s, "grade": g, "expandme": "player", "price": price, "coach": rng.choice(TRADE2_MANAGERS),
                        "__badges": card_badges(s)}
    return _json(out)


def ep_player_move(pid, where, query, body):
    """POST /player/<_id>/move/firstteam|secondteam (Tim > Manajemen pemain > Skuad): Tim inti <->
    Tim Cadangan. Players in the 18 of the squad stay in Tim inti."""
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    p = next((x for x in team["players"] if iid(x) == pid), None)
    if p is None or (where == "secondteam" and in_squad(team, p)):
        return _json({"result": False, "reason": "TRANSFERMARKET_SELL_ERROR_FIRSTTEAM"})
    if where == "firstteam" and p.get("team2") and first_team_count(team) >= FIRST_TEAM_MAX:
        return _json({"result": False, "reason": "FIRSTTEAM_REGISTRATION_FAIL_POPUP_TITLE"})  # Tim inti full
    if where == "secondteam":
        p["team2"] = True
    else:
        p.pop("team2", None)
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})

def ep_player_release(pid, query, body):
    """DELETE /player/<_id> (Skuad > Lepas, PlayerPoolItemListRenderer.onOkDeletePlayer; issue #44: the
    player stayed): the card is gone for good, no EP back. The client says "{0} telah dilepas" on any
    result true; the list drops the card through the reply's resources. Adopted upstream's handler:
    a card in the 18-man squad, a club down to 18 players, or a rental card stays
    (COMMON_PLAYER_INFO_REMOVE_NOTALLOWED). Our in_squad check covers starters AND subs; the client
    moves a card to Tim Cadangan before releasing, so a squad player can never be deleted here.
    method accepts a real DELETE or POST+_method (upstream), so both client forms work."""
    try:
        method = (json.loads(body or b"{}").get("_method") or REQUEST["method"]).upper()
    except (ValueError, AttributeError):
        method = REQUEST["method"]
    if method != "DELETE":  # what the path got before
        return (ep_empty if method == "GET" else ep_telemetry)(query, body)
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    p = next((x for x in team["players"] if iid(x) == pid), None)
    if p is None:
        return _json({"result": False, "reason": "NO_SUCH_PLAYER"})
    if (in_squad(team, p) or len(team["players"]) <= 18
            or p.get("contracttype") == "rental" or not rental_keeps(team)):  # Skuad Pinjaman
        return _json({"result": False, "reason": "COMMON_PLAYER_INFO_REMOVE_NOTALLOWED"})
    remove_player(team, p)
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)})


# --------------------------------------------------------------------------- #
# Kontrak pemain (Tim > Manajemen pemain > Kontrak pemain, FO3's craft; issue #44: the tab was empty).
# TeamManagementPlayerCraftTabPage lists GET /mixin/recipes {recipeid: recipe}, category "player"
# only: {recipeid, category, materials [MATERIAL_PLAYER 0: {itemid, count} (the player's pieces),
# MATERIAL_CONTRACT 1: {itemid, count}], result.normal {id: spid, grade, price}, money.ep (the fee)};
# what I have comes from my items (CoachProxy.items, by itemid). "Kontrak" posts /mixin/<recipeid>
# {materials: [{type "item", id: stack _id, count}]} and on {result: true, results: [{spid, grade}]}
# shows the signed card (TeamManagementPlayerCraftPopupScreen). The super material (features
# ...craft.material, materials[0].replace) is off. A piece is an item of type ITEM_PLAYER_CRAFT with
# staticdata spid / enhance: Item saya leaves those out (CoachProxy.getShowItemInInventory).
# Recipes (gamedata/craft.json, the admin page's Shop tab; issue #44: "Can we change the player list in
# craft system?"): its players [spid] (one card a player, the first), or none = the `count` best Legend
# players (TC_LEGENDS seasons, one card each, on the Market); each at +`grade` for `pieces` of his pieces,
# one contract and `fee` of the card's price. Pieces come from the "Kotak player piece" item (CRAFT_BOX:
# 1-3 pieces of a random recipe; Shop, match reward cards, daily rewards, the Bag...), the contract from
# the Shop. A player taken off the list keeps his pieces (they count again if he comes back).
# --------------------------------------------------------------------------- #
CRAFT_CONTRACT, CRAFT_BOX = 970_000_000, 970_000_001  # icons: a signed sheet, a crate of balls
CRAFT_PIECE = 971_000_000  # + player id: that player's pieces
CRAFT_FILE = os.path.join(HERE, "gamedata", "craft.json")
CRAFT_DEFAULT = {"players": [], "count": 30, "pieces": 10, "fee": 0.05, "grade": 1}
CRAFT_BOX_EP = 5_000_000  # a paid Shop's box price at player prices x1


def is_piece(itemid):
    return CRAFT_PIECE < int(itemid) < CRAFT_PIECE + 1_000_000


def craft_cfg():
    """CRAFT_DEFAULT with gamedata/craft.json's settings (read at every use: a change counts from the
    next request, the client's list from the next login)."""
    try:
        with open(CRAFT_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    return {**CRAFT_DEFAULT, **{k: v for k, v in (cfg if isinstance(cfg, dict) else {}).items() if k in CRAFT_DEFAULT}}


def craft_cards():
    """[(spid, player id, short name)] of the recipes, in the list's order (the default list: best first)."""
    cfg = craft_cfg()
    return _craft_cards(tuple(int(s) for s in cfg["players"]), int(cfg["count"]))


@functools.lru_cache(maxsize=8)
def _craft_cards(players, count):
    with closing(_db()) as c:
        # The short name is only shown inside piece_def(); use the server language's table so a
        # Chinese deployment shows 罗纳尔多 rather than Ronaldo (namesind as a fallback).
        if name_table() == "nameschi":
            short = "COALESCE(nzh.short, nid.short)"
            names = "JOIN namesind nid ON nid.playerid = p.playerid LEFT JOIN nameschi nzh ON nzh.playerid = p.playerid"
        else:
            short, names = "nid.short", "JOIN namesind nid ON nid.playerid = p.playerid"
        if players:
            q = f"SELECT p.spid, p.playerid, {short} FROM players p {names} WHERE p.spid = ?"
            rows = [r for r in (c.execute(q, (s,)).fetchone() for s in players) if r]
        else:
            rows = c.execute(f"""SELECT p.spid, p.playerid, {short} FROM players p {names}
                                 WHERE p.spid / 1000000 IN ({_in(TC_LEGENDS)}) ORDER BY {POSOVR} DESC, p.spid""").fetchall()
    market, seen, out = market_spids(), set(), []
    for spid, pid, name in rows:
        if (players or spid in market) and pid not in seen:
            seen.add(pid)
            out.append((spid, pid, name))
    return out if players else out[:count]


def craft_recipes():
    """GET /mixin/recipes: {recipeid (the player id): recipe}."""
    cfg, out = craft_cfg(), {}
    for spid, pid, _ in craft_cards():
        price = card_price(spid, cfg["grade"])
        out[str(pid)] = {"recipeid": pid, "category": "player",
                         "materials": [{"itemid": CRAFT_PIECE + pid, "count": cfg["pieces"]}, {"itemid": CRAFT_CONTRACT, "count": 1}],
                         "result": {"normal": {"id": spid, "grade": cfg["grade"], "price": price}},
                         "money": {"ep": sig3(price * cfg["fee"])}}
    return out


def piece_def(itemid):
    """A piece's staticdata: the card of its recipe (else the player's best card), which a reward card
    draws with a puzzle (RewardCardFront.setPuzzleData: spid, enhance)."""
    pid = int(itemid) - CRAFT_PIECE
    spid, name = next(((s, n) for s, p, n in craft_cards() if p == pid), (None, None))
    if spid is None:
        with closing(_db()) as c:
            r = c.execute(f"SELECT p.spid FROM players p WHERE p.playerid = ? AND p.spid >= 1000000 ORDER BY {POSOVR} DESC",
                          (pid,)).fetchone()
        spid = r[0] if r else pid
        name = card_name(spid)
    cfg = craft_cfg()
    return {"itemid": int(itemid), "productid": int(itemid),
            "name": trf("CRAFT.piece.name", "Player piece {name}", name=name), "category": "USE",
            "type": "ITEM_PLAYER_CRAFT", "unit": "COUNT", "itemicon": ITEMS[CRAFT_BOX][1], "stackable": True,
            "spid": spid, "enhance": cfg["grade"],
            "description": trf("CRAFT.piece.description",
                               "Kumpulkan {pieces} untuk mengontrak {name} (Tim > Manajemen pemain > Kontrak pemain).",
                               pieces=cfg["pieces"], name=name)}


def ep_mixin(rid, query, body):
    """POST /mixin/<recipeid>: sign the recipe's card for my pieces of him, a contract and the fee (the
    stacks counted are mine, whichever ids the request names) -> {result, results [{spid, grade}]} and
    /coach/me (items, EP, players) for the list's counts."""
    st = _state(); slot = _default_slot(st); coach = my_coach(st); team = st["teams"][str(slot)]
    r = craft_recipes().get(str(rid))
    if r is None:
        return _json({"result": False, "reason": "CRAFTSYSTEM_ERROR_03"})
    need = {m["itemid"]: m["count"] for m in r["materials"]}
    have = {i["itemid"]: i for i in coach.get("items", []) if i["itemid"] in need}
    if len(team["players"]) >= MAX_PLAYERS:
        return _json({"result": False, "reason": "CRAFTSYSTEM_ERROR_01"})
    if any(have.get(i, {}).get("remains", 0) < n for i, n in need.items()):
        return _json({"result": False, "reason": "CRAFTSYSTEM_ERROR_02"})
    if coach.get("ep", START_EP) < r["money"]["ep"]:
        return _json({"result": False, "reason": "CRAFTSYSTEM_ERROR_05"})
    for i, n in need.items():
        have[i]["remains"] -= n
        if not have[i]["remains"]:
            coach["items"].remove(have[i])
    add_ep(st, -r["money"]["ep"])
    card = r["result"]["normal"]
    add_player(team, card["id"], card["grade"])
    _save(st)
    return _json({"result": True, "results": [{"spid": card["id"], "grade": card["grade"]}],
                  "resources": coach_me_resources(st, slot)})


def ep_trade3_info(query, body):
    """POST /trade3/info {}: the client only reads the pushed resources (scouters)."""
    st = _state()
    return _json({"result": True, "resources": coach_me_resources(st, _default_slot(st))})


#region 更衣室旧实现（留档，已停用）
# 相关功能已转由 modules/locker_room.py 实现（asset 值修正 + 球鞋收敛到原版 419 个 code，
# 详见 docs/更衣室.md）。下面这段仅作历史留档，不在运行时执行；上方 import 的新函数生效。
if False:
    # --------------------------------------------------------------------------- #
    # Locker room (Tim > Locker room, issue #13) dresses a Tim inti player and changes shirt numbers.
    # ItemController fills its panels from GET /static/db/LOCKERROOMITEM {lockerroomid: item}: Atas
    # takes type TOP, Bawah PANTS, Boots SHOES, each only with visible true; LockerRoomController
    # localizes itemname and splits color at ","; each stepper is sorted by order. With no table every
    # stepper was empty and the boots panel threw (ItemPanelShoes.onStepperBrandChanged). Steppers:
    #   TOP: TATTOO (tattocode), UNIFORMKIND (jerseystylecode; option FIT sets jerseyfit),
    #        UNIFORMARM (jerseysleevlengthcode; option WINTERGEAR), WRIST, GLOVE
    #   PANTS: SOCKS (socklengthcode), KNEE
    #   SHOES: shoecode; option = brand, the brand stepper's LOCKERROOM_SHOES_BRAND_<option>
    # WRIST, KNEE and GLOVE option PLAYERGLOVE are accessory meshes (0 = none): id [asset],
    # [asset + 1] or both for left, right or both, colour = the LOCKERROOM_COLOR_<c> picked from
    # `color`, minus 1. GLOVE option GKGLOVE (keepers only): mesh [asset, asset + 1], texture color[0].
    # Only the client's own meshes are used (its default look: wrist 67, glove 6, knee 1, keeper
    # glove 18 with the LOCKERROOM_GLOVEGK_<gkglovetypecode> textures); the ids of the other wrist,
    # glove and knee kinds are not in the client.
    # A look is saved as the card's lr {lockerroomid: {id, pos?, clr?}} (PUT /lockerroom/<_id>/itemset
    # on player or panel change and on exit), which getPlayerAssetsFromLockerRoomItems turns into the
    # 3D player in matches, only while the coach holds a running ticket: the first item with itemid
    # 801 (LockerRoomController._lockerRoomItemID), createat set and expireat (ms) in the future. The
    # shirt number needs the ticket too (LOCKERROOM_TICKET_BACKNUMBER_OVER).
    # --------------------------------------------------------------------------- #
    LR_TICKET = 801  # the client's own icon externalAssets/shop/801.png (a shirt and boots)
    # The Item saya tile prints staticdata.name verbatim -- no client language key is involved (the
    # locker room's own labels are LOCKERROOM_TICKET_*, this one is server data) -- so it follows the
    # server language: tr() reads LOCKERROOM.ticket.name from responses/localization.json and keeps
    # the Indonesian literal for the packs that have no entry. Chinese uses the client's own wording
    # for the ticket (LOCKERROOM_TICKET_DISC / LOCKERROOM_BACKNUMBER_USE_TICKET_TOP: 更衣室使用券).
    LR_TICKET_ITEM = {"_id": "lockerroomticket", "id": "lockerroomticket", "itemid": LR_TICKET, "remains": 1, "count": 1,
                      "expireable": True, "expired": False, "createat": 1483228800000, "expireat": VIP_UNTIL,
                      "staticdata": {"itemid": LR_TICKET, "productid": LR_TICKET,
                                     "name": tr("LOCKERROOM.ticket.name", "Tiket locker room"),
                                     "category": "LOCKERROOM", "type": "LOCKERROOM", "unit": "COUNT",
                                     "itemicon": LR_TICKET}}
    LR_COLORS = ",".join(map(str, range(1, 11)))  # LOCKERROOM_COLOR_1..10
    LR_GK_GLOVES = (*range(1, 12), *range(91, 119))  # LOCKERROOM_GLOVEGK_<gkglovetypecode>
    LR_SHOES = {  # LOCKERROOM_SHOES_<shoecode> by brand (LOCKERROOM_SHOES_BRAND_<brand>; the rest ETC)
        "ADIDAS": ('12 21-36 71-72 74-78 80-81 83-84 87 89 91-93 126-150 198-205 207-211 14085-14086 '
                   '14088 14090 14126-14129 14131-14158 14216 14500-14503 15021-15023 15026 15029 '
                   '15031-15032 15034-15035 15129-15160 15205-15213 15215-15227 16131 16147-16148 '
                   '17130-17142 17144-17158 18019-18025 18027-18034 18038-18044 18099 18108-18109 '
                   '18115 18123 18143 18209-18227'),
        "NIKE": ('38-45 117 161 224 226 228-232 14101 14168-14181 15045-15047 15049-15062 15168-15181 '
                 '15230-15237 17173-17174 17176 17178-17180 17183 17185 18045-18048 18050-18058 18063 '
                 '18080 18181 18235-18243 18253 18343'),
        "PUMA": ('47-51 109 170-178 14107 14185-14187 15063 15065 15184-15187 15238-15244 17189-17195 '
                 '18065 18067-18069 18232-18234'),
        "MIZUNO": ('60-63 95-96 154-160 220 14162 14164 14167 15039-15042 15162 15164 15167 '
                   '15203-15204 15255 17167-17170 18093-18094 18096-18097 18244-18245'),
        "UMBRO": ('52-57 70 182-183 185-186 188 212-217 14188-14193 15067-15070 15072-15073 '
                  '15188-15193 15245-15251 17196-17204 18071-18073 18077-18079 18250-18252'),
        "UNDER ARMOUR": ('58-59 189-194 14194-14196 15075-15076 15078-15079 15081 15194-15196 '
                         '15252-15254 17205-17208 18083-18086'),
        "NEW BALANCE": ('15043-15044 17171-17172 18087-18090 18246-18249'),
        "ASICS": ('17159-17161 18105-18106'),
        "HUMMEL": ('15228-15229 18037'),
        "JOMA": ('17163-17166 18036 18111-18112 18128'),
        "LOTTO": ('37 73 152 14161 15161 17162 18018'),
        "PIRMA": ('17186-17188 18016-18017'),
        "ETC": ('0 15-20 46 64-69 153 196-197 218-219 14182-14183 14197-14202 15015-15020 15182-15183 '
                '15197-15202'),
    }


    def _spans(text):
        """'1-3 7' -> 1, 2, 3, 7."""
        for s in text.split():
            a, _, b = s.partition("-")
            yield from range(int(a), int(b or a) + 1)


    def _lr_item(kind, category, name, asset, order, **extra):
        return {"type": kind, "visible": True, "category": category, "itemname": "LOCKERROOM_" + name,
                "asset": asset, "order": order, **extra}


    @functools.lru_cache(maxsize=None)
    def lockerroom_items():
        """GET /static/db/LOCKERROOMITEM. Ids stay fixed (saved looks refer to them): the rows below
        1-17, keeper gloves 1000 + texture, boots 100000 + shoecode."""
        rows = (("TOP", "TATTOO", "TOP_TATTOOSHOW", 0, {}), ("TOP", "TATTOO", "TOP_TATTOOHIDDEN", -1, {}),
                ("TOP", "UNIFORMKIND", "TOP_OUTSTYLE", 0, {}), ("TOP", "UNIFORMKIND", "TOP_INSTYLE", 1, {}),
                ("TOP", "UNIFORMKIND", "TOP_TECHSTYLE", 1, {"option": "FIT"}),
                ("TOP", "UNIFORMARM", "TOP_UNISHORT", 0, {}), ("TOP", "UNIFORMARM", "TOP_UNILONG", 1, {}),
                ("TOP", "UNIFORMARM", "TOP_UNIWINTERGEAR", 1, {"option": "WINTERGEAR"}),
                ("TOP", "WRIST", "TOP_WRISTHIDDEN", 0, {}), ("TOP", "WRIST", "TOP_WRISTSHORT", 67, {"color": LR_COLORS}),
                ("TOP", "GLOVE", "TOP_GLOVEHIDDEN", 0, {"option": "PLAYERGLOVE"}),
                ("TOP", "GLOVE", "TOP_GLOVEFIELD", 6, {"option": "PLAYERGLOVE", "color": LR_COLORS}),
                ("PANTS", "SOCKS", "PANTS_SOCKSNORMAL", 0, {}), ("PANTS", "SOCKS", "PANTS_SOCKSSHORT", 1, {}),
                ("PANTS", "SOCKS", "PANTS_SOCKSLONG", 2, {}),
                ("PANTS", "KNEE", "PANTS_KNEEHIDDEN", 0, {}), ("PANTS", "KNEE", "PANTS_KNEEPAD", 1, {"color": LR_COLORS}))
        items = {str(i): _lr_item(*row[:4], i, **row[4]) for i, row in enumerate(rows, 1)}
        for i, n in enumerate(LR_GK_GLOVES):
            items[str(1000 + n)] = _lr_item("TOP", "GLOVE", f"GLOVEGK_{n}", 18, i, option="GKGLOVE", color=str(n))
        for b, (brand, codes) in enumerate(LR_SHOES.items()):
            for k, code in enumerate(_spans(codes)):
                items[str(100_000 + code)] = _lr_item("SHOES", "SHOES", f"SHOES_{code}", code, b * 1000 + k, option=brand)
        return items


    def _my_card(pid):
        st = _state(); slot = _default_slot(st)
        return st, slot, next((p for p in st["teams"][str(slot)]["players"] if iid(p) == pid), None)


    def ep_lockerroom_itemset(pid, query, body):
        """PUT /lockerroom/<_id>/itemset {itemset: {lockerroomid: {id, pos?, clr?}}} ({} = Reset): the
        card's look. The reply's /coach/me gives the client the new lr, which it reads back when the
        player is picked again."""
        st, slot, p = _my_card(pid)
        if p is None:
            return _json({"result": False})
        items = lockerroom_items()
        itemset = json.loads(body or b"{}").get("itemset") or {}
        lr = {k: v for k, v in itemset.items() if k in items and isinstance(v, dict)}
        if lr:
            p["lr"] = lr
        else:
            p.pop("lr", None)
        _save(st)
        return _json({"result": True, "resources": coach_me_resources(st, slot)})


    def ep_lockerroom_jersey(pid, query, body):
        """PUT /lockerroom/<_id>/jersey {desired, giverplayerid}: shirt number 1-99; the player who
        wears it gets this player's old number."""
        st, slot, p = _my_card(pid)
        n = int(json.loads(body or b"{}").get("desired") or 0)
        if p is None or not 1 <= n <= 99:
            return _json({"result": False})
        giver = next((x for x in st["teams"][str(slot)]["players"] if x is not p and x.get("jersey") == n), None)
        if giver is not None:
            giver["jersey"] = p.get("jersey", 0)
        p["jersey"] = n
        _save(st)
        return _json({"result": True, "resources": coach_me_resources(st, slot)})


#endregion

# --------------------------------------------------------------------------- #
# Shop > Pemain sells player packs for EP; Item saya > Pemain opens them one card at a time
# (TeamManagementPlayerCardScreen: POST /item/<_id>/use -> {player}). Icons are the real FO3 ID
# shop images in the client's CDN cache (externalAssets/shop/<itemid>.png). A pack draws a
# Market card from its pool, cheaper cards more likely (weight price^-0.75: ~0.5% for a card
# worth 10x the pool median); its price is the expected card value at fifaaddict prices.
# --------------------------------------------------------------------------- #
POSITIONS = {"GK": (0, 0), "DF": (1, 8), "MF": (9, 19), "FW": (20, 27)}  # preferredposition1
PACKS = {  # itemid (= shop icon): (name, pool)
    28001: ("Premier League 65+", {"league": 13, "ovr": 65}),
    28002: ("Bundesliga 65+", {"league": 19, "ovr": 65}),
    28003: ("LaLiga 65+", {"league": 53, "ovr": 65}),
    28004: ("Serie A 65+", {"league": 31, "ovr": 65}),
    28005: ("Ligue 1 65+", {"league": 16, "ovr": 65}),
    28006: ("FW 60+", {"pos": "FW", "ovr": 60}),
    28007: ("MF 60+", {"pos": "MF", "ovr": 60}),
    28008: ("DF 60+", {"pos": "DF", "ovr": 60}),
    28009: ("GK 60+", {"pos": "GK", "ovr": 60}),
    8223600: ("FW 65+", {"pos": "FW", "ovr": 65}),
    8223601: ("MF 65+", {"pos": "MF", "ovr": 65}),
    8223602: ("DF 65+", {"pos": "DF", "ovr": 65}),
    8223603: ("GK 65+", {"pos": "GK", "ovr": 65}),
    8223508: ("FW NEW 70+ 2017", {"pos": "FW", "ovr": 70, "season": 88}),
    8223509: ("MF NEW 70+ 2017", {"pos": "MF", "ovr": 70, "season": 88}),
    8223510: ("DF NEW 70+ 2017", {"pos": "DF", "ovr": 70, "season": 88}),
    82214068: ("World Best 300 2017", {"top": 300, "season": 88}),
    82214180: ("World Best 50 2017", {"top": 50, "season": 88}),
    # This Season = the current season: 26 LIVE once tools/fo4_season.py installed it, else
    # 2017 (spid season 88 = the client's DEFAULT_SEASON_ID, badge '17)
    45011: ("This Season Top 10", {"top": 10, "season": gen_teams.CURRENT_SEASON}),
    45012: ("This Season Top 20", {"top": 20, "season": gen_teams.CURRENT_SEASON}),
    45013: ("This Season Top 30", {"top": 30, "season": gen_teams.CURRENT_SEASON}),  # (Top 50 = World Best 50 2017)
    45097: ("This Season Top 30 +8", {"top": 30, "season": gen_teams.CURRENT_SEASON, "grade": 8}),
    # older seasons; fifaaddict season codes: 2006..2011 = 6..11, 2014 = 14, 2015 = 15
    45004: ("06-11 Player Top 10", {"top": 10, "seasons": (6, 7, 8, 9, 10, 11)}),
    45006: ("06-11 Player Top 30", {"top": 30, "seasons": (6, 7, 8, 9, 10, 11)}),
    45007: ("06-11 Player Top 50", {"top": 50, "seasons": (6, 7, 8, 9, 10, 11)}),
    82214356: ("All '07", {"season": 7}),
    739: ("'08 Top 3", {"top": 3, "season": 8}),
    15031: ("'14 Top 30 +5", {"top": 30, "season": 14, "grade": 5}),
    16001: ("'15 Top 30 +5", {"top": 30, "season": 15, "grade": 5}),
    # special seasons: wc2010 = 47, ucl2010 = 69, wc2014 = 77, tots2014 = 53, 16ec = 35, lp = 23,
    # wb (World Best) = 91, wl (World Legend) = 93
    7622: ("World Cup '10 Top 30", {"top": 30, "season": 47}),
    7618: ("Europe '10 Top 30 +3", {"top": 30, "season": 69, "grade": 3}),
    880047: ("World Cup '14 Top 50", {"top": 50, "season": 77}),
    45020: ("Special Season '14 Top 30", {"top": 30, "season": 77}),
    45063: ("Special Season '14 Top 50 +5", {"top": 50, "season": 77, "grade": 5}),
    45026: ("Team of the Season '14 Top 20", {"top": 20, "season": 53}),
    45027: ("Team of the Season '14 Top 30", {"top": 30, "season": 53}),
    45028: ("Team of the Season '14 Top 50", {"top": 50, "season": 53}),
    45130: ("Team of the Season '14 All", {"season": 53}),
    8157: ("EC Top 10", {"top": 10, "season": 35}),
    82232124: ("EC Top 30 +3", {"top": 30, "season": 35, "grade": 3}),
    8135: ("Best EC 30 +5", {"top": 30, "season": 35, "grade": 5}),
    8329: ("LP Top 50 +3", {"top": 50, "season": 23, "grade": 3}),
    8334: ("World Best 5", {"top": 5, "season": 91}),
    8336: ("World Best 1", {"top": 1, "season": 91}),
    82231307: ("World Best +5", {"season": 91, "grade": 5}),
    8194: ("World Legend Top 30", {"top": 30, "season": 93}),
    8335: ("World Legend Top 3", {"top": 3, "season": 93}),
    # every season
    82214007: ("Top 300", {"top": 300}),
    8223562: ("Best 30", {"top": 30}),
    # user: "pack baru khusus all session grade 1-8", then "all session pack  top 50 ganti menjadi top 200",
    # then "all session top 200 pack ganti ke all session top 300" and "(OVR 81– sampai tertinggi)":
    # every Market card rated 81 and up (353 cards; a top-300 cut kept only 43 of the 96 81s)
    7675: ("All Season Top 300 +8", {"ovr": 81 + GRADE_BOOST[1], "grade": 8, "all": True}),
}
# "All <season>" like All '07 for every season fifaaddict lists (user: "yang keluar cuma 07,
# saya mau semua session"): (fifaaddict label, card season codes, closest shop icon). Codes
# checked against fifaaddict's own listings (e.g. tco92 = 49, mufclegend = 55, cel = 31 + 33).
# FA_SEASONS = (
#     ("06", (6,), 45004), ("06U", (63,), 7618), ("06WC", (65,), 7622), ("08", (8,), 739), ("08E", (67,), 8157),
#     ("09", (9,), 45006), ("10", (10,), 45007), ("10U", (69,), 7618), ("10WC", (47,), 7622), ("11", (11,), 45004),
#     ("14", (14,), 15031), ("14WC", (77,), 880047), ("14T", (53,), 45026), ("15", (15,), 16001), ("16", (16,), 16001),
#     ("17", (88,), 45011), ("16EC", (35,), 8157), ("16TH", (45,), 8545), ("WB", (91,), 8334), ("WL", (93,), 8194),
#     ("UB", (28,), 8336), ("UL", (30,), 8335), ("EL", (27,), 8194), ("LP", (23,), 8329), ("CP", (22,), 8549),
#     ("CC", (24,), 8547), ("17TH", (44,), 8545), ("TCO92", (49,), 8546), ("MUA", (55,), 8547), ("ML", (71,), 8549),
#     ("TL", (51,), 8549), ("VL", (61,), 8549), ("CL", (89,), 8549), ("KL02", (95,), 8546), ("CEL", (31, 33), 8335),
#     ("U23", (29,), 8545), ("KXI", (97,), 8546), ("MUL", (48,), 8547), ("VS", (73,), 2000006),
#     # FIFA Online 4's 26 LIVE / 25 LIVE and the 2018 World Cup's best 300 squad players (tools/fo4_season.py;
#     # empty until it is installed)
#     ("26 LIVE", (300,), 45011), ("25 LIVE", (325,), 45013), ("WC18", (78,), 880047),
# )
# TODO：国服赛季卡包
FA_SEASONS = (
    ("06", (6,), 45004), ("06U", (63,), 7618), ("06WC", (65,), 7622), ("08", (8,), 739), ("08E", (67,), 8157),
    ("09", (9,), 45006), ("10", (10,), 45007), ("10U", (69,), 7618), ("10WC", (47,), 7622), ("11", (11,), 45004),
    ("14", (14,), 15031), ("14WC", (77,), 880047), ("14T", (53,), 45026), ("15", (15,), 16001), ("16", (16,), 16001),
    ("17", (88,), 45011), ("16EC", (35,), 8157), ("16TH", (45,), 8545), ("WB", (91,), 8334), ("WL", (93,), 8194),
    ("UB", (28,), 8336), ("UL", (30,), 8335), ("LP", (23,), 8329), ("CP", (22,), 8549),
    ("CC", (24,), 8547), ("TCO92", (49,), 8546), ("CL", (39,), 8549), ("CEL", (31, 33), 8335),
    ("TB", (74,), 82214188), ("TT", (75,), 82214188), ("TC", (60,), 82214188),
    ("19U", (78,), 82214188), ("LH", (58,), 82214188), ("US", (52,), 82214188),
    ("BOE", (25,), 82214188), ("MOG", (50,), 82214188), ("VTR", (18,), 82214188),
    ("GR", (13,), 82214188), ("MC", (5,), 82214188), ("21TOTY", (4,), 82214188),
    ("21TOTYN", (3,), 82214188), ("HOT", (66,), 82214188), ("NHD", (40,), 82214188), ("COC", (34,), 82214188), ("ICONS", (70,), 82214188)
)

# the admin page's own seasons (issue #38: gamedata/seasons.json, tools/fo4_season.py install adds
# their badges): a Top 200 pack and a season color each, from the next start
CUSTOM_SEASONS = os.path.join(HERE, "gamedata", "seasons.json")
CUSTOM_SEASON_CODES = ()
try:
    with open(CUSTOM_SEASONS, encoding="utf-8") as _f:
        _own = sorted(json.load(_f).items(), key=lambda kv: int(kv[0]))
    FA_SEASONS += tuple((s["name"], (int(code),), 45011) for code, s in _own)
    CUSTOM_SEASON_CODES = tuple(int(code) for code, _ in _own)
except (OSError, ValueError, KeyError, AttributeError):
    pass
# the seasons this server added to FO3's own (tools/fo4_season.py: 26 LIVE 300, 25 LIVE 325, WC18 78;
# the admin page's own): in the classic world (gen_teams.world) the virtual managers leave them out
ADDED_SEASONS = frozenset((300, 325, 78, *CUSTOM_SEASON_CODES))
# each one the season's 200 best cards (user: "all session pack  top 50 ganti menjadi top 200")
PACKS.update({92000000 + codes[0]: (f"{label} Top 200", {"seasons": codes, "icon": icon, "top": 200, "all": True})
              for label, codes, icon in FA_SEASONS})
PACKS[82214356] = ("07 Top 200", {"season": 7, "top": 200, "all": True})  # the original All '07 item
# every Market card of every season, so each one is in some pack (the season packs keep only
# their 200 best; '17 alone has 15,000+ cards); the "ALL" icon of All Season Top 300 +8
ALL_PLAYERS_PACK = 92000000
PACKS[ALL_PLAYERS_PACK] = ("Semua Pemain", {"all": True, "icon": 7675})
# Draft packs (issue #27, "Pilih pak pemain", category DRAFTPACK): Item saya > Pemain > Gunakan
# opens TeamManagementDraftPackScreen for one season (staticdata.draft {season, grade, availables}).
# GET /item/draftpack/<itemid>/players/<n> = the pack's n most valuable cards: the first call
# (n = availables) fills the pick list, the second (n = 100) is the search list; a searched card
# outside those is priced by POST /transfer/price/default/<grade>. "Konfirmasi" opens the card
# screen, which posts /item/<_id>/use {id, spids}: one of the picked cards, at the pack's grade.
# Icons 99000xx are the server's own (assets/, tools/draft_icons.py: season tag + picks).
PACKS.update({
    8223735: ("06 Draft Pick 3", {"season": 6, "all": True, "draft": 3, "icon": 9900006}),
    200005: ("2017 Draft Pick 5", {"season": 88, "all": True, "draft": 5, "icon": 9900088}),
    97093: ("World Legend Draft Pick 3", {"season": 93, "all": True, "draft": 3, "icon": 9900093}),
})
# the manager level rewards' packs FO3 had and the Shop has not (LEVEL_ITEMS): not sold in the Shop
REWARD_PACKS = {
    98000001: ("Top 100", {"top": 100, "icon": 82214007}), 98000002: ("Best 50", {"top": 50, "icon": 45007}),
    98000003: ("Best 20", {"top": 20, "icon": 45012}), 98000004: ("Best 10", {"top": 10, "icon": 45011}),
    98000005: ("Best 7", {"top": 7, "icon": 8334}), 98000006: ("DF 70+", {"pos": "DF", "ovr": 70, "icon": 8223510}),
    98000007: ("MF 70+", {"pos": "MF", "ovr": 70, "icon": 8223509}), 98000008: ("FW 70+", {"pos": "FW", "ovr": 70, "icon": 8223508}),
    98000009: ("Best 30 +5", {"top": 30, "grade": 5, "icon": 45097}), 98000010: ("Best 20 +5", {"top": 20, "grade": 5, "icon": 45012}),
    98000011: ("Best 7 +5", {"top": 7, "grade": 5, "icon": 8334}), 98000012: ("'09 Best 10", {"top": 10, "season": 9, "icon": 45006}),
    98000013: ("'07 Best 10", {"top": 10, "season": 7, "icon": 82214356}), 98000014: ("'06 Best 10", {"top": 10, "season": 6, "icon": 45004}),
}
PACKS.update(REWARD_PACKS)
PACK_BUNCHES = (1, 10)  # buy 1 or 10 (10 packs at a fixed price 5% off: product_price)
_PACK_POOL = {}


def pack_pool(itemid):
    """[(spid, weight)] of the Market cards a pack can give (cached)."""
    if itemid not in _PACK_POOL:
        f = PACKS[itemid][1]
        lo, hi = POSITIONS.get(f.get("pos"), (0, 27))
        seasons = f.get("seasons") or ((f["season"],) if "season" in f else None)
        # "65+" = the rating the card shows once opened (POSOVR base + its grade's boost, as on fifaaddict)
        # Every pack takes only cards licensed for the ID region (permid): unlicensed cards
        # (Korean-only seasons 20/21/29/37/95, ...) never drop. The legacy "all" flag no longer
        # bypasses this -- it stays in the config/admin form for compatibility only.
        with closing(_db()) as c:
            rows = c.execute(f"""SELECT p.spid, {POSOVR} AS ovr FROM players p LEFT JOIN permid m ON m.spid = p.spid
                                 WHERE ovr >= ?1 AND p.preferredposition1 BETWEEN ?2 AND ?3
                                 AND (?4 IS NULL OR p.leagueid = ?4) AND m.licensed = 1""",
                             (f.get("ovr", 0) - GRADE_BOOST[1], lo, hi, f.get("league"))).fetchall()
        rows = sorted(((s, o) for s, o in rows if on_market(s) and (not seasons or s // 1000000 in seasons)),
                      key=lambda r: -r[1])[:f.get("top")]
        # a price far below the pool's (odd fifaaddict data, e.g. a 120k World Best card among 20M+
        # ones) would win almost every draw: weigh anything under a tenth of the median as that tenth
        card_ovrs([s for s, _ in rows])  # one batch: card by card took 12 s for Semua Pemain's 44,703
        prices = [card_price(s) for s, _ in rows]
        floor = sorted(prices)[len(prices) // 2] / 10 if prices else 0  # no card: an empty pool
        _PACK_POOL[itemid] = [(s, max(p, floor) ** -0.75) for (s, _), p in zip(rows, prices)]
    return _PACK_POOL[itemid]


def pack_grades(itemid):
    """[(grade, weight)]: a "+N" pack's card comes at a random grade +1..+N, lower grades more
    likely (weight N-g+1: for +5 that is 33/27/20/13/7%); other packs give +1. A draft pack's
    cards come at its grade (the draft screen shows their prices at it)."""
    f = PACKS[itemid][1]
    n = f.get("grade", 1)
    return [(n, 1)] if f.get("draft") else [(g, n - g + 1) for g in range(1, n + 1)]


def draft_top(itemid, n):
    """A draft pack's n most valuable cards (the default picks and the search list)."""
    return sorted((s for s, _ in pack_pool(itemid)), key=lambda s: (-card_price(s), s))[:n]


def pack_grade(itemid):
    grades = pack_grades(itemid)
    return random.choices([g for g, _ in grades], [w for _, w in grades])[0]


@functools.lru_cache(maxsize=None)
def pack_ev(itemid):
    """The expected value of the card a pack gives, unrounded (cached; set_economy and a changed
    pack drop it)."""
    draft = PACKS[itemid][1].get("draft")
    if draft:  # the default picks (the n best cards) at the pack's grade: it gives one of the n picked
        g = pack_grades(itemid)[0][0]
        top = draft_top(itemid, draft)
        return sum(card_price(s, g) for s in top) / len(top) if top else 0
    pool, grades = pack_pool(itemid), pack_grades(itemid)
    if not pool:
        return 0
    gw = sum(w for _, w in grades)
    return sum(card_price(s, g) * w * gwt for s, w in pool for g, gwt in grades) / sum(w for _, w in pool) / gw


def pack_price(itemid):
    return sig3(pack_ev(itemid) * ECONOMY["packs"])  # the admin page's pack price setting on top of the cards' worth


def pack_worth(itemid):
    """The most a pack fetches on the Market, unrounded (a paid Shop's price): its cards' worth
    times the pack setting, with the dynamic Market at their dearest swing: a pack is kept until
    opened, so at any lower price it made EP on its players' dear days (a one-player pack up to 11%,
    91 of the 92 packs on some day)."""
    return pack_ev(itemid) * ECONOMY["packs"] * (MARKET_SWING_MAX if ECONOMY["dynamic"] else 1)


def warm_packs():
    """Build every pack pool and price and the trade pools once (~20 s) so the first Shop or
    Tukar request does not stall the client. Under STATE_LOCK, like a request: an economy save
    (set_economy drops these caches) cannot land between a price and its caching."""
    for itemid in list(PACKS):
        with STATE_LOCK:
            if itemid in PACKS:
                pack_price(itemid)
    with STATE_LOCK:
        trade3_pool()


SHOP_FREE = True  # user: "shop jadi 0 semua" -> every Shop product costs 0 EP (admin page: shop.json "free")


def item_def(itemid):
    """Item staticdata (POST /static/cache/item, shop products, coach items)."""
    if itemid == EP_ITEM:
        return EP_ITEM_DEF
    if itemid == ES_ITEM:
        return ES_ITEM_DEF
    if itemid in ITEMS:
        return use_item_def(itemid)
    if itemid in PACKAGES or itemid in MONTHLY:
        return package_def(itemid)
    if is_piece(itemid):
        return piece_def(itemid)
    name, f = PACKS[itemid]
    d = {"itemid": itemid, "productid": itemid, "name": name, "category": "PLAYERPACK",
         "type": "LEAGUE" if "league" in f else "POSITION" if "pos" in f else "CUSTOM",
         "unit": "COUNT", "itemicon": f.get("icon", itemid), "currency": "ep",
         **({"bundleicon": f["icon"]} if "icon" in f else {}),  # several packs share one icon
         "bunches": [{"bunch": n, "price": product_price(itemid, n)} for n in PACK_BUNCHES],
         **({"draw": {"year": 2017}} if f.get("season") == 88 else {})}
    if f.get("draft"):  # one season: the draft screen's name search filters on it
        d.update(category="DRAFTPACK", type="DRAFTPACK", draft={
            "season": (f.get("seasons") or (f.get("season"),))[0], "grade": f.get("grade", 1), "availables": f["draft"]})
    return d


# --------------------------------------------------------------------------- #
# Shop items besides player packs (icons = the real FO3 ID shop images in the client cache).
# Category USE (Shop > Dapat dikonsumsi; Item saya > Dapat dikonsumsi): "Gunakan" opens the
# item's screen (GeneralInventoryTileItemRenderer.useUseItem by staticdata.type), which posts
# /item/<_id>/use (ItemUtil.postItemUse):
#   EP_LOTTERY (TeamManagementEPCardScreen) {id} -> {result, ep}
#   ITEM_LOTTERY (TeamManagementRandomCardScreen) {id} -> {result, ep} | {result, item:{itemid, count}}
#   COACHNAME_CHANGE {name} -> {result} (the name check first posts /coach/reservename {name})
#   TEAM_CHANGE (nation/league/club steppers, /static/info/team/summary/<id>) {teamid} -> {result}
# PACKAGE (Shop > Paket) bundles drop their items into the inventory on purchase; MILEAGE
# (MP Shop) sells copies of some items. All free while SHOP_FREE.
# --------------------------------------------------------------------------- #
EP_ITEM = 1  # externalAssets/shop/1.png = EP coin: EP in Bag entries and package contents
EP_ITEM_DEF = {"itemid": EP_ITEM, "productid": EP_ITEM, "name": "EP", "category": "EP", "type": "EP",
               "unit": "EP", "itemicon": EP_ITEM}
ES_ITEM = 2  # upgrade points (money.es) in package contents, credited like EP; icon 8700001 = "P"
ES_ITEM_DEF = {"itemid": ES_ITEM, "productid": ES_ITEM, "name": "Upgrade point", "category": "USE", "type": "ES",
               "unit": "COUNT", "itemicon": 8700001}
ITEMS = {  # itemid: (name, icon, type, effect, description)
    501: ("Lucky EP", 501, "EP_LOTTERY", {"ep": (10_000, 1_000_000)}, "Buka kartu: dapat 10.000 - 1.000.000 EP."),
    50029: ("Lucky EP max 20.000.000", "ID50029", "EP_LOTTERY", {"ep": (100_000, 20_000_000)},
            "Buka kartu: dapat 100.000 - 20.000.000 EP."),
    50028: ("Lucky EP max 50.000.000", "ID50028", "EP_LOTTERY", {"ep": (200_000, 50_000_000)},
            "Buka kartu: dapat 200.000 - 50.000.000 EP."),
    908: ("Jutawan EP Lottery", 908, "EP_LOTTERY", {"ep": (1_000_000, 10_000_000)}, "Undian EP: 1 - 10 juta EP."),
    50019: ("EP +200.000", "ID50019", "EP_LOTTERY", {"ep": (200_000, 200_000)}, "Langsung dapat 200.000 EP."),
    50020: ("EP +500.000", "ID50020", "EP_LOTTERY", {"ep": (500_000, 500_000)}, "Langsung dapat 500.000 EP."),
    50021: ("EP +1.000.000", "ID50021", "EP_LOTTERY", {"ep": (1_000_000, 1_000_000)}, "Langsung dapat 1.000.000 EP."),
    50840: ("Kantong EP", "ID50840", "EP_LOTTERY", {"ep": (500_000, 5_000_000)}, "Isi 500.000 - 5.000.000 EP."),
    50841: ("Peti EP", "ID50841", "EP_LOTTERY", {"ep": (5_000_000, 30_000_000)}, "Isi 5 - 30 juta EP."),
    119082304: ("Mesin Jackpot EP", 119082304, "EP_LOTTERY", {"ep": (100_000, 100_000_000)},
                "Jackpot: 100.000 - 100.000.000 EP."),
    # random boxes: one prize from the table, (weight, EP amount | pack itemid)
    50121: ("Kotak Platinum", "ID50121GP", "ITEM_LOTTERY",
            {"prizes": [(10, 8334), (5, 8194), (25, 82214007), (30, 45011), (30, ("ep", 10_000_000))]},
            "Hadiah acak: World Best 5, World Legend Top 30, Top 300, This Season Top 10 atau 10 juta EP."),
    50122: ("Kotak Emas", "ID50122GP", "ITEM_LOTTERY",
            {"prizes": [(30, 82214180), (40, 45012), (30, ("ep", 3_000_000))]},
            "Hadiah acak: World Best 50 2017, This Season Top 20 atau 3 juta EP."),
    50123: ("Kotak Perak", "ID50123GP", "ITEM_LOTTERY",
            {"prizes": [(25, 8223600), (25, 8223601), (25, 8223602), (25, ("ep", 1_000_000))]},
            "Hadiah acak: pak FW/MF/DF 65+ atau 1 juta EP."),
    50124: ("Kotak Perunggu", "ID50124GP", "ITEM_LOTTERY",
            {"prizes": [(25, 28006), (25, 28007), (25, 28008), (25, ("ep", 300_000))]},
            "Hadiah acak: pak FW/MF/DF 60+ atau 300.000 EP."),
    50125: ("Kotak Metal", "ID50125GP", "ITEM_LOTTERY",
            {"prizes": [(50, 82214356), (50, ("ep", 100_000))]}, "Hadiah acak: pak 07 Top 200 atau 100.000 EP."),
    200130000: ("Kotak Hadiah Perak", 200130000, "ITEM_LOTTERY",
                {"prizes": [(40, ("ep", 200_000)), (30, 28009), (30, 82214068)]},
                "Hadiah acak: 200.000 EP, pak GK 60+ atau World Best 300 2017."),
    200130001: ("Kotak Hadiah Emas", 200130001, "ITEM_LOTTERY",
                {"prizes": [(40, ("ep", 1_000_000)), (30, 45007), (30, 45013)]},
                "Hadiah acak: 1 juta EP, 06-11 Player Top 50 atau This Season Top 30."),
    3002: ("Ganti nama manager", 3002, "COACHNAME_CHANGE", {}, "Ganti nama manager Anda."),
    3001: ("Ganti tim", 3001, "TEAM_CHANGE", {}, "Pindah ke klub lain (logo, seragam, liga); pemain tetap."),
    # Player Growth's Reset button (any item of this type; icon drawn for this server)
    3003: ("Reset poin taktik", 9900200, "PLAYER_GROWTH_RESET", {},
           "Perkembangan pemain: kembalikan semua poin taktik yang dipakai satu pemain."),
    # Kontrak pemain (issue #44): the contract it takes, and a box of pieces (its "Gunakan" opens it
    # as any random box; pieces: how many of one recipe's player)
    CRAFT_CONTRACT: ("Kontrak pemain", 119110705, "ITEM_USE_CRAFT", {},
                     "Dipakai di Tim > Manajemen pemain > Kontrak pemain, bersama player piece dan EP."),
    CRAFT_BOX: ("Kotak player piece", 120013101, "ITEM_LOTTERY", {"pieces": (1, 3)},
                "Isi 1-3 player piece dari satu pemain legenda (untuk Kontrak pemain)."),
    # Upgrade 2.5 boost items (EnhanceControlPanel lists type ENHANCEMENT_BOOST; names from the
    # client's ENHANCEMENT_BOOST<id>; the cache has no icons of their own, 1000002 = green arrows)
    1000052: ("Enhancement Boost Gold", 1000002, "ENHANCEMENT_BOOST", {"boost": 0.15}, "Upgrade: peluang sukses +15%."),
    1000053: ("Enhancement Boost Silver", 1000002, "ENHANCEMENT_BOOST", {"boost": 0.10}, "Upgrade: peluang sukses +10%."),
    1000054: ("Enhancement Boost Bronze", 1000002, "ENHANCEMENT_BOOST", {"boost": 0.05}, "Upgrade: peluang sukses +5%."),
    # League Simulation coupon (user: "item untuk League Simulation, jadi tanpa main league langsung
    # hasil"): Liga's Simulasi button (LeagueCupFrontScreenCalendarTabPage) counts the Item saya
    # items of type LEAGUE_SIMULATION and stays off at 0 (a click then opens the Shop on its
    # SIMULATION_ITEM_ID "2001"); each simulated match uses one up (ep_l2_match)
    2001: ("Simulasi Liga", 2001, "LEAGUE_SIMULATION", {}, "Liga: hasil satu pertandingan langsung, tanpa main."),
    # EXP capsules (issue #27, "Level capsule"; TeamManagementExpCapsuleScreen): "Gunakan" lists the
    # players it fits (below the max level, at most level lv, of the season) and posts
    # /item/<_id>/use {targetid}; that player gets the EXP. LV.1 -> LV.23 takes 25.300 EXP.
    6001: ("EXP Capsule 1.000", "ID50071", "PLAYER_EXP_CAPSULE", {"exp": 1000}, "EXP pemain +1.000."),
    6002: ("EXP Capsule 5.000", "ID50071", "PLAYER_EXP_CAPSULE", {"exp": 5000}, "EXP pemain +5.000."),
    6003: ("EXP Capsule Max", "ID50071", "PLAYER_EXP_CAPSULE", {"exp": 25_300}, "Pemain langsung ke level max (LV.23)."),
    6004: ("EXP Capsule LV.10", "ID50071", "PLAYER_EXP_CAPSULE", {"exp": 3000, "lv": 10},
           "EXP pemain +3.000, untuk pemain LV.10 ke bawah."),
    6005: ("EXP Capsule 2017", "ID50071", "PLAYER_EXP_CAPSULE", {"exp": 10_000, "season": 88},
           "EXP pemain +10.000, untuk pemain musim 2017."),
    # Condition items (SquadPlayerConditionFixPopup: the "状态道具" panel on the pre-match squad
    # screen). The client lists the itemids from STATICVALUES.condition_item_setting, counts how
    # many of each the coach owns, and posts POST /match/<id>/condition/<itemid>/use
    # {side, targetid}. `condition` is the 5-grade HUD code (5=极佳, 2=佳, 0=一般, -2=差, -5=极差);
    # `stamina` 0..1 is the stamina bar. The grade potions (6010/6011) change ONLY the HUD grade;
    # the stamina bar is a separate item (6012), so using a condition potion no longer refills it.
    # Icons: the client cache has no condition-potion art; reuse the small EXP/plus graphics.
    6010: ("Premium condition potion", 82233597, "CONDITION_FIX", {"condition": 5},
           "Naikkan kondisi satu pemain minimal 1 tingkat."),
    6011: ("Condition potion", 82233598, "CONDITION_FIX", {"condition": 2},
           "Ubah kondisi satu pemain (tidak menurun)."),
    6012: ("Stamina recovery (single)", 82233599, "CONDITION_FIX", {"stamina": 1.0},
           "Pulihkan stamina penuh satu pemain."),
}
# Condition potion rolls. The popup sorts items by ascending itemid, so 6010 is guide-icon
# slot 0 (getConditionIndex(condition)-1: every grade above the current one) and 6011 is
# slot 1 (getConditionIndex(condition): the current grade plus every grade above it).
CONDITION_POTION_ITEMS = (6010, 6011)
CONDITION_GRADE_ORDER = (-5, -2, 0, 2, 5)  # 极差 → 差 → 一般 → 佳 → 极佳
CONDITION_REGULAR_STAY_CHANCE = 0.10


def roll_condition_grade(itemid, cur):
    """Roll a non-downgrading HUD grade matching the popup's guide icons.

    6010 (premium): split evenly over all grades above `cur` (guaranteed upgrade).
    6011 (regular): 10% chance of staying at `cur`, otherwise split 90% evenly over the
    grades above `cur`.
    """
    higher = [g for g in CONDITION_GRADE_ORDER if g > cur]
    if not higher:  # 极佳: nothing to roll, the caller refuses the potion
        return cur
    if int(itemid) == 6010 or random.random() >= CONDITION_REGULAR_STAY_CHANCE:
        return random.choice(higher)
    return cur


SIM_COUPON = 2001
# Condition-fix items shown on the pre-match squad screen (see ITEMS above). Kept as a tuple so
# the STATICVALUES list and the use endpoint share one source of truth.
CONDITION_ITEMS = (6010, 6011, 6012)
CONDITION_FIX_LIMIT = 5  # STATICVALUES.limit.condition_item_limit: max uses of condition items per match
PACKAGES = {  # itemid: (name, icon, [(itemid, count)], description); bought = contents to Item saya
    801: ("Paket Starter", 801, [(28006, 1), (28007, 1), (28008, 1), (28009, 1), (50020, 2)],
          "Pak FW/MF/DF/GK 60+ dan 2x EP +500.000."),
    50880: ("Kotak Terima Kasih", "ID50880", [(50021, 1), (50122, 1), (501, 3)],
            "EP +1.000.000, Kotak Emas dan 3x Lucky EP."),
    50881: ("Kotak World Best", "ID50881", [(8334, 1), (82214180, 3), (82214068, 5)],
            "World Best 5, 3x World Best 50 2017, 5x World Best 300 2017."),
    50882: ("Kotak Legenda 06-11", "ID50882", [(45004, 1), (45006, 2), (45007, 3)],
            "06-11 Player Top 10, 2x Top 30, 3x Top 50."),
    118012902: ("Kotak Upgrade", 118012902, [(15031, 1), (7618, 1), (82232124, 1)],
                "'14 Top 30 +5, Europe '10 Top 30 +3, EC Top 30 +3."),
    80000001: ("VIP Premium", "vipterbaru", [(50028, 1), (50121, 1), (50021, 5)],
               "Lucky EP max 50 juta, Kotak Platinum, 5x EP +1.000.000."),
    # upgrade points (user: "point upgrade beli dimana?"): Upgrade's "Gunakan poin" / restore
    81000100: ("Upgrade Point 100", 8700001, [(ES_ITEM, 100)], "100 upgrade point untuk Upgrade."),
    81000500: ("Upgrade Point 500", 8700001, [(ES_ITEM, 500)], "500 upgrade point untuk Upgrade."),
    81001000: ("Upgrade Point 1.000", 8700001, [(ES_ITEM, 1000)], "1.000 upgrade point untuk Upgrade."),
}
PACKAGES.update({  # Serial product steps (CHAINED below), bought in order
    70000001: ("Paket Berantai 1/3", 200130000, [(501, 3), (28007, 1)], "Tahap 1: 3x Lucky EP dan pak MF 60+."),
    70000002: ("Paket Berantai 2/3", 200130001, [(50122, 1), (50021, 1)], "Tahap 2: Kotak Emas dan EP +1.000.000."),
    70000003: ("Paket Berantai 3/3", "ID50121GP", [(50121, 1), (8334, 1)], "Tahap 3: Kotak Platinum dan World Best 5."),
})
MP_SHOP = (501, 50123, 50122, 45013, 45006, 3002)  # MP Shop (shopcategory MILEAGE) copies
MP_SHOPID = 900_000_000  # MP Shop entries: shopid = MP_SHOPID + itemid (productid stays itemid)
# Serial product (ShopChainedPackageTabPage, ShopController.currentChainedItemCheck): one entry
# {shopcategory CHAINED, step, chained: [later steps]}; the client shows step 0 = the entry
# itself, step k = chained[k-1]; remainedperaccount 0 marks a bought step ("complete").
CHAINED = {70000001: (70000001, 70000002, 70000003)}  # first step's itemid: all steps
# Special Bonus (ShopSpecialTabPage): GET /specifictarget {issell, targets:[{stid, endtime}]} and
# GET /shop/list/STSHOP = [entries with those stids] (ShopController keeps the targeted ones).
SPECIAL = (8335, 8194, 50841, 50881)
STSHOPID = 910_000_000
# Paket Bulanan (ShopMonthlyPackageTabPage: shopcategory MONTHLYPACK; ShopMonthlyPackageProxy):
# items now, then dailyitems every day for daily_period days; GET /monthlypack = my packages
# [{productid, product, expireat, rewardedat}], POST /monthlypack (the proxy, once a day while
# active) drops the day's items into the Bag as type "monthlypack".
MONTHLY = {  # itemid: (name, icon, days, items now, daily items, description)
    81000001: ("Paket Bulanan EP", "ID50840", 30, [(50021, 1)], [(EP_ITEM, 200_000)],
               "Langsung EP +1.000.000, lalu 200.000 EP tiap hari selama 30 hari."),
    81000002: ("Paket Bulanan Pak", 200130001, 30, [(8223601, 1)], [(28007, 1), (EP_ITEM, 50_000)],
               "Langsung pak MF 65+, lalu pak MF 60+ dan 50.000 EP tiap hari selama 30 hari."),
    81000003: ("Paket Bulanan Premium", "ID50841", 30, [(50121, 1)], [(45013, 1), (EP_ITEM, 500_000)],
               "Langsung Kotak Platinum, lalu This Season Top 30 dan 500.000 EP tiap hari selama 30 hari."),
}


# item tuples: index 0 = name, 4 = description (icon/type/effect are data, not text)
localize_tuple_table(ITEMS, "ITEMS", {"name": 0, "description": 4})
# package tuples: index 0 = name, 3 = description (index 2 = contents, data not text)
localize_tuple_table(PACKAGES, "PACKAGES", {"name": 0, "description": 3})
# monthly tuples: index 0 = name, 5 = description (index 2..4 = days/items, data not text)
localize_tuple_table(MONTHLY, "MONTHLY", {"name": 0, "description": 5})


localize_pack_terms(PACKS)


def use_item_def(itemid, prizes=True):
    name, icon, typ, eff, desc = ITEMS[itemid]
    return {"itemid": itemid, "productid": itemid, "name": name, "category": "USE", "type": typ, "unit": "COUNT",
            "itemicon": icon, "bundleicon": icon, "currency": "ep", "stackable": True, "description": desc,
            # TeamManagementEPCardScreen.onQuery sizes the coin counter from count.max
            **({"count": {"min": eff["ep"][0], "max": eff["ep"][1]}} if "ep" in eff else {}),
            # an EXP capsule's EXP and limits (GeneralInventoryTileItemRenderer.useUseItem)
            **{"capsule" + k: eff[k] for k in ("exp", "lv", "season") if eff.get(k)},
            # the popup only reads staticdata.type (CONDITION_RANDOM disables reuse); the
            # before/after icons come from /condition/<id>/use's condition_before/after.
            **({"type": "CONDITION_RANDOM"} if eff.get("condition") == "random" else {}),
            # a random box's prizes: TeamManagementRandomCardScreen.SetItemBackground hands
            # staticdata.availables to its panel as item tiles (GeneralInventoryTileItemRenderer);
            # none crashed every box at "Gunakan" (issue #12). A box among the prizes shows no prizes
            # of its own (no loop).
            **({"availables": [prize_item(p) for _, p in eff["prizes"]]} if prizes and "prizes" in eff else {}),
            **({"availables": [{"itemid": CRAFT_PIECE + pid, "count": 1, "staticdata": piece_def(CRAFT_PIECE + pid)}
                               for _, pid, _ in craft_cards()]} if prizes and "pieces" in eff else {}),
            "bunches": [{"bunch": n, "price": product_price(itemid, n)} for n in PACK_BUNCHES]}


def prize_item(p):
    """A prize ("ep", amount) | itemid as an item entry {itemid, count, staticdata}."""
    if isinstance(p, tuple):
        return {"itemid": EP_ITEM, "count": p[1], "staticdata": EP_ITEM_DEF}
    return {"itemid": p, "count": 1, "staticdata": use_item_def(p, False) if p in ITEMS else item_def(p)}


def package_def(itemid):
    if itemid in MONTHLY:
        name, icon, days, now, daily, desc = MONTHLY[itemid]
        contents, extra = now, {"daily_period": days, "monthly_platform": "all",
                                "dailyitems": [{"itemid": i, "count": n, "staticdata": item_def(i)} for i, n in daily]}
    else:
        name, icon, contents, desc = PACKAGES[itemid]
        extra = {}
    return {"itemid": itemid, "productid": itemid, "name": name, "category": "PACKAGE", "type": "ITEM",
            "unit": "COUNT", "itemicon": icon, "bundleicon": icon, "currency": "ep", "description": desc,
            "bunches": [{"bunch": 1, "price": product_price(itemid, 1)}], **extra,
            "items": [{"itemid": i, "count": n, "staticdata": item_def(i)} for i, n in contents]}


SHOP_NEW = (45011, 45004, 50121, 50881, 501)  # Rekomendasi: "new" order
SHOP_BEST = (82214180, 8223600, 28001, 28003, 8223601)  # Rekomendasi: Terlaris rank


def shop_entry(itemid, category="PLAYERPACK", shopid=None):
    d = item_def(itemid)
    rank = {k: t.index(itemid) + 1 for k, t in (("new", SHOP_NEW), ("best", SHOP_BEST)) if itemid in t and not shopid}
    icon = d.get("bundleicon", itemid)
    items = d["items"] if category == "PACKAGE" else [{"itemid": itemid, "count": 1, "staticdata": d}]
    return {"_id": str(shopid or itemid), "shopid": shopid or itemid, "shopcategory": category, "forceenable": True,
            "visible": True, **rank, "salestart": "2014-01-01T00:00:00.000Z", "saleend": "2035-01-01T00:00:00.000Z",
            "product": {"itemid": itemid, "staticdata": {**d, "bundleicon": icon, "items": items}}}


CHAIN_STEPS = {i: (first, k) for first, steps in CHAINED.items() for k, i in enumerate(steps)}


def chained_entry(st, first):
    """A Serial product at my progress: step = steps bought (capped at the last)."""
    steps, done = CHAINED[first], my_coach(st).get("chain", {}).get(str(first), 0)
    parts = [dict(shop_entry(i, "CHAINED"), remainedperaccount=0 if k < done else 1, buy=k < done)
             for k, i in enumerate(steps)]
    return {**parts[0], "step": min(done, len(steps) - 1), "chained": parts[1:]}


def shop_list(st):
    """GET /shop/list: every Shop tab's products (ShopController filters them by shopcategory);
    the ones hidden on the admin page and packs without a card (a season not installed) are left out."""
    on = lambda i: i not in SHOP_HIDDEN
    return ([shop_entry(i) for i in PACKS if on(i) and i not in REWARD_PACKS and pack_pool(i)]
            + [shop_entry(i, "USE") for i in ITEMS if on(i)]
            + [shop_entry(i, "PACKAGE") for i in PACKAGES if i not in CHAIN_STEPS and on(i)]
            + [shop_entry(i, "MILEAGE", MP_SHOPID + i) for i in MP_SHOP if on(i)]
            + [shop_entry(i, "MONTHLYPACK") for i in MONTHLY if on(i)]
            + [chained_entry(st, first) for first in CHAINED if on(first)])


def product_category(itemid):
    return "PLAYERPACK" if itemid in PACKS else "USE" if itemid in ITEMS else "PACKAGE"


# --------------------------------------------------------------------------- #
# Shop catalog from the admin page (user: "di admin page buatkan untuk kontrol shop semua tab, bisa
# buat pack baru, paket baru dll"; issue #10). gamedata/shop.json holds only what was changed
# there, on top of the built-in tables above:
#   free     every product costs 0 EP (default SHOP_FREE)
#   prices   {itemid: EP for one}: a fixed price, also while the Shop is free (0 = free)
#   hidden   [itemid]: left out of every Shop tab (cards and items already owned still work)
#   packs    {itemid: {name, icon, seasons [codes], top, ovr (rating at +1), grade (max +N), pos
#             (FW/MF/DF/GK), league, all (legacy: kept for compatibility, no longer bypasses the
#             ID-license filter -- every pack takes only licensed cards), draft (pick N of
#             one season's cards, opened at +grade)}}
#   items    {itemid: {name, icon, type, description, ep [min, max] | prizes [[weight, itemid |
#             {"ep": n}]] | boost (0..1) | exp, lv, season (EXP capsule)}}: the types use_item knows
#   packages {itemid: {name, icon, contents [[itemid, count]], description}}
#   monthly  {itemid: {name, icon, days, now [[itemid, count]], daily [[itemid, count]], description}}
#   lists    {new, best (Rekomendasi), mp (MP Shop), special (Bonus spesial): [itemid],
#             chained: [[package itemid, ...]] (Paket berantai, bought in order)}
# A built-in itemid in packs/items/packages/monthly is replaced by that entry. apply_shop()
# rebuilds the tables in place (every lookup above keeps working) and drops the pack pools.
# --------------------------------------------------------------------------- #
SHOP_FILE = os.path.join(HERE, "gamedata", "shop.json")
SHOP_ITEM_TYPES = ("EP_LOTTERY", "ITEM_LOTTERY", "COACHNAME_CHANGE", "TEAM_CHANGE", "ENHANCEMENT_BOOST", "LEAGUE_SIMULATION",
                   "PLAYER_EXP_CAPSULE", "PLAYER_GROWTH_RESET", "CONDITION_FIX")
SHOP_ID_BASE = {"packs": 93_000_000, "items": 94_000_000, "packages": 95_000_000, "monthly": 96_000_000}
SHOP_HIDDEN = frozenset()
_SHOP_BASE = None
_SHOP = {}


def shop_config():
    """The admin page's Shop changes (gamedata/shop.json), {} when there are none."""
    try:
        with open(SHOP_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _pairs(rows):
    return [(int(i), int(n)) for i, n in rows]


def pack_from(v):
    f = {k: v[k] for k in ("top", "ovr", "grade", "pos", "league", "draft") if v.get(k) not in (None, "", 0)}
    if v.get("seasons"):
        f["seasons"] = tuple(int(s) for s in v["seasons"])
    if v.get("all"):
        f["all"] = True
    if v.get("icon"):
        f["icon"] = v["icon"]
    return (str(v["name"]), f)


def pack_to(entry):
    name, f = entry
    seasons = f.get("seasons") or ((f["season"],) if "season" in f else ())
    return {"name": name, "icon": f.get("icon", ""), "seasons": list(seasons), "all": bool(f.get("all")),
            **{k: f.get(k) for k in ("top", "ovr", "grade", "pos", "league", "draft")}}


def item_from(v):
    t = v["type"]
    eff = ({"ep": tuple(int(x) for x in v["ep"])} if t == "EP_LOTTERY"
           else {"pieces": tuple(int(x) for x in v["pieces"])} if t == "ITEM_LOTTERY" and v.get("pieces")  # CRAFT_BOX
           else {"prizes": [(int(w), ("ep", int(p["ep"])) if isinstance(p, dict) else int(p)) for w, p in v["prizes"]]}
           if t == "ITEM_LOTTERY" else {"boost": float(v["boost"])} if t == "ENHANCEMENT_BOOST"
           else {k: int(v[k]) for k in ("exp", "lv", "season") if v.get(k)} if t == "PLAYER_EXP_CAPSULE"
           else ({k: v[k] for k in ("condition", "stamina") if v.get(k) not in (None, "")}
                 if t == "CONDITION_FIX" else {}))
    return (str(v["name"]), v.get("icon") or "", t, eff, str(v.get("description") or ""))


def item_to(entry):
    name, icon, t, eff, desc = entry
    return {"name": name, "icon": icon, "type": t, "description": desc,
            **({"ep": list(eff["ep"])} if "ep" in eff else {}), **({"boost": eff["boost"]} if "boost" in eff else {}),
            **{k: eff[k] for k in ("exp", "lv", "season") if k in eff},
            **{k: eff[k] for k in ("condition", "stamina") if k in eff},
            **({"prizes": [[w, {"ep": p[1]} if isinstance(p, tuple) else p] for w, p in eff["prizes"]]}
               if "prizes" in eff else {})}


def package_from(v):
    return (str(v["name"]), v.get("icon") or "", _pairs(v["contents"]), str(v.get("description") or ""))


def package_to(entry):
    name, icon, contents, desc = entry
    return {"name": name, "icon": icon, "contents": [list(c) for c in contents], "description": desc}


def monthly_from(v):
    return (str(v["name"]), v.get("icon") or "", int(v["days"]), _pairs(v["now"]), _pairs(v["daily"]),
            str(v.get("description") or ""))


def monthly_to(entry):
    name, icon, days, now, daily, desc = entry
    return {"name": name, "icon": icon, "days": days, "now": [list(c) for c in now], "daily": [list(c) for c in daily],
            "description": desc}


SHOP_KINDS = {"packs": (PACKS, pack_from, pack_to), "items": (ITEMS, item_from, item_to),
              "packages": (PACKAGES, package_from, package_to), "monthly": (MONTHLY, monthly_from, monthly_to)}


def apply_shop(cfg=None):
    """Rebuild the Shop tables from the built-in ones plus gamedata/shop.json (or cfg)."""
    global _SHOP_BASE, _SHOP, SHOP_FREE, SHOP_HIDDEN, SHOP_NEW, SHOP_BEST, MP_SHOP, SPECIAL, CHAINED, CHAIN_STEPS
    if _SHOP_BASE is None:
        _SHOP_BASE = {"free": SHOP_FREE, "new": SHOP_NEW, "best": SHOP_BEST, "mp": MP_SHOP, "special": SPECIAL,
                      "chained": dict(CHAINED), **{k: dict(t) for k, (t, _, _) in SHOP_KINDS.items()}}
    _SHOP = shop_config() if cfg is None else cfg
    before = dict(PACKS)
    for kind, (table, conv, _) in SHOP_KINDS.items():
        table.clear()
        table.update(_SHOP_BASE[kind])
        table.update({int(k): conv(v) for k, v in (_SHOP.get(kind) or {}).items()})
    lists = _SHOP.get("lists") or {}
    SHOP_FREE = bool(_SHOP.get("free", _SHOP_BASE["free"]))
    SHOP_HIDDEN = frozenset(int(i) for i in _SHOP.get("hidden") or ())
    SHOP_NEW, SHOP_BEST, MP_SHOP, SPECIAL = (tuple(int(i) for i in lists.get(k, _SHOP_BASE[k]))
                                             for k in ("new", "best", "mp", "special"))
    CHAINED = ({int(c[0]): tuple(int(i) for i in c) for c in lists["chained"] if c} if "chained" in lists
               else dict(_SHOP_BASE["chained"]))
    CHAIN_STEPS = {i: (first, k) for first, steps in CHAINED.items() for k, i in enumerate(steps)}
    changed = [k for k in set(before) | set(PACKS) if before.get(k) != PACKS.get(k)]
    for k in changed:  # rebuild only the pools of changed packs (all of them take ~7 s)
        _PACK_POOL.pop(k, None)
    if changed:
        pack_ev.cache_clear()  # a changed pack kept its old price (the others' are a quick sum again)


def product_price(itemid, n):
    """EP for a bunch of n: the admin page's fixed price (10 packs 5% off), else 0 while the Shop
    is free, else what it is worth (shop_worth) rounded up: a paid Shop sells nothing for less EP
    than it gives or fetches (rounded to the nearest, or 5% off for 10, a pack made EP: its cards
    sell for 99.75% of their price at best)."""
    fixed = (_SHOP.get("prices") or {}).get(str(itemid))
    if fixed is not None:
        return sig3(int(fixed) * n * (0.95 if n > 1 and itemid in PACKS else 1))
    return 0 if SHOP_FREE else nice_ceil(shop_worth(itemid) * n)


# What holds no EP costs in a paid Shop, at player prices x1 (issue #30: "all Shop items should have
# reasonable prices that scale according to the selected Economy difficulty"), so times the Ekonomi
# tab's player price setting; the admin page's fixed price wins. A boost costs the upgrade points
# "Gunakan poin" takes at +9 for the same chance (Silver +10% = 100 points).
ES_EP = 1000  # an upgrade point
EXP_EP = 10  # a point of a player's EXP (LV.1 -> LV.23 takes 25,300)
CHANGE_EP = {"COACHNAME_CHANGE": 100_000, "TEAM_CHANGE": 300_000, "PLAYER_GROWTH_RESET": 200_000, "ITEM_USE_CRAFT": 1_000_000}


def shop_worth(itemid, depth=0):
    """EP worth of one itemid in a paid Shop: a pack its cards' (pack_worth), EP its amount, an EP
    card its expected EP, a box its expected prize, a package or monthly pack all it gives, a
    League Simulation coupon the most its round pays; upgrade points, boosts, EXP capsules and a
    name or team change their set price (ES_EP, EXP_EP, CHANGE_EP)."""
    if depth > 4:  # an admin-made box or package holding itself
        return 0
    worth = lambda i: shop_worth(i, depth + 1)
    if itemid == EP_ITEM:
        return 1
    if itemid == ES_ITEM:
        return ES_EP * ECONOMY["players"]
    if itemid in PACKS:
        return pack_worth(itemid)
    if itemid in ITEMS:
        typ, eff = ITEMS[itemid][2:4]
        if "ep" in eff:  # use_item: triangular(lo, hi, mode lo)
            return (2 * eff["ep"][0] + eff["ep"][1]) / 3
        if "boost" in eff:
            return eff["boost"] / ES_BOOST * enhance_es({"grade": 9}) * ES_EP * ECONOMY["players"]
        if "exp" in eff:
            return eff["exp"] * EXP_EP * ECONOMY["players"]
        if typ in CHANGE_EP:
            return CHANGE_EP[typ] * ECONOMY["players"]
        if "pieces" in eff:
            return CRAFT_BOX_EP * ECONOMY["players"]
        if typ == "LEAGUE_SIMULATION":  # a won match, its reward card, its share of the season's prizes
            cfg = match_reward_cfg()
            cards = [(w, p["ep"] if isinstance(p, dict) else worth(p)) for w, p in cfg["cards"]
                     if isinstance(p, dict) or p in ITEMS or p in PACKS]  # as match_cards_reward draws
            total = sum(w for w, _ in cards)
            card = sum(w * v for w, v in cards) / total if total else 0
            return cfg["result"]["win"]["ep"] + card + season_top_ep() / (2 * (LEAGUE_SIZE - 1))
        prizes = eff.get("prizes") or ()
        total = sum(w for w, _ in prizes)
        return sum(w * (p[1] if isinstance(p, tuple) else worth(p)) for w, p in prizes) / total if total else 0
    if itemid in MONTHLY:
        _, _, days, now, daily, _ = MONTHLY[itemid]
        return sum(n * worth(i) for i, n in now) + days * sum(n * worth(i) for i, n in daily)
    if itemid in PACKAGES:
        return sum(n * worth(i) for i, n in PACKAGES[itemid][2])
    return 0


apply_shop()

# 控制“特殊商品”弹窗的接口
def ep_specifictarget(query, body):
    """GET /specifictarget: Special Bonus is open for me (ShopController.getSpecialShopInfo)."""
    return _json({"issell": False, "targets": [{"stid": STSHOPID + i, "endtime": "2035-01-01T00:00:00.000Z"}
                                              for i in SPECIAL if i not in SHOP_HIDDEN]})


def ep_stshop(query, body):
    """GET /shop/list/STSHOP: the Special Bonus products."""
    return _json([dict(shop_entry(i, product_category(i), STSHOPID + i), stid=STSHOPID + i)
                  for i in SPECIAL if i not in SHOP_HIDDEN])


def monthly_list(st):
    """GET /monthlypack body: my active monthly packages."""
    return [{"_id": f"{i:024x}", "productid": i, "product": {"itemid": i, "staticdata": item_def(i)},
             "purchasedat": w3c(m["since"]), "expireat": w3c(m["expire"]), "rewardedat": w3c(m["rewarded"])}
            for i, m in ((int(k), v) for k, v in my_coach(st).get("monthly", {}).items()) if m["expire"] > time.time()]


def ep_monthlypack(query, body):
    """GET /monthlypack: my packages; POST: today's daily items of each (once a day) to the Bag."""
    st = _state()
    if body:  # POST (ShopMonthlyPackageProxy.requestReward)
        today = today_wib()
        for k, m in my_coach(st).get("monthly", {}).items():
            if m["expire"] > time.time() and today_wib(m["rewarded"]) != today and int(k) in MONTHLY:
                name, _, _, _, daily, _ = MONTHLY[int(k)]
                e = bag_add(st, trf("BAG.monthlypack.title", "{name} - hadiah harian", name=name),
                            [{"itemid": i, "count": n} for i, n in daily],
                            msg=trf("BAG.monthlypack.msg", "Hadiah harian {name}.", name=name))
                e["type"] = "monthlypack"
                m["rewarded"] = time.time()
        _save(st)
        return _json({"result": True, "resources": [{"uri": "/monthlypack", "body": monthly_list(st)},
                                                    {"uri": "/bag", "body": bag_list(st)}]})
    return _json(monthly_list(st))


def inventory_add(coach, itemid, count):
    inv = coach.setdefault("items", [])
    it = next((i for i in inv if i["itemid"] == itemid), None)
    if it is None:
        it = {"_id": new_iid(), "itemid": itemid, "remains": 0}
        inv.append(it)
    it["remains"] += count
    return it


def my_coach(st):
    return next(c for c in st["coaches"] if c["slot"] == _default_slot(st))


def coach_items(st, slot, where="items"):
    """/coach/me items (where="depot": the Gudang list): one stack per pack ({_id, itemid,
    remains}); expireable marks an owned item (GeneralInventoryTileItemRenderer: Gunakan button
    instead of Beli). Item saya also holds the locker room ticket for good."""
    coach = next(c for c in st["coaches"] if c["slot"] == slot)
    return [{"_id": i["_id"], "id": i["_id"], "itemid": i["itemid"], "remains": i["remains"], "count": i["remains"],
             "expireable": True, "expired": False, "staticdata": item_def(i["itemid"])}
            for i in coach.get(where, []) if i["itemid"] in PACKS or i["itemid"] in ITEMS or is_piece(i["itemid"])] \
        + [LR_TICKET_ITEM] * (where == "items")


def ep_shop_purchase(query, body):
    """POST /shop/purchase {shopid, productid, bunch: price option index}: pay EP; packs and
    items go to Item saya, a package's contents too."""
    req = json.loads(body or b"{}")
    shopid = int(req.get("shopid") or 0)
    gp = shopid >= GP_SHOPID and gp_shop_prices().get(shopid - GP_SHOPID)  # a Quest window reward box: GP
    itemid = int(req.get("productid") or 0) or (shopid - GP_SHOPID if gp else shopid % MP_SHOPID % STSHOPID)
    if itemid in SHOP_HIDDEN and not gp or not any(itemid in t for t in (PACKS, ITEMS, PACKAGES, MONTHLY)):
        return _json({"result": False, "reason": "NOT_EXIST_PRODUCT"})
    bunches = [{"bunch": 1, "price": gp}] if gp else item_def(itemid)["bunches"]
    b = bunches[min(max(int(req.get("bunch") or 0), 0), len(bunches) - 1)]
    st = _state(); slot = _default_slot(st); coach = my_coach(st)
    if gp:
        m = missions_state(st)
        if m["gp"] < gp:
            return _json({"result": False, "reason": "NOT_ENOUGH_GP"})
        m["gp"] -= gp
    elif coach_me(st, slot)["money"]["ep"] < b["price"]:
        return _json({"result": False, "reason": "NOT_ENOUGH_EP"})
    else:
        add_ep(st, -b["price"])
    contents = PACKAGES[itemid][2] if itemid in PACKAGES else MONTHLY[itemid][3] if itemid in MONTHLY else [(itemid, 1)]
    for i, n in contents:
        if i == EP_ITEM:
            add_ep(st, n * b["bunch"])
        elif i == ES_ITEM:
            add_es(st, n * b["bunch"])
        else:
            inventory_add(coach, i, n * b["bunch"])
    if itemid in MONTHLY:  # a month of daily items (renewing extends it)
        m = coach.setdefault("monthly", {}).setdefault(str(itemid), {"since": time.time(), "expire": time.time(), "rewarded": 0})
        m["expire"] = max(m["expire"], time.time()) + MONTHLY[itemid][2] * 86400
    if itemid in CHAIN_STEPS:
        first, k = CHAIN_STEPS[itemid]
        chain = coach.setdefault("chain", {})
        chain[str(first)] = max(chain.get(str(first), 0), k + 1)
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)
                  + ([{"uri": "/monthlypack", "body": monthly_list(st)}] if itemid in MONTHLY else [])})


def use_item(st, slot, coach, it, req):
    """/item/<_id>/use for a USE item (see ITEMS): its effect, one used up."""
    _, _, typ, eff, _ = ITEMS[it["itemid"]]
    if typ in ("ENHANCEMENT_BOOST", "LEAGUE_SIMULATION", "ITEM_USE_CRAFT"):  # spent by Upgrade / Simulasi / Kontrak pemain
        return {"result": False, "reason": "ITEM_USE_ERROR"}
    out = {"result": True}
    if typ == "EP_LOTTERY":  # lower amounts more likely
        lo, hi = eff["ep"]
        out["ep"] = lo if lo == hi else max(lo, round(random.triangular(lo, hi, lo), -4))
        add_ep(st, out["ep"])
    elif typ == "ITEM_LOTTERY" and "pieces" in eff:  # Kotak player piece: pieces of one recipe's player
        if not craft_cards():
            return {"result": False, "reason": "ITEM_USE_ERROR"}
        piece, n = CRAFT_PIECE + random.choice(craft_cards())[1], random.randint(*eff["pieces"])
        inventory_add(coach, piece, n)
        out["item"] = {"itemid": piece, "count": n, "staticdata": piece_def(piece)}
    elif typ == "ITEM_LOTTERY":
        prize = random.choices([p for _, p in eff["prizes"]], [w for w, _ in eff["prizes"]])[0]
        if isinstance(prize, tuple):
            out["ep"] = prize[1]
            add_ep(st, prize[1])
        else:
            inventory_add(coach, prize, 1)
            out["item"] = {"itemid": prize, "count": 1, "staticdata": item_def(prize)}
    elif typ == "COACHNAME_CHANGE":
        name = str(req.get("name") or "").strip()
        if not 2 <= len(name) <= 12:
            return {"result": False, "reason": "COACH_CREATION_ERROR_COACH_TOO_SHORT"}
        coach["name"] = name
    elif typ == "TEAM_CHANGE":
        teamid = int(req.get("teamid") or 0)
        if not roster(teamid)["team"]["players"]:
            return {"result": False, "reason": "ITEM_USE_ERROR"}
        if teamid != int(coach.get("teamid") or 0):
            # The Liga season belongs to the club being left: its table and matchrecords name my
            # teamid, so the new club either inherited the old one's points (a switch inside the
            # same league kept the whole season running) or the season sat in the state while
            # /league2/me hid it (another league). A club change starts it over; the creation
            # screen keeps the difficulty that was picked last time, like PUT /league2/abandon.
            st["league2"] = {"difficultyselect": (st.get("league2") or {}).get("difficultyselect", 10)}
            # Same for a cup whose draw has me coaching the club I leave: the group table, the
            # knockout bracket and every saved result name it, and the client would offer it as
            # "the cup I am playing" while the squad screen shows the old club. A national-team
            # cup is about the nation the picker chose (cup_side_teamid returns it), so it stays.
            old = int(coach.get("teamid") or 0)
            for cid in [cid for cid, cup in (st.get("cups") or {}).items()
                        if cup_side_teamid(cup) == old]:
                del st["cups"][cid]
        coach["teamid"] = teamid
    elif typ == "PLAYER_EXP_CAPSULE":  # the players ExpCapsuleSelectingPage lists: below the max level, lv, season
        p = next((p for p in st["teams"][str(slot)]["players"] if iid(p) == str(req.get("targetid"))), None)
        level = player_levelinfo(p)["level"] if p else PLAYER_MAX_LEVEL
        if (level >= PLAYER_MAX_LEVEL or level > (eff.get("lv") or PLAYER_MAX_LEVEL)
                or eff.get("season") and p["spid"] // 1000000 != eff["season"]):
            return {"result": False, "reason": "ITEM_USE_ERROR"}
        gain_exp(p, eff["exp"], player_need, PLAYER_MAX_LEVEL)
    elif typ == "PLAYER_GROWTH_RESET":  # Player Growth's Reset: the card's points back to me
        p = next((p for p in st["teams"][str(slot)]["players"] if iid(p) == str(req.get("targetid"))), None)
        if p is None or not (p.get("sp") or {}).get("used"):
            return {"result": True}  # nothing to reset: the item stays (the page shuts the game on false)
        csp = coach_sp(coach)
        csp["used"] = max(0, csp["used"] - p.pop("sp")["used"])
    it["remains"] -= 1
    if not it["remains"]:
        coach["items"].remove(it)
    return out


def ep_item_use(item_id, query, body):
    """POST /item/<_id>/use: open one pack -> {result, player: {spid, grade, price}}; USE items
    see use_item."""
    st = _state(); slot = _default_slot(st); coach = my_coach(st); team = st["teams"][str(slot)]
    it = next((i for i in coach.get("items", []) if i["_id"] == item_id and i["remains"] > 0), None)
    req = json.loads(body or b"{}")
    if it is not None and it["itemid"] in ITEMS:
        before = my_teamid(st)
        out = use_item(st, slot, coach, it, req)
        if out["result"]:
            _save(st)
        res = coach_me_resources(st, slot)
        if my_teamid(st) != before:
            # Ganti tim: the Liga screen keeps the /league2/me body it read at login, so dropping
            # the season in use_item is invisible until a restart (LeagueCupProxy.onChangeResource
            # is what rebuilds the calendar and the menu's season front). Push it with the club
            # resource: /coach/me alone only refreshes the squad.
            res += l2_resources(st)
        return _json({**out, "resources": res})
    if it is None or it["itemid"] not in PACKS:
        return _json({"result": False, "reason": "INVALID_ITEM"})
    if len(team["players"]) >= MAX_PLAYERS:
        return _json({"result": False, "reason": "Exceed plyer limit"})  # client shows "squad full"
    pool = pack_pool(it["itemid"])
    draft = PACKS[it["itemid"]][1].get("draft")
    if draft:  # one of the cards picked on the draft screen, each as likely
        try:
            picks = sorted({int(s) for s in req.get("spids") or []})
        except (TypeError, ValueError):
            picks = []
        if len(picks) != draft or not set(picks) <= {s for s, _ in pool}:
            return _json({"result": False, "reason": "ITEM_USE_ERROR"})
        spid = random.choice(picks)
    else:
        spid = random.choices([s for s, _ in pool], [w for _, w in pool])[0]
    g = pack_grade(it["itemid"])
    p = add_player(team, spid, g)
    it["remains"] -= 1
    if not it["remains"]:
        coach["items"].remove(it)
    _save(st)
    return _json({"result": True, "player": {"_id": p["_id"], "spid": spid, "grade": g, "price": card_price(spid, g)},
                  "resources": coach_me_resources(st, slot)})


def ep_draftpack_players(itemid, n, query, body):
    """GET /item/draftpack/<itemid>/players/<n>: the draft pack's n most valuable cards
    [{spid, price}] (the client sets their grade itself)."""
    itemid = int(itemid)
    if not PACKS.get(itemid, ("", {}))[1].get("draft"):
        return _json([])
    g = pack_grades(itemid)[0][0]
    return _json([{"spid": s, "price": card_price(s, g)} for s in draft_top(itemid, int(n))])


def ep_transfer_price_default(grade, query, body):
    """POST /transfer/price/default/<grade> {spids}: Market prices of cards at that grade
    ({prices: [{spid, price}]}; the draft screen's search results outside its list)."""
    spids = []
    for s in json.loads(body or b"{}").get("spids") or []:
        try:
            spids.append(int(s))
        except (TypeError, ValueError):
            pass
    return _json({"prices": [{"spid": s, "price": card_price(s, int(grade))} for s in spids if on_market(s)]})


def ep_static_item(query, body):
    """POST /static/cache/item {itemids} -> {itemid: staticdata} (ItemUtil cache)."""
    ids = []
    for i in json.loads(body or b"{}").get("itemids") or []:
        try:
            ids.append(int(i))
        except (TypeError, ValueError):
            pass
    return _json({str(i): item_def(i) for i in ids if i in (EP_ITEM, ES_ITEM) or i in PACKS or i in ITEMS or i in PACKAGES
                  or is_piece(i)})


# --------------------------------------------------------------------------- #
# Gudang (Item saya > Gudang, ItemDepotTabPage; issue #12): coach["depot"] holds stacks like
# coach["items"]. An Item saya tile (packs, USE items: GeneralInventoryTileItemRenderer
# .isMovableItem) posts /items/itemtodepot {moveitems: [id]}; a Gudang tile posts
# /item/depottoitem/<_id> {} (ItemUtil.checkMovableItemsToInventory checks for room first).
# Whole stacks move. On {result: true} the client GETs /item/depot (an array of coach_items
# entries) and shows DepotItemMoveCompletePopup; otherwise a dialog with `reason`.
# --------------------------------------------------------------------------- #
def stack_move(coach, item_id, src, dst):
    """Move stack item_id from coach[src] to coach[dst], joining a stack of the same item there."""
    it = next((i for i in coach.get(src, []) if i["_id"] == item_id and i["remains"] > 0), None)
    if it is None:
        return False
    coach[src].remove(it)
    same = next((i for i in coach.setdefault(dst, []) if i["itemid"] == it["itemid"]), None)
    if same is None:
        coach[dst].append(it)
    else:
        same["remains"] += it["remains"]
    return True


def depot_reply(st, ok):
    if not ok:  # nothing saved: a refused move changes nothing
        return _json({"result": False, "reason": "Item tidak ditemukan."})
    _save(st)
    slot = _default_slot(st)
    return _json({"result": True, "resources": coach_me_resources(st, slot)
                  + [{"uri": "/item/depot", "body": coach_items(st, slot, "depot")}]})


def ep_item_to_depot(query, body):
    """POST /items/itemtodepot {moveitems: [_id...]}: Item saya -> Gudang (the locker room ticket stays)."""
    st = _state(); coach = my_coach(st)
    moved = [stack_move(coach, str(i), "items", "depot") for i in json.loads(body or b"{}").get("moveitems") or []
             if str(i) != LR_TICKET_ITEM["_id"]]
    return depot_reply(st, moved and all(moved))


def ep_depot_to_item(item_id, query, body):
    """POST /item/depottoitem/<_id> {}: Gudang -> Item saya."""
    st = _state()
    return depot_reply(st, stack_move(my_coach(st), item_id, "depot", "items"))


def ep_item_depot(query, body):
    """GET /item/depot: the Gudang list."""
    st = _state()
    return _json(coach_items(st, _default_slot(st), "depot"))


# --------------------------------------------------------------------------- #
# Daily login reward: the first login of a day (WIB, at PUT /coach/<slot>/default) drops that
# day's reward into the Bag (Item saya > Items, ItemBagTabPage: GET /bag; "Terima" = POST
# /bag/<id>/unpack, "Terima semua" = POST /bag/unpackall {reqUnpackItems}). 7-day cycle on a
# consecutive-login streak; the table is gamedata/daily_rewards.json (admin page edits it).
# Bag entries are event packs (ItemUtil.isEventItempackData: no product, type "event",
# items [{itemid, count}] expanded via /static/cache/item, players [{spid, grade}]).
# --------------------------------------------------------------------------- #
DAILY_FILE = os.path.join(HERE, "gamedata", "daily_rewards.json")
DAILY_DEFAULT = [{"ep": 1000000}, {"ep": 2000000}, {"pack": 28007}, {"ep": 3000000}, {"pack": 28006},
                 {"ep": 5000000}, {"ep": 10000000, "pack": 82214068}]  # day 1..7
WIB = 7 * 3600


def daily_table():
    try:
        with open(DAILY_FILE, encoding="utf-8") as f:
            return json.load(f) or DAILY_DEFAULT
    except (OSError, ValueError):
        return DAILY_DEFAULT


def today_wib(ts=None):
    return time.strftime("%Y-%m-%d", time.gmtime((time.time() if ts is None else ts) + WIB))


def reward_items(reward):
    return ([{"itemid": EP_ITEM, "count": int(reward["ep"])}] if reward.get("ep") else []) + \
           ([{"itemid": int(reward["pack"]), "count": int(reward.get("count") or 1)}] if reward.get("pack") else [])


def daily_note(st, now=None):
    """Today's login reward as an event notification, once a day (user: "daily login belum ada"):
    its toast (EVENT_GET_MESSAGE) and a list entry that opens EventRewardPopup (SystemMessageUtil
    event.reward: details = the event {type daily, opts.dailytype, rewardindex (day - 1),
    messages.popup {name, description}, assets, items}), or None."""
    d, today = my_coach(st).get("daily") or {}, today_wib(now)
    if d.get("last") != today or d.get("noted") == today:
        return None
    d["noted"] = today
    table, n = daily_table(), d["streak"]
    items = [{**it, "staticdata": item_def(it["itemid"])} for it in reward_items(table[(n - 1) % len(table)])]
    return {**note("event", "reward", {
        "type": "daily", "opts": {"dailytype": "continuous"}, "rewardindex": n - 1, "assets": {}, "items": items,
        "title": tr("DAILY.note.title", "Hadiah login harian"),
        "messages": {"popup": {"name": tr("DAILY.note.title", "Hadiah login harian"),
            "description": trf("DAILY.note.description",
                "Login {n} hari berturut-turut. Hadiahnya sudah masuk Bag (Item saya).", n=n)}}},
        now), "stackable": True}


def ep_event_daily(query, body):
    """PUT /events/rewards/daily: InGameEventController asks for it 0-2 minutes into a session and
    when the UTC date turns. Today's login reward if not given yet, and its notification."""
    st = _state()
    daily_login(st)
    n = daily_note(st)
    _save(st)
    if n:
        messenger_push("/inbox/my/notifications/latest", n)
    return _json({"result": True})


# Play time rewards (user: "sama hadiah berapa lama player login"): InGameEventController's "dt"
# event in GET /events: condition.dt {time {beginningat, prevsession (s)}, timeline [s per step],
# endline (s), rewarded}, limit.reward (rounds a day). The client counts prevsession + its clock
# since beginningat (ms, a number: TimerUtil.convertToUTCTime adds -timezone minutes to it, as to
# the server time, so its "UTC" day is the WIB day of /info/server/time's timezone -420; a W3C string
# made an invalid date, read as midnight), starts over at 00:00 WIB (prevsession 0, rewarded 0), and
# once a step of the timeline is passed asks PUT /events/rewards/dt; done = rewarded >= steps x
# limit.reward. The time is the server's play time (note_activity: request gaps up to PLAYTIME_GAP)
# since that WIB day began.
PLAYTIME_FILE = os.path.join(HERE, "gamedata", "playtime_rewards.json")
PLAYTIME_DEFAULT = [{"minutes": 10, "ep": 1000000}, {"minutes": 30, "ep": 3000000}, {"minutes": 60, "pack": 28007}]
DT_EVENTID = 1002


def playtime_table():
    try:
        with open(PLAYTIME_FILE, encoding="utf-8") as f:
            return json.load(f) or PLAYTIME_DEFAULT
    except (OSError, ValueError):
        return PLAYTIME_DEFAULT


def played_today(st, now=None):
    """(my coach's "dt" record, seconds played since 00:00 WIB): its base is the play time then."""
    coach = my_coach(st)
    total = coach.get("playtime", 0) + PLAYTIME["pending"]
    day = today_wib(now)
    if (coach.get("dt") or {}).get("day") != day:
        coach["dt"] = {"day": day, "base": total, "rewarded": 0}
    return coach["dt"], int(total - coach["dt"]["base"])


def dt_event(st, now=None):
    now = time.time() if now is None else now
    d, secs = played_today(st, now)
    table = playtime_table()
    timeline = [int(r["minutes"]) * 60 for r in table]
    return {"eventid": DT_EVENTID, "active": True, "reason": [],
            "condition": {"type": "dt", "timeset": ENHANCE_EVENT["condition"]["timeset"],
                          "targetuser": ENHANCE_EVENT["condition"]["targetuser"],
                          "dt": {"time": {"beginningat": int(now * 1000), "prevsession": secs}, "timeline": timeline,
                                 "endline": timeline[-1], "rewarded": d["rewarded"]}},
            # a step's reward: [{items: [...]}] (InGameDTEventViewer.updateRewardIcon shows
            # reward[step][0].items[0]; a bare item list threw TypeError #1010 entering the lobby)
            "limit": {"reward": 1}, "reward": [[{"items": [{**it, "staticdata": item_def(it["itemid"])} for it in reward_items(r)]}]
                                                for r in table],
            "messages": {"main": {"name": "Hadiah waktu bermain", "description": "Main " + ", ".join(
                f"{r['minutes']}" for r in table) + " menit hari ini (sejak 00:00 WIB): tiap target memberi hadiah ke Bag."}}}


def events_body(st):
    return {"events": [ENHANCE_EVENT, dt_event(st)] if st.get("coaches") else [ENHANCE_EVENT]}


def ep_events(query, body):
    st = _state()
    # out = events_body(st)
    out = {} # TODO: 暂时禁用累计时长活动
    _save(st)
    return _json(out)


def ep_event_dt(query, body):
    """PUT /events/rewards/dt: the next step's reward once its time is played (2 minutes' slack: the
    client counts its own clock), then the event as it is now."""
    st, now = _state(), time.time()
    d, secs = played_today(st, now)
    table = playtime_table()
    i = d["rewarded"]
    ok = i < len(table) and secs + 120 >= int(table[i]["minutes"]) * 60
    n = None
    if ok:
        d["rewarded"] = i + 1
        items = reward_items(table[i])
        bag_add(st, trf("BAG.playtime.title", "Hadiah main {minutes} menit", minutes=table[i]["minutes"]), items,
                msg=trf("BAG.playtime.msg", "Kamu sudah main {minutes} menit hari ini.", minutes=table[i]["minutes"]))
        n = {**note("event", "reward", {
            "type": "dt", "opts": {}, "rewardindex": i, "assets": {}, "title": "Hadiah waktu bermain",
            "items": [{**it, "staticdata": item_def(it["itemid"])} for it in items],
            "messages": {"popup": {"name": "Hadiah waktu bermain", "description":
                f"Main {table[i]['minutes']} menit hari ini. Hadiahnya sudah masuk Bag (Item saya)."}}}, now), "stackable": True}
    out = events_body(st)
    _save(st)
    if n:
        messenger_push("/inbox/my/notifications/latest", n)
    return _json({"result": ok, "resources": [{"uri": "/events", "body": out}]})


def bag_add(st, title, items=(), players=(), msg=""):
    # The gift detail popup shows the player card's level via levelinfo.level, so store it
    # the same way owned_team() does (level 1 by default) instead of leaving the client undefined.
    entry = {"_id": new_iid(), "title": title, "msg": msg, "items": list(items),
             "players": [{**p, "levelinfo": player_levelinfo(p)} for p in players],
             "createdat": int(time.time())}
    my_coach(st).setdefault("bag", []).append(entry)
    return entry


def daily_login(st, now=None):
    """Grant today's reward once per WIB day; returns the new bag entry or None."""
    now = time.time() if now is None else now
    d = my_coach(st).setdefault("daily", {"last": "", "streak": 0, "total": 0})
    if d["last"] == today_wib(now):
        return None
    d["streak"] = d["streak"] + 1 if d["last"] == today_wib(now - 86400) else 1
    d["total"] += 1
    d["last"] = today_wib(now)
    table, n = daily_table(), d["streak"]
    return bag_add(st, trf("DAILY.login.title", "Hadiah login harian - hari ke-{n}", n=n),
                   reward_items(table[(n - 1) % len(table)]),
                   msg=trf("DAILY.login.msg",
                           "Login {n} hari berturut-turut. Login lagi besok untuk hadiah hari ke-{next}.",
                           n=n, next=n + 1))


@functools.lru_cache(maxsize=1)
def season_names():
    """{season: label} from CHATTING_SEASON_HEADER_<season> in the server language pack."""
    src = asset_path(LANG_PACK)
    d = client_json(src, LANG_ENTRY) if src else {}
    return {int(k.rsplit("_", 1)[1]): v for k, v in d.items()
            if k.startswith("CHATTING_SEASON_HEADER_") and k.rsplit("_", 1)[1].isdigit()}


def bag_list(st):
    out = []
    names = season_names()
    for e in my_coach(st).get("bag", []):
        icon = next((PACKS.get(i["itemid"], ("", {}))[1].get("icon", i["itemid"])
                     for i in e["items"] if i["itemid"] != EP_ITEM), EP_ITEM)
        # ShopItemDescription.MakeEventItemDesc tooltip: msg = text, date (W3C) = "Tanggal diterima"
        players = [{**p, "levelinfo": player_levelinfo(p),
                    "seasonname": names.get(p["spid"] // 1000000, str(p["spid"] // 1000000))}
                   for p in e["players"]]
        # Gifts sent before the admin texts were localized still carry the Indonesian literals.
        title, msg = e["title"], e.get("msg") or tr("BAG.default.msg", "Hadiah dari server.")
        if title == "Hadiah admin":
            title = tr("BAG.admin.title", "Hadiah admin")
        elif title.startswith("Pemain: "):
            title = tr("BAG.gift_player", "Pemain: {0}").format(title[len("Pemain: "):])
        if msg == "Hadiah dari admin server.":
            msg = tr("BAG.admin.msg", "Hadiah dari admin server.")
        out.append({"_id": e["_id"], "id": e["_id"], "type": e.get("type", "event"), "title": title,
                    "msg": msg, "date": w3c(e["createdat"]),
                    "items": e["items"], "players": players, "bundleicon": icon})
    return out


def bag_apply(st, entry):
    """Credit a bag entry: EP, packs and items to Item saya, players to the club."""
    coach = my_coach(st); team = st["teams"][str(_default_slot(st))]
    for it in entry["items"]:
        if it["itemid"] == EP_ITEM:
            add_ep(st, it["count"])
        elif it["itemid"] in PACKS or it["itemid"] in ITEMS:
            inventory_add(coach, it["itemid"], it["count"])
    for p in entry["players"]:
        add_player(team, p["spid"], p.get("grade", 1), (p.get("levelinfo") or {}).get("level", 1))
    coach["bag"].remove(entry)


# Manager level rewards (issue #35: "When level up got nothing", FO3's table at
# fifaaddict.com/fo3level_rewards.php): the EP and items of every level 2..100 go to the Bag
# ("Hadiah naik level") as the manager reaches it. The post-match screen shows them in its level-up
# popup (PostMatchRewardDefaultScene.showCoachLevelUpPopup: GET /coach/me/level/reward, a list of
# item tiles; CoachLevelUpPopup) and the coming levels' behind its info icon (setLevelUpRewards:
# GET /static/db/REWARDS/coachlevelup {"<level>": {coachlevel, items}}, CoachLevelUpRewardsPopup).
# Items this server has no use for are left out (staff packs, Red Ball, locker room and reward boost
# coupons, EXP transfer); the EXP capsules are the nearest of ours (LV5 1,000, LV7 5,000, LV10 the
# LV.10 one, LV17+ Max). EP follows the Ekonomi tab's player prices, like the missions'.
LEVEL_EP = (50_000,) * 6 + (60_000, 70_000, 80_000, 90_000, 110_000, 120_000, 130_000, 140_000, 150_000, 160_000,
            170_000, 180_000, 200_000, 210_000, 220_000, 230_000, 240_000, 260_000, 270_000, 280_000, 300_000,
            310_000, 330_000, 340_000, 360_000, 380_000, 390_000, 410_000, 430_000, 450_000, 470_000, 500_000,
            520_000, 540_000, 560_000, 590_000, 610_000, 640_000, 670_000, 690_000, 720_000, 800_000, 900_000,
            1_000_000, 1_100_000, 1_200_000, 1_300_000, 1_400_000, 990_000, 1_030_000, 1_070_000, 1_120_000,
            *range(1_900_000, 4_000_000, 100_000), *range(4_900_000, 19_000_000, 1_000_000),
            *range(20_900_000, 29_000_000, 2_000_000))  # levels 2..100
_TOP300, _TOP100, _BEST50, _BEST30, _BEST20, _BEST10, _BEST7 = 82214007, 98000001, 98000002, 8223562, 98000003, 98000004, 98000005
_DF70, _MF70, _FW70, _B30P5, _B20P5, _B7P5 = 98000006, 98000007, 98000008, 98000009, 98000010, 98000011
_SIM, _TEAM, _ALL = 2001, 3001, 92000000
LEVEL_ITEMS = {  # level: ((itemid, count), ...); the levels left out give EP only
    2: ((_TOP300, 2), (_ALL, 5), (_SIM, 3)), 3: ((_TOP100, 2), (_ALL, 5)), 4: ((_TOP300, 2), (_SIM, 3)),
    5: ((_TOP300, 2), (_TEAM, 1)), 6: ((_TOP300, 2), (_SIM, 3)), 7: ((_TOP300, 2), (6001, 2)), 8: ((_TOP300, 2),),
    9: ((_TOP300, 2),), 10: ((_TOP100, 1), (_SIM, 20), (_TEAM, 1)), 11: ((_TOP100, 1), (6002, 2)),
    12: ((_TOP100, 1), (28004, 1), (6004, 2)), 13: ((_TOP100, 1), (28002, 1)), 14: ((_TOP100, 1), (28003, 1)),
    15: ((_TOP100, 1), (28001, 1)), 16: ((_TOP100, 1), (8223603, 1)), 17: ((_TOP100, 1), (8223603, 1)),
    18: ((_TOP100, 2), (8223603, 2)), 41: ((_BEST30, 5), (_DF70, 3)), 43: ((_BEST30, 6), (_DF70, 3)),
    44: ((_BEST30, 6), (_MF70, 3)), 45: ((_BEST10, 1), (_MF70, 3)), 46: ((_BEST10, 1), (_MF70, 3)),
    47: ((_BEST10, 1), (_FW70, 3)), 48: ((_BEST10, 1), (_FW70, 3)), 49: ((_BEST10, 1), (_FW70, 3)),
    51: ((_BEST10, 1),), 52: ((_BEST10, 2),), 53: ((_BEST10, 2),), 54: ((_BEST10, 2),), 55: ((_BEST10, 2),),
    60: ((_BEST10, 2), (98000012, 3), (_BEST50, 5)), 61: ((_BEST10, 2), (98000013, 3), (_BEST50, 6)),
    62: ((_BEST10, 2), (_BEST50, 8)), 63: ((_BEST7, 2), (45004, 2)), 64: ((_BEST7, 2), (45004, 2)),
    65: ((_BEST7, 2), (45004, 4)), 66: ((_BEST7, 2), (45004, 4), (_SIM, 20)), 67: ((_BEST7, 2), (45004, 5)),
    68: ((_BEST7, 2), (98000014, 1), (45004, 5)), 69: ((_BEST7, 2), (_BEST50, 4)), 70: ((_BEST7, 2), (_BEST50, 4)),
    71: ((_BEST7, 2), (_BEST50, 4)), 72: ((_BEST7, 2), (_BEST50, 5)), 73: ((_BEST7, 2), (_BEST30, 5)),
    74: ((_BEST7, 2), (_BEST30, 5)), 75: ((_BEST7, 2), (_BEST30, 5)), 76: ((_BEST7, 2), (_BEST30, 6)),
    77: ((_BEST7, 2), (_BEST30, 6), (_SIM, 20)), 78: ((_BEST7, 2), (_BEST30, 7)), 79: ((_B30P5, 2), (_BEST50, 1)),
    80: ((_B30P5, 2), (_BEST50, 2)), **{lv: ((_B20P5, 2),) for lv in range(81, 100)},
    90: ((_B20P5, 2), (6003, 1)), 93: ((_B20P5, 2), (6003, 1)), 100: ((_B7P5, 1), (6003, 1)),
}


def level_reward_items(level):
    """[{itemid, count}] of reaching manager level `level`: its EP (x the player price setting),
    then its items (one the admin page removed is skipped)."""
    ep = int(LEVEL_EP[level - 2] * ECONOMY["players"]) if 2 <= level <= len(LEVEL_EP) + 1 else 0
    return ([{"itemid": EP_ITEM, "count": ep}] if ep else []) + \
           [{"itemid": i, "count": n} for i, n in LEVEL_ITEMS.get(level, ()) if i in PACKS or i in ITEMS]


def coach_gain_exp(st, n):
    """gain_exp for my manager: each level he reaches puts its reward in the Bag and in the
    level-up popup's list (coach["levelreward"])."""
    coach = my_coach(st)
    prev, cur = gain_exp(coach, n, coach_need, COACH_MAX_LEVEL)
    for level in range(prev["level"] + 1, cur["level"] + 1):
        items = level_reward_items(level)
        if items:
            bag_add(st, trf("BAG.coachlevel.title", "Hadiah naik level Lv.{level}", level=level), items,
                    msg=trf("BAG.coachlevel.msg", "Level manajer naik ke {level}.", level=level))
            coach.setdefault("levelreward", []).extend(items)
    return prev, cur


def ep_level_reward(query, body):
    """GET /coach/me/level/reward: what the last level-ups gave (summed by item), once."""
    st = _state()
    got = my_coach(st).pop("levelreward", [])
    if got:
        _save(st)
    total = {}
    for it in got:
        total[it["itemid"]] = total.get(it["itemid"], 0) + it["count"]
    return _json([{"itemid": i, "count": n, "staticdata": item_def(i)} for i, n in total.items()])


def ep_level_reward_table(query, body):
    """GET /static/db/REWARDS/coachlevelup: every level's reward, for the coming levels' list."""
    return _json({str(lv): {"coachlevel": lv, "items": [{**it, "staticdata": item_def(it["itemid"])}
                                                        for it in level_reward_items(lv)]}
                  for lv in range(2, COACH_MAX_LEVEL + 1)})


# --------------------------------------------------------------------------- #
# Staff (user: "Aktifkan kembali staff", fifaaddict.com/fo3staff.php): Tim > Manajemen Staff and its
# tabs Staff yang dimiliki (the role frames), Latihan (upgrade), Rekrut (packs) and Pembinaan
# (study). CoachProxy reads it all from /coach/me team (staff_team) once the account has
# features.teammanagement.staffmanagement, and /static/db/STAFF (staff_static) once at boot. A
# staff in a role frame with contract left (life, in matches) boosts the starters of its position
# group, a MEDICAL, PREMIUM or FRONT one every starter: the client adds it to its squad lists
# (TeamColorController.applyStaffBoostStat; xi_ratings does the same for summary.ovr) and native
# recomputes it in a match from side.team.staffroles + staffs (0x93e230, which checks neither
# contract nor status: match_side sends the working ones only). Names and the pools of boost
# 1 / 2 / 3 are fifaaddict's (its ids 10xx..40xx and 9117..9122 are the client's 11xx..41xx and
# 9500..9505, the set the client cache has pictures of). Garena's grades, EXP, fees and contracts
# are lost: the numbers below are the server's own. "Boost mental status" (condition) is left out:
# the client leaves it to the server, and native's scale for a player's condition is unknown.
STAFF_FIT = ("MEDICAL", "PREMIUM", "FRONT")  # boost every starter (the others: their own group)
_SB3 = {"FW": "ballcontrol reactions finishing sprintspeed strength positioning acceleration",
        "MF": "dribbling shortpassing strength sprintspeed reactions acceleration positioning",
        "DF": "strength positioning reactions sprintspeed acceleration", "GK": "gkdiving gkpositioning gkreflexes",
        "FRONT": "jumping finishing strength agility acceleration"}
_SHEAD = (  # 9021..9033 (fifaaddict's made-up-name twins of 9001..9013): boost 1, boost 2 pool
    ("strength", "sprintspeed penalties finishing shotpower freekickaccuracy"),
    ("sprintspeed", "longpassing shortpassing crossing agility acceleration"),
    ("sprintspeed", "dribbling ballcontrol agility curve acceleration"),
    ("longpassing", "headingaccuracy jumping positioning longshots vision"),
    ("reactions", "positioning aggression jumping interceptions curve"),
    ("strength", "slidingtackle interceptions vision positioning longpassing"),
    ("finishing", "positioning volleys shotpower freekickaccuracy agility"),
    ("aggression", "standingtackle longpassing jumping headingaccuracy ballcontrol"),
    ("standingtackle", "slidingtackle positioning vision jumping headingaccuracy"),
    ("headingaccuracy", "positioning volleys jumping agility reactions"),
    ("ballcontrol", "shortpassing longpassing vision dribbling freekickaccuracy"),
    ("longshots", "crossing marking vision interceptions longpassing"),
    ("shotpower", "standingtackle aggression interceptions crossing longpassing"))
_SFRONT = (  # 9500..9505 (fifaaddict 9117..9122): boost 1 pool, boost 2 pool
    ("shotpower finishing jumping volleys aggression strength positioning reactions",
     "longshots volleys vision shotpower aggression finishing dribbling ballcontrol positioning reactions stamina balance curve"),
    ("marking interceptions reactions sprintspeed acceleration slidingtackle standingtackle dribbling",
     "longpassing shortpassing aggression marking crossing interceptions dribbling ballcontrol reactions stamina balance slidingtackle standingtackle"),
    ("longshots agility ballcontrol reactions stamina sprintspeed acceleration vision",
     "longpassing longshots vision shortpassing aggression finishing dribbling ballcontrol positioning reactions stamina balance agility"),
    ("ballcontrol balance agility interceptions reactions marking slidingtackle standingtackle",
     "jumping aggression strength positioning headingaccuracy longpassing interceptions vision shortpassing dribbling ballcontrol agility"),
    ("finishing dribbling ballcontrol positioning reactions sprintspeed strength acceleration",
     "longshots jumping volleys vision headingaccuracy shortpassing aggression shotpower dribbling ballcontrol positioning stamina strength"),
    ("longpassing vision shortpassing positioning balance dribbling ballcontrol agility",
     "longpassing longshots vision shortpassing aggression reactions dribbling ballcontrol positioning stamina balance agility"))


def _staff_kind(pos, first, b1s, b2s, b3, expect=1):
    """{stfid: (position, (boost 1, 2, 3 pools), gradeexpect id)} of the staff first, first + 1, ...
    (b1s: each one's boost 1 pool; b2s: (pool, how many staff in a row have it), ...)."""
    b2 = [p.split() for p, n in b2s for _ in range(n)]
    return {first + i: (pos, (tuple(b.split()), tuple(b2[i]), tuple(b3.split())), expect) for i, b in enumerate(b1s)}


# stfid: (position, (boost 1, 2, 3 pools), gradeexpect id); a helper (Staff pembantu, only ever an
# upgrade material) has no pools
STAFF_CATALOGUE = {
    **_staff_kind("FW", 1101, ("dribbling", "dribbling", "freekickaccuracy", "shotpower", "crossing") * 2,
                  (("longpassing longshots jumping volleys vision", 5), ("shortpassing agility headingaccuracy aggression", 5)), _SB3["FW"]),
    **_staff_kind("MF", 2101, ("longpassing", "standingtackle", "ballcontrol", "longshots", "aggression", "freekickaccuracy") * 2,
                  (("headingaccuracy finishing marking vision", 6), ("shotpower crossing interceptions", 6)), _SB3["MF"]),
    **_staff_kind("DF", 3101, ("marking", "standingtackle", "slidingtackle", "interceptions", "jumping", "shortpassing",
                               "headingaccuracy") * 2,
                  (("aggression longpassing crossing", 7), ("dribbling ballcontrol vision", 7)), _SB3["DF"]),
    **_staff_kind("GK", 4101, ("gkhandling", "gkkicking") * 2, (("jumping longpassing", 2), ("positioning reactions", 2)), _SB3["GK"]),
    **_staff_kind("MEDICAL", 5001, ("stamina", "balance"), (("stamina balance", 2),), "stamina balance"),
    **_staff_kind("MEDICAL", 9507, ("sprintspeed", "jumping", "dribbling", "agility", "reactions"), (("stamina balance", 5),),
                  "stamina balance ovr", expect=2),
    **_staff_kind("PREMIUM", 9021, [b for b, _ in _SHEAD], [(p, 1) for _, p in _SHEAD], "ovr", expect=2),
    **_staff_kind("FRONT", 9500, [b for b, _ in _SFRONT], [(p, 1) for _, p in _SFRONT], _SB3["FRONT"]),
    **{4901 + i: (pos, None, 1) for i, pos in enumerate(("FW", "MF", "DF", "GK", "MEDICAL"))},
}
STAFF_SLOTS = ("FW", "MF", "DF", "PREMIUM", "GK", "MEDICAL", "FRONT")  # role frames role00..06 (role03: the centre), all open
STAFF_MAX_GRADE, STAFF_LIFE, STAFF_MAX = 10, 50, 30  # half stars; contract matches (config.max_staff_life); staff a manager keeps
STAFF_GRADEUP = tuple(100 * g for g in range(1, STAFF_MAX_GRADE))  # EXP from grade g to g + 1 (exptable gradeupto)
# what reaching grade g adds to boosts 1 / 2 / 3 (gradeexpect): boost 1 +1 a grade (1 at 0.5 star,
# 10 at 5 stars, as the one figure found: a fitness coach's stamina +9 at 4.5 and +10 at 5 stars),
# boost 2 from 1.5 stars (+1 every other grade, 4), boost 3 from 3 stars (3); an OVR boost 3 (head
# coaches, the special fitness coaches; OVR is every stat) +1 at 3 and at 5 stars only
STAFF_EXPECT = {1: {g: (1, g % 2, int(g >= 6 and g % 2 == 0)) for g in range(2, STAFF_MAX_GRADE + 1)},
                2: {g: (1, g % 2, int(g in (6, 10))) for g in range(2, STAFF_MAX_GRADE + 1)}}
STAFF_MATERIAL_EXP = (30, 50, 80, 120)  # x the material's grade: other position, same, a helper of another, of the same
STAFF_ENHANCE_EP = 2_000  # x the material's grade (enhancefee)
STAFF_JACKPOT = (0.1, 0.5)  # chance of Latihan's bonus EXP, and its size (x the materials' EXP)
STAFF_CONTRACT_EP = 100  # x grade, per match a recontract adds
_ALL5, _ALL7 = ("FW", "MF", "DF", "GK", "MEDICAL"), ("FW", "MF", "DF", "GK", "MEDICAL", "FRONT", "PREMIUM")
# Rekrut: recruitid: (STAFFPACK_NAME_n, STAFFPACK_DESC_n, EP, positions, grades, helper chance,
# staff whose picture the tile shows without one of its own, icon: the tile's picture
# externalAssets/shop/<icon>.png, issue #41's pack art: drop it in OWN_ASSETS). The client's names and
# descriptions do not pair by number (DESC_2 is the FW pack's text, DESC_5 the ALL one's); 8 and 10
# are test data.
STAFF_PACKS = {
    2: (2, 5, 50_000, _ALL5, (2, 5), 0.2, 2103, "broall"), 3: (3, 2, 50_000, ("FW",), (2, 5), 0.2, 1105, "brofw"),
    4: (4, 3, 50_000, ("MF",), (2, 5), 0.2, 2103, "bromf"), 5: (5, 4, 50_000, ("DF",), (2, 5), 0.2, 3108, "brodf"),
    6: (6, 6, 50_000, ("GK",), (2, 5), 0.2, 4103, "brogk"), 7: (7, 7, 150_000, _ALL5, (3, 6), 0.2, 3108, "silall"),
    13: (13, 13, 300_000, ("MEDICAL",), (2, 6), 0, 9507, "medical"),
    9: (9, 9, 600_000, _ALL7, (2, 10), 0.2, 9027, "goldall"),
    11: (11, 11, 1_500_000, ("FRONT",), (6, 10), 0, 9501, "position"),
    12: (12, 12, 3_000_000, ("MEDICAL", "FRONT", "PREMIUM"), (6, 10), 0, 9027, "goldall")}
# the free row: ALL staff pack (0.5~2.0 star) once a day for logging in, once for 3 matches played
STAFF_FREE_ID, STAFF_FREE_MATCHES = 1, 3
STAFF_FREE_PACK = (1, 1, 0, _ALL5, (1, 4), 0.2, 1105, "staffpack_2103")
STAFF_PACK_PICTURES = {p[7]: p[6] for p in (STAFF_FREE_PACK, *STAFF_PACKS.values())}  # icon: stfid (asset_path)
STAFF_OPEN_MAX = 10  # staff one Rekrut buys at most (the count list; issue #41: 10 at once)
# Pembinaan (STAFF_STUDY_LOCAINFO01..06): lid: (boost it changes, None = Europe's random +1..3 on one,
# positions, lowest grade, EP, matches). Each repeat at a place doubles its fee, up to the max.
STAFF_STUDY = {"1": (0, ("FW", "DF"), 1, 20_000, 5), "2": (0, ("MF",), 1, 20_000, 5),
               "3": (1, ("MF", "DF"), 3, 30_000, 5), "4": (1, ("FW",), 3, 30_000, 5),
               "5": (2, ("FW", "MF", "DF", "GK", "MEDICAL", "FRONT"), 6, 50_000, 5), "6": (None, _ALL7, 1, 50_000, 10)}
STAFF_STUDY_FEE_X, STAFF_STUDY_FEE_MAX = 2, 1_000_000


def staff_ep(n):
    """EP of a staff price, on the Ekonomi tab's player price setting."""
    return nice_price(n * ECONOMY["players"])


def staff_helper(s):
    return STAFF_CATALOGUE[s["stfid"]][1] is None


def staff_grow(s, g, rng=random):
    """s reaches grade g: its boosts grow by gradeexpect, and a new one takes a stat of its pool."""
    s["grade"] = g
    pos, pools, expect = STAFF_CATALOGUE[s["stfid"]]
    for k, n in enumerate(STAFF_EXPECT[expect][g] if pools else ()):
        if n and k < len(s["effect"]):
            s["effect"][k]["amount"] += n
        elif n:
            s["effect"].append({"effect": rng.choice(pools[k]), "amount": n})


def staff_make(sid, grade, rng=random):
    """A new staff sid of grade `grade`, its boosts grown from 0.5 star."""
    s = {"_id": new_iid(), "stfid": sid, "grade": 1, "exp": 0, "life": STAFF_LIFE, "status": None,
         "effect": [{"effect": rng.choice(STAFF_CATALOGUE[sid][1][0]), "amount": 1}] if STAFF_CATALOGUE[sid][1] else []}
    for g in range(2, grade + 1):
        staff_grow(s, g, rng)
    return s


def staff_new(pack, rng=random):
    """A staff out of a Rekrut pack: one of its positions, a staff of it (or that position's helper),
    a grade of its range (each half star up 0.6 times as likely)."""
    positions, (lo, hi), helper = pack[3], pack[4], pack[5]
    pos = rng.choice(positions)
    ids = [i for i, c in STAFF_CATALOGUE.items() if c[0] == pos and c[1]]
    helpers = [i for i, c in STAFF_CATALOGUE.items() if c[0] == pos and not c[1]]
    sid = helpers[0] if helpers and rng.random() < helper else rng.choice(ids)
    return staff_make(sid, rng.choices(range(lo, hi + 1), [0.6 ** (g - lo) for g in range(lo, hi + 1)])[0], rng)


def staff_gain(s, n, rng=random):
    """n EXP into s (Latihan): each grade it reaches grows its boosts; at 5 stars EXP stays 0."""
    s["exp"] += n
    while s["grade"] < STAFF_MAX_GRADE and s["exp"] >= STAFF_GRADEUP[s["grade"] - 1]:
        s["exp"] -= STAFF_GRADEUP[s["grade"] - 1]
        staff_grow(s, s["grade"] + 1, rng)
    if s["grade"] >= STAFF_MAX_GRADE:
        s["exp"] = 0


def staff_out(s):
    """A staff as coach.team.staffs holds it. Never `id`: the client names it (commonname, a
    language key) only without one; effect must be an array or the whole coach feed stops."""
    pos, pools, _ = STAFF_CATALOGUE[s["stfid"]]
    g = s["grade"]
    return {"_id": s["_id"], "stfid": s["stfid"], "commonname": f"STAFF_NAME_{s['stfid']}", "position": pos, "grade": g,
            "exp": s["exp"], "gradeupto": STAFF_GRADEUP[g - 1] if g < STAFF_MAX_GRADE else 0, "life": s["life"],
            "status": s.get("status"), "material": not pools, "effect": [dict(e) for e in s["effect"]],
            **({"study": copy.deepcopy(s["study"])} if s.get("study") else {})}


def staff_slots(raw):
    """The staff _id in each role frame (None: empty)."""
    return (list(raw.get("staffslots") or []) + [None] * len(STAFF_SLOTS))[:len(STAFF_SLOTS)]


def staff_team(raw):
    """The staff fields of my coach.team: staffroles = one entry per role frame of role set 1
    (staffroleidx; nothing in the client switches sets), staffsmc = my matches played (a study is
    done matchcount of them after its mcdate)."""
    return {"staffs": [staff_out(s) for s in raw.get("staffs") or []], "staffroleidx": 1, "maxstaff": STAFF_MAX,
            "staffroles": [{"roleidx": 1, "slotidx": i + 1, "open": True, "staffid": sid}
                           for i, sid in enumerate(staff_slots(raw))],
            "staffsmc": int(raw.get("staffsmc") or 0)}


def staff_working(team):
    """The staffs (staff_out) of a team's role frames that work: appointed, with contract left."""
    by, out = {s["_id"]: s for s in team.get("staffs") or []}, {}
    for r in team.get("staffroles") or []:
        s = by.get(r.get("staffid"))
        if s and s.get("status") == "appointed" and s.get("life", 0) > 0:
            out[s["_id"]] = s
    return list(out.values())


def staff_stat(s):
    """{stat: boost} of a staff (CoachProxy.staffStatCheck)."""
    out = {}
    for e in s["effect"]:
        out[e["effect"]] = out.get(e["effect"], 0) + e["amount"]
    return out


def staff_match(team):
    """side.team staffroles + staffs of my match side: the working staff only, each with its stat;
    both lists the same length (native walks staffroles up to len(staffs))."""
    work = staff_working(team)
    return {"staffroles": [{"roleidx": 1, "slotidx": i + 1, "open": True, "staffid": s["_id"]} for i, s in enumerate(work)],
            "staffs": [dict(s, stat=staff_stat(s)) for s in work]}


def staff_static():
    """/static/db/STAFF, cached by the client from boot. Without `study` CoachProxy skips config
    (maxstaff stays 0); stafflist must hold every stfid once a staff exists (else the coach feed
    throws); Latihan predicts from exptable / materialexp / enhancefee / gradeexpect (staff_gain and
    ep_staff_enhance agree); a study place's location must be a frame of the Pembinaan map."""
    grades = range(1, STAFF_MAX_GRADE + 1)
    return {"config": {"max_staff_open_count": STAFF_OPEN_MAX, "max_staff_life": STAFF_LIFE, "default_staff_count": STAFF_MAX,
                       "max_staff_studyfee": staff_ep(STAFF_STUDY_FEE_MAX), "multiply_study_fee": STAFF_STUDY_FEE_X},
            "slots": {"1": [{"slot": i + 1, "position": p, "enabled": True, "lv": 0} for i, p in enumerate(STAFF_SLOTS)]},
            "stafflist": {str(i): {"material": not c[1], "enablemax": False, "expectid": c[2]} for i, c in STAFF_CATALOGUE.items()},
            "exptable": {str(g): {"totalexp": sum(STAFF_GRADEUP[:g - 1]), "gradeupto": (STAFF_GRADEUP + (0,))[g - 1]} for g in grades},
            "materialexp": {str(g): [n * g for n in STAFF_MATERIAL_EXP] for g in grades},
            "enhancefee": {str(g): {"fee": staff_ep(STAFF_ENHANCE_EP * g)} for g in grades},
            "gradeexpect": {str(e): {str(g): {"effects": list(v)} for g, v in t.items()} for e, t in STAFF_EXPECT.items()},
            "study": {lid: {"location": f"LOCATION_NAME_0{lid}", "grade": g, "fee": staff_ep(fee), "matchcount": n,
                            "position": list(pos), "boosttype": "enhance" if k is None else "change",
                            "effectstring": f"STAFF_STUDY_EXPECTATION0{4 if k is None else k + 1}"}
                      for lid, (k, pos, g, fee, n) in STAFF_STUDY.items()}}


def my_staff(st):
    """(my raw team, its staff list)."""
    team = st["teams"][str(_default_slot(st))]
    return team, team.setdefault("staffs", [])


def staff_find(staffs, sid):
    return next((s for s in staffs if s["_id"] == sid), None)


def staff_reply(st, **extra):
    """A staff change: the screens redraw from the /coach/me resource only."""
    return _json({"result": True, **extra, "resources": coach_me_resources(st, _default_slot(st))})


def staff_fail(reason):
    """reason is a language key the screens show (never DEFCON_ENTIRE_USER: a connection error)."""
    return _json({"result": False, "reason": reason})


def staff_free_state(team, now=None):
    """Today's free Rekrut pack {day, matches, claimed}, new at WIB midnight ("Reset setiap hari 0")."""
    if (team.get("staffrecruit") or {}).get("day") != today_wib(now):
        team["staffrecruit"] = {"day": today_wib(now), "matches": 0, "claimed": []}
    return team["staffrecruit"]


def ep_staff_recruit_list(query, body):
    """GET /staff/recruit: a top-level array; "free" rows show one line per eventlist key (an object:
    STAFF_FREEPACK_<KEY>_*), whose enable is the button."""
    st = _state()
    team = st["teams"].get(str(_default_slot(st)))
    if team is None:
        return _json([])
    f = staff_free_state(team)
    row = lambda rid, p, kind: {"recruitid": rid, "recruittype": kind, "icon": p[7],
                                "staffpack_name": f"STAFFPACK_NAME_{p[0]}", "staffpack_desc": f"STAFFPACK_DESC_{p[1]}"}
    n = min(f["matches"], STAFF_FREE_MATCHES)
    return _json([dict(row(rid, p, "normal"), ep=staff_ep(p[2]), item=0) for rid, p in STAFF_PACKS.items()] + [
        dict(row(STAFF_FREE_ID, STAFF_FREE_PACK, "free"), eventlist={
            "login": {"count": 1, "targetcount": 1, "enable": "login" not in f["claimed"]},
            "pcmatch": {"count": n, "targetcount": STAFF_FREE_MATCHES,
                        "enable": n >= STAFF_FREE_MATCHES and "pcmatch" not in f["claimed"]}})])


def ep_staff_recruit(rid, query, body):
    """POST /staff/recruit/<recruitid> {feetype: "ep"} or {eventtype: login | pcmatch}: one staff
    (the popup asks once per card), appended last: the popup shows staffs[length - 1] when the
    /coach/me resource comes, and stalls with no way out if a "result: true" brings none."""
    req = json.loads(body or b"{}")
    st = _state(); team, staffs = my_staff(st)
    if len(staffs) >= STAFF_MAX:
        return staff_fail("ITEM_INVENTORY_ERROR_STAFF_FULL_INFO")
    if int(rid) == STAFF_FREE_ID:
        f, k = staff_free_state(team), req.get("eventtype")
        if k not in ("login", "pcmatch") or k in f["claimed"] or (k == "pcmatch" and f["matches"] < STAFF_FREE_MATCHES):
            return staff_fail("STAFF_GET_FREEPACKCOMPLETE")
        f["claimed"].append(k)
        pack = STAFF_FREE_PACK
    else:
        pack = STAFF_PACKS.get(int(rid))
        if pack is None:
            return staff_fail("ITEM_USE_ERROR")
        if my_coach(st).get("ep", START_EP) < staff_ep(pack[2]):
            return staff_fail("STAFF_NOT_ENOUGH_GAMEMONEY")
        add_ep(st, -staff_ep(pack[2]))
    staffs.append(staff_new(pack))
    _save(st)
    return staff_reply(st)


def ep_staff_appoint(sid, query, body):
    """PUT /staff/appoint/<_id> {slot}: into role frame slot (1-based) of its position, taking the
    place of the one there; DELETE: out of its frame. The frames redraw from the resource only."""
    req = json.loads(body or b"{}")
    st = _state(); team, staffs = my_staff(st)
    s, slots = staff_find(staffs, sid), staff_slots(team)
    if s is None:
        return staff_fail("ITEM_USE_ERROR")
    if req.get("_method") == "DELETE":
        team["staffslots"], s["status"] = [None if x == sid else x for x in slots], None
        _save(st)
        return staff_reply(st, staffid=sid)
    i = int(req.get("slot") or 0) - 1
    if not 0 <= i < len(STAFF_SLOTS) or staff_helper(s) or s.get("status") == "studying" \
            or STAFF_CATALOGUE[s["stfid"]][0] != STAFF_SLOTS[i]:
        return staff_fail("ITEM_USE_ERROR")
    prev = staff_find(staffs, slots[i]) if slots[i] != sid else None
    slots = [None if x == sid else x for x in slots]
    if prev:
        prev["status"] = None
    slots[i], s["status"], team["staffslots"] = sid, "appointed", slots
    _save(st)
    who = lambda x: {"_id": x["_id"], "id": x["_id"], "status": x["status"]}
    return staff_reply(st, appointed={"appointedstaff": who(s), "prevstaff": prev and who(prev)})


def ep_staff_fire(sid, query, body):
    """DELETE /staff/<_id>: Hapus (offered for a staff with nothing to do only)."""
    req = json.loads(body or b"{}")
    st = _state(); _, staffs = my_staff(st)
    s = staff_find(staffs, sid)
    if req.get("_method") != "DELETE" or s is None or s.get("status"):
        return staff_fail("ITEM_USE_ERROR")
    staffs.remove(s)
    _save(st)
    return staff_reply(st)


def staff_contract_fee(s):
    return staff_ep(STAFF_CONTRACT_EP * s["grade"] * (STAFF_LIFE - s["life"]))


def ep_staff_recontract_preview(query, body):
    """PUT /staff/recontract/preview {staffs: [_id]}: each one's fee back to a full contract (the
    popup reads boost without a guard; no VIP or PC discount here). Also after Rank and quick
    matches, for staff with 5 matches or fewer left."""
    ids = set(json.loads(body or b"{}").get("staffs") or [])
    rows = [{"id": s["_id"], "base": staff_contract_fee(s), "availablematchcount": STAFF_LIFE - s["life"],
             "contractfee": staff_contract_fee(s)} for s in my_staff(_state())[1] if s["_id"] in ids]
    return _json({"result": True, "total": sum(r["contractfee"] for r in rows), "staffs": rows, "boostfactor": 0,
                  "boost": {"igr": 0, "vip": 0, "discountlimit": 0}})


def ep_staff_recontract(query, body):
    """PUT /staff/recontract {staffs: [_id]}: back to STAFF_LIFE matches, for their fees."""
    ids = set(json.loads(body or b"{}").get("staffs") or [])
    st = _state(); _, staffs = my_staff(st)
    picked = [s for s in staffs if s["_id"] in ids and s["life"] < STAFF_LIFE]
    fee = sum(staff_contract_fee(s) for s in picked)
    if not picked:
        return staff_fail("PLAYER_RECONTRACT_ERROR_POPUP_TITLE")
    if my_coach(st).get("ep", START_EP) < fee:
        return staff_fail("STAFF_NOT_ENOUGH_GAMEMONEY")
    add_ep(st, -fee)
    for s in picked:
        s["life"] = STAFF_LIFE
    _save(st)
    return staff_reply(st)


def staff_material_exp(target, m):
    """EXP material m gives target (the Latihan popup's sum: materialexp[grade][same position + 2 x helper])."""
    same = STAFF_CATALOGUE[m["stfid"]][0] == STAFF_CATALOGUE[target["stfid"]][0]
    return STAFF_MATERIAL_EXP[int(same) + 2 * int(staff_helper(m))] * m["grade"]


def ep_staff_enhance(tid, query, body):
    """PUT /staff/enhance/<target _id> {materials: [_id] x 1..10}: the materials (free staff, gone
    after) go into the target's EXP for enhancefee EP each. jackpot: bonus EXP on top of what the
    popup predicted (it plays its bonus scene, then shows the staff as the resource has it)."""
    req = json.loads(body or b"{}")
    st = _state(); _, staffs = my_staff(st)
    t = staff_find(staffs, tid)
    mats = [staff_find(staffs, m) for m in dict.fromkeys(req.get("materials") or [])]
    if t is None or staff_helper(t) or t.get("status") == "studying" or t["grade"] >= STAFF_MAX_GRADE \
            or not 1 <= len(mats) <= 10 or any(m is None or m is t or m.get("status") for m in mats):
        return staff_fail("STAFF_TRAINING_ERROR_POPUP_INFO")
    fee = sum(staff_ep(STAFF_ENHANCE_EP * m["grade"]) for m in mats)
    if my_coach(st).get("ep", START_EP) < fee:
        return staff_fail("STAFF_NOT_ENOUGH_GAMEMONEY")
    gain = sum(staff_material_exp(t, m) for m in mats)
    jackpot = random.random() < STAFF_JACKPOT[0]
    staff_gain(t, gain + (int(gain * STAFF_JACKPOT[1]) if jackpot else 0))
    for m in mats:
        staffs.remove(m)
    add_ep(st, -fee)
    _save(st)
    return staff_reply(st, jackpot=jackpot)


def staff_study_pool(s, k):
    """What a study may turn boost k of s into: that boost's stats over the staff of its position
    (OVR only for one whose own pool has it), less the one it has."""
    pos, pools, _ = STAFF_CATALOGUE[s["stfid"]]
    out = {x for c in STAFF_CATALOGUE.values() if c[0] == pos and c[1] for x in c[1][k]}
    out -= {s["effect"][k]["effect"]} | ({"ovr"} - set(pools[k]))
    return sorted(out)


def staff_study_fee(s, lid):
    """The client's sum: min(max_staff_studyfee, fee x multiply_study_fee ^ studies of s at lid)."""
    n = len(((s.get("study") or {}).get("history") or {}).get(lid, []))
    return min(staff_ep(STAFF_STUDY_FEE_MAX), staff_ep(STAFF_STUDY[lid][3]) * STAFF_STUDY_FEE_X ** n)


def ep_staff_study(lid, query, body):
    """PUT /staff/study/<lid> {staffs: [_id]}: a free staff goes to place lid (one at a time) for its
    matchcount matches; the result is rolled now (the tab reads study.boost before the return)."""
    req = json.loads(body or b"{}")
    st = _state(); team, staffs = my_staff(st)
    s, place = staff_find(staffs, (req.get("staffs") or [None])[0]), STAFF_STUDY.get(lid)
    if s is None or place is None or s.get("status") or staff_helper(s) or s["grade"] < place[2] \
            or STAFF_CATALOGUE[s["stfid"]][0] not in place[1] \
            or any(x.get("status") == "studying" and x["study"]["lid"] == lid for x in staffs):
        return staff_fail("STAFF_STUDY_DISABLE")
    k = place[0]
    if k is None:
        k = random.randrange(len(s["effect"]))
        boost = {"boosttype": "enhance", "effectidx": k, "inc": random.choices((1, 2, 3), (6, 3, 1))[0]}
    else:
        pool = staff_study_pool(s, k) if k < len(s["effect"]) else []
        if not pool:
            return staff_fail("STAFF_STUDY_DISABLE")
        boost = {"boosttype": "change", "effectidx": k, "effect": random.choice(pool)}
    fee = staff_study_fee(s, lid)
    if my_coach(st).get("ep", START_EP) < fee:
        return staff_fail("STAFF_EP_NOTENOUGH")
    add_ep(st, -fee)
    study = s.setdefault("study", {})
    # prevboost: the boost last applied (green while away); never missing for a staff away
    study.update(lid=lid, mcdate=int(team.get("staffsmc") or 0), prevboost=study.get("boost") or {"effectidx": -1}, boost=boost)
    study.setdefault("history", {}).setdefault(lid, []).append(w3c(time.time()))
    s["status"] = "studying"
    _save(st)
    return staff_reply(st)


def ep_staff_study_complete(lid, query, body):
    """PUT /staff/study/<lid>/complete: back from place lid once its matches are played, the boost
    applied (Europe's + replaces the last one Europe gave: "boost sebelumnya akan di reset"). The
    return popup reads staffs as {_id: staff}."""
    st = _state(); team, staffs = my_staff(st)
    s = next((x for x in staffs if x.get("status") == "studying" and x["study"]["lid"] == lid), None)
    if s is None or int(team.get("staffsmc") or 0) - s["study"]["mcdate"] < STAFF_STUDY[lid][4]:
        return staff_fail("STAFF_STUDY_DISABLE")
    study = s["study"]; b = study["boost"]
    if b["boosttype"] == "change":
        s["effect"][b["effectidx"]]["effect"] = b["effect"]
    else:
        old = study.pop("bonus", None)
        if old:
            s["effect"][old["effectidx"]]["amount"] -= old["inc"]
        s["effect"][b["effectidx"]]["amount"] += b["inc"]
        study["bonus"] = {"effectidx": b["effectidx"], "inc": b["inc"]}
    s["status"] = None
    _save(st)
    return staff_reply(st, staffs={s["_id"]: staff_out(s)})


def staff_after_match(st):
    """A match of mine played to the end (no simulations, as the free pack's rule says): the study
    counter moves on, each staff in a role frame plays a match of its contract, the free pack counts it."""
    team = st["teams"].get(str(_default_slot(st)))
    if team is None:
        return
    team["staffsmc"] = int(team.get("staffsmc") or 0) + 1
    for s in team.get("staffs") or []:
        if s.get("status") == "appointed":
            s["life"] = max(0, s["life"] - 1)
    staff_free_state(team)["matches"] += 1


def bag_reply(st):
    return _json({"result": True, "overdueitems": [],
                  "resources": coach_me_resources(st, _default_slot(st)) + [{"uri": "/bag", "body": bag_list(st)}]})


def ep_bag_unpack(bid, query, body):
    """POST /bag/<id>/unpack: take one bag entry."""
    st = _state()
    entry = next((e for e in my_coach(st).get("bag", []) if e["_id"] == bid), None)
    if entry is None:
        return _json({"result": False, "reason": "ITEM_USE_ERROR"})
    if len(st["teams"][str(_default_slot(st))]["players"]) + len(entry["players"]) > MAX_PLAYERS:
        return _json({"result": False, "reason": "TRANSFERMARKET_FULLSLOT_DESC"})
    bag_apply(st, entry)
    _save(st)
    return bag_reply(st)


def ep_bag_unpackall(query, body):
    """POST /bag/unpackall {reqUnpackItems: [id...]}: take them all (club slots permitting)."""
    ids = set(map(str, json.loads(body or b"{}").get("reqUnpackItems") or []))
    st = _state(); team = st["teams"][str(_default_slot(st))]
    for e in [e for e in my_coach(st).get("bag", []) if e["_id"] in ids]:
        if len(team["players"]) + len(e["players"]) <= MAX_PLAYERS:
            bag_apply(st, e)
    _save(st)
    return bag_reply(st)


# --------------------------------------------------------------------------- #
# Missions (issue #33: "the Mission section is completely empty"). The client has two mission
# systems of its own and reports nothing to them, so the server counts my play (coach
# ["missions"]: matches, wins, goals, Rank matches and wins, upgrades; per WIB day, week and in
# all) and feeds both from GET /achievement/me {summary, achievement, quest} (AchievementProxy
# reads it by path; a cached resource, so the replies after a match or an upgrade carry it):
#  * Manager > Daftar pencapaian (CoachAchievementListTabPage): a row per badge group of up to 5
#    achievements of up to 5 grades. GET /static/info/ACHIEVEMENT {list: defs, mixed: {group:
#    [ids]}}; a def {id (an int), name, shortdesc / longdesc ({0} = the target), difficulty
#    (stars), rewards [{todo, reward [{itemid, count}]}]}; the group's own def (id = the group)
#    names its row. GET /static/db/BADGES [{itemid, category, itemicon, itemback, asset: group,
#    image_effect}] lists a row ("misc" has no badge: the client adds that row itself). GET
#    /static/db/ITEMNAMES {itemid: {<language>: name}}: a reward with no name throws. Progress entries:
#    {id, aon: true (else 0 shows), complete, progress {grade from 1, detail {current, total}},
#    rewards {available, grade}}; a row stops drawing at an id without one. Once a badge is earned,
#    its group's {id, complete, completedat} too (the panel lights and dates a badge that has one). POST /achievement/<id>/reward/<grade> pays a grade; a group all paid
#    earns its badge (coach badges; POST /badge/<itemid>/use wears it, 0 none). The misc row holds
#    the daily missions, reset at 00:00 WIB.
#  * The Quest window (AchievementQuestWindow, "Quest Mingguan"; features.freeroambuttons.quest
#    adds its menu button): GET /static/info/request {expire [current's, next's], current [{name, todo,
#    reward {count}}], next [...]} = this week's quests (until Monday 00:00 WIB) and next week's,
#    the client switching itself at the reset; progress: /achievement/me quest [{id = index,
#    progress {detail {current}}, completedat}]: current == todo with a newer completedat lights
#    its button and posts "quest completed". A done quest pays GP (coach gpdata {point, until}; it
#    lapses at the reset, CoachProxy.clearGP) for the window's reward boxes (GET /shop/list/GPSHOP,
#    up to 5; /shop/purchase charges GP for them).
# The admin page's Misi tab (gamedata/missions.json): on/off, the texts' language, a multiplier on
# the targets and one on the rewards; EP rewards also follow the Ekonomi tab's player prices. Its
# weekly quest editor (user: "tambah editor untuk quest mingguan di admin panel"): the quests a week
# draws from (counter, target, GP, an own name), how many a week, the reward boxes (item, GP).
# --------------------------------------------------------------------------- #
MISSIONS_FILE = os.path.join(HERE, "gamedata", "missions.json")
MISSION_LANGS = {"id": "Bahasa Indonesia", "en": "English", "vi": "Tiếng Việt", "sc": "简体中文"}
# (id, group, counter or "level" / "grade" / "value" (from the coach and the club now), targets
# of its grades, stars). Daily ones: one grade, counted today
ACHIEVEMENTS = ((101, "lv", "level", (10, 20, 40, 70, 100), 2), (102, "lv", "match", (10, 50, 150, 400, 1000), 2),
                (103, "lv", "win", (5, 25, 75, 200, 500), 3), (201, "upg", "upgrade", (1, 5, 20, 50, 100), 2),
                (202, "upg", "grade", (3, 4, 5, 6, 7), 4), (301, "tv", "value", (10 ** 7, 10 ** 8, 10 ** 9, 10 ** 10, 10 ** 11), 3),
                (401, "gol", "goal", (10, 50, 150, 400, 1000), 2), (402, "gol", "rankwin", (1, 10, 30, 75, 150), 3))
DAILY = ((901, "match", 3, 30_000), (902, "win", 2, 40_000), (903, "goal", 5, 30_000), (904, "rank", 1, 20_000))
GRADE_REWARDS = ((50_000, None), (100_000, 501), (250_000, 28007), (500_000, 8223601), (1_000_000, 50122))  # EP, item
BADGE_GROUPS = {"lv": (900046, 1, 2), "upg": (900021, 1, 4), "tv": (900038, 1, 3), "gol": (900039, 1, 3)}  # badge, effect, stars
QUESTS = (("match", 10, 30), ("win", 6, 30), ("goal", 15, 25), ("upgrade", 3, 20), ("rank", 5, 25), ("rankwin", 3, 30),
          ("match", 20, 50), ("goal", 30, 45))  # (counter, target, GP): QUEST_COUNT of them a week
QUEST_COUNT = 5
GP_SHOP = ((50021, 40), (501, 20), (8223601, 50), (1000053, 30), (50122, 60))  # (itemid, GP): the reward boxes
GP_SHOPID = 920_000_000
QUEST_STATS = ("match", "win", "goal", "rank", "rankwin", "upgrade")  # the counters mission_event keeps a week
QUEST_MAX, GP_SHOP_MAX = 6, 5  # the window's quest list shows 6; it has 5 reward boxes (REWARD_BOX_COUNT)
MISSIONS_DEFAULT = {"enabled": True, "lang": "id", "targets": 1.0, "rewards": 1.0,
                    "quests": [{"stat": s, "todo": t, "gp": g, "name": ""} for s, t, g in QUESTS],
                    "questcount": QUEST_COUNT, "gpshop": [{"itemid": i, "gp": g} for i, g in GP_SHOP]}
MISSION_TEXT = {  # counter: {lang: (name, the goal ({0} = target), the goal said in full)}
    "level": {"id": ("Level manajer", "Capai level {0}", "Naikkan level manajer sampai level {0}."),
              "en": ("Manager level", "Reach level {0}", "Raise your manager to level {0}."),
              "vi": ("Cấp HLV", "Đạt cấp {0}", "Nâng HLV lên cấp {0}."),
              "sc": ("经理等级", "达到 {0} 级", "将经理等级提升到 {0} 级.")},
    "match": {"id": ("Pertandingan", "Main {0} pertandingan", "Mainkan {0} pertandingan di Liga, Cup atau Rank."),
              "en": ("Matches", "Play {0} matches", "Play {0} matches in League, Cup or Rank."),
              "vi": ("Trận đấu", "Chơi {0} trận", "Chơi {0} trận ở Giải đấu, Cúp hoặc Rank."),
              "sc": ("比赛", "进行 {0} 场比赛", "在联赛、杯赛或排位赛中进行 {0} 场比赛.")},
    "win": {"id": ("Kemenangan", "Menangi {0} pertandingan", "Menangkan {0} pertandingan."),
            "en": ("Wins", "Win {0} matches", "Win {0} matches."), "vi": ("Chiến thắng", "Thắng {0} trận", "Thắng {0} trận."),
            "sc": ("胜利", "赢得 {0} 场比赛", "赢得 {0} 场比赛.")},
    "goal": {"id": ("Gol", "Cetak {0} gol", "Cetak {0} gol di pertandingan yang kamu mainkan."),
             "en": ("Goals", "Score {0} goals", "Score {0} goals in the matches you play."),
             "vi": ("Bàn thắng", "Ghi {0} bàn", "Ghi {0} bàn trong các trận bạn chơi."),
             "sc": ("进球", "打进 {0} 个进球", "在你进行的比赛中打进 {0} 个进球.")},
    "rank": {"id": ("Rank", "Main {0} pertandingan Rank", "Mainkan {0} pertandingan Rank."),
             "en": ("Rank", "Play {0} Rank matches", "Play {0} Rank matches."), "vi": ("Rank", "Chơi {0} trận Rank", "Chơi {0} trận Rank."),
             "sc": ("排位赛", "进行 {0} 场排位赛", "进行 {0} 场排位赛.")},
    "rankwin": {"id": ("Kemenangan Rank", "Menang {0} kali di Rank", "Menangkan {0} pertandingan Rank."),
                "en": ("Rank wins", "Win {0} Rank matches", "Win {0} Rank matches."),
                "vi": ("Thắng Rank", "Thắng {0} trận Rank", "Thắng {0} trận Rank."),
                "sc": ("排位胜场", "排位赛获胜 {0} 次", "赢得 {0} 场排位赛.")},
    "upgrade": {"id": ("Upgrade berhasil", "Upgrade pemain {0} kali", "Berhasil meng-upgrade pemain {0} kali."),
                "en": ("Successful upgrades", "Upgrade players {0} times", "Upgrade players successfully {0} times."),
                "vi": ("Nâng cấp thành công", "Nâng cấp cầu thủ {0} lần", "Nâng cấp cầu thủ thành công {0} lần."),
                "sc": ("强化成功", "强化球员 {0} 次", "成功强化球员 {0} 次.")},
    "grade": {"id": ("Pemain berkelas", "Punya pemain +{0}", "Miliki pemain dengan grade +{0} atau lebih."),
              "en": ("Top grade", "Own a +{0} player", "Own a player of grade +{0} or higher."),
              "vi": ("Thẻ cấp cao", "Sở hữu cầu thủ +{0}", "Sở hữu cầu thủ cấp +{0} trở lên."),
              "sc": ("高等级球员", "拥有 +{0} 球员", "拥有 +{0} 或更高等级的球员.")},
    "value": {"id": ("Nilai tim", "Nilai tim {0} EP", "Naikkan nilai Tim inti sampai {0} EP."),
              "en": ("Team value", "Team value {0} EP", "Raise your first team's value to {0} EP."),
              "vi": ("Giá trị đội", "Giá trị đội {0} EP", "Nâng giá trị đội hình chính lên {0} EP."),
              "sc": ("球队价值", "球队价值 {0} EP", "将首发球队的价值提升到 {0} EP.")},
}
MISSION_WORDS = {  # lang: (group names, "Daily", "today", the reset note)
    "id": ({"lv": "Manajer", "upg": "Upgrade", "tv": "Nilai tim", "gol": "Gol", "misc": "Misi harian"},
           "Harian", "hari ini", "Direset tiap hari pukul 00:00 WIB."),
    "en": ({"lv": "Manager", "upg": "Upgrades", "tv": "Team value", "gol": "Goals", "misc": "Daily missions"},
           "Daily", "today", "Resets every day at 00:00 WIB."),
    "vi": ({"lv": "HLV", "upg": "Nâng cấp", "tv": "Giá trị đội", "gol": "Bàn thắng", "misc": "Nhiệm vụ hằng ngày"},
           "Hằng ngày", "hôm nay", "Làm mới mỗi ngày lúc 00:00 WIB."),
    "sc": ({"lv": "经理", "upg": "升级", "tv": "球队价值", "gol": "进球", "misc": "每日任务"},
           "每日", "今天", "每天 00:00（印尼时间）重置."),
}


def missions_cfg():
    try:
        with open(MISSIONS_FILE, encoding="utf-8") as f:
            cfg = {**MISSIONS_DEFAULT, **json.load(f)}
    except (OSError, ValueError):
        return dict(MISSIONS_DEFAULT)
    return cfg if cfg["lang"] in MISSION_LANGS else {**cfg, "lang": MISSIONS_DEFAULT["lang"]}


def week_end(now=None):
    """This mission week's end, Monday 00:00 WIB (epoch s)."""
    t = time.gmtime((time.time() if now is None else now) + WIB)
    return calendar.timegm((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0)) + (7 - t.tm_wday) * 86400 - WIB


def mission_target(n, cfg):
    return max(1, round(n * cfg["targets"]))


def mission_ep(n, cfg):
    return nice_price(n * cfg["rewards"] * ECONOMY["players"])


def mission_defs(cfg):
    """[(def for /static/info/ACHIEVEMENT, group, counter, daily)] in the admin page's language."""
    lang = cfg["lang"]
    groups, daily_word, today, reset = MISSION_WORDS[lang]
    out = []
    for aid, group, stat, todos, stars in ACHIEVEMENTS:
        name, short, long = MISSION_TEXT[stat][lang]
        todos = [mission_target(t, cfg) if stat not in ("level", "grade") else t for t in todos]
        rewards = [{"todo": t, "reward": [{"itemid": EP_ITEM, "count": mission_ep(ep, cfg)}]
                    + ([{"itemid": item, "count": 1}] if item else [])} for t, (ep, item) in zip(todos, GRADE_REWARDS)]
        out.append(({"id": aid, "name": name, "shortdesc": short, "longdesc": long, "difficulty": stars, "rewards": rewards},
                    group, stat, False))
    for aid, stat, todo, ep in DAILY:
        name, short, long = MISSION_TEXT[stat][lang]
        out.append(({"id": aid, "name": f"{daily_word}: {name}", "shortdesc": f"{short} {today}",
                     "longdesc": f"{short} {today}. {reset}", "difficulty": 1,
                     "rewards": [{"todo": mission_target(todo, cfg), "reward": [{"itemid": EP_ITEM, "count": mission_ep(ep, cfg)}]}]},
                    "misc", stat, True))
    return out


def week_quests(cfg, week_end_ts):
    """The week's quests: [(name, counter, target, GP)], the same draw for the same week and list.
    A quest's own name may say its target as {0}."""
    out, pool = [], cfg["quests"]
    for q in random.Random(f"quests/{week_end_ts}").sample(pool, min(cfg["questcount"], len(pool))):
        todo = mission_target(q["todo"], cfg)
        name = (q.get("name") or MISSION_TEXT[q["stat"]][cfg["lang"]][1]).replace("{0}", f"{todo:,}")
        out.append((name, q["stat"], todo, max(1, round(q["gp"] * cfg["rewards"]))))
    return out


def quest_key(stat, todo):
    """A done quest in coach missions.quests: its counter and target (an edited list keeps it)."""
    return f"{stat}:{todo}"


def mission_gp(coach):
    m = coach.get("missions", {})
    return m.get("gp", 0) if m.get("week") == week_end() else 0


def missions_state(st, now=None):
    """My mission counters, turned over to today (WIB) and this week."""
    now = time.time() if now is None else now
    m = my_coach(st).setdefault("missions", {})
    day, week = today_wib(now), week_end(now)
    if m.get("day") != day:
        m.update(day=day, daily={}, dailyclaimed=[])
    if m.get("week") != week:
        m.update(week=week, weekly={}, quests={}, gp=0)
    if any(k.isdigit() for k in m["quests"]):  # by its place in the week's list, before the quest editor
        qs = week_quests(missions_cfg(), week)
        m["quests"] = {quest_key(*qs[int(k)][1:3]) if k.isdigit() and int(k) < len(qs) else k: v
                       for k, v in m["quests"].items()}
    for k, v in (("total", {}), ("claimed", {}), ("groups", {}), ("badges", []), ("currentbadge", 0)):
        m.setdefault(k, v)
    return m


def mission_event(st, now=None, **counts):
    """Count my play (match, win, goal, rank, rankwin, upgrade); a quest just done pays its GP."""
    cfg = missions_cfg()
    if not cfg["enabled"]:
        return
    now = time.time() if now is None else now
    m = missions_state(st, now)
    for k, n in counts.items():
        for scope in ("daily", "weekly", "total"):
            m[scope][k] = m[scope].get(k, 0) + int(n)
    for _, stat, todo, gp in week_quests(cfg, m["week"]):
        if quest_key(stat, todo) not in m["quests"] and m["weekly"].get(stat, 0) >= todo:
            m["quests"][quest_key(stat, todo)] = w3c(now)
            m["gp"] += gp


def mission_value(st, m, stat, daily):
    if stat == "level":
        return coach_levelinfo(my_coach(st))["level"]
    team = st["teams"].get(str(_default_slot(st))) or {"players": [], "squad": {"positions": [], "kickers": []}}
    if stat == "grade":
        return max((grade_of(p) for p in team["players"]), default=0)
    if stat == "value":
        return first_team_value(owned_team(team))
    return m["daily" if daily else "total"].get(stat, 0)


def achievement_me(st, now=None):
    """GET /achievement/me: my achievements, daily missions and this week's quests."""
    cfg = missions_cfg()
    if not cfg["enabled"]:
        return {"summary": {"done": 0, "total": 0, "rewardable": 0}, "achievement": [], "quest": []}
    m = missions_state(st, now)
    rows, groups = [], {}
    for d, group, stat, daily in mission_defs(cfg):
        todos = [r["todo"] for r in d["rewards"]]
        paid = int(str(d["id"]) in m["dailyclaimed"]) if daily else m["claimed"].get(str(d["id"]), 0)
        grade, cur = min(paid + 1, len(todos)), mission_value(st, m, stat, daily)
        rows.append({"id": d["id"], "aon": True, "complete": paid >= len(todos),
                     "progress": {"grade": grade, "detail": {"current": min(cur, todos[grade - 1]), "total": todos[grade - 1]}},
                     "rewards": {"available": paid < len(todos) and cur >= todos[paid], "grade": paid}})
        groups.setdefault(group, []).append(paid >= len(todos))
    done = sum(r["complete"] for r in rows)
    # a group's own entry only once its badge is earned: the panel lights the badge and shows the
    # date whenever there is one (none was 1.1.1970 on an unlit row)
    out = rows + [{"id": g, "complete": True, "completedat": m["groups"][g]} for g in groups if g in m["groups"]]
    quests = [{"id": i, "progress": {"detail": {"current": min(m["weekly"].get(stat, 0), todo)}},
               **({"completedat": m["quests"][quest_key(stat, todo)]} if quest_key(stat, todo) in m["quests"] else {})}
              for i, (_, stat, todo, _) in enumerate(week_quests(cfg, m["week"]))]
    return {"summary": {"done": done, "total": len(rows), "rewardable": sum(r["rewards"]["available"] for r in rows)},
            "achievement": out, "quest": quests}


def achievement_resources(st):
    return [{"uri": "/achievement/me", "body": achievement_me(st)}] if missions_cfg()["enabled"] else []


def ep_achievement_me(query, body):
    st = _state()
    out = achievement_me(st)
    _save(st)  # the day / week turned over
    return _json(out)


def ep_achievement_other(cid, query, body):
    """GET /achievement/<another manager>: his badge popup; the virtual managers have none."""
    return _json({"summary": {"done": 0, "total": 0, "rewardable": 0}, "achievement": []})


def ep_static_achievement(query, body):
    cfg = missions_cfg()
    if not cfg["enabled"]:
        return _json({"list": [], "mixed": {}})
    defs, groups = mission_defs(cfg), MISSION_WORDS[cfg["lang"]][0]
    mixed = {}
    for d, group, _, _ in defs:
        mixed.setdefault(group, []).append(d["id"])
    stars = {g: v[2] for g, v in BADGE_GROUPS.items()}
    return _json({"list": [d for d, _, _, _ in defs] + [{"id": g, "name": groups[g], "difficulty": stars.get(g, 1)} for g in mixed],
                  "mixed": mixed})


def ep_badges(query, body):
    return _json([{"itemid": b, "category": "BADGE", "itemicon": b, "itemback": "defaultblack", "asset": g, "image_effect": fx}
                  for g, (b, fx, _) in BADGE_GROUPS.items()])


def ep_itemnames(query, body):
    """GET /static/db/ITEMNAMES {itemid: {<language>: name}}: the reward panels' (and Upgrade's) item
    names. The client reads name[Localization.LOCALE] (= ep_locale's language), so every language
    code gets one (issue #36: the Vietnamese pack's "vie" showed "undefined" and a UI error)."""
    ids = [EP_ITEM, ES_ITEM, *PACKS, *ITEMS, *PACKAGES, *MONTHLY, *(CRAFT_PIECE + pid for _, pid, _ in craft_cards())]
    return _json({str(i): dict.fromkeys(("kor", "eng", "chi", "vie", "tha", "ind", "jpn"), item_def(i)["name"]) for i in ids})


def ep_quest_bank(query, body):
    """GET /static/info/request: this week's quests and next week's. expire is [this week's end,
    next week's] (AchievementProxy.checkCurrentQuestAndFeed reads expire[i] for current / next)."""
    cfg, end = missions_cfg(), week_end()
    expire = [w3c(end), w3c(end + 7 * 86400)]
    if not cfg["enabled"]:
        return _json({"expire": expire, "current": [], "next": []})
    bank = lambda e: [{"name": name, "todo": todo, "reward": {"count": gp}, "platform": 1}
                      for name, _, todo, gp in week_quests(cfg, e)]
    return _json({"expire": expire, "current": bank(end), "next": bank(end + 7 * 86400)})


def gp_shop_prices():
    """{itemid: GP} of the Quest window's reward boxes (the admin page's list)."""
    return {b["itemid"]: b["gp"] for b in missions_cfg()["gpshop"]}


def gp_shop_list():
    """The Quest window's reward boxes: Shop entries priced in GP."""
    out = []
    for itemid, gp in gp_shop_prices().items():
        e = shop_entry(itemid, "GPSHOP", GP_SHOPID + itemid)
        e["product"]["staticdata"]["bunches"] = [{"bunch": 1, "price": gp}]
        # the reward box's picture; bundleicon is read only there and by the Shop's tiles (TileList)
        e["product"]["staticdata"]["bundleicon"] = f"{QUEST_ICON}{e['product']['staticdata']['bundleicon']}"
        out.append(e)
    return out


def ep_achievement_reward(aid, grade, query, body):
    """POST /achievement/<id>/reward/<grade>: pay a grade that is done."""
    st = _state(); cfg = missions_cfg(); slot = _default_slot(st)
    me = achievement_me(st)
    row = next((r for r in me["achievement"] if str(r["id"]) == aid), None)
    found = next(((d, group, daily) for d, group, _, daily in mission_defs(cfg) if str(d["id"]) == aid), None)
    if not cfg["enabled"] or row is None or found is None or int(grade) != row["rewards"]["grade"] + 1 \
            or not row["rewards"]["available"]:
        return _json({"result": False, "reason": "ACHIEVEMENT_REWARDS_ERROR"})
    d, group, daily = found
    m, coach = missions_state(st), my_coach(st)
    reward = d["rewards"][row["rewards"]["grade"]]["reward"]
    for r in reward:
        if r["itemid"] == EP_ITEM:
            add_ep(st, r["count"])
        else:
            inventory_add(coach, r["itemid"], r["count"])
    if daily:
        m["dailyclaimed"].append(aid)
    else:
        m["claimed"][aid] = row["rewards"]["grade"] + 1
    after = achievement_me(st)
    ids = {d["id"] for d, g, _, _ in mission_defs(cfg) if g == group}
    if all(r["complete"] for r in after["achievement"] if r["id"] in ids) and group in BADGE_GROUPS \
            and BADGE_GROUPS[group][0] not in m["badges"]:
        m["groups"][group] = w3c(time.time())  # the badge screen shows after the popup
        m["badges"].append(BADGE_GROUPS[group][0])
        after = achievement_me(st)
    _save(st)
    return _json({"result": True, "rewards": [{**r, "staticdata": item_def(r["itemid"])} for r in reward],
                  "resources": [{"uri": "/achievement/me", "body": after}] + coach_me_resources(st, slot)})


def ep_badge_use(itemid, query, body):
    """POST /badge/<itemid>/use: wear an earned badge (0 = none)."""
    st = _state()
    m = missions_state(st)
    if int(itemid) and int(itemid) not in m["badges"]:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    m["currentbadge"] = int(itemid)
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, _default_slot(st))})


# --------------------------------------------------------------------------- #
# Virtual managers (issue #30, stage 1): a fixed crowd of generated managers for Multiple > Rank
# (LadderMatchController in data/ui/libs/Module.big), which had no other players. Each one has a
# name, a level, a club the club picker lists, a card grade by tier (+1 beginners, +2/+3
# intermediate, +4..+6 advanced) and a ladder rating per mode; one seed, so the same crowd every
# run. Matches against them are stage 2. Shapes:
#   /ladder/leaderboard  [ladder index: [{name, elo, rank}]] (the front window shows the top 3)
#   /ladder/friends/info [{_id, name, teamid, ovr {FW, MF, DF}, elo [i], wins [i], losses [i],
#                         forfeits [i]}], i = ladder index (rebuildLadderRecordFriendsInfo)
#   /ladder/my/info      {start, next, ladder_<mode> records, ladder_total}: this season (ladder_my_info)
#   /ladder/season/info  {sid, prevsid}; /coach/me statistics.ladder {seasons}
# The divisions (/ladder/division/info: {name, rating}, highest first; 1050 = Amateur B, +50 a step
# to Legendary A at 1700) is a responses/ file; the rewards (/ladder/reward/info: divs [{name
# DIVISION_<div>, items [main, sub]}], wins [{from, items}]) are ladder_rewards() (see there).
# --------------------------------------------------------------------------- #
VM_COUNT, VM_SEED, VM_FRIENDS = 100, 30, 20
LADDER_COUNT = 6  # covers every ladder index (Enums.LADDER_MATCH_COUNT and 3vs3 roleplay)
VM_TIERS = (  # (share, card grade range, level range, ladder rating range)
    (0.50, (1, 1), (3, 30), (1000, 1250)),  # beginners: Amateur to Semi-Pro
    (0.35, (2, 3), (25, 60), (1200, 1500)),  # intermediate: Semi-Pro to World class
    (0.15, (4, 6), (50, 100), (1450, 1780)),  # advanced: World class and Legendary
)
VM_WORDS = ("Garuda", "Macan", "Rajawali", "Elang", "Badai", "Petir", "Naga", "Banteng", "Kopi", "Sambal",
            "Bintang", "Komodo", "Tiger", "Wolf", "Shadow", "Ninja", "Samurai", "Falcon", "Viper", "Storm",
            "Phoenix", "Rocket", "Panda", "Cobra", "Lotus", "Mango", "Pho", "Siam", "Mekong", "Saigon",
            "Hanoi", "Bangkok", "Jakarta", "Bandung", "Medan", "Kancil", "Kucing", "Gajah", "Singa", "Hiu")
VM_TAGS = ("FC", "10", "99", "07", "Gol", "Striker", "Juara", "Master", "Pro", "King", "77", "GG", "_x",
           "88", "23", "Captain", "Keeper", "Boss", "Legend", "Jr")


# The crowd lives on (issue #30, stage 3; user: "manajer virtual bisa bertambah, skuad bisa
# berubah, bisa ada upgrade atau downgrade grade, random level pemain"). Its calendar starts at
# VM_EPOCH (day 0 = the first crowd, vm_base); from day 1 newcomers join (vm_newcomers) and every
# manager's squad changes day by day (vm_team). All of it is seeded by manager and day: nothing
# is stored, every server run sees the same crowd on the same day.
VM_EPOCH = calendar.timegm((2026, 11, 1, 0, 0, 0))
# The crowd's generation (user: "Di admin panel tambah untuk generate ulang virtual manager"): the
# admin page's Generate ulang counts it up (VM_GEN_FILE {"gen": n}); every crowd seed takes it in
# (vmseed), so names, tiers, clubs, squads, styles, ratings, regions and the AI clubs are new while
# the ids stay (what the save refers to by id keeps working). 0 = the crowd as it always was; it
# counts from the server's next start.
VM_GEN_FILE = os.path.join(HERE, "gamedata", "vm_gen.json")


def vm_generation():
    try:
        with open(VM_GEN_FILE, encoding="utf-8") as f:
            return max(0, int(json.load(f).get("gen") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


VM_GEN = vm_generation()  # the crowd in use: the saved one, changed only by the admin page


def vmseed(s):
    return s if not VM_GEN else f"{s}#g{VM_GEN}"


def vm_set_generation(gen):
    """Save the crowd's generation and use it at once: every crowd cache is dropped."""
    global VM_GEN
    os.makedirs(os.path.dirname(VM_GEN_FILE), exist_ok=True)
    with open(VM_GEN_FILE, "w", encoding="utf-8") as f:
        json.dump({"gen": gen}, f)
    VM_GEN = gen
    for f in (vm_crowd, vm_skill, vm_thirds, vm_base, vm_extra, vm_newcomers, vm_theme, vm_live_elo, vm_squad,
              vm_ratings, vm_value, club_vm_points, ai_clubs):
        f.cache_clear()
    VM_SEASON.clear()
VM_MAX = 2000  # the crowd stops growing here (user: "max player ai online 1000"; issue #36: doubled)
# The rest of the population beside the first crowd (VM_EXTRA): there from day 0 with this
# season's record so far, like the first crowd, so the rankings and the Rank searches hold some
# 2,000 managers (two groups) while the first crowd (the friends) and the newcomers keep their ids and names.
# Ids from vm2000; names from VM_WORDS2 x VM_TAGS2 (950, none of the first pool's, none holding a
# word the chat overlay masks: "Captain" has "tai").
VM_EXTRA, VM_EXTRA_ID = 850, 2000
VM_WORDS2 = ("Bromo", "Rinjani", "Toba", "Lombok", "Sumba", "Flores", "Ambon", "Borneo", "Celebes", "Danang",
             "Halong", "Dalat", "Manila", "Penang", "Malaka", "Johor", "Sabah", "Brunei", "Yangon", "Lion",
             "Eagle", "Hawk", "Bear", "Shark", "Dragon", "Thunder", "Blaze", "Comet", "Meteor", "Nova",
             "Orion", "Zeus", "Apollo", "Kaiser", "Sultan", "Pendekar", "Satria", "Jagoan", "Surya", "Arjuna",
             "Badak", "Buaya", "Merpati", "Pinisi", "Keris", "Topan", "Gelora", "Senayan", "Mustang", "Jaguar")
VM_TAGS2 = tuple(t for t in VM_TAGS if t != "Captain")
# A second group of the population (issue #36: "Could you consider doubling the number of AI virtual
# players"): VM_EXTRA2 more from vm4000, named from VM_WORDS3 x VM_TAGS2 without the pairs the chat
# overlay masks (FORBIDDENWORDS_CHAT_ENG/IND: VM_NAMES3_MASKED); the first group keeps its ids and names.
VM_EXTRA2, VM_EXTRA2_ID = 1000, 4000
VM_WORDS3 = ("Merapi", "Semeru", "Kerinci", "Batur", "Bunaken", "Lawu", "Cebu", "Davao", "Luzon", "Hue", "Nhatrang",
             "Vungtau", "Cantho", "Haiphong", "Krabi", "Chiangmai", "Ubud", "Tidore", "Ternate", "Banda", "Natuna",
             "Krakatau", "Jambi", "Riau", "Palu", "Kendari", "Sorong", "Merauke", "Kupang", "Sumbawa", "Wakatobi",
             "Cakra", "Sakti", "Gemilang", "Kilat", "Rimau", "Harimau", "Kijang", "Rusa", "Cendrawasih", "Kakatua",
             "Nuri", "Camar", "Marlin", "Barracuda", "Orca", "Puma", "Lynx", "Raven", "Condor", "Atlas", "Vortex",
             "Turbo", "Sniper", "Maestro", "Rebel", "Spartan", "Viking", "Gladiator", "Ronin", "Shogun", "Mamba",
             "Raptor", "Hydra", "Kraken", "Zenith", "Nebula", "Galaxy", "Cosmos", "Pulsar")
VM_NAMES3_MASKED = {"MerapiStriker", "SemeruKing", "LawuKing", "CebuKing", "VungtauKing", "CanthoJuara", "CanthoJr",
                    "KrakatauKing", "RiauKing", "PaluKing", "KendariLegend", "MeraukeBoss", "RimauKing", "HarimauKing",
                    "NuriLegend", "AtlasStriker"}
VM_JOIN = (0, 1, 1, 2, 3)  # managers who join on one day (one is drawn)
VM_JOIN_TIER = (0.7, 0.25, 0.05)  # a newcomer's tier odds: mostly beginners
VM_LIFE = (0.12, 0.08, 0.03)  # a day's odds: a transfer, an upgrade try, a starter's level up


def vm_day(t=None):
    """The crowd's day number now (or at t): whole UTC days since VM_EPOCH."""
    return (int(time.time() if t is None else t) - VM_EPOCH) // 86400


def virtual_managers():
    """The crowd now: [{_id, name, level, teamid, grade, elo [i], wins [i], losses [i],
    forfeits [i]}], the first crowd strongest tier last, the rest of the population, then the
    newcomers (vm_base, vm_extra and vm_newcomers, then this season's games so far: vm_crowd).
    One clock read: a call across midnight on the 1st must not pair next month with this month's
    last day."""
    now = time.time()
    t = time.gmtime(now)
    return vm_crowd(ladder_season(now)[0], t.tm_mday, t.tm_hour)


VM_GAMES = (0, 0, 1, 1, 2, 3)  # Rank games a manager plays on one ladder in a day (one is drawn)
# the hours (UTC) a manager plays or joins, one drawn: 01..19 = 08:00..02:00 WIB, the evening
# (16:00..23:00 WIB) twice as busy; nobody plays 03:00..07:00 WIB
VM_HOURS = tuple(range(1, 20)) + tuple(range(9, 17))


@functools.lru_cache(maxsize=2)
def vm_crowd(sid, day, hour):
    """The crowd at hour `hour` (UTC) of day `day` of season sid: every manager plays a few Rank
    games a day on each ladder, at seeded hours, against players near his rating, and wins by the
    Elo odds tilted by his own skill (+-60), so the ratings, the records and the rankings move
    through the day. A newcomer is there from the hour he joined and plays from then on; one who
    joined in an earlier season starts this one at his first rating with no games. Seeded by
    manager, season and day: nothing is stored, the same hour always gives the same crowd. The
    days before today come from vm_crowd_start; an hour plays only today's games."""
    first = vm_season_first(sid)
    today = first + day - 1
    joined = {m["_id"]: (jd, jh) for jd, jh, m in vm_newcomers(today)}
    out = copy.deepcopy(vm_crowd_start(sid, day) + [m for jd, jh, m in vm_newcomers(today) if jd == today and jh <= hour])
    for vm in out:
        vm_play(vm, sid, day, first, joined.get(vm["_id"]), hour)
    return out


VM_SEASON = {}  # "crowd": (sid, day, the crowd at the start of that season day), see vm_crowd_start


def vm_season_first(sid):
    """The crowd day of season sid's day 1."""
    return vm_day(calendar.timegm((sid // 100, sid % 100, 1, 0, 0, 0)))


def vm_crowd_start(sid, day):
    """The crowd at the start of season day `day`, its days 1..day-1 played: kept for the season and
    moved on a day at a time (VM_SEASON), as replaying a month of 1,000 managers every hour took
    0.4 s (now: once per server run; a new day ~40 ms, a new hour ~20 ms, all under STATE_LOCK).
    Season day 1 starts with the first crowd and the rest with their
    records, and the newcomers of earlier seasons at their first rating; a day's newcomers come in
    on their day. Never changed in place: a copy is moved on."""
    first = vm_season_first(sid)
    s, d0, crowd = VM_SEASON.get("crowd") or (None, 0, None)
    if s != sid or d0 > day:
        d0, crowd = 1, copy.deepcopy(vm_base() + vm_extra() + [m for _, _, m in vm_newcomers(first - 1)])
    elif d0 < day:
        crowd = copy.deepcopy(crowd)
    news = vm_newcomers(first + day - 2) if day > 1 else []
    joined = {m["_id"]: (jd, jh) for jd, jh, m in news}
    for d in range(d0, day):
        crowd += copy.deepcopy([m for jd, _, m in news if jd == first + d - 1])
        for vm in crowd:
            vm_play(vm, sid, d, first, joined.get(vm["_id"]))
    VM_SEASON["crowd"] = (sid, day, crowd)
    return crowd


@functools.lru_cache(maxsize=None)
def vm_skill(vid):
    return random.Random(vmseed(f"{vid}/skill")).randint(-60, 60)


def vm_play(vm, sid, d, first, joined=None, hour=None):
    """His Rank games of season day d, seeded by manager, season and day (the draw order is the
    record): a game before his join hour on his join day (joined = (crowd day, hour UTC)) never
    happened. With `hour` (today's) the later ones are drawn but not played yet, and today's 1on1 /
    VS Manager hours are kept: his presence (vm_status)."""
    rnd, skill = random.Random(vmseed(f"{vm['_id']}/{sid}/{d}")), vm_skill(vm["_id"])
    jd, jh = joined or (None, 0)
    for i in range(LADDER_COUNT):
        for _ in range(rnd.choice(VM_GAMES)):
            at, opp = rnd.choice(VM_HOURS), vm["elo"][i] + rnd.randint(-80, 80)
            won = rnd.random() < 1 / (1 + 10 ** ((opp - vm["elo"][i] - skill) / 400))
            if first + d - 1 == jd and at < jh:  # before he joined
                continue
            if hour is not None and i in (0, 3):
                vm.setdefault("hours", []).append(at)
            if hour is None or at <= hour:
                expect = 1 / (1 + 10 ** ((opp - vm["elo"][i]) / 400))
                vm["elo"][i] = max(LADDER_START, round(vm["elo"][i] + LADDER_K * (won - expect)))
                vm["wins" if won else "losses"][i] += 1


@functools.lru_cache(maxsize=None)
def vm_thirds():
    """Clubs by strength for a manager's club: a beginner gets one from the bottom third of a
    league, intermediate the middle, advanced the top (club_index lists each league's clubs
    strongest first). all_clubs, so that a club without a kit only moves its own managers (vm_make)."""
    thirds = ([], [], [])
    for _, leagues in all_clubs():
        for lid, teams in leagues:
            if lid != gen_teams.NATIONAL_LEAGUE:
                for k, t in enumerate(teams):
                    thirds[2 - min(2, 3 * k // len(teams))].append(t)
    return thirds


def vm_make(rnd, n, name, tier, played=True):
    """Manager n (id vm<n>) of tier `tier` (VM_TIERS), drawn from rnd. played: this season's
    record so far (the first crowd's), else none (a newcomer)."""
    _, grades, levels, ratings = VM_TIERS[tier]
    pool = vm_thirds()[tier] or vm_thirds()[0]
    # a club without a kit: the next one of its third that has one (no extra draw: the rest stays)
    kit = lambda t: next((c for c in pool[pool.index(t):] + pool if has_kit(c)), t)
    base = rnd.randint(*ratings)
    elo = [max(1000, base + rnd.randint(-40, 40)) for _ in range(LADDER_COUNT)]
    games = [rnd.randint(10, 60) * (tier + 1) if played else 0 for _ in range(LADDER_COUNT)]
    wins = [round(g * min(0.8, 0.35 + (e - 1000) / 2000)) for g, e in zip(games, elo)]
    forfeits = [rnd.randint(0, g // 25) for g in games]
    return {"_id": f"vm{n:04d}", "name": name, "level": rnd.randint(*levels),
            "teamid": kit(rnd.choice(pool)), "grade": rnd.randint(*grades),
            "elo": elo, "wins": wins, "forfeits": forfeits,
            "losses": [g - w - f for g, w, f in zip(games, wins, forfeits)]}


@functools.lru_cache(maxsize=None)
def vm_base():
    """The first crowd (VM_COUNT managers, VM_TIERS shares) at the start of a season."""
    rnd = random.Random(vmseed(VM_SEED))
    names = rnd.sample([w + t for w in VM_WORDS for t in VM_TAGS], VM_COUNT)
    out = []
    for tier, (share, *_) in enumerate(VM_TIERS):
        for _ in range(round(share * VM_COUNT) if tier < 2 else VM_COUNT - len(out)):
            out.append(vm_make(rnd, len(out), names[len(out)], tier))
    return out


@functools.lru_cache(maxsize=None)
def vm_extra():
    """The rest of the population (VM_EXTRA managers from VM_EXTRA_ID, then VM_EXTRA2 from
    VM_EXTRA2_ID; VM_TIERS shares each), there from day 0 with this season's record so far, like
    the first crowd."""
    return (vm_group("extra", VM_EXTRA, VM_EXTRA_ID, [w + t for w in VM_WORDS2 for t in VM_TAGS2])
            + vm_group("extra2", VM_EXTRA2, VM_EXTRA2_ID,
                       [w + t for w in VM_WORDS3 for t in VM_TAGS2 if w + t not in VM_NAMES3_MASKED]))


def vm_group(seed, n, first_id, pool):
    """n managers from first_id, named from pool, VM_TIERS shares (seeded by seed)."""
    rnd = random.Random(vmseed(f"{VM_SEED}/{seed}"))
    names = rnd.sample(pool, n)
    out = []
    for tier, (share, *_) in enumerate(VM_TIERS):
        for _ in range(round(share * n) if tier < 2 else n - len(out)):
            out.append(vm_make(rnd, first_id + len(out), names[len(out)], tier))
    return out


@functools.lru_cache(maxsize=4)
def vm_newcomers(day):
    """[(join day, join hour UTC, manager)] of the managers who joined on crowd days 1..day:
    VM_JOIN a day, tiers by VM_JOIN_TIER, a name nobody has, ids after the first crowd's, until
    the crowd (the first one, the rest of the population and them) holds VM_MAX."""
    taken = {m["name"] for m in vm_base()}
    free = sorted(w + t for w in VM_WORDS for t in VM_TAGS if w + t not in taken)
    out = []
    for d in range(1, day + 1):
        rnd = random.Random(vmseed(f"vmjoin/{d}"))
        for _ in range(rnd.choice(VM_JOIN)):
            if VM_COUNT + VM_EXTRA + VM_EXTRA2 + len(out) >= VM_MAX:
                return out
            tier = rnd.choices(range(len(VM_TIERS)), VM_JOIN_TIER)[0]
            name = free.pop(rnd.randrange(len(free)))
            out.append((d, rnd.choice(VM_HOURS), vm_make(rnd, VM_COUNT + len(out), name, tier, played=False)))
    return out


VmCard = collections.namedtuple("VmCard", "ovr spid pid team nation height born rep pace power tech passing "
                                           "defence shooting gk stamina")


@functools.lru_cache(maxsize=None)
def vm_card_pool():
    """{role (POS_ROLE of preferredposition1): [VmCard]} of every Market card, any season (in the
    classic world FO3's own seasons only): what a virtual manager's squad is drawn from (rating,
    ids, club, nation, height, birth year, reputation and the stat groups the squad themes rank by)."""
    pool, added = {}, ADDED_SEASONS if gen_teams.WORLD == "classic" else ()
    # VM opponent squads are built from Market cards rather than gen_teams' SQL squad pools, so
    # without this they can still draw a card whose bare has no fifa_ng_db.players row (e.g. the
    # season-10 Adriano 10106019). Client getBestEleven() then dereferences an empty player and
    # crashes on kickoff. Same list as the CPU squad queries; a player's own club is never filtered.
    blocked = gen_teams.ng_blocked_bares()
    born = "CAST(substr(p.birthdate, instr(p.birthdate, ' ') - 4, 4) AS INTEGER)"
    with closing(_db()) as c:
        for r in c.execute(f"""SELECT p.spid, p.playerid, p.preferredposition1, {POSOVR}, p.teamid, p.nationality,
                p.height, {born}, p.internationalrep, (p.sprintspeed + p.acceleration) / 2,
                (p.strength + p.jumping + p.headingaccuracy) / 3, (p.dribbling + p.ballcontrol + p.agility) / 3 + 3 * p.skillmoves,
                (p.shortpassing + p.vision + p.longpassing) / 3, (p.standingtackle + p.marking + p.interceptions) / 3,
                (p.finishing + p.shotpower + p.longshots) / 3, (p.gkreflexes + p.gkdiving) / 2, p.stamina FROM players p"""):
            spid, pid, pos, *rest = r
            if (0 <= pos < POS_SUB and on_market(spid) and spid // 1000000 not in added
                    and spid % 1000000 not in blocked):
                pool.setdefault(POS_ROLE[pos], []).append(VmCard(rest[0], spid, pid, *rest[1:]))
    return pool


# Squad themes (user: "Virtual manager tambah variasi dalam pemilihan skuad: ada yang ikuti meta,
# klub tertentu, negara tertentu, pemain tertentu, team color tertentu, stats tertentu"). Each
# manager builds around one theme (VM_THEMES by tier, seeded by his id, kept for good):
#   free    any card near his rating (the squads as they were)
#   club    a top club (user: "Klub dan negara top saja"; his own when it is one): its players now
#           or formerly (the club team color)
#   nation  a top nation (the nation team color)
#   color   one of the game's special team colors: a card season or a named set (tc_special_sets)
#   star    a card of one famous player (reputation 4+), the rest his top club's or nation's mates
#   meta    the stats that win games in FO3 by role (VM_META: pace up front, size and strength at the back)
#   stat    one stat group (VM_STAT_THEMES): pace, power, technique, passing, defence, shooting, youth, old school
# A theme takes cards near his rating only (+-vm_theme_width(centre): no stronger squads), a slot it
# cannot fill takes any card, and a club, nation, color or star theme must fill VM_THEME_MIN of his XI.
VM_THEMES = (("free", 30, 15, 5), ("club", 25, 20, 24), ("nation", 15, 15, 22), ("color", 5, 15, 20),
             ("star", 5, 10, 10), ("meta", 5, 10, 15), ("stat", 15, 15, 3))  # (theme, beginner, intermediate, advanced)
VM_THEME_WIDTH, VM_THEME_MIN = 8, 9
VM_THEME_UNDER = 6  # from 传奇A on: a theme card may sit at most this far under his centre
VM_THEME_UNDER_CLUB = 18  # club pools thin out most at 90+: allow lower OVR, upgraded to +10
VM_THEME_UNDER_NATION = 12  # nation pools are wider than single clubs, but still need room


def vm_theme_width(centre):
    """Theme window above his rating: VM_THEME_WIDTH below 传奇A (centre 86), then wider where
    the card pool thins out above 90: 10 at 86-90 and 12 from 92 up (see vm_theme_fit)."""
    return VM_THEME_WIDTH if centre < 86 else 10 if centre < 92 else 12


def vm_theme_fit(ovr, centre, kind=None):
    """Whether a card of rating ovr fits a theme squad centred at centre: +-VM_THEME_WIDTH below
    传奇A (centre 86), else VM_THEME_UNDER under and vm_theme_width above (no weak floaters, no
    stronger squads). Club / nation themes may reach deeper under centre: those extra cards get a
    floor grade in vm_squad (+10 from 1800, +8 from 1600) so the squad stays gold-heavy."""
    if centre < 86:
        return abs(ovr - centre) <= VM_THEME_WIDTH
    under = VM_THEME_UNDER_CLUB if kind == "club" else VM_THEME_UNDER_NATION if kind == "nation" else VM_THEME_UNDER
    return centre - under <= ovr <= centre + vm_theme_width(centre)


VM_TOP_CLUBS = (243, 241, 240, 11, 10, 5, 9, 1, 18, 21, 22, 45, 47, 44, 52, 48, 73)  # Real Madrid .. PSG
VM_TOP_NATIONS = (54, 52, 45, 21, 18, 14, 27, 34, 38, 7, 60, 10)  # Brazil .. Croatia
VM_STAT_THEMES = ("pace", "power", "tech", "passing", "defence", "shooting", "youth", "veteran")
# The meta by role, from FO3's own press (Inven, Gamemeca 2013-2018): "physical online" before the
# Impact Engine (Nov 2015: strength, height, heading), pace for everyone after it; a tall, strong,
# finishing striker; wingers with pace and a shot (cutting in); a CAM who passes and shoots; a CM
# with stamina and passing; a tall, heavy CDM; CBs with pace, strength, height and marking; an
# aggressive full back with pace; a tall keeper.
_FB = {"pace": 1.5, "defence": 1, "stamina": 0.5}
_CB = {"pace": 1, "power": 1, "height": 1, "defence": 1}
_ST = {"pace": 1, "shooting": 1, "power": 1, "height": 0.5}
VM_META = {"GK": {"gk": 2, "height": 1.5}, "SW": _CB, "CB": _CB, "FB": _FB, "WB": _FB,
           "DM": {"power": 1, "height": 1, "defence": 1, "stamina": 0.5}, "CM": {"stamina": 1, "passing": 1, "pace": 0.5},
           "WM": {"pace": 1, "passing": 0.5, "stamina": 0.5, "shooting": 0.5}, "AM": {"passing": 1, "shooting": 1, "power": 0.5},
           "W": {"pace": 1.5, "shooting": 1, "tech": 0.5}, "CF": _ST, "ST": _ST}
# the cards rankers fielded (same sources): Drogba, Ibrahimovic, C. Ronaldo, Pogba, Yaya Toure, Rio
# Ferdinand, Hummels, Rojo, Neuer, Henry, Ronaldinho, Vieira, Gullit, Rijkaard, van Basten, Crespo,
# van Nistelrooy, Maldini, van der Sar, Effenberg, Kompany, Ronaldo (R9), Courtois, Messi and
# Neymar after the new engine: a meta squad takes them when they are near his rating
VM_META_ICONS = frozenset((31432, 41236, 20801, 195864, 20289, 7289, 178603, 201862, 167495, 1625, 28130, 1419, 214100,
                           214098, 192181, 7512, 10264, 1109, 51539, 215558, 139720, 37576, 192119, 158023, 190871))


def vm_score(c, role, kind):
    """How well card c (VmCard) fits a meta or stat theme in role (higher is better)."""
    feat = lambda k: (c.height - 170) * 2 if k == "height" else getattr(c, k)
    if kind == "meta":
        return sum(w * feat(k) for k, w in VM_META[role].items()) + 40 * (c.pid in VM_META_ICONS)
    if kind in ("youth", "veteran"):
        return c.born if kind == "youth" else -c.born
    return feat("gk") + feat("height") / 2 if role == "GK" else feat(kind)  # a keeper is picked as a keeper


@functools.lru_cache(maxsize=None)
def vm_theme_keys():
    """{theme: candidate keys}: the top clubs and nations, the special team colors with 40 or more
    Market cards (not the admin page's colors and seasons: they would change every crowd squad)."""
    sets = tc_special_sets()
    own = {cid for cid, *_ in tc_custom()} | {TC_SEASON + code for code in CUSTOM_SEASON_CODES}
    return {"club": list(VM_TOP_CLUBS), "nation": list(VM_TOP_NATIONS),
            "color": sorted(cid for cid, (spids, _) in sets.items() if len(spids & market_spids()) >= 40 and cid not in own)}


@functools.lru_cache(maxsize=512)
def vm_theme_pool(kind, key):
    """{role: [VmCard]} of the cards a club / nation / color theme takes."""
    hist = tc_static()[1]
    spids = tc_special_sets()[key][0] if kind == "color" else None
    fits = {"club": lambda c: c.team == key or key in hist.get(c.pid, ()), "nation": lambda c: c.nation == key,
            "color": lambda c: c.spid in spids}[kind]
    return {role: [c for c in cs if fits(c)] for role, cs in vm_card_pool().items()}


def vm_theme_cover(kind, key, roles, centre):
    """XI slots (roles) a club / nation / color theme fills near the rating centre."""
    pool = vm_theme_pool(kind, key)
    return sum(min(n, sum(vm_theme_fit(c.ovr, centre, kind) for c in pool.get(role, ())))
               for role, n in collections.Counter(roles).items())


@functools.lru_cache(maxsize=1)
def vm_nation_teamids():
    """{nationality code: national teamid} of the game's national sides (config/nations.json).
    VM_TOP_NATIONS holds EA nationality codes; a match side's teamid is the national team's
    own id (league 78), which is what the cup picker and kit loader use."""
    out = {}
    for tid, code in sorted(gen_teams.nation_codes().items()):
        out.setdefault(code, tid)
    return out


def vm_theme_teamid(vm, theme):
    """The team a manager's side plays under: a club or nation theme takes that club / national
    side so its crest and kit match the cards. Season / special-color, star, meta and stat themes
    have no single club (e.g. the 终极巨星 color) and keep the manager's own teamid."""
    kind, key = theme
    if kind == "club":
        return key
    if kind == "nation":
        return vm_nation_teamids().get(key, vm["teamid"])
    return vm["teamid"]


@functools.lru_cache(maxsize=4096)
def vm_theme(vid, centre, roles, teamid):
    """(theme, key) of a manager's squad (VM_THEMES), seeded by his id: drawn by his tier (by his
    rating centre) until one fits his XI roles near his rating; else free."""
    rnd = random.Random(vmseed(f"{vid}/theme"))
    tier = 0 if centre < 69 else 1 if centre < 76 else 2
    keys = vm_theme_keys()
    fills = lambda kind, key: vm_theme_cover(kind, key, roles, centre) >= VM_THEME_MIN
    for _ in range(6):
        kind = rnd.choices([t for t, *_ in VM_THEMES], [w[tier] for _, *w in VM_THEMES])[0]
        if kind in ("free", "meta"):
            return kind, None
        if kind == "stat":
            return kind, rnd.choice(VM_STAT_THEMES)
        if kind == "star":
            pool = vm_card_pool()
            stars = sorted({c.pid for role in set(roles) for c in pool.get(role, ())
                            if c.rep >= 4 and centre - 4 <= c.ovr <= centre + 10})
            for pid in rnd.sample(stars, min(8, len(stars))):
                c = next(c for cs in pool.values() for c in cs if c.pid == pid)
                for mates in rnd.sample([("club", c.team), ("nation", c.nation)], 2):
                    if mates[1] in keys[mates[0]] and fills(*mates):
                        return kind, (pid, *mates)
            continue
        first = [teamid] if kind == "club" and teamid in VM_TOP_CLUBS else []
        for key in first + rnd.sample(keys[kind], min(12, len(keys[kind]))):
            if fills(kind, key):
                return kind, key
    return "free", None


def vm_theme_cards(theme, role, centre, used):
    """The cards his theme takes for a slot in role (none: any card near his rating)."""
    kind, key = theme
    if kind == "free":
        return []
    pool = (vm_theme_pool(*key[1:]) if kind == "star" else vm_theme_pool(kind, key)
            if kind in ("club", "nation", "color") else vm_card_pool())
    cand = [c for c in pool.get(role, ())
            if vm_theme_fit(c.ovr, centre, kind) and c.pid not in used]
    if cand and kind in ("meta", "stat"):  # the best fifth of the cards near his rating
        cand.sort(key=lambda c: -vm_score(c, role, key if kind == "stat" else kind))
        return cand[:max(3, len(cand) // 5)]
    return cand


# A virtual manager's playing style (issue #30). The match reads side.<x>.tactics[squad.tactic or 0]
# (build-up, chance creation, defence) and side.team.squad (formation id, each slot's pos and
# starting [attack participation, defence participation, x, y]) for the CPU side exactly as for
# mine (fifazf 0x9480d0 -> 0x9c2310 at kick-off). teammentality is not applied to a CPU side.
# Sliders 1..100 (<34 low, >=67 high); radios positioning 1 organised / 2 free form, defenderline
# 1 cover / 2 offside trap; participation 0 medium, 1 low, 2 high. The first four are the engine's
# own presets (fifazf 0x17742f8: Possession, Counter Attack, High Pressure, Long Ball).
VM_STYLES = {  # (bus speed, pass, positioning, cc pass, cross, shoot, positioning, def pressure,
               # aggression, width, defenderline), mentality, formation, (att, def) for DF / MF / FW
    "possession": ((20, 20, 2, 25, 25, 25, 2, 50, 25, 50, 1), 3, "4-3-3(1)", ((0, 0), (0, 0), (2, 1))),
    "counter": ((95, 50, 1, 50, 50, 50, 1, 10, 50, 60, 1), 2, "4-4-1-1(1)", ((1, 2), (0, 2), (2, 1))),
    "press": ((50, 50, 1, 75, 50, 75, 1, 85, 75, 25, 2), 4, "4-2-3-1(1)", ((0, 2), (2, 2), (2, 2))),
    "longball": ((90, 90, 1, 75, 75, 75, 1, 50, 75, 50, 1), 3, "4-4-2(1)", ((1, 2), (0, 0), (2, 1))),
    "parkbus": ((30, 70, 1, 30, 40, 30, 1, 15, 40, 25, 1), 1, "5-4-1(2)", ((1, 2), (1, 2), (2, 1))),
    "allout": ((80, 45, 2, 80, 70, 85, 2, 75, 70, 70, 2), 5, "4-2-4", ((2, 0), (2, 0), (2, 1))),
}


def vm_style(vm):
    return random.Random(vmseed(f"{vm['_id']}/style")).choice(sorted(VM_STYLES))


def style_tactic(name, i=0):
    v, mentality = VM_STYLES[name][:2]
    return {"id": i, "name": "", "teammentality": mentality,
            "bus": {"buildupspeed": v[0], "passing": v[1], "positioning": v[2]},
            "cc": {"passing": v[3], "crossing": v[4], "shooting": v[5], "positioning": v[6]},
            "def": {"mentality": v[7], "aggression": v[8], "teamwidth": v[9], "defenderline": v[10]}}


def style_slots(name):
    """His style's formation as squad slots [{pos, starting}] (11), or None if the client's
    formation table lacks it."""
    _, _, formation, part = VM_STYLES[name]
    form = next((f for f in formation_table()["common"] if f["formationname"] == formation), None)
    line = lambda p: (0, 0) if p == 0 else part[0 if p <= 8 else 1 if p <= 19 else 2]  # GK / DF 1-8 / MF 9-19 / FW
    return form and [{"pos": p, "starting": [*line(p), o["x"], o["y"]]} for p, o in zip(form["positions"], form["offsets"])]


def vm_team(vid, day=None, elo=None):
    """A virtual manager's squad on crowd day `day` (today by default): vm_squad. `elo` overrides
    his strength rating with the ladder slot being played (matching's rating, not his best slot)."""
    return vm_squad(vid, vm_day() if day is None else day, elo)


def vm_origin(vid, day):
    """(join day, record) of manager vid as he joined the crowd (vm_base: day 0), or None."""
    return next(((jd, m) for jd, _, m in vm_newcomers(day) if m["_id"] == vid),
                next(((0, m) for m in vm_base() + vm_extra() if m["_id"] == vid), None))


@functools.lru_cache(maxsize=None)
def vm_live_elo(vid, day):
    """His best ladder rating at the start of crowd day `day` (the crowd virtual_managers builds,
    hour 0); his base rating on another day (a test's day, team value history)."""
    _, base = vm_origin(vid, day)
    if day != vm_day():
        return max(base["elo"])
    t = VM_EPOCH + day * 86400
    sid = ladder_season(t)[0]
    m = next((m for m in vm_crowd(sid, time.gmtime(t).tm_mday, 0) if m["_id"] == vid), None)
    return max(m["elo"]) if m else max(base["elo"])


def vm_centre(vm, live):
    """His card rating centre: 64 (a beginner) to 82 by his first ladder rating, or from 传奇A
    (live rating 1700) on: 86 at 1700, 90 at 1800, 92 at 1860, 96 at 1920, 100 at 1980 (the
    ultimate legends)."""
    if live >= 1700:
        return 100 if live >= 1980 else 96 if live >= 1920 else 92 if live >= 1860 else 90 if live >= 1800 else 86
    return 64 + (max(vm["elo"]) - LADDER_START) * 18 // 780


def vm_grade_range(live):
    """(gfloor, gmax) card upgrade range by the opponent's live ladder rating: +5 silver from
    职业C (1300), occasional +8 gold from 世界级 (1450), silver/gold mix from 传奇C (1600),
    mostly +8 from 传奇B (1650), all +8 from 传奇A (1700), occasional +9 from 1750,
    +10 from 1800 and all +10 from 1920. See vm_grade_draw for the per-tier draw weights."""
    if live >= 1920:
        return 10, 10
    if live >= 1860:
        return 9, 10
    if live >= 1800:
        return 8, 10
    if live >= 1750:
        return 8, 9
    if live >= 1700:
        return 8, 8
    if live >= 1650:
        return 7, 8
    if live >= 1600:
        return 6, 8
    if live >= 1450:
        return 6, 8
    if live >= 1350:
        return 5, 6
    if live >= 1300:
        return 5, 5
    if live >= 1150:
        return 2, 4
    return 1, 3


def vm_grade_draw(live):
    """Offsets below gmax when drawing a new card: how often it sits at gmax vs lower."""
    if live >= 1860:
        return (0, 0, 1, 2)
    if live >= 1800:
        return (0, 1, 1, 2)
    if live >= 1750:
        return (0, 1, 1, 1, 1, 1, 1, 1, 1, 1)
    if live >= 1700:
        return (0,)
    if live >= 1650:
        return (0, 0, 0, 1)
    if live >= 1600:
        return (0, 0, 1, 1, 2)
    if live >= 1450:
        return (0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2, 2, 2)
    return (0, 1, 1, 2)


@functools.lru_cache(maxsize=512)
def vm_squad(vid, day, elo=None):
    """His squad on crowd day `day` (user: "skuad lawan kurang random session"): his style's
    formation (VM_STYLES; else his club's) and his club's kit, every position a random card of any
    season in that role, rated by his first ladder rating (about 64 for a beginner to 82 at
    Legendary, +-4; see vm_centre for 传奇A and up), plus 7 on the bench. Each card has its own grade
    and is at PLAYER_MAX_LEVEL (23). Then every day since he joined lives
    (VM_LIFE, seeded by his id and the day): a transfer swaps one of his 18 for another card of
    that role, an upgrade try moves one card by the Upgrade odds (ENHANCE_RATE; a failed try from
    +ENHANCE_DROP_FROM drops a grade; bounded by vm_grade_range(live) / vm_grade_draw(live):
    +5 silver from 职业C, occasional +8 from 世界级, silver/gold mix from 传奇C, mostly +8
    from 传奇B, all +8 from 传奇A (1700), occasional +9 from 1750, all +10 from 1920;
    never below his floor)."""
    joined, vm = vm_origin(vid, day)
    rnd, rc = random.Random(vmseed(vid)), random.Random(vmseed(f"{vid}/cards"))
    club = roster_team(vm["teamid"])
    slots = style_slots(vm_style(vm))
    formation = next((f["formationid"] for f in formation_table()["common"]
                      if slots and f["formationname"] == VM_STYLES[vm_style(vm)][2]), club["squad"].get("formation"))
    live = vm_live_elo(vid, day) if elo is None else elo
    centre = vm_centre(vm, live)
    gfloor, gmax = vm_grade_range(live)
    pool = vm_card_pool()
    xi = slots or club["squad"]["positions"]
    roles = tuple(POS_ROLE[s["pos"]] for s in xi)
    theme = vm_theme(vid, centre, roles, vm["teamid"])  # his squad theme (VM_THEMES)
    star = theme[1][0] if theme[0] == "star" else None

    def card(slot, r, used):
        """(slot, rating, spid, playerid, grade, level): a new card for slot near his rating, of
        his theme when it has one."""
        role = POS_ROLE[slot["pos"]] if slot["pos"] < POS_SUB else r.choice(("CB", "CM", "ST", "W", "FB"))
        cand = vm_theme_cards(theme, role, centre, used)
        for width in () if cand else (4, 8, 16, 99):
            cand = [c for c in pool.get(role, ()) if abs(c.ovr - centre) <= width and c.pid not in used]
            if cand:
                break
        c = r.choice(cand)
        if live >= 1300 and c.ovr < centre - VM_THEME_UNDER:  # lower OVR admitted by the wider club/nation window
            grade = 10 if live >= 1800 else 8 if live >= 1600 else 7 if live >= 1450 else 5
        elif gfloor >= 5:  # silver / gold: sit near gmax, with 50% +10 from 1860
            grade = max(gfloor, gmax - rc.choice(vm_grade_draw(live)))
        else:
            grade = max(1, gfloor, min(gmax, vm["grade"] + rc.choice((-1, 0, 0, 1))))
        return [slot, c.ovr, c.spid, c.pid, grade, PLAYER_MAX_LEVEL]

    chosen = []
    for slot in xi + [{"pos": POS_SUB}] * 7:
        chosen.append(card(slot, rnd, {c[3] for c in chosen}))
    if star and star not in {c[3] for c in chosen[:len(roles)]}:  # his favourite player in his XI: his best card near his rating
        cards = [(c, k) for k, role in enumerate(roles) for c in pool.get(role, ())
                 if c.pid == star and centre - 4 <= c.ovr <= centre + 10]
        if cards:
            c, k = max(cards, key=lambda x: (x[0].ovr, -x[1]))
            out, chosen[k][1:4] = chosen[k][1:4], [c.ovr, c.spid, c.pid]
            for b in chosen[len(roles):]:  # drawn for the bench before: the starter he replaces sits there
                if b[3] == star:
                    b[1:4] = out
    for d in range(joined + 1, day + 1):
        r = random.Random(vmseed(f"{vid}/life/{d}"))
        if r.random() < VM_LIFE[0]:  # a transfer: one out, one in (the Market); never his star
            k = r.randrange(len(chosen))
            if chosen[k][3] != star:
                chosen[k] = card(chosen[k][0], r, {c[3] for c in chosen})
        if r.random() < VM_LIFE[1]:  # an upgrade try
            c = chosen[r.randrange(len(chosen))]
            if c[4] < gmax:
                g = c[4]
                # Virtual managers have no material card: use the diagonal cell
                # (material = target), identical to the old 1D rate for old configs.
                p = ENHANCE_RATE[g][g - 1] if 1 <= g < len(ENHANCE_RATE) else 1.0
                c[4] += 1 if r.random() < p else -(g >= ENHANCE_DROP_FROM and g > gfloor)
    with closing(_db()) as c:
        players = [{"spid": spid, "expandme": "player", "price": ovr, "jersey": n + 1, "grade": g,
                    "levelinfo": {"level": lv, "exp": 0}, "jerseyname": gen_teams.jersey_name(c, pid, spid),
                    "__badges": card_badges(spid)}
                   for n, (_, ovr, spid, pid, g, lv) in enumerate(chosen)]
    # his cards' growth (Player Growth): points by his rating, 0 for a beginner up to a card's
    # limit at Legendary, on the stats of the card's role at its slot (the bench: its own position)
    budget = max(0, min(GROWTH_PLAYER_LIMIT, (max(vm["elo"]) - LADDER_START) * GROWTH_PLAYER_LIMIT // 780))
    for p, (slot, _, spid, *_) in zip(players, chosen):
        sp = vm_growth(vid, spid, POS_ROLE[slot["pos"]] if slot["pos"] < POS_SUB else card_role(spid), budget)
        if sp:
            p["sp"] = sp
    xi = [(slot, ovr, spid) for slot, ovr, spid, *_ in chosen if slot["pos"] < POS_SUB]
    best = sorted(xi, key=lambda x: -x[1])  # the kickers: his best outfield players (never the GK)
    squad = {"positions": [{**slot, "spid": spid} for slot, _, spid in xi], "captain": best[0][2],
             "kickers": [spid for slot, _, spid in best if slot["pos"]][:KICKERS], "formation": formation}
    return {"teamid": vm_theme_teamid(vm, theme), "squad": squad, "players": players,
            "formations": club.get("formations", [])}


VM_STAFF_ORDER = ("FW", "MF", "DF", "GK", "MEDICAL", "PREMIUM", "FRONT")  # the role frames a manager fills as he rises


def vm_staff(vm):
    """A virtual manager's staff (user: "harus mempunyai staff sesuai dengan level nya"): one role
    frame more every 12 levels (VM_STAFF_ORDER: an FW coach at level 1, all 7 from level 72), each a
    staff of that position of about grade 1 + level / 12 (+-1 half star; 5 stars near level 100),
    seeded by his id, always under contract. The staff fields of a raw team (staff_team)."""
    rng, level = random.Random(vmseed(f"{vm['_id']}/staff")), vm["level"]
    staffs, slots = [], [None] * len(STAFF_SLOTS)
    for k, pos in enumerate(VM_STAFF_ORDER[:min(len(VM_STAFF_ORDER), 1 + level // 12)]):
        sid = rng.choice([i for i, c in STAFF_CATALOGUE.items() if c[0] == pos and c[1]])
        s = staff_make(sid, max(1, min(STAFF_MAX_GRADE, 1 + level // 12 + rng.choice((-1, 0, 0, 1)))), rng)
        s.update(_id=f"{vm['_id']}st{k}", status="appointed")
        staffs.append(s)
        slots[STAFF_SLOTS.index(pos)] = s["_id"]
    return {"staffs": staffs, "staffslots": slots}


def vm_colors_staff(team, vm):
    """A virtual manager's owned_team with what boosts his starters in a match (user: "Virtual
    manager harus dapat bonus team color saat bertanding"): the team colors his XI meets, as mine,
    and his staff (an AI club stays without: a whole club would have its +4 for free)."""
    team["teamcolors"] = active_teamcolors(team)
    team.update(staff_match(staff_team(vm_staff(vm))))
    return team


def vm_side(vm, elo=None):
    """match.side for a virtual manager: his squad (each card at its grade and level) with its
    team colors and his staff, his style's tactic, his name on it (not "COM"). His club / nation
    theme also supplies the side's teamid (kit and crest), while season / special-color themes
    keep his own club. `elo` is the ladder slot being played, so his cards match the rating shown
    on the match screen instead of his best slot's rating."""
    team = copy.deepcopy(vm_team(vm["_id"], elo=elo))
    side = match_side(team, team["teamid"],
                      tactics=[style_tactic(vm_style(vm))], cpu_form=True)
    vm_colors_staff(side["team"], vm)
    side["players"] = [{"id": vm["_id"], "name": vm["name"], "levelinfo": {"level": vm["level"], "exp": 0}}]
    return side


def vm_ovr(vid, day=None):
    """A virtual manager's FW / MF / DF ratings: team_summary of his squad (grades and levels in)
    with his team colors and staff, as my own summary counts mine."""
    return vm_ratings(vid, vm_day() if day is None else day)


@functools.lru_cache(maxsize=512)
def vm_ratings(vid, day):
    team = vm_squad(vid, day)
    owned = vm_colors_staff(owned_team(copy.deepcopy(team)), vm_origin(vid, day)[1])
    ovr = team_summary(owned, team["teamid"]).get("ovr") or {}
    return {k: ovr.get(k, 0) for k in ("FW", "MF", "DF")}


def ladder_board(st, i):
    """Ladder i's ranking, the virtual managers and me: [(elo, name, _id)], best first."""
    me = my_coach(st)
    mine = [(my_ladder(st)["elo"][i], me["name"], me["_id"])] if my_ladder(st)["games"][i] else []
    return sorted([(m["elo"][i], m["name"], m["_id"]) for m in virtual_managers()] + mine, key=lambda e: -e[0])


def ep_ladder_leaderboard(query, body):
    st = _state()
    return _json([[{"_id": i_, "name": n, "elo": e, "rank": r + 1} for r, (e, n, i_) in enumerate(ladder_board(st, i)[:10])]
                  for i in range(LADDER_COUNT)])


def vm_friends():
    """Every fifth manager of the first crowd is a friend (a spread over the tiers): the Rank
    friends ranking and the Messenger friends list are the same 20."""
    return virtual_managers()[:VM_COUNT:VM_COUNT // VM_FRIENDS]


def ep_ladder_friends(query, body):
    return _json([{**{k: m[k] for k in ("_id", "name", "teamid", "elo", "wins", "losses", "forfeits")},
                   "ovr": vm_ovr(m["_id"])} for m in vm_friends()])


# Manager > Peringkat manajer (CoachRankingTabPage, issue #33: the list spun forever on {}).
# GET /coach/me/teamvalue/history {values}: my team value on each of the last TV_DAYS days, oldest
# first (the graph is 30 points of 12 px and dates them by the client's clock; no values = its
# spinner never stops). GET /rank/teamvalue/friend | club: a top-level array of {_id, rank, name,
# level, ovr {FW, MF, DF}, teamvalue {val}, fluc = yesterday's rank - today's (none = "NEW")}.
# Friends = the Messenger's 20 virtual managers and me; there are no clubs (club: {}), so the club
# tab says "not in any club". A team's value is the client's own (CoachProxy.expandTeam): the
# prices of its Tim inti cards. POST /coach/me/hiderank {hiderank} hides my name on the club tab.
TV_DAYS = 30


def first_team_value(team):
    return sum(p["price"] for p in team["players"] if p.get("state") == "first")


@functools.lru_cache(maxsize=256)
def vm_value(vid, day):
    """A virtual manager's team value on crowd day `day` (set_economy drops these)."""
    return first_team_value(owned_team(copy.deepcopy(vm_squad(vid, day))))


def tv_history(st):
    """My team value on each of the last TV_DAYS crowd days, oldest first: coach["tvhist"] {day:
    EP}, today's taken now; a day without one repeats the one before (the first known, before)."""
    coach, today = my_coach(st), vm_day()
    hist = {int(d): v for d, v in coach.get("tvhist", {}).items() if int(d) > today - TV_DAYS}
    hist[today] = first_team_value(coach_me(st, coach["slot"])["team"])
    coach["tvhist"] = {str(d): v for d, v in hist.items()}
    last, out = hist[min(hist)], []
    for d in range(today - TV_DAYS + 1, today + 1):
        last = hist.get(d, last)
        out.append(last)
    return out


def ep_tv_history(query, body):
    st = _state()
    values = tv_history(st)
    _save(st)
    return _json({"values": values})


def ep_rank_friends(query, body, vms=None):
    st = _state()
    coach, day = my_coach(st), vm_day()
    me, hist = coach_me(st, coach["slot"]), tv_history(st)
    _save(st)
    rows = [(m["_id"], m["name"], m["level"], vm_ovr(m["_id"]), vm_value(m["_id"], day),
             vm_value(m["_id"], day - 1 if vm_origin(m["_id"], day - 1) else day))
            for m in (vm_friends() if vms is None else vms)]
    rows.append((coach["_id"], coach["name"], me["levelinfo"]["level"],
                 {k: (me["summary"].get("ovr") or {}).get(k, 0) for k in ("FW", "MF", "DF")}, hist[-1], hist[-2]))
    before = {r[0]: k for k, r in enumerate(sorted(rows, key=lambda r: (-r[5], -r[2])), 1)}
    return _json([{"_id": i_, "name": n, "level": lv, "ovr": o, "teamvalue": {"val": v}, "rank": k, "fluc": before[i_] - k}
                  for k, (i_, n, lv, o, v, _) in enumerate(sorted(rows, key=lambda r: (-r[4], -r[2])), 1)])


def ep_hiderank(query, body):
    st = _state()
    my_coach(st)["hiderank"] = bool(json.loads(body or b"{}").get("hiderank"))
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, _default_slot(st))})


def ep_my_summary(cid, query, body):
    """GET /coach/<my id>/summary: my own profile (my row's Info button on a ranking), as
    ep_vm_summary gives a virtual manager's."""
    st = _state()
    coach = my_coach(st)
    if coach["_id"] != cid:
        return _json({"result": False, "reason": "invalid coach id"})
    me = coach_me(st, coach["slot"])
    return _json({"coach": {"_id": cid, "id": cid, **{k: me[k] for k in ("name", "levelinfo", "currentbadge", "playtime", "profile")},
                            "statistics": {"ladder": me["statistics"]["ladder"]}}, "friends": VM_FRIENDS})


def ep_coach_by_id(cid, query, body):
    """GET /coach/<my 24-hex id>: my own profile's squad popup. The exhibition / custom-match
    room's "my squad" button asks for the coach by its real id (not /coach/me); the client hands
    the whole object to PlayerListUtil.generateCaptainFromCoachInfo, which dereferences
    coach.team.captain/.squad/.players immediately. There was only /coach/<id>/summary and
    /coach/<vm id>, so this fell through to {} and threw #1010. Return the same body as
    /coach/me for my own id; any other id stays an empty object."""
    st = _state()
    coach = my_coach(st)
    if coach["_id"] != cid:
        return _json({})
    return _json(coach_me(st, coach["slot"]))


def ep_coach_profile(query, body):
    """PUT /coach/me/profile {description} | {picture: a card's _id} (Info Manager's Summary: its
    intro box, its manager photo; the photo redraws on result true)."""
    req = json.loads(body or b"{}")
    st = _state()
    prof = my_coach(st).setdefault("profile", {})
    if isinstance(req.get("description"), str):
        prof["description"] = req["description"][:200]
    if req.get("picture") is not None:
        prof["picture"] = str(req["picture"])
    _save(st)
    return _json({"result": True})


def vm_status(vm, hour=None):
    """His Messenger presence now (issue #30, simulated online presence): "busy" in an hour he has
    a Rank game today (vm_crowd), "online" the hour before or after one, else "offline". Game hours
    are VM_HOURS (08:00..02:00 WIB)."""
    h = time.gmtime().tm_hour if hour is None else hour
    hours = set(vm.get("hours", ()))
    return "busy" if h in hours else "online" if {(h - 1) % 24, (h + 1) % 24} & hours else "offline"


def ep_contact_list(query, body):
    """GET /contact/list (MessengerProxy): the friends list, the only place the client shows who
    is online. The 20 friends with their presence; newfriends must be an Array once friends is not
    empty (MessengerProxy.checkFriends throws and the messenger never gets ready). Left out on
    purpose: group (null = "Teman"; an unknown name asserts), club, channelid (0 disables "go to
    his channel")."""
    return _json({"friends": [{"_id": m["_id"], "coachname": m["name"], "status": vm_status(m), "level": m["level"],
                               "currdivision": f"DIVISION_{ladder_division(m['elo'][0])}"} for m in vm_friends()],
                  "newfriends": [], "requesting": [], "requested": [], "groups": []})


def presence_loop():
    """The server's thread: a /presence/<id> push for every friend whose status changed (the
    client repaints the friends list from these pushes, not from /contact/list again). The crowd
    is read under STATE_LOCK like a request's (its caches are built on first use)."""
    last = {}
    while True:
        try:
            with STATE_LOCK:
                st = _state()
                v = club_view(st)
                now = {m["_id"]: vm_status(m) for m in vm_friends() + [m["vm"] for m in (v["members"] if v else []) if m["vm"]]}
                club_idle(st)
                channel_idle()
            for vid, s in now.items():
                if last.get(vid) not in (None, s):
                    messenger_push(f"/presence/{vid}", {"status": s})
            last = now
        except Exception as e:  # keep the presence going
            print(f"presence loop: {e!r}", flush=True)
        time.sleep(60)


def ep_vm_summary(vid, query, body):
    """GET /coach/<vm id>/summary[?view=true]: his profile (the Info button of a friend or of the
    Rank friends ranking -> CoachUserPopupScreen; with {} it stayed invisible and kept the keys).
    The popup reads the last season and its 1on1 index; coach.roster is left out (an old one
    closes it)."""
    vm = vm_by_id(vid)
    if not vm:
        return _json({"result": False, "reason": "invalid coach id"})  # "Manager tidak lagi tersedia"
    now = time.time()
    day = time.strftime("%Y%m%d", time.gmtime(now))
    season = {"sid": str(ladder_season(now)[0]), "wins": vm["wins"], "losses": vm["losses"], "forfeits": vm["forfeits"],
              "elos": [[{"elo": e, "dateymd": day}] for e in vm["elo"]]}
    return _json({"coach": {"_id": vm["_id"], "id": vm["_id"], "name": vm["name"], "levelinfo": {"level": vm["level"], "exp": 0},
                            "currentbadge": 0, "playtime": 0, "profile": {"description": "", "views": 0},
                            "statistics": {"ladder": {"seasons": [season]}}}, "friends": VM_FRIENDS})


def ep_vm_ladder_info(vid, query, body):
    """GET /ladder/<vm id>/info (his profile): his 1on1 rating and rank."""
    vm = vm_by_id(vid)
    if not vm:
        return _json({})
    rank = next(r + 1 for r, e in enumerate(ladder_board(_state(), 0)) if e[2] == vid)
    return _json({"sid": str(ladder_season()[0]), "ladder_pvp_1v1": {"rank": rank, "elo": vm["elo"][0]}})


def ep_vm_coach(vid, query, body):
    """GET /coach/<vm id>?path=team (his profile): the team object itself; GET /coach/<vm id>
    (its squad popup, PlayerListUtil.generateCaptainFromCoachInfo): a coach like /coach/me, with
    the team and teamsquadlist.preset."""
    vm = vm_by_id(vid)
    if not vm:
        return _json({})
    team = vm_side(vm)["team"]
    if "path=team" in query:
        return _json(team)
    return _json({"id": vm["_id"], "_id": vm["_id"], "name": vm["name"], "teamid": vm["teamid"],
                  "levelinfo": {"level": vm["level"], "exp": 0}, "team": team, "kit": team.get("kit"),
                  "summary": team.get("summary"), "formations": team.get("formations", []),
                  "teamsquadlist": {"preset": preset_squads(team)}})


def ladder_season(t=None):
    """(sid, start, next) of the ladder season: the calendar month (sid yyyymm)."""
    y, mo = time.gmtime(t or time.time())[:2]
    nxt = (y + mo // 12, mo % 12 + 1)
    return y * 100 + mo, w3c(calendar.timegm((y, mo, 1, 0, 0, 0))), w3c(calendar.timegm((*nxt, 1, 0, 0, 0)))


def ep_ladder_season_info(query, body):
    sid, start, nxt = ladder_season()
    prev = sid - 1 if sid % 100 > 1 else sid - 89  # 202601 -> 202512
    return _json({"sid": sid, "prevsid": prev, "start": start, "end": nxt})


# --------------------------------------------------------------------------- #
# Matches against the virtual managers (issue #30, stage 2). The Rank buttons open a room and
# search at once (RoomController: POST /room {slotsize, type pvp_ladder_mgr | ...} -> resources
# [/room/<id>], RoomProxy base uri /room; quick match -> POST /matchmaking). The room's stage
# drives the screen (room / searching / matched ...) and matchmaking.resources carries the match
# (processRoomMatchmakingResource -> MatchProxy.registerByResource). The match is the real PvP
# type (Ladder_MGR_PvP_1v1 / Ladder_PvP_1v1): squad screen, multiplay game setting screen,
# then a match the client plays against its CPU, as the native session holds my user only
# (ladder_match). The opponent is the virtual manager nearest my rating, his club with every
# card at his grade; the result comes in by PUT /match/<id>/end. Enums: LADDER_IDX_1VS1 0,
# 2VS2 1, 3VS3 2, MANAGER 3; feature names vs1 / mgr1 (getLadderNameByIdx). My record is per
# season (the month) and goes out as /ladder/my/info ladder_<pvp_1v1 | mgr_pvp_1v1> and
# /coach/me statistics.ladder {seasons [{sid, elos [i] [...], wins, losses, forfeits, rank,
# division [i] {name, rank}, highrecord [i] {elo, rank}}], highrecords {elo [i], division [i]}}.
# --------------------------------------------------------------------------- #
LADDER_START, LADDER_K = 1000, 32
# A fresh player / new season starts here in both Ladder and KOTH (PROFESSIONAL_A / expert A,
# division rating 1400). This is only the player's starting rating; LADDER_START stays the fixed
# zero point of the difficulty formula (10 + (vm_elo - LADDER_START)//50), the VM strength curves
# and the rating floor, so raising it makes opponents stronger without inflating their displayed
# difficulty or weakening the VMs.
START_RATING = 1400
LADDER_DEPLOY = 5  # Enums.LADDER_MAX_DEPLOY_MATCH: placement matches
LADDER_MY_KEYS = {0: "ladder_pvp_1v1", 1: "ladder_pvp_2v2", 2: "ladder_pvp_3v3", 3: "ladder_mgr_pvp_1v1"}
LADDER_TYPES = ("Ladder_PvP_1v1", "Ladder_PvP_2v2", "Ladder_PvP_3v3", "Ladder_MGR_PvP_1v1")  # LadderMatchController.matchTypes


def ladder_index(room_type):
    return 3 if "mgr" in str(room_type) else 0


# Multiple > Persahabatan (issue #36: "Friendly Matches ... not working"; the screen was empty
# without features.friendlymatch). Its rooms (RoomController.createARoom: POST /room {type}) play
# against AI on the Rank path (the one-user session, see ladder_match): Quick match and Random
# match (pvp_random) search and find a virtual manager; a custom room (pvp_referee / pvp_custom)
# plays one invited from the friends list (POST /room/<id>/invite/<id>: he joins and gets ready);
# vs COM (pve*, PUT /room/<id>/type) plays the club picked in the room's AI picker (PUT
# /room/<id>/AI {index {nation, league, team, difficulty}}: indices into the client's SORTNATION,
# SORTLEAGUE/<nation>, SORTTEAM/<league> lists without 2111, difficulty 0..4 = Amateur..Legendary)
# once I press Mulai (PUT /room/<id>/side/left/ready). Results count in statistics.friendly
# {quick, custom, vscom} (friendly_record), not in the Rank ratings.
def room_kind(room_type):
    t = str(room_type)
    return ("ladder" if "ladder" in t else "koth" if t == "esports2" else "exhibition" if t == "pvp_exhibition"
            else "boxing" if t.endswith("_boxingday") else "vscom" if t.startswith("pve") else "friendly")


def room_ai_team(room):
    """The club the room's AI picker shows (RoomProxy's lists, 2111 dropped)."""
    idx = (room.get("AI") or {}).get("index") or {}
    pick = lambda xs, k: [x for x in xs if int(x) != 2111][max(0, min(int(idx.get(k) or 0), len([x for x in xs if int(x) != 2111]) - 1))]
    nation = pick([n for n, _ in club_index()], "nation")
    league = pick([lid for lid, _ in dict(club_index())[nation]], "league")
    return int(pick(json.loads(ep_sortteam("", b"")[1]).get(str(league)) or [my_teamid(_state())], "team"))


def room_vm(vm):
    """A virtual manager as a room user (the custom room's slot reads summary.id and summary.ovr)."""
    return {"id": vm["_id"], "_id": vm["_id"], "name": vm["name"], "teamid": vm["teamid"],
            "levelinfo": {"level": vm["level"], "exp": 0}, "captain": True, "summary": {"id": vm["teamid"], "ovr": vm_ovr(vm["_id"])}}


@functools.lru_cache(maxsize=None)
def ladder_divisions():
    with open(os.path.join(RESPONSES, "ladder_division_info.json"), encoding="utf-8") as f:
        return json.load(f)  # highest first


def ladder_division(elo):
    return next((d["name"] for d in ladder_divisions() if elo >= d["rating"]), ladder_divisions()[-1]["name"])


# Rank rewards (user: "hadiah ranking bisa dirubah di admin panel"): /ladder/reward/info {divs [{name
# DIVISION_<div>, items [main, sub]}], wins [{from, items}]}, the Rank screen's centre panel (its
# best division's main and sub item, the next weekly wins step). The admin page's Match tab writes
# gamedata/ladder_rewards.json over responses/ladder_rewards.json. They used to be shown only; now
# - the weekly wins steps reached this ISO week are paid (into the Bag) by the client's own flow:
#   ladder_total.midrewardable -> POST /ladder/reward -> {result, rewards {wins [[item tiles]]}}
#   (LadderWeeklyRewardPopup shows wins[0]);
# - a finished season pays at the new season's start (into the Bag): the main item of the division
#   of the ladder rated best at its end, the sub item of every other ladder played. Its season
#   record stays rewarded (LadderSeasonRewardPopupScreen wants records this server does not keep).
LADDER_REWARDS_FILE = os.path.join(HERE, "gamedata", "ladder_rewards.json")


def ladder_rewards():
    for f in (LADDER_REWARDS_FILE, os.path.join(RESPONSES, "ladder_rewards.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            continue
    return {"divs": [], "wins": []}


def ladder_week(st):
    """This ISO week's {week, wins, paid [from]} of my Rank matches."""
    week, wk = time.strftime("%G%V", time.gmtime()), my_coach(st).setdefault("ladderweek", {})
    if wk.get("week") != week:
        wk.clear()
        wk.update(week=week, wins=0)
    wk.setdefault("paid", [])
    return wk


def ladder_week_due(st):
    """The weekly wins steps reached and not paid yet: [{from, items}]."""
    wk = ladder_week(st)
    return [w for w in ladder_rewards()["wins"] if w["from"] <= wk["wins"] and w["from"] not in wk["paid"]]


def ep_ladder_reward(query, body):
    """POST /ladder/reward (LadderMatchFrontScreen.checkMidReward): the weekly wins steps reached."""
    st = _state()
    due = ladder_week_due(st)
    if not due:
        return _json({"result": False})
    items = [it for w in due for it in w["items"]]
    for w in due:
        bag_add(st, trf("BAG.ladderweek.title", "Hadiah Rank mingguan: {n} kemenangan", n=w["from"]), w["items"],
                msg=trf("BAG.ladderweek.msg", "{n} kemenangan Rank minggu ini.", n=w["from"]))
        ladder_week(st)["paid"].append(w["from"])
    _save(st)
    return _json({"result": True, "rewards": {"wins": [[{**it, "staticdata": item_def(it["itemid"])} for it in items]]}})


def ladder_season_pay(st, prev):
    """The finished season prev's rewards into the Bag (see ladder_rewards)."""
    played = [i for i in range(LADDER_COUNT) if (prev.get("games") or [0] * LADDER_COUNT)[i]]
    if not played:
        return None
    divs = {d["name"]: d["items"] for d in ladder_rewards()["divs"]}
    best = max(played, key=lambda i: prev["elo"][i])
    items = [it for i in played for it in divs.get(f"DIVISION_{ladder_division(prev['elo'][i])}", [])[0 if i == best else 1:][:1]]
    if not items:
        return None
    return bag_add(st, trf("BAG.ladderseason.title", "Hadiah musim Rank {sid}", sid=prev.get("sid", "")), items,
                   msg=trf("BAG.ladderseason.msg", "Divisi terbaik: {division}.",
                           division=ladder_division(prev["elo"][best]).replace("_", " ").title()))


def my_ladder(st):
    """This season's record: {sid, elo [i], high [i], wins, losses, draws, games,
    elos [i] [[elo, yyyymmdd]] (the rating at the end of each day played)}."""
    sid = ladder_season()[0]
    coach = my_coach(st)
    lad = coach.setdefault("ladder", {})
    # ratings recorded before they carried a date go on their season's first day
    lad["elos"] = [[e if isinstance(e, list) else [e, f"{lad['sid']}01"] for e in h] for h in lad.get("elos", [])]
    if lad.get("sid") != sid:  # a new season starts from scratch
        if any(lad.get("games") or ()):  # the finished one stays: the record screen's last season, best ratings
            coach["ladderprev"] = copy.deepcopy(lad)
            ladder_season_pay(st, lad)
            coach["ladderbest"] = [max(b, h) for b, h in zip(coach.get("ladderbest") or lad["high"], lad["high"])]
        lad.clear()
        lad.update(sid=sid, elo=[START_RATING] * LADDER_COUNT, high=[START_RATING] * LADDER_COUNT,
                   **{k: [0] * LADDER_COUNT for k in ("wins", "losses", "draws", "games")},
                   elos=[[] for _ in range(LADDER_COUNT)])
    return lad


def ladder_season_record(lad, rank):
    """One statistics.ladder season. elos [i] = the rating history as [{elo, dateymd "YYYYMMDD"}]
    (the friends ranking shows the last one's elo, none yet: "-"; the record screen's daily graph,
    LadderMatchRecordSeasonTabPage.drawDailyMatchRecord, parses dateymd). sid as a string:
    LadderMatchController.setSeasonalRecord(dest, sid:String, seasons) finds a season by
    season.sid === sid with /ladder/season/info's sid / prevsid coerced to a String, so a number
    never matched (my row in "Poin peringkat" stayed "- Poin", the record screen empty)."""
    return {"sid": str(lad["sid"]), "elos": [[{"elo": e, "dateymd": d} for e, d in h] for h in lad["elos"]],
            "wins": lad["wins"], "losses": lad["losses"], "forfeits": [0] * LADDER_COUNT, "rank": rank,
            # the record screen's "last 3 matches" (oldest first; {date, goals, goalsconceded,
            # shootout, shootoutconceded, streak +n win / -n loss, elodiff, elo, forfeits}) and
            # its "(Penalti x Menang y Kalah)"
            "recentmatches": lad.get("recent") or [[] for _ in range(LADDER_COUNT)],
            "swins": lad.get("swins") or [0] * LADDER_COUNT, "slosses": lad.get("slosses") or [0] * LADDER_COUNT,
            "division": [{"name": f"DIVISION_{ladder_division(e)}", "rank": r} for e, r in zip(lad["elo"], rank)],
            "highrecord": [{"elo": h, "rank": r} for h, r in zip(lad["high"], rank)]}


def ladder_statistics(st):
    lad, coach = my_ladder(st), my_coach(st)
    rank = [next(r + 1 for r, e in enumerate(ladder_board(st, i)) if e[2] == coach["_id"])
            if lad["games"][i] else 0 for i in range(LADDER_COUNT)]
    # this season last: Info Manager's Summary and the profile popup take the last one as the
    # current season (the Rank screens find a season by its sid)
    seasons = [ladder_season_record(lad, rank)]
    prev = coach.get("ladderprev")
    if prev:  # last season, ranked by its final ratings against the virtual managers. rewarded: no
        # season-end reward yet; without it LadderMatchFrontScreen.checkSeasonReward POSTs /ladder/reward
        # on every visit and opens the season reward popup on the default {result: true} (TypeError)
        seasons.insert(0, {**ladder_season_record(prev, [1 + sum(m["elo"][i] > e for m in virtual_managers()) if g else 0
                                                         for i, (e, g) in enumerate(zip(prev["elo"], prev["games"]))]),
                           "rewarded": True})
    # the best season (closure 46 of rebuildLadderRecordInfo): the best rating of any season, its division
    best = [max(b, h) for b, h in zip(coach.get("ladderbest") or lad["high"], lad["high"])]
    return {"seasons": seasons, "highrecords": {"elo": best, "division": [
        {"name": f"DIVISION_{ladder_division(b)}", "rank": r} for b, r in zip(best, rank)]}}, rank


def ep_ladder_my_info(query, body):
    return _json(ladder_my_info(_state()))


def ladder_my_info(st):
    lad = my_ladder(st)
    _, start, nxt = ladder_season()
    stats, rank = ladder_statistics(st)
    # sid: Info Manager's Summary shows this season's Rank rates only for a season of this sid
    out = {"sid": str(ladder_season()[0]), "start": start, "next": nxt}
    for i, key in LADDER_MY_KEYS.items():
        if lad["games"][i]:
            # firstround: the placement matches (LadderMatchFrontRecordWindow.setRankedMatchRecord
            # shows "Placement match x/5" while it is missing or ongoing; wins = a flag per match).
            # After the 5th, LadderMatchController.updateLadderResult pops the placement result
            # from beforeelo to afterelo (missing: NaN, shown as Legendary A)
            done = (lad.get("results") or [[]] * LADDER_COUNT)[i]
            out[key] = {"elo": lad["elo"][i], "highelo": lad["high"][i], "rank": rank[i],
                        "division": {"name": ladder_division(lad["elo"][i]), "rank": rank[i]},
                        "wins": lad["wins"][i], "losses": lad["losses"][i], "forfeits": 0,
                        "firstround": {"ongoing": lad["games"][i] < LADDER_DEPLOY, "wins": [r == 1 for r in done],
                                       "beforeelo": START_RATING,
                                       "afterelo": (lad.get("placed") or [None] * LADDER_COUNT)[i] or lad["elo"][i]}}
    played = [i for i in LADDER_MY_KEYS if lad["games"][i]]
    if played:
        # the Rank screen's centre panel ("Rekor rank terbaik musim ini", LadderMatchFrontRecordWindow
        # .initializeBestRecord): the season's best rating and its mode (a matchTypes name), games
        # played (against the division's mingames) and this week's wins (the weekly reward gauge).
        # Without it the panel says "Tdk ada rekor".
        best = max(played, key=lambda i: lad["high"][i])
        week = my_coach(st).get("ladderweek") or {}
        wins = week.get("wins", 0) if week.get("week") == time.strftime("%G%V", time.gmtime()) else 0
        out["ladder_total"] = {"midrewardable": bool(ladder_week_due(st)),  # checkMidReward: POST /ladder/reward
                               "highelo": lad["high"][best], "hightype": LADDER_TYPES[best],
                               "playedgames": sum(lad["games"]), "totalwins": wins}
    return out


def room_player(me):
    return {"id": me["id"], "_id": me["id"], "name": me["name"], "levelinfo": me["levelinfo"], "teamid": me["teamid"],
            "summary": me["summary"], "captain": True}


def ladder_room_reply(room):
    return _json({"result": True, "resources": [{"uri": f"/room/{room['roomid']}", "body": room}]})


def room_change(change):
    """A handler for PUT /room/<id>/...: change(st, room, request) on my room, the room back."""
    def handler(*args):
        *groups, query, body = args
        st = _state(); room = st.get("room")
        if room is None:
            return _json({"result": False, "reason": "invalid room"})
        out = change(st, room, json.loads(body or b"{}"), *groups)
        _save(st)
        return out or ladder_room_reply(room)
    return handler


def _room_type(st, room, req):
    """PUT /room/<id>/type {type}: vs Teman / vs COM / vs Random in the custom room."""
    room["type"] = str(req.get("type") or room["type"])
    room["side"]["left"]["ready"] = room["side"]["right"]["ready"] = False
    if room_kind(room["type"]) == "vscom":
        room["side"]["right"]["players"] = []


def _room_ai(st, room, req):
    """PUT /room/<id>/AI {index}: the AI picker's nation / league / club / difficulty."""
    room["AI"]["index"].update({k: int(v) for k, v in (req.get("index") or {}).items()
                                if k in ("nation", "league", "team", "difficulty") and str(v).lstrip("-").isdigit()})


def _room_ready(st, room, req, side):
    """PUT /room/<id>/side/<side>/ready {ready}: Ready against the friend I invited, or Mulai vs
    COM: the match comes a second later (ladder_found)."""
    if side not in room["side"]:
        return _json({"result": False, "reason": "invalid side"})
    room["side"][side]["ready"] = ready = bool(req.get("ready", True))
    kind = room_kind(room["type"])
    if ready and side == "left" and room["stage"] == "room" and (
            kind == "vscom" or kind in ("friendly", "exhibition") and room["side"]["right"]["players"]):
        room["search"] = os.urandom(4).hex()
        threading.Timer(1, ladder_found, (room["search"],)).start()


def _room_move_my_side(st, room, req):
    """PUT /room/<id>/my/side {side}: move my seat (RoomController.moveMySide). The client works
    out my side by finding my coach id in side.<left|center|right|referee>.players, so a move is
    taking my room_player out of whichever side holds it and putting it in the target side. It
    used to hit the catch-all room route (a no-op), so become referee / resign referee / change
    seat did nothing and the client kept showing the old side."""
    target = req.get("side")
    sides = room.get("side") or {}
    if target not in sides:
        return _json({"result": False, "reason": "invalid side"})
    me = coach_me(st, _default_slot(st))
    moved = None
    for side, data in sides.items():
        found = [p for p in (data.get("players") or []) if str(p.get("id")) == str(me["id"])]
        if found:
            moved = found[0]
            data["players"] = [p for p in data["players"] if p is not moved]
            data["ready"] = False
    if moved is None:
        return _json({"result": False, "reason": "not in room"})
    sides[target].setdefault("players", []).append(moved)
    sides[target]["ready"] = False


def _room_leave(st, room, req):
    """PUT /room/<id>/leave: out of the room (RoomProxy finds me gone: ON_LEAVE). RoomProxy
    decides I left by failing to find my coach id in ANY of side.left/center/right/referee
    players (fetchRoomPlayerResource); only then onRoomChangeReceived calls changeTo(null).
    Clearing just left used to be enough while I always sat on the left, but after my/side
    lets me move to right/center/referee, leaving there still finds me -> the room screen
    never closes (the Back button looks dead). Drop me from every side instead."""
    me_id = str(coach_me(st, _default_slot(st))["id"])
    st.pop("room", None)
    gone = dict(room, side={name: {**data,
        "players": [p for p in (data.get("players") or []) if str(p.get("id")) != me_id],
        "ready": False} for name, data in room["side"].items()})
    return _json({"result": True, "resources": [{"uri": f"/room/{room['roomid']}", "body": gone}]})


def _room_invite(st, room, req, vid):
    """POST /room/<id>/invite/<coachid>: the friend joins the right side a few seconds later, ready."""
    if not vm_by_id(vid) or room_kind(room["type"]) not in ("friendly", "exhibition"):
        return _json({"result": False, "reason": "invalid coach"})
    threading.Timer(random.uniform(2, 4), room_join, (room["roomid"], vid)).start()
    return _json({"result": True})


def room_join(roomid, vid):
    with STATE_LOCK:
        st = _state(); room = st.get("room"); vm = vm_by_id(vid)
        if room and room["roomid"] == roomid and vm and room["stage"] == "room" and room_kind(room["type"]) in ("friendly", "exhibition"):
            room["side"]["right"].update(players=[room_vm(vm)], ready=True)
            if room_kind(room["type"]) == "exhibition":  # his own pick of the recommended clubs
                mine = room["side"]["left"].get("authTeamId")
                room["side"]["right"]["authTeamId"] = random.Random(vmseed(vid)).choice([t for t in EXHIBITION_TEAMS if t != mine])
            _save(st)
            messenger_push(f"/room/{roomid}", room)


def ep_room(query, body):
    """POST /room {slotsize, type, properties}: my room, in stage "room"."""
    req = json.loads(body or b"{}")
    st = _state(); me = coach_me(st, _default_slot(st))
    i = ladder_index(req.get("type"))
    room = {"roomid": int(time.time()) % 1000000, "type": req.get("type", "pvp_ladder_mgr"), "stage": "room",
            "slotsize": int(req.get("slotsize") or 1), "option": {}, "publicset": True, "state": None,
            **({"ladder": {"elo": my_ladder(st)["elo"][i]}} if room_kind(req.get("type", "ladder")) == "ladder" else {}),
            "AI": {"index": {"nation": 0, "league": 0, "team": 0, "difficulty": 2}}, "matchmaking": None,
            "side": {"left": {"players": [room_player(me)], "ready": False}, "center": {"players": []},
                     "right": {"players": [], "ready": False}, "referee": {"players": []}}}
    st["room"] = room
    _save(st)
    return ladder_room_reply(room)


def ladder_opponent(st, i, rng=random):
    """One of the virtual managers nearest my rating on ladder i: the 5 closest below 传奇A,
    widened to 12 from 传奇A (1700) so the thin top of the crowd still yields varied themes."""
    elo = my_ladder(st)["elo"][i]
    near = sorted(virtual_managers(), key=lambda m: abs(m["elo"][i] - elo))[:12 if elo >= 1700 else 5]
    return rng.choice(near)


MESSENGER_PUSH = ("127.0.0.1", 28003)  # messenger.py PUSH_PORT
LADDER_SEARCH = (3, 7)  # seconds "searching" before the opponent is found


def messenger_push(uri, body):
    """Push a resource to the game over the messenger connection (best effort). One UDP datagram,
    framed by messenger.py with a u16 length: at most 64 KB (see push_match)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(json.dumps({"cmd": "push", "uri": uri, "body": body}, separators=(",", ":")).encode(), MESSENGER_PUSH)
    except OSError as e:
        print(f"messenger push {uri} failed: {e}", flush=True)


SHOP_CHANGED = 0  # ms of the last shop_changed(): GET /shop/list/clear


def shop_changed():
    """The Shop's products or prices changed on the admin page (issue #30: a preset chosen while
    the game ran left its Shop at the old prices). The game keeps /shop/list, /shop/list/STSHOP
    and /shop/products/* in StaticData for the whole session; StaticData's observer on the
    /shop/list/clear push drops them, so the Shop asks again the next time it opens (a tab
    already drawn keeps its prices until the game restarts). The same push twice does nothing
    (seen live: only the first {} cleared), so each change carries a new time, and GET
    /shop/list/clear (the game's read of an empty push) answers it."""
    global SHOP_CHANGED
    SHOP_CHANGED = max(int(time.time() * 1000), SHOP_CHANGED + 1)
    messenger_push("/shop/list/clear", {"changed": SHOP_CHANGED})


def push_match(match):
    """The match as pushed: every card of a big club (~165+) took it over the 64 KB a push can
    carry, so the Rank search never ended. Each side keeps the cards of its 18; the HTTP replies
    that follow (squad PUT, ready) carry the whole club."""
    m = copy.deepcopy(match)
    for side in m["side"].values():
        team = side.get("team") or {}
        squad = {str(p.get("id")) for p in (team.get("squad") or {}).get("positions", [])}
        kept = [p for p in team.get("players", []) if str(p.get("id")) in squad]
        if len(kept) >= len(squad):  # ids that do not match: keep them all
            team["players"] = kept
    return m


def ep_matchmaking(query, body):
    """POST /room/<id>/matchmaking: stage searching; a few seconds later the virtual opponent
    is found (ladder_found pushes the room, stage matched, the match in matchmaking.resources:
    the answer to this request is read before its callback starts the searching screen, so it
    cannot carry the match). DELETE (POST {_method: DELETE}): back to the room."""
    req = json.loads(body or b"{}")
    st = _state(); room = st.get("room")
    if room is None:
        return _json({"result": False})
    room["side"]["right"]["players"] = []
    if req.get("_method") == "DELETE":
        room.update(stage="room", matchmaking=None, search=None)
    else:
        room.update(stage="searching", matchmaking=None, search=os.urandom(4).hex())
        threading.Timer(random.uniform(*LADDER_SEARCH), ladder_found, (room["search"],)).start()
    _save(st)
    return ladder_room_reply(room)


def ep_room_back(query, body):
    """PUT /room/<id>/back (the Rank screen after a match): the room, /coach/me so the EP and EXP
    the match gave show at once, and /ladder/my/info (LadderMatchController's cached resource:
    the record panel is rebuilt from it; it was not fetched again after a match)."""
    st = _state(); room = st.get("room")
    res = coach_me_resources(st, _default_slot(st)) + [{"uri": "/ladder/my/info", "body": ladder_my_info(st)}]
    if room:
        room.update(stage="room", matchmaking=None, search=None)
        room["side"]["left"]["ready"] = False
        if room_kind(room["type"]) in ("ladder", "koth", "boxing") or room["type"] == "pvp_random":
            room["side"]["right"]["players"] = []
        _save(st)
        res.append({"uri": f"/room/{room['roomid']}", "body": room})
    vm_say_result()
    return _json({"result": True, "resources": res})


def ladder_found(search):
    """The opponent is found: the room goes matched (the versus intro), and 2 s later the match
    goes to its squad stage (MatchController ON_SQUADING), as a PvP server does once both are in."""
    with STATE_LOCK:
        st = _state(); room = st.get("room")
        if room and room.get("search") == search and (  # not cancelled; a room's Ready not taken back
                room["stage"] == "searching" or room["stage"] == "room" and room["side"]["left"].get("ready")):
            ladder_match(st, room)
            _save(st)
            mid = st["match"]["id"]
            messenger_push(f"/room/{room['roomid']}", dict(room, matchmaking={"resources": [
                {"uri": f"/match/{mid}", "body": push_match(st["match"])}]}))
            threading.Timer(2, ladder_squad, (mid,)).start()


def ladder_squad(mid):
    with STATE_LOCK:
        st = _state(); match = st.get("match")
        # the one-user session connects at once and the client asks for squad itself
        if match and match["id"] == mid and match["stage"] in ("created", "squad"):
            match["stage"] = "squad"
            vm = vm_by_id((st.get("ladder_pending") or {}).get("opponent"))  # his name and ready back (see ladder_match)
            for p in match["side"]["right"]["players"]:
                p["name"] = vm["name"] if vm else "COM"
            match["side"]["right"]["ready"] = True
            _save(st)
            messenger_push(f"/match/{mid}", push_match(match))


def ladder_match(st, room):
    """The match into the room (stage matched): Rank against the virtual manager nearest my
    rating; a friendly against the one invited or a near one; vs COM against the room's AI club
    (room_kind)."""
    i, kind = ladder_index(room["type"]), room_kind(room["type"])
    run = boxing_room_run(st, room) if kind == "boxing" else None
    arena = bool(run) and BOXING[run["bid"]]["type"] == "arena"
    if kind == "boxing" and not (run and run["state"] == "playing" and (run["teamid"] or not arena)):
        kind = "friendly"  # no run to play: an ordinary match
    me = coach_me(st, _default_slot(st)); teamid = me["teamid"]
    user = {"id": me["id"], "name": me["name"], "levelinfo": me["levelinfo"]}
    if kind in ("ladder", "koth"):
        # Rank reads/writes rankedstamina and KOTH es2stamina; neither shares the league's
        # `stamina` slot, so apply their kickoff percentages to their own slot before building
        # the side. League and cup recovery never touches these slots.
        apply_ladder_kickoff_recovery(st, "ranked" if kind == "ladder" else "es2")
    my_team = st["teams"][str(_default_slot(st))]
    excl = set()
    if kind in ("ladder", "koth"):
        # Rank / KOTH suspensions: keep the card in players[] with its `rankedcards` red badge
        # for the pre-match list, and keep it out of the 18 slots with exclude_spids. The saved
        # squad stays untouched, and the copy still carries the recovered stamina above. Each
        # mode reads its own ledger.
        my_team = copy.deepcopy(my_team)
        dkey = "ladder_discipline" if kind == "ladder" else "es2_discipline"
        disc = ladder_discipline_state(st, dkey) if kind == "ladder" else es2_discipline_state(st)
        apply_ladder_discipline(my_team, st, key=dkey, remove=False)
        excl = discipline_suspended(disc)
    injury_kind = "ranked" if kind == "ladder" else "es2" if kind == "koth" else "league"
    mine = match_side(my_team, teamid, user, _tactics(st)[1], st=st,
                      exclude_spids=excl or None, injury_kind=injury_kind)
    if kind == "vscom":
        vm, ai = None, room_ai_team(room)
        match = new_match("League_2_league", mine, match_side(roster_team(ai), ai, cpu_form=True))
        away = ai
    elif kind == "exhibition":  # each side the club picked in the room, at its own squad
        guest = room["side"]["right"]["players"]
        vm = (vm_by_id(guest[0]["id"]) if guest else None) or ladder_opponent(st, i)
        lt = room["side"]["left"].get("authTeamId") or EXHIBITION_TEAMS[0]
        away = room["side"]["right"].get("authTeamId") or EXHIBITION_TEAMS[1]
        mine = match_side(roster_team(lt), lt, user, [default_tactic(0)])
        theirs = match_side(roster_team(away), away, tactics=[style_tactic(vm_style(vm))], cpu_form=True)
        theirs["players"] = [{"id": vm["_id"], "name": vm["name"], "levelinfo": {"level": vm["level"], "exp": 0}}]
        mine["team"]["teamcolors"] = []
        match = new_match("League_2_league", mine, theirs)
    elif kind == "boxing" and not arena:  # Survival: my own squad against a manager, stronger as the streak grows
        vm = premier_opponent(run, len(run["matches"]) + 1)
        match = new_match("League_2_league", mine, vm_side(vm))
        away, grade = vm["teamid"], arena_clubs().get(vm["teamid"], 0)
        mine["players"][0]["winstreak"], match["side"]["right"]["players"][0]["winstreak"] = len(run["matches"]), 0
    elif kind == "boxing":  # Arena: the run's club against its next opponent, each at its own squad
        lt = run["teamid"]
        away, grade, vm = arena_opponent(run, len(run["matches"]) + 1)
        mine = match_side(roster_team(lt), lt, user, [default_tactic(0)])
        theirs = match_side(roster_team(away), away, tactics=[style_tactic(vm_style(vm))], cpu_form=True)
        theirs["players"] = [{"id": vm["_id"], "name": vm["name"], "levelinfo": {"level": vm["level"], "exp": 0}}]
        mine["team"]["teamcolors"] = []
        match = new_match("League_2_league", mine, theirs)
        # the squad and setting screens of this mode (setBoxingdayInfo) show each side's first user's
        # winstreak and, with gradebonus.<my side> > 0, the "Break rank" line: the bonus at stake
        streak = next((k for k, m in enumerate(reversed(run["matches"])) if m["res"] <= 0), len(run["matches"]))
        mine["players"][0]["winstreak"], theirs["players"][0]["winstreak"] = streak, 0
        stake = arena_ep(ARENA_WIN_EP[len(run["matches"])] * arena_factor(run["grade"]))
        match["gradebonus"] = {"left": nice_price(stake * ARENA_BREAK * max(0, grade - run["grade"])), "right": 0}
    else:
        guest = room["side"]["right"]["players"] if kind == "friendly" else []
        vm = (vm_by_id(guest[0]["id"]) if guest else None) or (koth_opponent(st) if kind == "koth" else ladder_opponent(st, i))
        i = KOTH_LADDER if kind == "koth" else i
        theirs = vm_side(vm, vm["elo"][i])
        match = new_match("League_2_league_MGR" if i == 3 else "League_2_league", mine, theirs)
        away = theirs["team"]["teamid"]
    apply_prematch(st, match, fixed_half_length=(kind == "ladder"))  # Rank's length is fixed
    if kind in ("ladder", "koth") or kind == "boxing" and not arena:
        # a level score goes to extra time, then penalties (Enums.DRAWMODE_EXTRATIME; native end rule
        # 9: the half-end check plays two extra halves and a shootout if still level). The shootout
        # comes back as matchStats home/away.shootout (ladder_record / koth_record count it)
        match["gamesettings"]["drawMode"] = 1
    # Liga levels 10..24 by his rating; vs COM the picker's 0..4 (Amateur..Legendary, the game's own)
    match["gamesettings"]["difficulty"] = (max(0, min(4, int(room["AI"]["index"].get("difficulty") or 0))) if kind == "vscom"
                                           else boxing_level(run) if kind == "boxing"
                                           else 10 + min(14, (vm["elo"][i] - LADDER_START) // 50))
    match["leagueparam"] = {"matchtype": "ladder" if kind == "ladder" else "friendly", "round": 0, "home": teamid,
                            "away": away, "leagueid": 0}
    if vm:
        mine_elo = my_koth(st)["elo"] if kind == "koth" else my_ladder(st)["elo"][i]
        match["elo"] = {"left": {"rating": mine_elo}, "right": {"rating": vm["elo"][i]}}
    # The PvP type: MatchController.connectToTheSession opens the native session
    # (LobbyManager::ConnectSession), whose user reader (fifazf 0x93d200) takes "ip", "id",
    # "name" as strings (jsoncpp asCString crashes on a missing one), "privateip" as a list and,
    # for ladder types, summary.ladderelo as the 5 ratings (the manager one is ladderelo[len - 2]).
    match["type"] = {"ladder": "Ladder_MGR_PvP_1v1" if i == 3 else "Ladder_PvP_1v1", "friendly": "Friendly_PvP_1v1",
                     "vscom": "Friendly_PvE_1v1", "koth": "Regional_League", "exhibition": "Exhibition_PvP",
                     "boxing": "Boxing_PvP"}[kind]
    match["id"] = str(int(time.time()) % 1000000000)  # relaySessionInfo.matchid = parseInt(resourceId)
    match["relayServer"] = {"address": "127.0.0.1:28010", "forceRelay": True}  # read, never contacted
    for p in match["side"]["left"]["players"]:
        p.update(ip="127.0.0.1", privateip=[], summary={"ladderelo": my_ladder(st)["elo"][:5]})
    if kind == "koth":  # the native user reader's KOTH rating (matchstats type Regional_League)
        for side, elo in (("left", my_koth(st)["elo"]), ("right", vm["elo"][KOTH_LADDER])):
            for p in match["side"][side]["players"]:
                p["matchstats"] = [{"type": "Regional_League", "elorating": elo}]
            # PlayerListUtil takes a Regional_League card's stamina from es2stamina (no default:
            # my squad screen showed empty stamina bars); KOTH keeps its own es2 slot, so only
            # fill cards that never had one rather than borrowing the league's stamina.
            for card in match["side"][side]["team"]["players"]:
                if card.get("es2stamina") is None:
                    card["es2stamina"] = 1.0
    if kind == "ladder":
        # PlayerListUtil / SquadUtil read a Ladder card's stamina from rankedstamina. A CPU
        # side carries only the rolled `stamina` (randomize_cpu_fitness), so its Rank squad
        # screen showed empty stamina bars while the match HUD was fine; mirror the CPU's
        # rolled bar onto rankedstamina. My own cards get 1.0 only when the slot is missing,
        # never the league slot's value.
        for side in ("left", "right"):
            for card in match["side"][side]["team"]["players"]:
                if card.get("rankedstamina") is None:
                    card["rankedstamina"] = card.get("stamina", 1.0) if side == "right" else 1.0
    # The opponent stays a side user (generateCaptainFromMatchInfo, the game setting screen) but
    # nameless while the match is "created": connectToTheSession leaves users whose name is
    # undefined out of the native session, so it has one user and nobody to wait for (no relay
    # traffic at all) and the client's CPU plays his side. Unready too, as
    # processMatchSideReadyResource reads the captain's name; ladder_squad gives both back.
    for p in match["side"]["right"]["players"]:
        p.pop("name", None)
    match["side"]["right"]["ready"] = False
    st["match"] = match
    st["ladder_pending"] = {"id": match["id"], "index": i, "opponent": vm["_id"] if vm else None, "kind": kind,
                            "teamid": away, "record": {"vscom": "vscom", "koth": "koth", "exhibition": "exhibition"}.get(
                                kind, "quick" if room["type"] == "pvp_random" else "custom"),
                            **({"grade": grade, "boxingid": run["bid"], "club": arena} if kind == "boxing" else {})}
    VM_CHAT_AFTER.clear()  # a result whose Rank screen never came back is not said on a later one
    room["side"]["right"]["players"] = [room_vm(vm)] if vm else []
    room.update(stage="matched", search=None, matchmaking={"resources": [{"uri": f"/match/{match['id']}", "body": match}]})


def ladder_result(st, mid, req):
    """A finished ladder match: my rating moves (Elo, K 32) and my record counts it."""
    p = st.get("ladder_pending") or {}
    if p.get("id") != mid:
        return
    # an opponent this server version does not know (the crowd changed while a match was pending)
    # plays at the start rating
    vm = vm_by_id(p["opponent"]) or {"elo": [LADDER_START] * LADDER_COUNT, "teamid": p.get("teamid")}
    if p.get("kind") == "exhibition":  # he played the club he picked
        vm = {**vm, "teamid": p["teamid"]}
        exhibition_played(st, 1)
    if p.get("kind") == "boxing":  # an Arena's club under his name
        vm = {**vm, "teamid": p["teamid"]}
    h, a = req.get("home") or {}, req.get("away") or {}
    mine, theirs = int(h.get("score") or 0), int(a.get("score") or 0)
    sh, sa = int(h.get("shootout") or 0), int(a.get("shootout") or 0)
    if str(h.get("id")) == str(p.get("teamid")) and str(a.get("id")) != str(h.get("id")):
        mine, theirs, sh, sa = theirs, mine, sa, sh
    if p.get("kind", "ladder") == "ladder":
        ladder_record(st, p["index"], vm, mine, theirs, sh, sa)
        advance_ladder_discipline(st)  # the ban served in this completed Rank match
    elif p["kind"] == "koth":
        advance_es2_discipline(st)  # the ban served in this completed Regional_League match
        old, new, streak = koth_record(st, vm, mine, theirs, sh, sa)
        if (st.get("match") or {}).get("id") == mid and "reward" in st["match"]:  # the reward screen's "Poin Divisi"
            st["match"]["reward"].update(preveloinfo={"elo": old}, eloinfo={"elo": new, "streak": streak, "goaldiff": mine - theirs})
    elif p["kind"] == "boxing":
        boxing_record(st, p, mine, theirs, sh, sa)
    else:
        friendly_record(st, p, vm, mine, theirs, sh, sa)
    st.pop("ladder_pending")
    VM_CHAT.pop(mid, None)
    if "_id" in vm:  # his word on it once I am back on the Rank screen (vm_say_result)
        VM_CHAT_AFTER["last"] = {"vm": vm["_id"], "outcome": "win" if (theirs, sa) > (mine, sh) else "loss" if (mine, sh) > (theirs, sa) else "draw"}
    if st.get("room"):
        st["room"].update(stage="room", matchmaking=None)
        if "ladder" in st["room"]:
            st["room"]["ladder"] = {"elo": my_ladder(st)["elo"][p["index"]]}


def vm_by_id(vid):
    return next((m for m in virtual_managers() if m["_id"] == vid), None)


def multiplay_add(st, mtype, vm, mine, theirs, sh, sa):
    """Manager > Info Manager > "Hasil tanding multiplayer" (CoachMultiResultTabPage): his crest,
    club, score and the type (Ranking / Rank Manager / Persahabatan); a coachid opens his profile."""
    me = my_coach(st)
    me["multiplay"] = (me.get("multiplay", []) + [{
        "type": mtype, "date": w3c(time.time()), "forfeits": 0,
        "team": {"teamid": me["teamid"], "score": mine, "shootout": sh, "coaches": [{"coachid": me["_id"], "name": me["name"]}]},
        "opponent": {"teamid": vm.get("teamid"), "score": theirs, "shootout": sa, "clubname": "",
                     "coaches": [{"coachid": vm["_id"], "name": vm["name"]}] if vm.get("_id") else []}}])[-MULTIPLAY_MAX:]


def friendly_record(st, p, vm, mine, theirs, sh, sa):
    """A friendly's result: statistics.friendly[quick | custom | vscom] (1 vs 1 row) and the
    multiplay list."""
    r = coach_record(my_coach(st), "friendly")
    row = r.setdefault(p["record"], {k: [0] * 5 for k in ("wins", "draws", "losses")})
    res = "wins" if (mine, sh) > (theirs, sa) else "losses" if (mine, sh) < (theirs, sa) else "draws"
    row[res][0] += 1
    if p["record"] == "quick":  # Quick match's best win streak
        r["streak"] = r.get("streak", 0) + 1 if res == "wins" else 0
        r["best"] = max(r.get("best", 0), r["streak"])
    multiplay_add(st, {"vscom": "Friendly_PvE_1v1", "exhibition": "Exhibition_PvP"}.get(p["kind"], "Friendly_PvP_1v1"),
                  vm, mine, theirs, sh, sa)


LADDER_RECENT, MULTIPLAY_MAX = 3, 20  # record screen's last matches (RANKEDMATCH_RECENT_MATCH_MAX); Info Manager's list


def ladder_record(st, i, vm, mine, theirs, sh=0, sa=0):
    """My ladder-i rating moves after a match against vm (Elo, K 32); the record counts it. A
    shootout (sh:sa) decides a level score."""
    lad = my_ladder(st)
    score = 1 if (mine, sh) > (theirs, sa) else 0 if (mine, sh) < (theirs, sa) else 0.5
    old = lad["elo"][i]
    expect = 1 / (1 + 10 ** ((vm["elo"][i] - lad["elo"][i]) / 400))
    lad["elo"][i] = max(LADDER_START, round(lad["elo"][i] + LADDER_K * (score - expect)))
    lad["high"][i] = max(lad["high"][i], lad["elo"][i])
    lad["games"][i] += 1
    lad[{1: "wins", 0: "losses", 0.5: "draws"}[score]][i] += 1
    day, hist = time.strftime("%Y%m%d", time.gmtime()), lad["elos"][i]  # one point a day for the graph
    if hist and hist[-1][1] == day:
        hist[-1][0] = lad["elo"][i]
    else:
        hist.append([lad["elo"][i], day])
    results = lad.setdefault("results", [[] for _ in range(LADDER_COUNT)])
    results[i] = (results[i] + [score])[:LADDER_DEPLOY]  # the placement matches' results
    if lad["games"][i] == LADDER_DEPLOY:  # placement over: the result popup's "to" rating
        lad.setdefault("placed", [None] * LADDER_COUNT)[i] = lad["elo"][i]
    now = w3c(time.time())
    if score != 0.5:  # the record screen's last matches (its streak has no draw; Info Manager shows it)
        recent = lad.setdefault("recent", [[] for _ in range(LADDER_COUNT)])
        prev = recent[i][-1]["streak"] if recent[i] else 0
        streak = (prev + 1 if prev > 0 else 1) if score == 1 else (prev - 1 if prev < 0 else -1)
        recent[i] = (recent[i] + [{"date": now, "goals": mine, "goalsconceded": theirs, "shootout": sh,
                                   "shootoutconceded": sa, "streak": streak, "elodiff": lad["elo"][i] - old,
                                   "elo": lad["elo"][i], "forfeits": 0}])[-LADDER_RECENT:]
        if sh or sa:  # "(Penalti x Menang y Kalah)"
            lad.setdefault("swins" if score == 1 else "slosses", [0] * LADDER_COUNT)[i] += 1
    multiplay_add(st, LADDER_TYPES[i] if i < len(LADDER_TYPES) else LADDER_TYPES[0], vm, mine, theirs, sh, sa)
    me = my_coach(st)
    # Info Manager's Rank record: matches, and per ladder the best rank and the best win streak
    r = coach_record(me, "ladder")
    r["count"] = r.get("count", 0) + 1
    run, best, top = (r.setdefault(k, [0] * LADDER_COUNT) for k in ("streak", "winningstreak", "rank"))
    run[i] = run[i] + 1 if score == 1 else 0
    best[i] = max(best[i], run[i])
    pos = next(k for k, e in enumerate(ladder_board(st, i), 1) if e[2] == me["_id"])
    top[i] = min(top[i] or pos, pos)
    # this ISO week's wins (ladder_my_info ladder_total), on the coach: a season can start mid-week
    ladder_week(st)["wins"] += score == 1


# --------------------------------------------------------------------------- #
# Virtual managers' chat (issue #30, part 3): the Rank opponent chats during the match, in his
# personality and in the language set on the admin page (gamedata/vm_chat.json). The match chat
# overlay (OverlayChatScreen; MatchController's observer on /match/<id>/messages/latest) shows a
# messenger push of [{type "chat", target, coachname, body, myside}] as "coachname: body", gray
# when myside is false; it listens in session matches only (Rank, not Liga/Cup). One line per
# push: every item of the array is shown again. Triggers come from the game's PUT
# /match/<id>/gameplay/event/<n> {type STARTHALF | SHOT | GOAL_TYPE_* | FOUL_*, teamid 0 = home
# = me, 1 = him}: there is no save event, so a SHOT with no GOAL of that team within
# VM_CHAT_SHOT s is his miss or my shot saved. The result line waits for the Rank screen (the
# result screen hides the overlay and the banners) and goes out as an /alert/<key>/latest banner.
# The client shows a typed line only when it comes back: POST /match/<id>/messages
# {message, target ""|"team"} is pushed back with myside true. The overlay masks every substring
# found in the client's localization/FORBIDDENWORDS_CHAT_<locale>.json (ENG or IND here: eng.big,
# ind.big), so the lines in responses/vm_chat.json avoid them ("masuk" has "asu", "cuma" "cum",
# "santai" "tai", "pass" "ass"; test_league.py checks); no emoji (the font has none).
# --------------------------------------------------------------------------- #
VM_CHAT_FILE = os.path.join(HERE, "gamedata", "vm_chat.json")
VM_CHAT_DEFAULT = {"enabled": True, "lang": "id", "newsregions": []}  # newsregions: the global chat's news besides the global
VM_CHAT_LANGS = {"id": "Bahasa Indonesia", "en": "English", "vi": "Tiếng Việt", "sc": "简体中文"}  # responses/vm_chat.json
VM_PERSONALITIES = ("friendly", "competitive", "funny", "confident", "playful")
VM_CHAT_ODDS = {"hello": 0.9, "goal": 1, "conceded": 0.85, "miss": 0.5, "save": 0.45, "reply": 0.6}
VM_CHAT_GAP, VM_CHAT_SHOT = 6, 4  # s between his lines (goals excepted); s for a shot to become a goal
VM_CHAT = {}  # match id -> {"last": monotonic time of his last line, "used": lines said, "shots": {teamid: sqid}}
VM_CHAT_AFTER = {}  # "last": {vm, outcome} of the last Rank result, said back on the Rank screen


def vm_chat_cfg():
    try:
        with open(VM_CHAT_FILE, encoding="utf-8") as f:
            cfg = {**VM_CHAT_DEFAULT, **json.load(f)}
        cfg = cfg if cfg["lang"] in VM_CHAT_LANGS else {**cfg, "lang": VM_CHAT_DEFAULT["lang"]}
        return {**cfg, "newsregions": [r for r in NEWS_REGIONS if r in (cfg.get("newsregions") or [])]}
    except (OSError, ValueError, TypeError):  # missing, broken, or not an object
        return dict(VM_CHAT_DEFAULT)


def vm_personality(vm):
    return random.Random(vmseed(vm["_id"])).choice(VM_PERSONALITIES)


def vm_chat_line(vm, trigger, used=()):
    """His line for trigger in the admin page's language and his personality; not one he said
    this match while he has another."""
    with open(os.path.join(RESPONSES, "vm_chat.json"), encoding="utf-8") as f:
        lines = json.load(f)[vm_chat_cfg()["lang"]][trigger][vm_personality(vm)]
    return random.choice([s for s in lines if s not in used] or lines)


def vm_say(mid, vm, trigger, delay):
    """His line for trigger into the match chat after delay s: by the trigger's odds, and not
    within VM_CHAT_GAP s of his last one unless it is about a goal."""
    if not vm_chat_cfg()["enabled"]:
        return
    s = VM_CHAT.setdefault(mid, {"last": 0, "used": set(), "shots": {}})
    now = time.monotonic()
    if random.random() >= VM_CHAT_ODDS[trigger] or (trigger not in ("goal", "conceded") and now - s["last"] < VM_CHAT_GAP):
        return
    s["last"] = now
    line = vm_chat_line(vm, trigger, s["used"])
    s["used"].add(line)
    threading.Timer(delay, messenger_push, (f"/match/{mid}/messages/latest", [
        {"type": "chat", "target": "", "coachname": vm["name"], "body": line, "myside": False}])).start()


def ladder_opponent_of(st, mid):
    """The virtual manager of Rank match mid, if that is the pending one."""
    p = st.get("ladder_pending") or {}
    return vm_by_id(p.get("opponent")) if p.get("id") == mid else None


def ep_gameplay_event(mid, n, query, body):
    """PUT /match/<id>/gameplay/event/<n> (the game's own request, during every local match;
    only "result" of the reply is read): his chat triggers in a Rank match."""
    ev = json.loads(body or b"{}")
    vm = ladder_opponent_of(_state(), mid)
    if vm:
        kind, team = str(ev.get("type", "")), ev.get("teamid")
        shots = VM_CHAT.setdefault(mid, {"last": 0, "used": set(), "shots": {}})["shots"]
        if kind == "STARTHALF" and ev.get("halftype") == "FIRST_HALF":
            vm_say(mid, vm, "hello", 3)
        elif kind.startswith("GOAL_TYPE"):
            # an own goal's teamid is the side that put it in its own net (fifazf 0xb43fb0 flips it)
            side = 1 - team if kind == "GOAL_TYPE_OWN_GOAL" and team in (0, 1) else team
            shots.pop(side, None)
            vm_say(mid, vm, "goal" if side == 1 else "conceded", 4)
        elif kind == "SHOT":
            shots[team] = n
            threading.Timer(VM_CHAT_SHOT, vm_shot_missed, (mid, vm, team, n)).start()
    return _json({"result": True})


def vm_shot_missed(mid, vm, team, n):
    with STATE_LOCK:  # a timer: no goal came of that shot, and the match is still on
        if ladder_opponent_of(_state(), mid) and VM_CHAT.get(mid, {}).get("shots", {}).get(team) == n:
            vm_say(mid, vm, "miss" if team == 1 else "save", 0.5)


def ep_match_messages(mid, query, body):
    """POST /match/<id>/messages {message, target} from the match chat overlay and the squad
    screen: the line comes back to me (myside true; the client shows nothing of its own), and in
    a Rank match he may answer. A post with "type" comes from the game itself (HTML), not typed."""
    req = json.loads(body or b"{}")
    text, target = str(req.get("message") or "")[:200], req.get("target") or ""
    st = _state()
    if text and "type" not in req:
        messenger_push(f"/match/{mid}/messages/latest", [
            {"type": "chat", "target": target, "coachname": my_coach(st)["name"], "body": text, "myside": True}])
        vm = ladder_opponent_of(st, mid)
        if vm and target != "team":
            vm_say(mid, vm, "reply", 2.5)
    return _json({"result": True})


def vm_say_result():
    """After a Rank match, back on the Rank screen: his word on the result as a banner
    (/alert/<key>/latest shows the last item as bold HTML for 10 s)."""
    after = VM_CHAT_AFTER.pop("last", None)
    vm = vm_by_id(after["vm"]) if after else None
    if vm and vm_chat_cfg()["enabled"]:
        line = vm_chat_line(vm, after["outcome"])
        text = f"<FONT COLOR='#ffcc00'>{html.escape(vm['name'])}</FONT>: {html.escape(line, quote=False)}"
        threading.Timer(1.5, messenger_push, ("/alert/vm/latest", [text])).start()


# Path-pattern routes (ids in the path); checked after the exact ENDPOINTS.
# --------------------------------------------------------------------------- #
# Clubs (issue #36: "Team creation not working ... add AI members and AI-controlled teams").
# Komunitas > Klub (ClubScreen and its tab pages; ClubProxy, ClubController) reads /club/me
# (ClubProxy.clubInfo; _id must be a string or clubid stays null) and the coach's club {clubid}
# (/coach/me; null = none, the list's create button). Founding: GET /club/fee/creation {fee}
# (the confirm dialog's EP), POST /club/create {name, description}. "Klub telah dibuat"'s
# Konfirmasi is enabled by ClubEvent.ON_CLUB_INFO_CHANGED, which only a /club/me fed by a write
# reply's resources sends (a GET fires ON_COMPLETE only), so every write reply here carries
# /club/me and /coach/me. A failure is {result false, reason} with ClubCreationScreen's reasons
# ("name is already used", "not enough money", "invalid name", ...). ClubScreen.refreshTabButton
# reads clubInfo.member.grade unguarded (master 10, submaster 8, manager 6, member 1; the
# Manajemen tab from 6); the info page reads rewards[i] (the week's club rewards: MATCH_PLUS_*
# boosts, value x100 = %) and member.rewards[day] (seven, one per weekday counted from resetat =
# the club day's start in minutes after 00:00 UTC).
# AI clubs (CLUB_AI): virtual managers, seeded and not stored. CLUB_IN of the crowd belong to one
# (drawn once per manager), the master is its highest level member; descriptions, news, board
# posts and chat come from responses/vm_club_chat.json in the chat language (admin Chat AI tab).
# I join one at once (POST /club/<id>/join) or found my own (st["club"]): managers without a club
# ask to join it over time (Manajemen > permohonan; they join at once while it takes members
# without a check). Members are online by their Rank hours (vm_status), earn activity points by
# their seeded days, and talk in the Klub chat tab: POST /club/me/message {message} comes back as
# one push to /club/me/message {type "chat", coachid, coachname, message} (MessagingGroupProxy's
# observer; a clubid other than mine would be filtered), online members answer it, greet newcomers
# and cheer my results. The week's club points give their boosts to my match rewards, and my own
# points of a day (CLUB_DAY_GOAL) pay CLUB_DAY_REWARD EP to the Bag.
# Left out: the club facility and club ranking (their features are off in account_base.json),
# club matches (PvP rooms). Emblems: see club_emblems.
# --------------------------------------------------------------------------- #
CLUB_FEE, CLUB_EXPAND_FEE = 10000, 5000  # EP: founding a club; one expansion
CLUB_LIMIT, CLUB_EXPAND, CLUB_LIMIT_MAX = 30, 10, 60  # members: a new club, one expansion, at most
CLUB_AI, CLUB_IN = 60, 0.6  # AI clubs; the share of virtual managers in one
CLUB_SUFFIX = ("FC", "United", "Squad", "Legends", "Warriors", "Elite", "Academy", "Stars", "Family", "Army",
               "Crew", "Club", "Brothers", "Rangers", "Titans")
CLUB_COLORS = (1203168, 13382451, 3381555, 16750848, 10027161, 39372, 16737843, 6697932, 13421619, 3355647)
CLUB_LEVELS = (0, 1500, 5000, 11000, 20000, 32000, 48000, 68000, 92000, 120000)  # total points of Lv.1..10
CLUB_REWARDS = ((300, "MATCH_PLUS_COACHEXP", 0.05), (800, "MATCH_PLUS_GAMEMONEY", 0.05),
                (1500, "MATCH_PLUS_PLAYEREXP_ALL", 0.05), (2500, "MATCH_PLUS_GAMEMONEY", 0.1))  # week's points -> boost
CLUB_DAY_GOAL, CLUB_DAY_REWARD = 30, 1000  # my points of a day -> EP to the Bag
CLUB_DAY_LIMIT, CLUB_WEEK_LIMIT, CLUB_MEMBER_DAY = 3000, 15000, 100  # point caps: club a day / a week, me a day
CLUB_ASK = 3 * 3600  # s: about one manager without a club asks to join my open club this often
CLUB_RESET = 17 * 60  # resetat: the club day starts 00:00 WIB = 17:00 UTC (minutes)
CLUB_STATIC = {"club_pre_members_max": 20, "club_dissolution_time": 60, "club_instant_dissolution_lv": 1}  # minutes
CLUB_REPLY = (0.8, 0.3)  # odds that an online member answers my chat line; that a second one does too
REQUEST = {"method": "GET"}  # the request being handled (H._respond, under STATE_LOCK)


def club_day(ts=None):
    """The club day number (WIB days since 1970)."""
    return int((time.time() if ts is None else ts) + WIB) // 86400


def club_activity():
    """CLUBACTIVITYPOINTS {kind: {points}} (the info page's tooltip lists them)."""
    with open(os.path.join(RESPONSES, "static_db_CLUBACTIVITYPOINTS.json"), encoding="utf-8") as f:
        return {k: v["points"] for k, v in json.load(f).items()}


@functools.lru_cache(maxsize=1)
def club_chat_file(mtime):
    with open(os.path.join(RESPONSES, "vm_club_chat.json"), encoding="utf-8") as f:
        return json.load(f)


def club_line(vm, trigger, seed=None):
    """His line for trigger in the chat language and his personality (seed: the same line for
    the same seed)."""
    lines = club_chat_file(os.path.getmtime(os.path.join(RESPONSES, "vm_club_chat.json")))[
        vm_chat_cfg()["lang"]][trigger][vm_personality(vm)]
    return (random.Random(seed) if seed is not None else random).choice(lines)


def club_vm_day(vid, day, keen):
    r = random.Random(vmseed(f"clubpts:{vid}:{day}"))
    return (10 if r.random() < 0.8 else 0) + 2 * round(keen * r.choice((0, 1, 2, 3, 4, 6)))


@functools.lru_cache(maxsize=8192)
def club_vm_points(vid, d0, d1):
    """Points manager vid earned on club days d0..d1: day by day for the last week, his average before
    (a club's history goes back before the crowd's VM_EPOCH)."""
    keen = random.Random(vmseed("clubkeen" + vid)).uniform(0.5, 1.5)
    exact = max(d0, d1 - 7)
    return max(0, exact - d0) * round(8 + 6 * keen) + sum(club_vm_day(vid, d, keen) for d in range(exact, d1 + 1))


def club_level(total):
    """(level, its first points, the next level's) for a club's total points."""
    lv = sum(total >= p for p in CLUB_LEVELS)
    return lv, CLUB_LEVELS[lv - 1], CLUB_LEVELS[lv] if lv < len(CLUB_LEVELS) else CLUB_LEVELS[-1]


def ai_clubs_now():
    return ai_clubs(club_day(), vm_chat_cfg()["lang"])


@functools.lru_cache(maxsize=2)
def ai_clubs(day, lang):
    """The AI clubs on club day `day` (texts in lang): {id: view} (club_view's shape). Who is in
    which club is drawn once per manager (seeded by his id), the first clubs the biggest; grades
    by level."""
    names = [f"{w} {s}" for w in VM_WORDS2 for s in CLUB_SUFFIX]
    random.Random(vmseed("clubnames")).shuffle(names)
    weights = [1 / (k + 10) for k in range(CLUB_AI)]
    clubs = {}
    for k in range(CLUB_AI):
        r = random.Random(vmseed(f"club{k}"))
        created = VM_EPOCH - r.randint(20, 700) * 86400
        clubs[f"club{k + 1:04d}"] = {
            "_id": f"club{k + 1:04d}", "name": names[k], "created": created, "color": r.choice(CLUB_COLORS),
            "allowjoin": r.random() < 0.85, "skipjudgement": True, "limit": CLUB_LIMIT + CLUB_EXPAND * (k < 8),
            "seed": k, "members": []}
    for m in sorted(virtual_managers(), key=lambda m: (-m["level"], m["_id"])):
        r = random.Random(vmseed("clubof" + m["_id"]))
        if r.random() < CLUB_IN:
            c = clubs[f"club{r.choices(range(CLUB_AI), weights)[0] + 1:04d}"]
            if len(c["members"]) < c["limit"] - 2:  # two seats left: I can always join
                c["members"].append({"id": m["_id"], "name": m["name"], "level": m["level"], "vm": m,  # joined in its life
                                     "joined": c["created"] + r.randint(0, max(0, (VM_EPOCH - c["created"]) // 86400)) * 86400})
    for c in clubs.values():
        for i, m in enumerate(c["members"]):
            m["grade"] = 10 if i == 0 else 8 if i == 1 else 6 if i < 4 else 1
        master = c["members"][0]["vm"] if c["members"] else {"_id": "vm0000"}
        c.update(description=club_line(master, "description", c["_id"]), descat=c["created"],
                 news=club_line(master, "news", f"{c['_id']}:{day // 7}"),
                 newsby=c["members"][0]["name"] if c["members"] else "", newsat=day // 7 * 7 * 86400 - WIB + 9 * 3600)
    return {k: c for k, c in clubs.items() if c["members"]}


def club_free(st):
    """Virtual managers in no club (AI or mine), weakest first."""
    taken = {m["id"] for c in ai_clubs_now().values() for m in c["members"]}
    c = st.get("club") or {}
    taken |= {m["id"] for m in c.get("members", [])} | {r["id"] for r in c.get("requests", [])}
    return [m for m in virtual_managers() if m["_id"] not in taken]


def club_me(st):
    """My own club activity record (in st["club"]["me"]): {days {day: {act: points}}, total}."""
    return st["club"].setdefault("me", {"days": {}, "total": 0})


def club_earn(st, act, kind=None):
    """My club activity: act (CLUB_POINT_LIST_<act>) worth CLUBACTIVITYPOINTS[kind or act]; the
    day's goal pays its EP once."""
    if not st.get("club"):
        return
    me, today = club_me(st), str(club_day())
    day = me["days"].setdefault(today, {})
    n = min(club_activity().get(kind or act.title(), 0), CLUB_MEMBER_DAY - sum(day.values()))
    if n <= 0:
        return
    day[act] = day.get(act, 0) + n
    me["total"] += n
    me["days"] = {d: v for d, v in me["days"].items() if int(d) > int(today) - 8}
    coach = my_coach(st)  # on the manager: leaving and joining again starts a new club record
    if sum(day.values()) >= CLUB_DAY_GOAL and coach.get("clubpaid") != int(today):
        coach["clubpaid"] = int(today)
        bag_add(st, tr("BAG.clubdaily.title", "Hadiah klub harian"),
                [{"itemid": EP_ITEM, "count": CLUB_DAY_REWARD}])


def club_view(st):
    """My club as club_body takes it ({_id, name, created, members [{id, name, level, grade,
    joined, vm}], ...}; me first in my own club), or None."""
    c = st.get("club")
    if not c:
        return None
    coach = my_coach(st)
    me = {"id": coach["_id"], "name": coach["name"], "level": coach_levelinfo(coach)["level"], "vm": None}
    vms = {m["_id"]: m for m in virtual_managers()}
    if c.get("ai"):
        v = ai_clubs_now().get(c["ai"])
        if v is None:  # gone (its members all left): so am I
            st["club"] = None
            return None
        return {**v, "members": [{**m, "vm": vms.get(m["id"], m["vm"])} for m in v["members"]]
                + [{**me, "grade": 1, "joined": c["joined"]}]}
    members = [{**me, "grade": 10, "joined": c["created"]}] + [
        {"id": m["id"], "name": vms[m["id"]]["name"], "level": vms[m["id"]]["level"], "grade": m["grade"],
         "joined": m["joined"], "vm": vms[m["id"]]} for m in c["members"] if m["id"] in vms]
    return {**c, "members": members}


def club_points(st, v, member):
    """(total, weekly, today) points of club view v, or of one member of it."""
    today, week0 = club_day(), club_day(week_end() - 7 * 86400)
    out = [0, 0, 0]
    for m in [member] if member else v["members"]:
        if m["vm"] is None:
            me = club_me(st)
            days = {int(d): sum(x.values()) for d, x in me["days"].items()}
            pts = (me["total"], sum(n for d, n in days.items() if d >= week0), days.get(today, 0))
        else:
            d0 = club_day(m["joined"])
            pts = (club_vm_points(m["id"], d0, today), club_vm_points(m["id"], max(d0, week0), today) if today >= d0 else 0,
                   club_vm_day(m["id"], today, random.Random(vmseed("clubkeen" + m["id"])).uniform(0.5, 1.5)) if today >= d0 else 0)
        out = [a + b for a, b in zip(out, pts)]
    return out


def club_member_row(st, m):
    """A row of GET /club/me/members (ClubMemberListTabPage)."""
    total, weekly, _ = club_points(st, None, m)
    if m["vm"] is None:
        coach = my_coach(st)
        div, status = ladder_division(my_ladder(st)["elo"][0]), "online"
    else:
        div, status = ladder_division(m["vm"]["elo"][0]), vm_status(m["vm"])
    seen = time.time() if status != "offline" else time.time() - random.Random(vmseed(f"seen:{m['id']}:{club_day()}")).randint(3600, 20 * 3600)
    return {"_id": m["id"], "coachid": m["id"], "name": m["name"], "level": m["level"],
            "division": f"DIVISION_{div}", "currdivision": f"DIVISION_{div}", "actpoints": {"weekly": weekly, "total": total},
            "joinedat": w3c(m["joined"]), "connectedat": w3c(seen), "donates": None, "grade": m["grade"],
            "online": status != "offline"}


def club_body(st, v, mine=False):
    """The club resource (/club/me, /club/<id>, the list's rows)."""
    total, weekly, today = club_points(st, v, None)
    level, lo, hi = club_level(total)
    master = v["members"][0]
    end = week_end()
    month = int(time.strftime("%Y%m", time.gmtime(time.time() + WIB)))
    body = {
        "_id": v["_id"], "name": v["name"], "createdat": w3c(v["created"]), "state": "inactive" if v.get("deleteat") else "active",
        "description": {"message": v["description"], "changedat": w3c(v["descat"])},
        "news": {"message": v["news"], "coachname": v["newsby"], "changedat": w3c(v["newsat"])},
        "allowjoin": v["allowjoin"], "skipjudgement": v["skipjudgement"], "color": v["color"],
        "masterid": master["id"], "mastername": master["name"], "masterlevel": master["level"],
        "membercount": len(v["members"]), "limits": {"members": v["limit"], "submasters": 2},
        "levelinfo": {"level": level, "from": lo, "to": hi, "actpoints": {
            "total": total, "weekly": weekly, "today": today, "weeklycached": weekly,
            "limits": {"weekly": CLUB_WEEK_LIMIT, "today": CLUB_DAY_LIMIT}, "resetat": CLUB_RESET,
            "weeklybegindate": w3c(end - 7 * 86400), "weeklyenddate": w3c(end - 1)}},
        "rewards": [{"points": p, "boost": {"type": t, "value": x}} for p, t, x in CLUB_REWARDS],
        "statistics": {"friendly": {"wins": 0, "total": 0, "forfeitwins": 0, "recent": {"month": month, "wins": 0, "forfeitwins": 0}},
                       "ranked": {"recent": {"wins": 0, "losses": 0, "total": 0, "wprating": 0, "sid": 0, "highrecord": {"wp": 0}},
                                  "highrecord": {"wp": 0, "rank": 0}, "last": {"rank": 0, "wprating": 0}}},
        "member": {"grade": -2}}  # the list's status: -2 none (may ask), -1 "Ditolak", 0 "Menunggu", 1+ "Bergabung"
    if v.get("deleteat"):
        body["willbedeletedat"] = w3c(v["deleteat"])
    if mine:
        me = next(m for m in v["members"] if m["vm"] is None)
        mt, mw, md = club_points(st, v, me)
        acts = club_me(st)["days"].get(str(club_day()), {})
        body["member"] = {
            "grade": me["grade"], "limits": {"today": CLUB_MEMBER_DAY},
            "actpoints": {"today": md, "weekly": mw, "total": mt, "activities": [{"actName": k, "point": n} for k, n in acts.items()]},
            "rewards": [{"goalpoints": CLUB_DAY_GOAL, "reward": {"name": "EP", "count": CLUB_DAY_REWARD}}] * 7,
            "reward": {"todaypoint": md, "prev": {"step": 0, "goalpoints": 0},
                       "next": {"step": 1, "goalpoints": CLUB_DAY_GOAL, "reward": {"clubep": 0, "expandme": 0}}},
            "statistics": {"ranked": {"recent": {"wins": 0, "losses": 0, "sid": 0}}}}
    return body


def club_boosts(st):
    """{boost type: value} my club's points of this week give my matches."""
    v = club_view(st)
    if not v:
        return {}
    weekly = club_points(st, v, None)[1]
    out = {}
    for p, t, x in CLUB_REWARDS:
        if weekly >= p:
            out[t] = out.get(t, 0) + x
    return out


def club_tick(st, now=None):
    """What happened in my club since the last look: the day's login points, managers who asked
    to join (joined at once while it takes members without a check), a dissolution that came due."""
    c = st.get("club")
    if not c:
        return
    now = time.time() if now is None else now
    if c.get("deleteat") and now >= c["deleteat"]:
        st["club"] = None
        return
    if "LOGIN" not in club_me(st)["days"].get(str(club_day()), {}):
        club_earn(st, "LOGIN", "Login")
    if c.get("ai") or not c.get("allowjoin"):
        c["next"] = max(c.get("next", now), now)  # closed: nobody queues up meanwhile
        return
    c["next"] = max(c.get("next", now), now - 4 * CLUB_ASK)  # a long absence brings a few, not a flood
    free = club_free(st)
    while free and c["next"] <= now and len(c["requests"]) < CLUB_STATIC["club_pre_members_max"] and len(c["members"]) + 1 < c["limit"]:
        at = c["next"]
        rnd = random.Random(f"{c['_id']}:{int(at)}")  # the same arrivals however often it is looked at
        c["next"] = at + CLUB_ASK * rnd.uniform(0.3, 1.7)
        vm = free.pop(rnd.randrange(len(free)))
        if c["skipjudgement"]:
            club_add_member(st, vm, at)
        else:
            c["requests"].append({"id": vm["_id"], "at": at})


def club_add_member(st, vm, at=None):
    c = st["club"]
    c["members"].append({"id": vm["_id"], "grade": 1, "joined": time.time() if at is None else at})
    c["requests"] = [r for r in c["requests"] if r["id"] != vm["_id"]]
    if at is None or time.time() - at < 60:  # one joining now says hello, a member welcomes him
        club_say(vm, "joined", 2)
        club_chat_reply(st, "welcome", 5, besides=vm["_id"])


def chat_push(uri, who, text, delay=0, **extra):
    """A line {type, coachid, coachname, message, time} into a chat tab, now or after delay s. time
    (W3C, when it is said) is the line's clock (TextArea.getHeaderByTarget); without it every line
    showed 7:00 (the epoch in WIB)."""
    go = lambda: messenger_push(uri, {"type": "chat", "coachid": who["_id"], "coachname": who["name"], "message": text,
                                      **extra, "time": w3c(time.time())})
    threading.Timer(delay, go).start() if delay else go()


def club_say(vm, trigger, delay):
    """Member vm's line for trigger into the Klub chat tab after delay s."""
    if vm_chat_cfg()["enabled"]:
        chat_push("/club/me/message", vm, club_line(vm, trigger), delay or 0.01)


def club_online(st, besides=None):
    v = club_view(st)
    return [m["vm"] for m in v["members"] if m["vm"] and m["id"] != besides and vm_status(m["vm"]) != "offline"] if v else []


def club_chat_reply(st, trigger, delay, besides=None, odds=(1, 0)):
    """One online member (maybe a second) says trigger's line."""
    online = club_online(st, besides)
    random.shuffle(online)
    for i, vm in enumerate(online[:2]):
        if random.random() < odds[i]:
            club_say(vm, trigger, delay + 3 * i + random.uniform(0, 3))


CLUB_HELLO = ("halo", "hai", "hi", "hello", "hey", "pagi", "siang", "sore", "malam", "chao", "chào", "xin chào", "assalam")
CLUB_THANKS = ("makasih", "terima kasih", "thanks", "thank", "thx", "cảm ơn", "cam on", "tq")


def ep_club_message(query, body):
    """POST /club/me/message {message, hint}: my line comes back to me (the client shows nothing
    of its own) and online members may answer."""
    req = json.loads(body or b"{}")
    text = str(req.get("message") or "")[:200]
    st = _state()
    if text and st.get("club"):
        coach = my_coach(st)
        chat_push("/club/me/message", coach, text, hint=req.get("hint"))
        low = text.lower()
        trigger = ("thanks" if any(w in low for w in CLUB_THANKS) else
                   "hello" if any(re.search(rf"\b{re.escape(w)}\b", low) for w in CLUB_HELLO) else "reply")
        club_chat_reply(st, trigger, 2, odds=CLUB_REPLY)
    return _json({"result": True})


def club_after_match(st, won, act):
    """A match of mine just ended: its activity points, and my club cheers the result."""
    if not st.get("club"):
        return
    club_earn(st, act, {"LEAGUE": "Match_League_league", "CUP": "Match_Cup_PvE"}.get(act, "Match_general"))
    club_chat_reply(st, ("loss", "draw", "win")[won + 1], 8, odds=(0.7, 0.2))


# Global chat (user: "global chat belum ada"): the Chatting window's Channel tab. ChattingController
# joins a channel (POST /chat/channel {channelid} or PUT /chat/channel/<id> -> {result, channelid,
# created, reason}; GET /chat/coach/<name>/channel/detail {result, channelid, coachid} for "go to
# his channel"); a line is POST /chat/my/channel/message {message, hint}, and every line of the
# channel, mine too (the client shows nothing of its own), comes as the pushed resource
# /chat/my/channel/messages/latest {type: "chat", coachid, coachname, message} (MessagingGroupProxy).
# The others in it are the online virtual managers: one or two may answer (the club chat's lines in
# the chat language, without the ones about a club) and now and then one talks by himself.
CHANNEL_MAX = 99
CHANNEL_REPLY = (0.7, 0.25)  # odds the first / second online manager answers
CHANNEL_IDLE = 0.1  # a minute


def channel_line(vm, trigger):
    lines = club_chat_file(os.path.getmtime(os.path.join(RESPONSES, "vm_club_chat.json")))[
        vm_chat_cfg()["lang"]][trigger][vm_personality(vm)]
    return random.choice([s for s in lines if not re.search(r"klub|club|clb", s, re.I)] or lines)


def channel_say(vm, trigger, delay):
    channel_say_text(vm, channel_line(vm, trigger), delay)


def channel_online():
    return [vm for vm in virtual_managers() if vm_status(vm) != "offline"]


def ep_channel_message(query, body):
    """POST /chat/my/channel/message {message, hint}: my line back to me, and maybe answers."""
    req = json.loads(body or b"{}")
    text = str(req.get("message") or "")[:200]
    if text:
        coach = my_coach(_state())
        chat_push("/chat/my/channel/messages/latest", coach, text, hint=req.get("hint"))
        low = text.lower()
        trigger = ("thanks" if any(w in low for w in CLUB_THANKS) else
                   "hello" if any(re.search(rf"\b{re.escape(w)}\b", low) for w in CLUB_HELLO) else "reply")
        online = channel_online()
        random.shuffle(online)
        for i, vm in enumerate(online[:2]):
            if random.random() < CHANNEL_REPLY[i]:
                channel_say(vm, trigger, 2 + 3 * i + random.uniform(0, 3))
    return _json({"result": True})


def ep_channel_join(cid, query, body):
    """POST /chat/channel {channelid} | PUT /chat/channel/<id>: any channel 1..CHANNEL_MAX."""
    cid = int(cid or json.loads(body or b"{}").get("channelid") or 1)
    if not 1 <= cid <= CHANNEL_MAX:
        return _json({"result": False, "reason": "channel does not exist", "channelid": cid})
    return _json({"result": True, "channelid": cid, "created": False, "reason": ""})


# The day's football in the channel (user: "virtual manager diskusi tentang trending sepakbola hari
# itu dari medsos untuk umum atau klub atau pemain atau negara yang mereka suka, ... negara regional
# bisa di setting di admin panel"; "Indonesia, Malaysia, Vietnam, Thailand, Korea pilih manual, global
# selalu aktif"). Topics: the global ones always, plus each country ticked on the admin page's Chat AI
# tab: Google Trends' searches rising there today whose news are about football, then Google News'
# football headlines in its language (X, Instagram and TikTok need a login; Reddit refuses a server),
# fetched once a day ("update sehari sekali tidak usah manual"); the channel talks always, not tied
# to the Rank chat's switch. A manager posts one: his club, his best card's player or his country (one
# of the ticked, his for good) when the news has them (vm_news_chat.json's lines for each), else a
# topic of the day; one or two others answer.
NEWS_GLOBAL = ("Global", "en-GB", "GB", "GB:en", "football", ())
NEWS_REGIONS = {  # region: (name, Google News hl, gl, ceid, query, words for its national team)
    "ID": ("Indonesia", "id", "ID", "ID:id", "sepak bola", ("timnas", "indonesia")),
    "MY": ("Malaysia", "ms", "MY", "MY:ms", "bola sepak", ("harimau malaya", "malaysia")),
    "VN": ("Việt Nam", "vi", "VN", "VN:vi", "bóng đá", ("tuyển việt nam", "việt nam")),
    "TH": ("ประเทศไทย", "th", "TH", "TH:th", "ฟุตบอล", ("ช้างศึก", "ทีมชาติไทย")),
    "KR": ("대한민국", "ko", "KR", "KR:ko", "축구", ("대표팀", "한국")),
}
NEWS_COUNTRY = {"ID": "Timnas Indonesia", "MY": "Harimau Malaya", "VN": "ĐT Việt Nam", "TH": "ช้างศึก", "KR": "대표팀"}  # as a line names it
FOOTBALL_WORDS = ("sepak bola", "bola", "liga", "timnas", "gol ", "pelatih", "striker", "football", "soccer", "premier league",
                  "laliga", "la liga", "serie a", "bundesliga", "ligue 1", "champions league", "fifa", "uefa", "bóng đá",
                  "ฟุตบอล", "축구", "transfer", "manchester", "madrid", "barcelona", "arsenal", "liverpool", "chelsea",
                  "juventus", "bayern", "psg", "inter ", "milan")
# never small talk: crime, deaths, violence, abuse, racism, drugs, gambling, disasters (a cheerful
# "Udah baca belum?" under an assault headline came up in the first try)
NEWS_SKIP = ("assault", "sexual", "rape", "murder", "kill", "dies", "died", "death", "dead", "abuse", "racis", "arrest",
             "court", "jail", "prison", "police", "crash", "tragedy", "funeral", "suicide", "cancer", "war ", "bomb",
             "shooting", "stabb", "drug", "gambl", "betting", "violence", "victim", "meninggal", "tewas", "wafat",
             "pelecehan", "perkosa", "pembunuhan", "kekerasan", "ditangkap", "polisi", "penjara", "narkoba", "rasis",
             "kecelakaan", "berduka", "judi", "korban", "qua doi", "tu vong", "cuong hiep", "bat giu", "ma tuy",
             "tai nan", "เสียชีวิต", "ข่มขืน", "ยาเสพติด", "사망", "성폭", "마약", "폭행")
NEWS = {"key": None, "at": 0, "items": []}  # the topics of the day: [{title, source, trend, region}]
CHANNEL_NEWS = 0.7  # share of the channel's idle lines that are about the news


def _plain(s):
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(ch)).lower()


def is_football(text):
    t = f" {_plain(text)} "
    return any(_plain(w) in t for w in FOOTBALL_WORDS)


def news_fetch(region, get=None):
    """The football topics now of a region ("" = the global ones), trends first: [{title, source,
    trend}] (at most 40)."""
    import urllib.parse, urllib.request, xml.etree.ElementTree as ET
    if get is None:
        if not EXTERNAL_NETWORK:
            return []
        get = lambda u: urllib.request.urlopen(urllib.request.Request(u, headers=FUTGG_UA), timeout=20).read()
    _, hl, gl, ceid, q, _ = NEWS_REGIONS[region] if region else NEWS_GLOBAL
    ns = {"ht": "https://trends.google.com/trending/rss"}
    items = []
    try:  # optional: a region without trends still has the news
        for it in ET.fromstring(get(f"https://trends.google.com/trending/rss?geo={gl}")).iter("item"):
            news = [(n.findtext("ht:news_item_title", "", ns), n.findtext("ht:news_item_source", "", ns))
                    for n in it.findall("ht:news_item", ns)]
            hit = next(((t, s) for t, s in news if is_football(t)), None)
            if hit or is_football(it.findtext("title", "")):
                t, s = hit or (news[0] if news else (it.findtext("title", ""), ""))
                items.append({"title": html.unescape(t).strip(), "source": s, "trend": it.findtext("title", "")})
    except Exception as e:
        print(f"news trends {region}: {e!r}", flush=True)
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": hl, "gl": gl, "ceid": ceid})
    for it in ET.fromstring(get(url)).iter("item"):
        t, s = html.unescape(it.findtext("title", "")), it.findtext("source", "")
        items.append({"title": (t[:-len(s) - 3] if s and t.endswith(" - " + s) else t).strip(), "source": s, "trend": ""})
    seen, out = set(), []
    for i in items:
        if i["title"] and i["title"].lower() not in seen and not any(w in f" {_plain(i['title'])} " for w in NEWS_SKIP):
            seen.add(i["title"].lower())
            out.append(i)
    return out[:40]


def news_refresh(now=None):
    """The global topics and the ticked countries', once a WIB day (again when the ticks change, or
    10 minutes after a fetch that got none); NEWS as it is now."""
    now = time.time() if now is None else now
    key = (tuple(vm_chat_cfg()["newsregions"]), today_wib(now))
    if NEWS["key"] != key or not NEWS["items"] and now - NEWS["at"] > 600:
        NEWS.update(key=key, at=now, items=[])
        items = []
        for region in ("", *key[0]):
            try:
                items += [{**i, "region": region} for i in news_fetch(region)]
            except Exception as e:  # one source down: the others still talk
                print(f"news {region or 'global'}: {e!r}", flush=True)
        NEWS["items"] = items
    return NEWS


def news_loop():
    """The server's thread: the channel's topics of the day (offline: none, the old idle lines)."""
    if not EXTERNAL_NETWORK:
        return
    while True:
        try:
            news_refresh()
        except Exception as e:
            print(f"news: {e!r}", flush=True)
        time.sleep(600)


@functools.lru_cache(maxsize=1)
def team_names():
    """{teamid: name} from the client's eng.db (data_0.big), {} without it."""
    try:
        from extract_fifadb import decrypt
        raw = client_big(os.path.join(GAME, "data", "data_0.big"), "data/db2/eng.db.db2")
        db = decrypt(bytes(raw))
        db[:16] = b"SQLite format 3\x00"
        with closing(sqlite3.connect(":memory:")) as c:
            c.deserialize(bytes(db))
            return dict(c.execute("SELECT teamid, teamname FROM team"))
    except Exception:
        return {}


NAME_SKIP = {"real", "club", "city", "united", "sporting", "athletic", "atletico", "calcio", "olympique", "borussia"}


def vm_likes(vm, regions):
    """[(kind, name, words)]: his club, his best card's player, his country (his for good of the
    ticked ones; none ticked, none)."""
    out = []
    club = team_names().get(vm["teamid"])
    if club:
        words = {_plain(club)} | {w for w in _plain(club).split() if len(w) >= 5 and w not in NAME_SKIP}
        out.append(("club", club, words))
    try:
        best = max(vm_team(vm["_id"])["players"], key=lambda p: card_ovr(p["spid"]))
        star = card_name(best["spid"])
        if not star.isdigit() and len(star.split()[-1]) >= 4:
            out.append(("player", star, {_plain(star.split()[-1])}))
    except (ValueError, KeyError):
        pass
    if regions:
        region = random.Random(vmseed("newsregion" + vm["_id"])).choice(sorted(regions))
        out.append(("country", NEWS_COUNTRY[region], set(NEWS_REGIONS[region][5])))
    return out


@functools.lru_cache(maxsize=1)
def news_chat_lines(mtime):
    with open(os.path.join(RESPONSES, "vm_news_chat.json"), encoding="utf-8") as f:
        return json.load(f)


def news_line(vm, kind, **words):
    """His line of kind (general, club, player, country, react) in the chat language, his mood."""
    lines = news_chat_lines(os.path.getmtime(os.path.join(RESPONSES, "vm_news_chat.json")))[vm_chat_cfg()["lang"]]
    return random.choice(lines[kind]).format(**words) + random.choice(lines["mood"][vm_personality(vm)])


def channel_news(online, rng=random):
    """A topic of the day by one online manager and answers from one or two others: [(vm, line, delay)]."""
    items = NEWS["items"]
    if not items or not online:
        return []
    who = rng.sample(online, min(3, len(online)))
    likes = vm_likes(who[0], sorted({i["region"] for i in items} - {""}))
    mine = {}  # kind: [(name, item)] of the news about what he likes
    for k, name, words in likes:
        mine[k] = [(name, i) for i in items if any(w in f" {_plain(i['title'])} " for w in words)]
    kinds = [k for k in mine if mine[k]] + ["general"]  # one kind at a time: a country's own team is in most of its news
    kind = rng.choice(kinds)
    if kind == "general":  # the day's top ones of one source (the global, or a ticked country)
        src = rng.choice(sorted({i["region"] for i in items}))
        name, item = "", rng.choice([i for i in items if i["region"] == src][:15])
    else:
        name, item = rng.choice(mine[kind])
    title = item["title"] if len(item["title"]) <= 110 else item["title"][:107].rstrip() + "..."
    out = [(who[0], news_line(who[0], kind, title=title, name=name), 0)]
    for i, vm in enumerate(who[1:]):
        if rng.random() < (0.85, 0.45)[i]:
            club = team_names().get(vm["teamid"]) or "timku"
            for _ in range(5):  # not the answer before his
                line = news_line(vm, "react", title=title, name=name, club=club)
                if not any(line.rstrip(" .:)^PDBx") [:20] == o[1][:20] for o in out[1:]):
                    break
            out.append((vm, line, 4 + 5 * i + rng.uniform(0, 4)))
    return out


def channel_say_text(vm, text, delay):
    """Into the Channel tab after delay s: always (the AI chat switch is the Rank opponents')."""
    chat_push("/chat/my/channel/messages/latest", vm, text, delay or 0.01)


def channel_idle():
    """Once a minute (presence_loop): now and then an online manager talks in the channel, mostly
    about the day's football when there are topics."""
    online = channel_online()
    if not online or random.random() >= CHANNEL_IDLE:
        return
    talk = channel_news(online) if random.random() < CHANNEL_NEWS else []
    for vm, text, delay in talk:
        channel_say_text(vm, text, delay)
    if not talk:
        channel_say(random.choice(online), "idle", 0)


def club_idle(st):
    """Once a minute (presence_loop): now and then an online member chats by himself."""
    if st.get("club") and random.random() < 0.15:
        club_chat_reply(st, "idle", 0)


def club_resources(st):
    """/club/me and /coach/me for a write reply (fires ON_CLUB_INFO_CHANGED)."""
    v = club_view(st)
    return [{"uri": "/club/me", "body": club_body(st, v, True) if v else {}}] + coach_me_resources(st, _default_slot(st))


def club_reply(st, ok=True, reason=None, **extra):
    _save(st)
    return _json({"result": ok, **({"reason": reason} if reason else {}), **extra,
                  **({"resources": club_resources(st)} if ok else {})})


def club_name_ok(name):
    n = len(name.encode("utf-8"))
    return 4 <= n <= 20 and name.strip() == name and not set(name) & set("<>&\"'\\/")


def ep_club_create(query, body):
    """POST /club/create {name, description}."""
    req = json.loads(body or b"{}")
    name, desc = str(req.get("name") or ""), str(req.get("description") or "")[:200]
    st = _state()
    coach = my_coach(st)
    if st.get("club"):
        return _json({"result": False, "reason": "already have a club"})
    if not club_name_ok(name):
        return _json({"result": False, "reason": "invalid name"})
    if name.lower() in {c["name"].lower() for c in ai_clubs_now().values()}:
        return _json({"result": False, "reason": "name is already used"})
    if coach.get("ep", START_EP) < CLUB_FEE:
        return _json({"result": False, "reason": "not enough money"})
    add_ep(st, -CLUB_FEE)
    now = time.time()
    st["club"] = {"_id": os.urandom(12).hex(), "name": name, "created": now, "description": desc, "descat": now,
                  "news": "", "newsby": coach["name"], "newsat": now, "allowjoin": True, "skipjudgement": False,
                  "color": CLUB_COLORS[0], "limit": CLUB_LIMIT, "members": [], "requests": [], "posts": [],
                  "next": now + CLUB_ASK / 2}
    club_earn(st, "CLUB_JOIN", "Club_Join")
    return club_reply(st, clubid=st["club"]["_id"], name=name)


def ep_club_me(query, body):
    """GET /club/me (or DELETE /club/me: close my club, after CLUB_STATIC's time)."""
    st = _state()
    if REQUEST["method"] == "DELETE":
        c = st.get("club")
        if not c or c.get("ai"):
            return _json({"result": False, "reason": "invalid request"})
        c["deleteat"] = time.time() + 60 * CLUB_STATIC["club_dissolution_time"]
        return club_reply(st)
    club_tick(st)
    _save(st)
    v = club_view(st)
    return _json(club_body(st, v, True) if v else {})


def ep_club_find(query, body):
    """GET /club/find?keyword&sort&order&allowjoin&skipjudgement&membernumfrom&membernumto:
    {clubs, count}; member.grade = me there (0 asked, -1 may ask, else my grade)."""
    q = urllib.parse.parse_qs(query)
    arg = lambda k, d="": (q.get(k) or [d])[0]
    st = _state()
    mine = club_view(st)
    views = list(ai_clubs_now().values())
    if mine:
        views = [mine if v["_id"] == mine["_id"] else v for v in views] + ([] if st["club"].get("ai") else [mine])
    rows = []
    for v in views:
        rows.append(club_body(st, v))
        if mine and v["_id"] == mine["_id"]:
            rows[-1]["member"] = {"grade": club_my_grade(st)}
    kw = arg("keyword").lower()
    lo, hi = int(arg("membernumfrom", "0") or 0), int(arg("membernumto", "0") or 0)
    rows = [r for r in rows if kw in r["name"].lower() and (arg("allowjoin") != "true" or r["allowjoin"])
            and (arg("skipjudgement") != "true" or r["skipjudgement"]) and r["membercount"] >= lo and (not hi or r["membercount"] <= hi)]
    key = {"name": lambda r: r["name"].lower(), "level": lambda r: r["levelinfo"]["level"],
           "weeklypoints": lambda r: r["levelinfo"]["actpoints"]["weeklycached"], "member": lambda r: r["membercount"]}
    rows.sort(key=key.get(arg("sort"), key["level"]), reverse=arg("order", "-1") == "-1")
    return _json({"clubs": rows, "count": len(rows)})


def ep_club_get(cid, query, body):
    """GET /club/<id>: a club's page (the list's detail popup)."""
    st = _state()
    v = ai_clubs_now().get(cid)
    mine = club_view(st)
    if mine and mine["_id"] == cid:
        return _json(club_body(st, mine, True))
    return _json(club_body(st, v) if v else {"result": False, "reason": "deleted club"})


def ep_club_join(cid, query, body):
    """POST /club/<id>/join: an AI club takes me at once (DELETE: an ask taken back)."""
    st = _state()
    if REQUEST["method"] == "DELETE":
        return _json({"result": True})
    v = ai_clubs_now().get(cid)
    if st.get("club"):
        return _json({"result": False, "reason": "already have a club"})
    if not v or not v["allowjoin"] or len(v["members"]) >= v["limit"]:
        return _json({"result": False, "reason": "invalid request"})
    st["club"] = {"ai": cid, "joined": time.time(), "posts": []}
    club_earn(st, "CLUB_JOIN", "Club_Join")
    club_chat_reply(st, "welcome", 4, odds=(1, 0.5))
    return club_reply(st)


def ep_club_leave(query, body):
    """PUT /club/me/member/leave: out of the AI club I joined."""
    st = _state()
    if not (st.get("club") or {}).get("ai"):
        return _json({"result": False, "reason": "invalid request"})
    st["club"] = None
    return club_reply(st)


def ep_club_members(query, body):
    st = _state()
    club_tick(st)
    _save(st)
    v = club_view(st)
    return _json([club_member_row(st, m) for m in v["members"]] if v else [])


def club_my_grade(st):
    v = club_view(st)
    return next((m["grade"] for m in v["members"] if m["vm"] is None), 0) if v else 0


def ep_club_member(mid, query, body):
    """POST /club/me/member/<memberid> {grade}: a member's grade in my club."""
    req = json.loads(body or b"{}")
    st = _state()
    c = st.get("club") or {}
    m = next((m for m in c.get("members", []) if m["id"] == mid), None)
    if c.get("ai") or not m or req.get("grade") not in (8, 6, 1):
        return _json({"result": False, "reason": "invalid request"})
    m["grade"] = req["grade"]
    return club_reply(st)


def ep_club_exclude(mid, query, body):
    """PUT /club/me/member/exclude/<memberid>: out of my club."""
    st = _state()
    c = st.get("club") or {}
    if c.get("ai") or not any(m["id"] == mid for m in c.get("members", [])):
        return _json({"result": False, "reason": "invalid request"})
    c["members"] = [m for m in c["members"] if m["id"] != mid]
    return club_reply(st)


def ep_club_requests(query, body):
    """GET /club/me/join/requests: managers asking to join my club."""
    st = _state()
    club_tick(st)
    _save(st)
    vms = {m["_id"]: m for m in virtual_managers()}
    return _json([{"id": r["id"], "coachid": r["id"], "name": vms[r["id"]]["name"], "level": vms[r["id"]]["level"],
                   "division": f"DIVISION_{ladder_division(vms[r['id']]['elo'][0])}", "ovr": vm_ovr(r["id"]),
                   "requestedat": w3c(r["at"]), "teamid": vms[r["id"]]["teamid"]}
                  for r in (st.get("club") or {}).get("requests", []) if r["id"] in vms])


def ep_club_request(rid, query, body):
    """PUT /club/me/join/<id> takes the manager in, DELETE turns him down."""
    st = _state()
    c = st.get("club") or {}
    if c.get("ai") or not any(r["id"] == rid for r in c.get("requests", [])):
        return _json({"result": False, "reason": "invalid request"})
    vm = vm_by_id(rid)
    if REQUEST["method"] == "DELETE" or not vm:
        c["requests"] = [r for r in c["requests"] if r["id"] != rid]
    elif len(c["members"]) + 1 >= c["limit"]:
        return _json({"result": False, "reason": "club is full"})
    else:
        club_add_member(st, vm)
    return club_reply(st)


def ep_club_settings(what, value, query, body):
    """POST /club/me/settings/description {description} | news {message} | allowjoin/<bool>,
    PUT .../color {color}."""
    req = json.loads(body or b"{}")
    st = _state()
    c = st.get("club") or {}
    if not c or c.get("ai"):
        return _json({"result": False, "reason": "invalid request"})
    now = time.time()
    if what == "description":
        c.update(description=str(req.get("description") or "")[:200], descat=now)
    elif what == "news":
        c.update(news=str(req.get("message") or "")[:200], newsby=my_coach(st)["name"], newsat=now)
    elif what == "allowjoin":
        c["allowjoin"] = value == "true"
    elif what == "skipjudgement":
        c["skipjudgement"] = value == "true"
    elif what == "color" and isinstance(req.get("color"), int):
        c["color"] = req["color"]
        messenger_push("/club/me/settings/emblem/latest", {"clubid": c["_id"]})  # its emblem follows (club_emblems)
    return club_reply(st)


def ep_club_expand(n, query, body):
    """POST /club/me/expand/<n>: CLUB_EXPAND more members for CLUB_EXPAND_FEE EP."""
    st = _state()
    c = st.get("club") or {}
    if c.get("ai") or not c or c["limit"] >= CLUB_LIMIT_MAX:
        return _json({"result": False, "reason": "invalid request"})
    if my_coach(st).get("ep", START_EP) < CLUB_EXPAND_FEE:
        return _json({"result": False, "reason": "not enough money"})
    add_ep(st, -CLUB_EXPAND_FEE)
    c["limit"] += CLUB_EXPAND
    return club_reply(st)


def ep_club_undelete(query, body):
    st = _state()
    (st.get("club") or {}).pop("deleteat", None)
    return club_reply(st)


def club_board(st):
    """The board: my posts and the members' (seeded, a few a day), newest first."""
    v = club_view(st)
    if not v:
        return []
    posts = [{**p} for p in st["club"].get("posts", [])]
    today = club_day()
    for m in v["members"]:
        if m["vm"] is None:
            continue
        for d in range(max(club_day(m["joined"]), today - 6), today + 1):
            r = random.Random(vmseed(f"board:{m['id']}:{d}"))
            if r.random() < 0.12:
                at = d * 86400 - WIB + r.randint(9, 23) * 3600
                if at < time.time():
                    posts.append({"_id": f"{m['id']}x{d}", "coachid": m["id"], "name": m["name"],
                                  "message": club_line(m["vm"], "board", f"board:{m['id']}:{d}"), "at": at})
    posts.sort(key=lambda p: -p["at"])
    return [{"_id": p["_id"], "name": p["name"], "message": p["message"], "createdat": w3c(p["at"])} for p in posts[:50]]


def ep_club_posts(query, body):
    return _json(club_board(_state()))


def ep_club_post(pid, query, body):
    """POST /club/me/post/ {msg}: my post on the board; DELETE /club/me/post/<id>: one of mine gone."""
    req = json.loads(body or b"{}")
    st = _state()
    c = st.get("club")
    if not c:
        return _json({"result": False, "reason": "invalid request"})
    if REQUEST["method"] == "DELETE":
        c["posts"] = [p for p in c.get("posts", []) if p["_id"] != pid]
    else:
        text = str(req.get("msg") or req.get("message") or "")[:200]
        if not text:
            return _json({"result": False, "reason": "invalid request"})
        coach = my_coach(st)
        c.setdefault("posts", []).append({"_id": os.urandom(12).hex(), "coachid": coach["_id"], "name": coach["name"],
                                          "message": text, "at": time.time()})
        c["posts"] = c["posts"][-30:]
        club_earn(st, "CLUB_BOARD", "Club_Board")
    return club_reply(st)


def ep_contact_club(query, body):
    """GET /contact/club {members}: the chat window's Klub member list; their presence follows as
    /presence/<id> pushes (now, and from presence_loop on change)."""
    st = _state()
    v = club_view(st)
    members = [m for m in (v["members"] if v else []) if m["vm"]]
    threading.Timer(1, lambda: [messenger_push(f"/presence/{m['id']}", {"status": vm_status(m["vm"])}) for m in members]).start()
    return _json({"members": [{"_id": m["id"], "coachname": m["name"]} for m in members]})


def ep_club_record(what, query, body):
    """GET /club/record/members | opponent | recent | leaderboard (no club matches here)."""
    st = _state()
    v = club_view(st)
    month = int(time.strftime("%Y%m", time.gmtime(time.time() + WIB)))
    if what == "members":
        mine = coach_me(st, _default_slot(st))["summary"].get("ovr") or {}
        rows = [{"coachid": m["id"], "name": m["name"], "level": m["level"], "grade": m["grade"], "ranking": i + 1,
                 "ovr": vm_ovr(m["id"]) if m["vm"] else {k: mine.get(k, 0) for k in ("FW", "MF", "DF")},
                 "statistics": {"friendly": {"recent": {"wins": 0, "forfeitwins": 0}}}} for i, m in enumerate(v["members"] if v else [])]
        return _json({"month": month, "members": rows})
    if what == "leaderboard":
        clubs = sorted(ai_clubs_now().values(), key=lambda c: -club_points(st, c, None)[1])
        return _json({"month": month, "leaderboardlist": [
            {"clubid": c["_id"], "clubname": c["name"], "level": club_level(club_points(st, c, None)[0])[0], "rank": i + 1,
             "wins": 0, "forfeitwins": 0, "totalwins": 0, "totalforfeitwins": 0, "total": 0, "wp": 0} for i, c in enumerate(clubs)]})
    return _json({"month": month, "opponentrecords": [], "recentmatches": []})


# Club emblems (user: "lanjutkan fitur selanjutnya", after the loan squad: the clubs' own crests).
# ExternalAssetLoaderUtil.loadClubEmblem asks GET /club/<id>/emblem/small|medium|large.png (on
# Module.server, not the CDN) for every club a screen shows; the original game's files in the
# client's _cache/club/<id>/emblem are 20, 50 and 100 px RGBA PNGs. The request got {} (the client
# kept that as the picture, so the default crest showed). Now every club has an emblem of its own,
# drawn here without an image library: a shield, roundel or pennant in the club's colour with one
# of ten fields and a charge, all drawn from the club's id (emblem_design), so a club keeps its
# emblem and my own club's follows the colour picked in Klub > Manajemen: that save pushes
# /club/me/settings/emblem/latest {clubid}, on which the client drops its cached files
# (CoachProxy "ClubEmblemInvalidator") and loads them again.
EMBLEM_PX = {"small": 20, "medium": 50, "large": 100}
EMBLEM_MASTER = 200  # drawn at this size, then averaged down to each file's
EMBLEM_INNER = 0.86  # the field inside the border, as a share of the whole
EMBLEM_SHAPES, EMBLEM_FIELDS, EMBLEM_CHARGES = 3, 10, 5
EMBLEM_STAR = [(0.5 + r * math.sin(i * math.pi / 5), 0.47 - r * math.cos(i * math.pi / 5))
               for i in range(10) for r in [0.2 if i % 2 == 0 else 0.085]]


def png_rgba(px, w, h):
    """An 8-bit RGBA PNG of the pixel bytes px (rows from the top)."""
    chunk = lambda k, c: struct.pack(">I", len(c)) + k + c + struct.pack(">I", zlib.crc32(k + c))
    raw = b"".join(b"\0" + px[y * w * 4:(y + 1) * w * 4] for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def emblem_design(cid, color):
    """(shape, field, charge, (colour, second, border, charge colour)) of a club's emblem."""
    r = random.Random(vmseed(f"emblem/{cid}"))
    a = (color >> 16 & 255, color >> 8 & 255, color & 255)
    light = (a[0] * 299 + a[1] * 587 + a[2] * 114) // 1000 >= 150
    second = (24, 32, 44) if light else (240, 240, 240)
    gold = (242, 194, 48)
    return (r.randrange(EMBLEM_SHAPES), r.randrange(EMBLEM_FIELDS), r.randrange(EMBLEM_CHARGES),
            (a, second, tuple(v * 45 // 100 for v in a), gold if sum(abs(x - y) for x, y in zip(a, gold)) > 150 else second))


def emblem_in(shape, x, y):
    """Is (x, y) of the unit square inside the outline: 0 shield, 1 roundel, 2 pennant."""
    if shape == 1:
        return (x - 0.5) ** 2 + (y - 0.5) ** 2 <= 0.2116
    if not 0.04 <= y <= 0.96:
        return False
    if shape == 0:
        half = 0.43 if y <= 0.5 else 0.43 * max(0.0, 1 - ((y - 0.5) / 0.46) ** 2) ** 0.5
    else:
        half = 0.43 if y <= 0.34 else 0.43 * (1 - ((y - 0.34) / 0.62) ** 1.8)
    return abs(x - 0.5) <= half


def emblem_charge(charge, u, v, grow=1.0):
    """Is (u, v) on the charge (1 disc, 2 star, 3 lozenge, 4 ring), scaled by grow about its centre."""
    u, v = 0.5 + (u - 0.5) / grow, 0.47 + (v - 0.47) / grow
    d = (u - 0.5) ** 2 + (v - 0.47) ** 2
    if charge == 1:
        return d <= 0.0225
    if charge == 3:
        return abs(u - 0.5) / 0.13 + abs(v - 0.47) / 0.19 <= 1
    if charge == 4:
        return 0.0121 <= d <= 0.03
    if charge == 2 and d <= 0.04:
        hit, pts = False, EMBLEM_STAR
        for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
            if (y1 > v) != (y2 > v) and u < x1 + (v - y1) * (x2 - x1) / (y2 - y1):
                hit = not hit
        return hit
    return False


def emblem_field(field, u, v):
    """Is (u, v) of the field in its second colour."""
    if field == 1:
        return int(u * 5) % 2 == 1  # pales
    if field == 2:
        return 0.37 <= v <= 0.6  # a band across
    if field == 3:
        return abs(u - v) <= 0.13  # a bend
    if field == 4:
        return u >= 0.5  # halves
    if field == 5:
        return (u < 0.5) != (v < 0.47)  # quarters
    if field == 6:
        return abs(v - 0.3 - abs(u - 0.5) * 0.9) <= 0.09  # a chevron
    if field == 7:
        return abs(u - 0.5) <= 0.085 or abs(v - 0.42) <= 0.085  # a cross
    if field == 8:
        return int(v * 6) % 2 == 1  # hoops
    if field == 9:
        return v <= 0.32  # a chief
    return False


@functools.lru_cache(maxsize=256)
def club_emblems(cid, color):
    """{size: PNG bytes} of a club's emblem in its colour (kept: a drawing takes about 0.1 s)."""
    shape, field, charge, (a, second, border, cc) = emblem_design(cid, color)
    n, k = EMBLEM_MASTER, 1 / EMBLEM_INNER
    master = []  # premultiplied (r, g, b, alpha 0|1) per sample
    for j in range(n):
        y = (j + 0.5) / n
        v = 0.5 + (y - 0.5) * k
        for i in range(n):
            x = (i + 0.5) / n
            if not emblem_in(shape, x, y):
                master.append(None)
                continue
            u = 0.5 + (x - 0.5) * k
            if not emblem_in(shape, u, v):
                master.append(border)
            elif charge and emblem_charge(charge, u, v):
                master.append(cc)
            elif charge and emblem_charge(charge, u, v, 1.22):
                master.append(border)
            else:
                master.append(second if emblem_field(field, u, v) else a)
    out = {}
    for size, px in EMBLEM_PX.items():
        f, buf = n // px, bytearray()
        for j in range(px):
            for i in range(px):
                cells = [master[(j * f + dj) * n + i * f + di] for dj in range(f) for di in range(f)]
                hit = [c for c in cells if c is not None]
                if hit:
                    buf += bytes(sum(c[ch] for c in hit) // len(hit) for ch in range(3)) + bytes([255 * len(hit) // len(cells)])
                else:
                    buf += b"\0\0\0\0"
        out[size] = png_rgba(bytes(buf), px, px)
    return out


def club_colour(st, cid):
    """The colour of club cid (mine or an AI club), None for no such club."""
    mine = st.get("club") or {}
    if not mine.get("ai") and cid == mine.get("_id"):
        return mine.get("color", CLUB_COLORS[0])
    return (ai_clubs_now().get(cid) or {}).get("color")


def ep_club_emblem(cid, size, query, body):
    """GET /club/<id>/emblem/small|medium|large.png."""
    color = club_colour(_state(), cid)
    return ep_empty(query, body) if color is None else ("image/png", club_emblems(cid, color)[size])


def club_id(st):
    """My club's id for /coach/me club.clubid (None: in no club)."""
    c = st.get("club") or {}
    return c.get("ai") or c.get("_id")


def ep_rank_club(query, body):
    """GET /rank/teamvalue/club: Peringkat manajer's club tab, my club's members and me."""
    v = club_view(_state())
    return ep_rank_friends(query, body, [m["vm"] for m in v["members"] if m["vm"]]) if v else _json([])


# --------------------------------------------------------------------------- #
# King of the Hill (issue #36: "King of the Hill Mode Cannot Be Started"): the Esports
# "Grassroot" Regional League (RegionalLeagueController / Proxy; room type esports2, match type
# Regional_League). RegionalLeagueProxy starts only with features.esports.regionalleague (without
# it the main screen said "Musim sedang tidak aktif"); then GET /esports2/region/seasons/presently
# {seasons, regiongrouptrees, prev}: the season with startdt <= now < enddt (local dates
# "YYYYMMDD") is current, one a month here, open all day ("0000".."2400"). Its regiongroup.id
# names the region tree {major: {id, name, rewardgroupid, children {id: {id, name, parent}}}}.
# I pick a region (POST /esports2/region/register {regiongroupid = the region}), its board is GET
# /esports2/region/leaderboard/<region> (an array of {cid, name, elo, wins, losses}: the virtual
# managers there on their KOTH rating, ladder index KOTH_LADDER, which the Rank screens never
# show). /coach/me statistics.esports2 {seasonid, regionid (only once registered: isInSeason
# reads hasOwnProperty), introid (= the season once its intro was left: PUT
# /esports2/region/intro), elo, wins, losses, ...; rewarded true and midrewarded [] keep the
# reward screen away}. CoachProxy grades that elo with /static/db/ESPORTS2_BALANCING_DEFAULT
# synchronously, so GET /static/initialize preloads it (an async null was a TypeError inside
# onChangeCoachMeResource: the black FREEROAM). Mulai: POST /room {type esports2}, matchmaking,
# then the Rank path (ladder_match, the one-user session) against a manager of my region near my
# rating; the result moves my KOTH rating (Elo) and fills the reward screen's "Poin Divisi" box
# (match.reward preveloinfo / eloinfo). Weekly and season rewards: see koth_rewards.
# --------------------------------------------------------------------------- #
KOTH_GROUP, KOTH_LADDER = "1", 5
KOTH_REGIONS = (("1", "Sumatera", (("101", "Medan"), ("102", "Padang"), ("103", "Palembang"), ("104", "Pekanbaru"))),
                ("2", "Jawa", (("201", "Jakarta"), ("202", "Bandung"), ("203", "Semarang"), ("204", "Yogyakarta"),
                               ("205", "Surabaya"), ("206", "Malang"))),
                ("3", "Kalimantan", (("301", "Pontianak"), ("302", "Balikpapan"), ("303", "Banjarmasin"))),
                ("4", "Sulawesi", (("401", "Makassar"), ("402", "Manado"))),
                ("5", "Bali Nusra", (("501", "Denpasar"), ("502", "Mataram"))),
                ("6", "Maluku Papua", (("601", "Ambon"), ("602", "Jayapura"))))
# Region sets (user: "admin panel bisa ubah nama region ke wilayah indo, SG/Malay, Thai dan vietnam";
# issue #36 asked for Vietnamese names): the admin page picks one (KOTH_FILE {"regions": key}). Each
# set has its own ids, so after a switch my region is none (the main screen asks for one again) and
# the virtual managers spread over the new set's cities. Names are keys of the region pickers: unique.
KOTH_SETS = {
    "id": KOTH_REGIONS,
    "sgmy": (("11", "Singapore", (("1101", "Jurong"), ("1102", "Woodlands"), ("1103", "Tampines"), ("1104", "Ang Mo Kio"))),
             ("12", "Utara", (("1201", "George Town"), ("1202", "Alor Setar"), ("1203", "Ipoh"))),
             ("13", "Lembah Klang", (("1301", "Kuala Lumpur"), ("1302", "Shah Alam"), ("1303", "Petaling Jaya"))),
             ("14", "Selatan", (("1401", "Seremban"), ("1402", "Melaka"), ("1403", "Johor Bahru"))),
             ("15", "Pantai Timur", (("1501", "Kota Bharu"), ("1502", "Kuala Terengganu"), ("1503", "Kuantan"))),
             ("16", "Sabah Sarawak", (("1601", "Kota Kinabalu"), ("1602", "Kuching"), ("1603", "Miri")))),
    "th": (("21", "Greater Bangkok", (("2101", "Bangkok"), ("2102", "Nonthaburi"), ("2103", "Samut Prakan"))),
           ("22", "Central", (("2201", "Ayutthaya"), ("2202", "Nakhon Pathom"))),
           ("23", "North", (("2301", "Chiang Mai"), ("2302", "Chiang Rai"), ("2303", "Phitsanulok"))),
           ("24", "Northeast", (("2401", "Khon Kaen"), ("2402", "Nakhon Ratchasima"), ("2403", "Udon Thani"),
                                ("2404", "Ubon Ratchathani"))),
           ("25", "East", (("2501", "Chonburi"), ("2502", "Pattaya"), ("2503", "Rayong"))),
           ("26", "South", (("2601", "Phuket"), ("2602", "Hat Yai"), ("2603", "Surat Thani")))),
    "vn": (("31", "Miền Bắc", (("3101", "Hà Nội"), ("3102", "Hải Phòng"), ("3103", "Quảng Ninh"), ("3104", "Bắc Ninh"))),
           ("32", "Miền Trung", (("3201", "Đà Nẵng"), ("3202", "Huế"), ("3203", "Vinh"), ("3204", "Nha Trang"))),
           ("33", "Tây Nguyên", (("3301", "Buôn Ma Thuột"), ("3302", "Pleiku"), ("3303", "Đà Lạt"))),
           ("34", "Đông Nam Bộ", (("3401", "TP. Hồ Chí Minh"), ("3402", "Biên Hòa"), ("3403", "Thủ Dầu Một"),
                                  ("3404", "Vũng Tàu"))),
           ("35", "Tây Nam Bộ", (("3501", "Cần Thơ"), ("3502", "Long Xuyên"), ("3503", "Rạch Giá")))),
    # Chinese set (region ids 71-74, cities 7101.. — clear of the custom set's 41+). Names are
    # Chinese on purpose: the client looks each name up with Localization.getLocalizedString,
    # which echoes the key back when absent, so a Chinese name displays as-is without any
    # language-table edit.
    "cn": (("71", "华东", (("7101", "上海"), ("7102", "南京"), ("7103", "杭州"), ("7104", "苏州"),
                            ("7105", "青岛"), ("7106", "厦门"))),
           ("72", "华南", (("7201", "广州"), ("7202", "深圳"), ("7203", "东莞"), ("7204", "佛山"),
                            ("7205", "珠海"), ("7206", "南宁"))),
           ("73", "华中", (("7301", "武汉"), ("7302", "长沙"), ("7303", "郑州"), ("7304", "合肥"),
                            ("7305", "南昌"), ("7306", "济南"))),
           ("74", "华北", (("7401", "北京"), ("7402", "天津"), ("7403", "石家庄"), ("7404", "太原"),
                            ("7405", "沈阳"), ("7406", "大连")))),
}
KOTH_FILE = os.path.join(HERE, "gamedata", "koth.json")
# King of the Hill rewards (user: "buat editor hadiah king off hill"): the admin page writes
# KOTH_REWARDS_FILE over responses/koth_rewards.json {week {type winning|match, win, match, items,
# grade, divs [{name, items}]}, season {grade, divs [{name, items}], ranking [{from, to, items}]}}
# (divs worst first, as the client indexes them: divisions - 1 - the elo's division). The season
# shows them (reward.week win / match / grade, reward.season grade / ranking; reward.config = the
# head tab's gauges: this week's wins or matches, this week's wins, the season's wins). A season
# has 4 weeks (schedule.midreward = the days after its start a week ends: days 1-7 .. 22-28):
# once one ended, statistics.midrewarded[that week] false sends the client to the reward screen
# (RegionalLeagueController.routing "reward"), which POSTs /esports2/region/reward. The previous
# season does it with statistics.seasonid = it and rewarded false. The reply {reward {config,
# week {type, target, grade, win, match}, season {target, grade, ranking}}} lists what was earned
# ({rewarded, items}; not earned = shown greyed with its goal); earned items go to the Bag.
KOTH_REWARDS_FILE = os.path.join(HERE, "gamedata", "koth_rewards.json")
KOTH_MIDREWARD = [7, 14, 21, 28]
KOTH_SCALES = ("normal", "medium", "large", "exlarge")


def koth_rewards():
    for f in (KOTH_REWARDS_FILE, os.path.join(RESPONSES, "koth_rewards.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            continue
    return {}


def koth_goals(cfg):
    return {"weekly_winning_reward_condition": cfg["week"]["win"], "weekly_match_reward_condition": cfg["week"]["match"],
            "weekly_grade_reward_condition": cfg["week"]["grade"], "season_grade_reward_condition": cfg["season"]["grade"]}


def koth_week(t=None):
    """This King of the Hill week: 0 for days 1-7 of the WIB month .. 4 for days 29-31 (no reward)."""
    return (time.gmtime((time.time() if t is None else t) + WIB).tm_mday - 1) // 7


def koth_div_items(divs, elo):
    name = "DIVISION_" + ladder_division(elo)
    return next((d["items"] for d in divs if d["name"] == name), [])


# The admin page's own set (user: "buatkan untuk custom area king of hill di admin page"; issue
# #36 asked for Sa Pa in Miền Bắc): KOTH_CUSTOM_FILE [{id, name, cities [{id, name}]}], region ids
# from 41, a city's id its region's + 01..99 (the admin page keeps the ids of names it already had).
KOTH_CUSTOM_FILE = os.path.join(HERE, "gamedata", "koth_custom.json")
_KOTH_CUSTOM = {}  # (file, mtime, size) -> its tree: an edit counts at once


def koth_custom():
    """The custom set as a KOTH_SETS tree, () while there is none."""
    try:
        st = os.stat(KOTH_CUSTOM_FILE)
    except OSError:
        return ()
    key = (KOTH_CUSTOM_FILE, st.st_mtime_ns, st.st_size)
    if key not in _KOTH_CUSTOM:
        try:
            with open(KOTH_CUSTOM_FILE, encoding="utf-8") as f:
                tree = tuple((str(r["id"]), str(r["name"]), tuple((str(c["id"]), str(c["name"])) for c in r["cities"]))
                             for r in json.load(f))
        except (OSError, ValueError, KeyError, TypeError):
            tree = ()
        _KOTH_CUSTOM.clear()
        _KOTH_CUSTOM[key] = tree
    return _KOTH_CUSTOM[key]


def koth_set():
    """The region set in use (a KOTH_SETS key, or "custom" while it has a city)."""
    try:
        with open(KOTH_FILE, encoding="utf-8") as f:
            key = json.load(f).get("regions")
    except (OSError, ValueError, AttributeError):
        key = None
    return key if key in KOTH_SETS or key == "custom" and any(subs for _, _, subs in koth_custom()) else "id"


def koth_tree(key=None):
    """((major id, name, ((city id, name), ...)), ...) of a region set (the one in use)."""
    key = key or koth_set()
    return koth_custom() if key == "custom" else KOTH_SETS[key]


@functools.lru_cache(maxsize=16)
def _koth_leaves(tree):
    leaves = {sid: (name, mid, mname) for mid, mname, subs in tree for sid, name in subs}
    return leaves, tuple(sorted(leaves))


def koth_leaves(key):
    """{city id: (name, major id, major name)} of a region set."""
    return _koth_leaves(koth_tree(key))[0]


def vm_region(vid, key=None):
    return random.Random(vmseed("region" + vid)).choice(_koth_leaves(koth_tree(key))[1])


def koth_season(sid):
    y, m = divmod(sid, 100)
    ny, nm = (y + m // 12, m % 12 + 1)
    divs, cfg = len(ladder_divisions()), koth_rewards()
    ranks = [{"rank_from": r["from"], "rank_to": r["to"], "items": r["items"]} for r in cfg["season"]["ranking"]]
    return {"_id": str(sid), "title": f"地区争霸赛 {m:02d}/{y}",
            "schedule": {"startdt": f"{y}{m:02d}01", "enddt": f"{ny}{nm:02d}01", "week": [True] * 7, "midreward": KOTH_MIDREWARD,
                         "weekdays": {"starttime": "0000", "endtime": "2400"}, "weekend": {"starttime": "0000", "endtime": "2400"}},
            "regiongroup": {"id": KOTH_GROUP}, "scale": {"medium": 30, "large": 60, "exlarge": 100},
            "condition": {"autoreg": False, "regonlyigr": False, "playonlyigr": False},
            "reward": {"popup": False, "config": koth_goals(cfg),
                       "week": {"type": cfg["week"]["type"], "win": cfg["week"]["items"], "match": cfg["week"]["items"],
                                "grade": [d["items"] for d in cfg["week"]["divs"]][:divs]},
                       "season": {"grade": {"1": [d["items"] for d in cfg["season"]["divs"]][:divs]},
                                  "ranking": {"1": {k: ranks for k in KOTH_SCALES}}}}}


def koth_sid():
    """This King of the Hill season: the WIB month (the client picks the season by its own date)."""
    return ladder_season(time.time() + WIB)[0]


def ep_koth_presently(query, body):
    sid = koth_sid()
    nxt = sid + 1 if sid % 100 < 12 else sid + 89
    # keyed by name: the region pickers list the keys (RegionalLeagueProxy.mainRegionList / subRegionList)
    tree = {mname: {"id": mid, "name": mname, "rewardgroupid": 1,
                    "children": {n: {"id": s, "name": n, "parent": mname} for s, n in subs}} for mid, mname, subs in koth_tree()}
    return _json({"seasons": [koth_season(sid), koth_season(nxt)], "regiongrouptrees": {KOTH_GROUP: tree}, "prev": []})


def my_koth(st, coach=None):
    """My KOTH record of this season {sid, regionid, introid, elo, wins, draws, losses, streak,
    weeks [{wins, games, elo}] (koth_week), paid [week], prev}: a new month starts at the start
    rating in the same region; the one I played stays as prev {sid, regionid, elo, wins, rank,
    rewarded} until its rewards were shown. Before the first manager is made (a fresh install's
    boot asks /esports2/region/register/<season> first: issue #42, the client quit) a blank one
    that is not kept."""
    sid = koth_sid()
    if coach is None:
        coach = next((c for c in st["coaches"] if c["slot"] == _default_slot(st)), None)
    r = (coach if coach is not None else {}).setdefault("es2", {})
    if r.get("sid") != sid:
        if r.get("sid") and r.get("regionid") and r.get("wins", 0) + r.get("draws", 0) + r.get("losses", 0):
            key = koth_set()
            above = sum(m["elo"][KOTH_LADDER] > r["elo"] for m in virtual_managers() if vm_region(m["_id"], key) == r["regionid"])
            r["prev"] = {"sid": r["sid"], "regionid": r["regionid"], "elo": r["elo"], "wins": r["wins"],
                         "rank": above + 1, "rewarded": False}
        r.update(sid=sid, elo=START_RATING, wins=0, draws=0, losses=0, streak=0, introid="",
                 weeks=[{"wins": 0, "games": 0, "elo": START_RATING} for _ in range(5)], paid=[])
    for k in ("week", "weekwins", "weekgames"):  # the ISO-week counters of before
        r.pop(k, None)
    r.setdefault("weeks", [{"wins": 0, "games": 0, "elo": r["elo"]} for _ in range(5)])
    r.setdefault("paid", [])
    return r


def koth_week_due(r, t=None):
    """The ended week of this season whose rewards were not shown yet (it had matches), or None."""
    i = min(koth_week(t), len(KOTH_MIDREWARD)) - 1
    return i if i >= 0 and r["weeks"][i]["games"] and i not in r["paid"] else None


def ep_koth_reward(query, body):
    """POST /esports2/region/reward: the previous season's rewards, else the ended week's (see
    koth_rewards); earned items go to the Bag."""
    st = _state()
    r, cfg = my_koth(st), koth_rewards()
    none = {"rewarded": False, "items": []}
    out = {"config": koth_goals(cfg), "week": {"type": cfg["week"]["type"], "target": False, "grade": none, "win": none, "match": none},
           "season": {"target": False, "grade": none, "ranking": none}}
    got = []
    prev, week = r.get("prev") or {}, koth_week_due(r)
    if prev and not prev["rewarded"]:
        grade = koth_div_items(cfg["season"]["divs"], prev["elo"])
        rank = next((x["items"] for x in cfg["season"]["ranking"] if x["from"] <= prev["rank"] <= x["to"]), [])
        g_ok, r_ok = bool(grade) and prev["wins"] >= cfg["season"]["grade"], bool(rank)
        out["season"] = {"target": True, "grade": {"rewarded": g_ok, "items": grade}, "ranking": {"rewarded": r_ok, "items": rank}}
        got = grade * g_ok + rank * r_ok
        prev["rewarded"] = True
        title = trf("BAG.kothseason.title", "Hadiah musim King of the Hill {sid}", sid=prev["sid"])
        msg = trf("BAG.kothseason.msg", "Peringkat {rank} di region, divisi {division}.",
                  rank=prev["rank"], division=ladder_division(prev["elo"]).replace("_", " ").title())
    elif week is not None:
        w = r["weeks"][week]
        grade = koth_div_items(cfg["week"]["divs"], w["elo"])
        goal = w["wins"] >= cfg["week"]["win"] if cfg["week"]["type"] == "winning" else w["games"] >= cfg["week"]["match"]
        g_ok = bool(grade) and w["wins"] >= cfg["week"]["grade"]
        won = {"rewarded": goal and bool(cfg["week"]["items"]), "items": cfg["week"]["items"]}
        out["week"] = {"type": cfg["week"]["type"], "target": True, "grade": {"rewarded": g_ok, "items": grade}, "win": won, "match": won}
        got = cfg["week"]["items"] * won["rewarded"] + grade * g_ok
        r["paid"] = sorted({*r["paid"], *range(week + 1)})
        title = trf("BAG.kothweek.title", "Hadiah mingguan King of the Hill (minggu {n})", n=week + 1)
        msg = trf("BAG.kothweek.msg", "{wins} menang dari {games} laga.", wins=w["wins"], games=w["games"])
    else:
        return _json({"result": False})
    if got:
        bag_add(st, title, got, msg=msg)
    _save(st)
    return _json({"result": True, "reward": out, "resources": coach_me_resources(st, _default_slot(st))})


def koth_board(st, region):
    """[(elo, wins, losses, id, name)] of a region (a major one: all of its own), best first: its
    virtual managers, and me."""
    key = koth_set()
    within = lambda leaf: leaf == region or (koth_leaves(key).get(leaf) or (0, 0))[1] == region
    rows = [(m["elo"][KOTH_LADDER], m["wins"][KOTH_LADDER], m["losses"][KOTH_LADDER], m["_id"], m["name"])
            for m in virtual_managers() if within(vm_region(m["_id"], key))]
    r, coach = my_koth(st), my_coach(st)
    if within(r.get("regionid")):
        rows.append((r["elo"], r["wins"], r["losses"], coach["_id"], coach["name"]))
    return sorted(rows, key=lambda x: (-x[0], -x[1], x[3]))


def koth_statistics(st, coach):
    r = my_koth(st, coach)
    # seasonid only once a region is picked: the main screen shows its "pick a region" panel while
    # the season is not mine (isCurrentSeasonRegistered), and Mulai Laga needs regionid too
    leaves = koth_leaves(koth_set())
    prev, week = r.get("prev") or {}, r["weeks"][koth_week()] if koth_week() < len(r["weeks"]) else {}
    if prev and not prev["rewarded"] and prev["regionid"] in leaves:  # the reward screen of that season first
        name, _, parent = leaves[prev["regionid"]]
        return {"seasonid": str(prev["sid"]), "introid": str(prev["sid"]), "elo": prev["elo"], "wins": prev["wins"],
                "losses": 0, "forfeits": 0, "midwins": 0, "midmatches": 0, "rank": prev["rank"], "rewarded": False,
                "midrewarded": [], "regionid": prev["regionid"], "regionname": {"name": name, "parent": parent}}
    out = {"seasonid": str(r["sid"]) if r.get("regionid") in leaves else "", "introid": r.get("introid", ""),
           "elo": r["elo"], "wins": r["wins"],
           "losses": r["losses"], "forfeits": 0, "midwins": week.get("wins", 0), "midmatches": week.get("games", 0),
           "rank": 0, "rewarded": True,
           "midrewarded": [not (w["games"] and i not in r["paid"]) for i, w in enumerate(r["weeks"][:len(KOTH_MIDREWARD)])]}
    if r.get("regionid") in leaves:
        name, _, parent = leaves[r["regionid"]]
        out.update(regionid=r["regionid"], regionname={"name": name, "parent": parent})
        if coach is my_coach(st):
            out["rank"] = next(k for k, x in enumerate(koth_board(st, r["regionid"]), 1) if x[3] == coach["_id"])
    return out


def ep_koth_register_counts(sid, query, body):
    """GET /esports2/region/register/<season>: players per region (the region picker shows them)."""
    key = koth_set()
    count = collections.Counter(vm_region(m["_id"], key) for m in virtual_managers())
    r = my_koth(_state())
    if r.get("regionid"):
        count[r["regionid"]] += 1
    return _json({"result": True, "registeredplayer": {k: count[k] for k in koth_leaves(key)}})


def ep_koth_register(query, body):
    """POST /esports2/region/register {regiongroupid}: my region for the season (and after)."""
    region = str(json.loads(body or b"{}").get("regiongroupid") or "")
    if region not in koth_leaves(koth_set()):
        return _json({"result": False, "reason": "Esports_Grassroot_RegionSelect_Fail"})
    st = _state()
    my_koth(st)["regionid"] = region
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, _default_slot(st))})


def ep_koth_intro(query, body):
    """PUT /esports2/region/intro {seasonid}: the intro was left; the menu opens the main screen."""
    st = _state()
    my_koth(st)["introid"] = str(json.loads(body or b"{}").get("seasonid") or koth_sid())
    _save(st)
    return _json({"result": True, "resources": coach_me_resources(st, _default_slot(st))})


def ep_koth_leaderboard(region, query, body):
    return _json([{"cid": i, "name": n, "elo": e, "wins": w, "losses": l} for e, w, l, i, n in koth_board(_state(), region)[:100]])


def koth_opponent(st):
    """One of the five managers of my region nearest my KOTH rating (anyone if the region has none)."""
    r = my_koth(st)
    key = koth_set()
    pool = [m for m in virtual_managers() if vm_region(m["_id"], key) == r.get("regionid")] or virtual_managers()
    return random.choice(sorted(pool, key=lambda m: abs(m["elo"][KOTH_LADDER] - r["elo"]))[:5])


def koth_record(st, vm, mine, theirs, sh, sa):
    """A KOTH result: my rating moves (Elo, K 32), the record and the multiplay list count it;
    (rating before, rating after, streak) for the reward screen."""
    r = my_koth(st)
    score = 1 if (mine, sh) > (theirs, sa) else 0 if (mine, sh) < (theirs, sa) else 0.5
    old = r["elo"]
    expect = 1 / (1 + 10 ** ((vm["elo"][KOTH_LADDER] - old) / 400))
    r["elo"] = max(LADDER_START, round(old + LADDER_K * (score - expect)))
    r[{1: "wins", 0: "losses", 0.5: "draws"}[score]] += 1
    r["streak"] = (max(r["streak"], 0) + 1 if score == 1 else min(r["streak"], 0) - 1 if score == 0 else 0)
    w = r["weeks"][min(koth_week(), len(r["weeks"]) - 1)]
    w.update(games=w["games"] + 1, wins=w["wins"] + (score == 1), elo=r["elo"])
    multiplay_add(st, "Regional_League", vm, mine, theirs, sh, sa)
    return old, r["elo"], r["streak"]


# Multiple > Exhibition (see the Live Center note by its ENDPOINTS)
EXHIBITION_PLAYS = 5
EXHIBITION_TEAMS = tuple(VM_TOP_CLUBS[:8])


def exhibition_played(st, add=0):
    """Exhibition matches I played today (WIB)."""
    r = my_coach(st).setdefault("exhibition", {})
    if r.get("day") != today_wib():
        r.update(day=today_wib(), played=0)
    r["played"] += add
    return r["played"]


def ep_exhibition_room(query, body):
    """POST /exhibition/room: my Exhibition room, my side on the first recommended club."""
    st = _state()
    if exhibition_played(st) >= EXHIBITION_PLAYS:
        return _json({"result": False, "reason": "the point is not enough"})
    ep_room(query, json.dumps({**json.loads(body or b"{}"), "type": "pvp_exhibition"}).encode())
    st = _state(); room = st["room"]
    room["side"]["left"]["authTeamId"] = EXHIBITION_TEAMS[0]
    _save(st)
    return ladder_room_reply(room)


def _room_team(st, room, req):
    """POST /exhibition/room/<id>/team {teamid, side}: the club that side plays."""
    side, teamid = req.get("side"), int(req.get("teamid") or 0)
    if side not in ("left", "right") or not roster(teamid)["team"]["players"]:
        return _json({"result": False, "reason": "invalid team"})
    room["side"][side]["authTeamId"] = teamid
    room["side"]["left"]["ready"] = False


ROUTES = [
    (re.compile(r"/item/(\w+)/use"), ep_item_use),
    (re.compile(r"/item/draftpack/(\d+)/players/(\d+)"), ep_draftpack_players),
    (re.compile(r"/transfer/price/default/(\d+)"), ep_transfer_price_default),
    (re.compile(r"/item/depottoitem/(\w+)"), ep_depot_to_item),
    (re.compile(r"/bag/(\w+)/unpack"), ep_bag_unpack),
    (re.compile(r"/coach/(\w+)/postponed"), ep_coach_postponed),
    (re.compile(r"/stadium/(\d+)"), ep_stadium),
    (re.compile(r"/lockerroom/(\w+)/itemset"), ep_lockerroom_itemset),
    (re.compile(r"/lockerroom/(\w+)/jersey"), ep_lockerroom_jersey),
    (re.compile(r"/static/info/authentic/team/(licensed|all)/(\d+)"), ep_authentic_team),
    (re.compile(r"/static/info/team/summary/(\d+)"), ep_team_summary),
    (re.compile(r"/player/(\w+)/move/(firstteam|secondteam)"), ep_player_move),
    (re.compile(r"/player/(\w+)"), ep_player_release),
    (re.compile(r"/mixin/(\w+)"), ep_mixin),  # (/mixin/recipes: ENDPOINTS, matched first)
    (re.compile(r"/player/(\w+)/extra/growth"), ep_player_growth),
    (re.compile(r"/player/(\w+)/enhance/(\w+)/preview"), ep_enhance_preview),
    (re.compile(r"/player/(\w+)/enhance2\.5/(\w+)/preview/(\d)/(-?\d+)/(-?\d+)"), ep_enhance25_preview),
    (re.compile(r"/player/(\w+)/enhance2\.5/(\w+)/(\d)/(-?\d+)/(-?\d+)"), ep_enhance25),
    (re.compile(r"/player/(\w+)/enhance/(\w+)(?:/(-?\w+)/(-?\w+))?"), ep_enhance),
    (re.compile(r"/transfer/top/50(?:/position/(\w+))?"), ep_transfer_top),
    (re.compile(r"/transfer/search/(\d+)"), ep_transfer_search),
    (re.compile(r"/transfer/purchase/(\d+)/(\d+)/(\d+)/purchase"), ep_transfer_purchase),
    (re.compile(r"/transfer/price/(\d+)/(\d+)"), ep_transfer_price),
    (re.compile(r"/transfer/my/offer/completed/(\w+)(?:/(\w+))?"), ep_offer_collect),
    (re.compile(r"/transfer/my/offer/(waiting|expired)/(\w+)"), ep_offer_cancel),
    (re.compile(r"/transfer/offer/from/(\w+)"), ep_offer_reoffer),
    (re.compile(r"/transfer/(\d+)/(\d+)/detail"), ep_transfer_detail),
    # a system notification clicked away (SystemMessageCommand.deleteNotification): not kept
    (re.compile(r"/inbox/my/notifications/(\w+)"), lambda nid, q, b: _json({"result": True})),
    (re.compile(r"/match/([0-9a-f]+)/player/ready"), ep_match_player_ready),
    (re.compile(r"/match/([0-9a-f]+)/side/(\w+)/ready"), ep_match_ready),
    (re.compile(r"/match/([0-9a-f]+)/side/(\w+)/squad"), ep_match_squad),
    (re.compile(r"/match/([0-9a-f]+)/condition/(\d+)/use"), ep_match_condition_fix),
    (re.compile(r"/match/([0-9a-f]+)/end"), ep_match_end),
    (re.compile(r"/match/(\d+)/gameplay/event/(\d+)"), ep_gameplay_event),
    (re.compile(r"/match/([0-9a-f]+)/messages"), ep_match_messages),
    # a virtual manager's profile (CoachUserPopupScreen: summary, 1on1 rank, squad, achievements)
    (re.compile(r"/coach/(vm\d{4})/summary"), ep_vm_summary),
    (re.compile(r"/coach/([0-9a-f]{24})/summary"), ep_my_summary),
    (re.compile(r"/coach/([0-9a-f]{24})"), ep_coach_by_id),
    (re.compile(r"/achievement/(\d+)/reward/(\d+)"), ep_achievement_reward),
    (re.compile(r"/achievement/(vm\d{4}|[0-9a-f]{24})"), ep_achievement_other),
    (re.compile(r"/badge/(\d+)/use"), ep_badge_use),
    (re.compile(r"/ladder/(vm\d{4})/info"), ep_vm_ladder_info),
    (re.compile(r"/coach/(vm\d{4})"), ep_vm_coach),
    (re.compile(r"/achievement/(vm\d{4})"), lambda vid, q, b: _json({"summary": {"done": 0}})),
    (re.compile(r"/match/([0-9a-f]+)/gamesettings"), ep_match_gamesettings),
    # StaticData bescripts go to native as-is (BeginnersGuideManager.startLeagueTutorial ->
    # ApplyCampaignScript); "{}" for an unknown GET crashed the script parser. Ones without a
    # responses/ file get camera_controller's do-nothing script (no tutorial prompts, no crash).
    (re.compile(r"/static/bescript/(\w+)"), lambda name, q, b: from_file("/static/bescript/camera_controller")),
    # GET /game/inweburl/<notice|webevent|cookie|vip_purchase|...> {url}: StartupNoticeScreen
    # .onReceivedNoticeUrl hands url straight to native LoadWebAddress, and a missing one (the
    # old "{}") is a NULL string there -> crash on the manager select screen whenever the notice
    # popup opens. Garena's pages are gone: an empty page, or for the notice the admin page's picture.
    (re.compile(r"/game/inweburl/(\w+)"), lambda name, q, b: _json({"result": True, "url": notice_url() if name == "notice" else "about:blank"})),
    (re.compile(r"/match/([0-9a-f]{9,24})"), ep_match_get),
    (re.compile(r"/league2/sponsor/(\d+)"), ep_l2_sponsor),
    (re.compile(r"/cup/([0-9a-f]{24})/match"), ep_cup_match),
    (re.compile(r"/cup/([0-9a-f]{24})/next"), ep_cup_next),
    (re.compile(r"/cup/([0-9a-f]{24})/(?:resume|test)"), ep_cup_resume),
    (re.compile(r"/cup/([0-9a-f]{24})/leave"), ep_cup_leave),
    (re.compile(r"/cup/([0-9a-f]{24})"), lambda cupid, q, b: _json(next(
        (r["body"] for c in [(_state().get("cups") or {}).get(cupid)] if c for r in cup_resources(c)), {}))),
    # the ladder room (RoomController paths under /room/<id>) and its AI picker (RoomProxy
    # StaticData.fetch "SORT" + NATION | LEAGUE | TEAM, id): one list of ids each
    (re.compile(r"/room/\d+/matchmaking"), ep_matchmaking),
    (re.compile(r"/room/\d+/back"), ep_room_back),
    (re.compile(r"/room/\d+/type"), room_change(_room_type)), (re.compile(r"/room/\d+/AI"), room_change(_room_ai)),
    (re.compile(r"/room/\d+/side/(\w+)/ready"), room_change(_room_ready)),
    (re.compile(r"/room/\d+/my/side"), room_change(_room_move_my_side)),
    (re.compile(r"/room/\d+/leave"), room_change(_room_leave)), (re.compile(r"/room/\d+/invite/(\w+)"), room_change(_room_invite)),
    (re.compile(r"/room/\d+/[\w/]+"), room_change(lambda st, room, req: None)),  # slotsize, drawmode, ...: as it is
    (re.compile(r"/static/db/SORTLEAGUE/(\d+)"), lambda n, q, b: _json(json.loads(ep_sortleague(q, b)[1]).get(n, []))),
    (re.compile(r"/static/db/SORTTEAM/(\d+)"), lambda l, q, b: _json(json.loads(ep_sortteam(q, b)[1]).get(l, []))),
    (re.compile(r"/staff/recruit/(\d+)"), ep_staff_recruit), (re.compile(r"/staff/appoint/(\w+)"), ep_staff_appoint),
    (re.compile(r"/staff/study/(\w+)/complete"), ep_staff_study_complete), (re.compile(r"/staff/study/(\w+)"), ep_staff_study),
    (re.compile(r"/staff/enhance/(\w+)"), ep_staff_enhance), (re.compile(r"/staff/([0-9a-f]{24})"), ep_staff_fire),
    (re.compile(r"/exhibition/room/\d+/team"), room_change(_room_team)),  # Exhibition
    (re.compile(r"/exhibition/info/authentic/team/(\d+)"), lambda t, q, b: ep_authentic_team("all", t, q, b)),
    (re.compile(r"/esports2/region/register/(\w+)"), ep_koth_register_counts),  # King of the Hill
    (re.compile(r"/esports2/region/leaderboard/(\w+)"), ep_koth_leaderboard),
    # Komunitas > Klub (issue #36); /club/me, /club/find, ... are ENDPOINTS
    (re.compile(r"/club/fee/expansion/(\d+)"),
     lambda n, q, b: _json({"fee": CLUB_EXPAND_FEE, "newLimit": min(int(n) + CLUB_EXPAND, CLUB_LIMIT_MAX)})),
    (re.compile(r"/club/me/member/exclude/(\w+)"), ep_club_exclude), (re.compile(r"/club/me/member/(\w+)"), ep_club_member),
    (re.compile(r"/club/me/join/(\w+)"), ep_club_request), (re.compile(r"/club/me/expand/(\d+)"), ep_club_expand),
    (re.compile(r"/club/me/settings/(description|news|allowjoin|skipjudgement|color)(?:/(\w+))?"), ep_club_settings),
    (re.compile(r"/club/me/post/(\w*)"), ep_club_post), (re.compile(r"/club/record/(\w+)"), ep_club_record),
    (re.compile(r"/club/(\w+)/emblem/(small|medium|large)\.png"), ep_club_emblem),
    (re.compile(r"/club/(\w+)/join"), ep_club_join), (re.compile(r"/club/(\w+)"), ep_club_get),
]


def route(path):
    for pat, fn in ROUTES:
        m = pat.fullmatch(path)
        if m:
            return lambda q, b, g=m.groups(): fn(*g, q, b)


ENDPOINTS = {
    "/info/server/config": ep_server_config,
    "/info/server/locale": ep_locale,
    "/info/server/time": ep_server_time,
    "/game/my/ipaddress": ep_my_ip,
    "/publisher/garena/sign": ep_garena_sign,
    "/publisher/nexon/2ndauth": ep_nexon_2ndauth,
    "/telemetry/gameconnection": ep_telemetry,
    "/shop/cash/charge/url": ep_shop_url,
    "/shop/cash/history/url": ep_shop_url,
}
ENDPOINTS["/contact/list"] = ep_contact_list
ENDPOINTS["/stadium/list"] = ep_stadium_list  # before the /stadium/<id> route
ENDPOINTS["/mixin/recipes"] = lambda q, b: _json(craft_recipes())  # Kontrak pemain's list (before /mixin/<id>)
ENDPOINTS.update({"/ladder/reward": ep_ladder_reward, "/ladder/reward/info": lambda q, b: _json(ladder_rewards())})
ENDPOINTS.update({"/ladder/leaderboard": ep_ladder_leaderboard, "/ladder/friends/info": ep_ladder_friends,
                  "/ladder/my/info": ep_ladder_my_info, "/ladder/season/info": ep_ladder_season_info,
                  "/room": ep_room, "/matchmaking": ep_matchmaking})
ENDPOINTS["/coaches"] = ep_coaches
ENDPOINTS["/coach/me"] = ep_coach_me
# Multiple > Live Center (issue #36): its front screen read these unguarded, and {} gave two UI
# error popups (EXHIBITIONMATCH entrycondition.NORMAL_use, fixture curr.length). No live matches.
# Exhibition: EXHIBITION_PLAYS a day (/exhibition/info/points {point = played, maxpoint}; the button
# is on while plays are left). Its room (POST /exhibition/room, type pvp_exhibition) puts a licensed
# club on each side (side.<side>.authTeamId; the room's arrows walk recommendteams, "all teams"
# picks any: POST /exhibition/room/<id>/team {teamid, side}); the opponent is a friend invited from
# the list (a virtual manager, who joins with a club of his own and is ready), then my Ready plays
# Exhibition_PvP on the Rank path (ladder_match), each side the club's own squad, no team colors
# or staff; a squad change goes to that club (ep_match_squad).
ENDPOINTS.update({
    "/static/db/EXHIBITIONMATCH": lambda q, b: _json({"entrycondition": {"NORMAL_use": True, "IGR_use": False, "VIP_use": False},
                                                      "recommendteams": list(EXHIBITION_TEAMS),
                                                      "staticvalues": {k: EXHIBITION_PLAYS for k in ("Normal_count", "IGR_count", "VIP1_count")}}),
    "/exhibition/info/points": lambda q, b: _json({"point": exhibition_played(_state()), "maxpoint": EXHIBITION_PLAYS}),
    "/exhibition/room": ep_exhibition_room,
    "/livematch/info/fixture": lambda q, b: _json({"prev": [], "curr": [], "remainedsecs": 86400})})


# --------------------------------------------------------------------------- #
# Tim > Live Boost (user: "implementasikan fitur live boost ambil dari totw ea efc update perminggu";
# the account's mainmenu.teammanagement.liveboost; Market > Beli gets a "Terbaik minggu" tab too). The
# client has all of it (LiveCenterLiveBoostScreen, Module.big's PlayerBoostController) once
# features.livecenter.boost is on:
#  * GET /static/db/LIVEBOOST {weekid, month, weekofmonth, expiretime, liveplayers {groupid: [{pid,
#    boost, best11, position}]}}: kept while expiretime is ahead (an older one is dropped, "Received
#    Old Live Boost Data", and the button stays off), fetched again after it. Every card of a listed
#    player gets +boost (1..10) on every stat in the client: squad lists, the Market's rating, both
#    match sides (PlayerListUtil.checkBoostPlayer; not in Road to World).
#  * The screen: a stepper entry per group (LEAGUENAME(id), else LIVEBOOST_CUSTOM_<id>), its best11
#    in a 4-3-3 (1 GK, 4 DF, 3 MF, 3 FW by Enums.PLAYERPOSITION), 7 more as subs, each player as his
#    best card of any season (findPlayersInDB). Owning 11 of a group (grade > 0, not rental) turns on
#    "Terima": POST /live/boost/collecting/rewards {weekid, leagueid} -> {result, items} | {result:
#    false, reason: "rewarded" | "invalid week and league data"}; GET /live/boost/info {info.rewarded}.
#  * A PvP match's boostweekid must be that weekid: MatchController.processMatchWeekIDResource
#    fetches the data again on a mismatch before it sends ready (new_match).
# The players are EA FC's Team of the Week from fut.gg's API (EA's pages have no list; futbin, futwiz
# and fifplay answer a server with a Cloudflare challenge): the current FC's Team of the Week cards
# (rarity 3), the newest batch (a week's 23 come at once, Wednesday 18:00 UK), each +5 (user: "jika
# masuk totw rating tambah 5"); men only (FO3 has no women); each as his FO3 player id: EA's own id when
# fifadb has him with that birth date, else the 26 LIVE new player of that birth date and name
# (tools/fo4_season.py PIDS). One group, 2900 (the pack's LIVEBOOST_CUSTOM_2900, renamed in
# LANG_FIXES): 23 players of many leagues would never make 11 of one league. live_boost_loop checks
# every hour and fetches when a new week is due.
LIVEBOOST = os.path.join(HERE, "gamedata", "live_boost.json")
LIVEBOOST_GROUP = 2900
LIVEBOOST_BOOST = 5  # on every stat of every card of a Team of the Week player (the client takes 1..10)
LIVEBOOST_OWN = 11  # LiveCenterLiveBoostScreen.PLAYER_COUNT_FOR_REWARD
LIVEBOOST_REWARD_EP = 100_000  # x the player price setting
FUTGG, FUTGG_UA = "https://www.fut.gg/api/fut", {"User-Agent": "Mozilla/5.0"}  # urllib's own is refused
WEEK = 7 * 86400
LIVEBOOST_LINES = {"GK": 1, "DF": 4, "MF": 3, "FW": 3}
LIVEBOOST_LINE = {**dict.fromkeys(("RB", "LB", "CB", "RWB", "LWB"), "DF"),
                  **dict.fromkeys(("CDM", "CM", "CAM", "RM", "LM"), "MF"),
                  **dict.fromkeys(("RW", "LW", "ST", "CF", "RF", "LF"), "FW"), "GK": "GK"}


def _futgg(path):
    import urllib.request
    with urllib.request.urlopen(urllib.request.Request(FUTGG + path, headers=FUTGG_UA), timeout=30) as r:
        return json.load(r)


def _utc(s):
    """fut.gg's "2026-11-04T18:00:44.769558Z" as a timestamp."""
    return calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))


def totw_cards(now, get=_futgg):
    """(game, week, release time, cards) of the newest Team of the Week: FC <game> from September
    (the year before until a new FC has its first week), a week = the cards made within 3 days."""
    t = time.gmtime(now)
    game = t.tm_year % 100 + (t.tm_mon >= 9)
    for g in (game, game - 1):
        cards, page = [], 1
        while page:
            d = get(f"/players/v2/{g}/?page={page}&rarity_id=3")
            cards += d.get("data") or []
            page = d.get("next")
        if cards:
            break
    else:
        raise ValueError("fut.gg has no Team of the Week cards")
    cards.sort(key=lambda c: c["createdAt"])
    weeks = [[cards[0]]]
    for c in cards[1:]:
        if _utc(c["createdAt"]) - _utc(weeks[-1][-1]["createdAt"]) > 3 * 86400:
            weeks.append([])
        weeks[-1].append(c)
    return g, len(weeks), _utc(weeks[-1][0]["createdAt"]), weeks[-1]


def totw_pid(card, c, pids, fo4):
    """A Team of the Week card's FO3 player id, or None."""
    b = str(card.get("birthDate") or "")
    if len(b) != 8:
        return None
    y, m, d = int(b[:4]), int(b[4:6]), int(b[6:])
    row = c.execute("SELECT birthdate FROM players WHERE playerid = ? LIMIT 1", (int(card["basePlayerEaId"]),)).fetchone()
    if row and str(row[0]).split()[0] == f"{m}/{d}/{y}":
        return int(card["basePlayerEaId"])
    name = card.get("commonName") or f"{card.get('firstName') or ''} {card.get('lastName') or ''}"
    best = max(((fo4._same_name(name, k.split("|", 1)[1]), pid) for k, pid in pids.items()
                if k.startswith(f"{y}-{m}-{d}|")), default=(0, None))
    return best[1] if best[0] >= 1.5 else None


def totw_fetch(now=None, get=_futgg):
    """Fetch the newest Team of the Week into LIVEBOOST (the week kept as it is when it is not new)."""
    import importlib.util
    if get is _futgg and not EXTERNAL_NETWORK:
        return live_boost()
    now = time.time() if now is None else now
    game, week, released, cards = totw_cards(now, get)
    old = live_boost()
    if old and (old["game"], old["week"]) == (game, week):
        return old
    spec = importlib.util.spec_from_file_location("fo4_season", os.path.join(HERE, "tools", "fo4_season.py"))
    fo4 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fo4)
    try:
        with open(fo4.PIDS) as f:
            pids = json.load(f)
    except (OSError, ValueError):
        pids = {}
    players, missing = [], []
    with closing(_db()) as c:
        for card in sorted(cards, key=lambda x: -x["overall"]):
            name = card.get("commonName") or f"{card.get('firstName')} {card.get('lastName')}"
            pid = totw_pid(card, c, pids, fo4) if card.get("gender") == 1 else None
            if pid is None or any(p["pid"] == pid for p in players):
                missing.append(name)
                continue
            players.append({"pid": pid, "name": name, "overall": card["overall"], "position": card.get("position") or "CM",
                            "boost": LIVEBOOST_BOOST})
    left = dict(LIVEBOOST_LINES)
    for p in players:  # the best in each line of a 4-3-3 start
        line = LIVEBOOST_LINE.get(p["position"], "MF")
        p["best11"] = left[line] > 0
        left[line] -= p["best11"]
    # the screen fills a line's empty places with copies of its last player (4 x van Hecke): the
    # next best play there instead, out of position (the nearest line; nobody else in goal)
    order = ("FW", "MF", "DF")
    for p in players:
        line = LIVEBOOST_LINE.get(p["position"], "MF")
        free = [x for x in order if left[x]]
        if not p["best11"] and line != "GK" and free:
            spot = min(free, key=lambda x: abs(order.index(x) - order.index(line)))
            p.update(best11=True, position={"FW": "ST", "MF": "CM", "DF": "CB"}[spot])
            left[spot] -= 1
    lb = {"game": game, "week": week, "released": released, "fetched": now, "players": players, "missing": missing}
    os.makedirs(os.path.dirname(LIVEBOOST), exist_ok=True)
    with open(LIVEBOOST + ".tmp", "w", encoding="utf-8") as f:
        json.dump(lb, f, ensure_ascii=False, indent=1)
    os.replace(LIVEBOOST + ".tmp", LIVEBOOST)
    print(f"live boost: FC {game} Team of the Week {week}, {len(players)} players ({len(missing)} not in FO3)", flush=True)
    return lb


def live_boost():
    """The Team of the Week the server has (LIVEBOOST), or None."""
    try:
        with open(LIVEBOOST, encoding="utf-8") as f:
            lb = json.load(f)
        return lb if lb.get("players") else None
    except (OSError, ValueError):
        return None


def live_boost_weekid(lb=None):
    """FC 27's week 8 = 2708 (0 without a Team of the Week)."""
    lb = lb or live_boost()
    return lb["game"] * 100 + lb["week"] if lb else 0


def live_boost_loop():
    """The server's thread: the Team of the Week at start and whenever a new week is due (hourly)."""
    if not EXTERNAL_NETWORK:
        return
    while True:
        lb = live_boost()
        if not lb or time.time() >= lb["released"] + WEEK:
            try:
                totw_fetch()
            except Exception as e:  # offline, fut.gg down: the last week stays
                print(f"live boost: {e!r}", flush=True)
        time.sleep(3600)


def ep_liveboost_static(query, body):
    """GET /static/db/LIVEBOOST. expiretime = the next week's release, or an hour on while it is late."""
    lb, now = live_boost(), time.time()
    if not lb:
        return _json({"weekid": 0, "month": 1, "weekofmonth": 1, "expiretime": w3c(now - 60), "liveplayers": {}})
    rel = time.gmtime(lb["released"])
    nxt = lb["released"] + WEEK
    return _json({"weekid": live_boost_weekid(lb), "month": rel.tm_mon, "weekofmonth": (rel.tm_mday - 1) // 7 + 1,
                  "expiretime": w3c(nxt if nxt > now + 600 else now + 3600),
                  "liveplayers": {str(LIVEBOOST_GROUP): [{k: p[k] for k in ("pid", "boost", "best11", "position")}
                                                         for p in lb["players"]]}})


def ep_liveboost_info(query, body):
    """GET /live/boost/info: this week's reward taken or not."""
    return _json({"info": {"rewarded": live_boost_weekid() in my_coach(_state()).get("liveboostrewards", [])}})


def ep_liveboost_reward(query, body):
    """POST /live/boost/collecting/rewards {weekid, leagueid}: EP to the Bag for owning 11 of this
    week's players (grade > 0, as the screen counts), once a week."""
    req = json.loads(body or b"{}")
    lb, st = live_boost(), _state()
    week, coach = live_boost_weekid(lb), my_coach(st)
    team = st["teams"].get(str(_default_slot(st))) or {"players": []}
    owned = {int(p["spid"]) % 1000000 for p in team["players"] if grade_of(p) > 0}
    if not lb or str(req.get("weekid")) != str(week) or str(req.get("leagueid")) != str(LIVEBOOST_GROUP) \
            or len(owned & {p["pid"] for p in lb["players"]}) < LIVEBOOST_OWN:
        return _json({"result": False, "reason": "invalid week and league data"})
    if week in coach.get("liveboostrewards", []):
        return _json({"result": False, "reason": "rewarded"})
    items = [{"itemid": EP_ITEM, "count": int(LIVEBOOST_REWARD_EP * ECONOMY["players"])}]
    bag_add(st, trf("BAG.liveboost.title", "Hadiah LIVE BOOST - Team of the Week {week}", week=lb["week"]), items,
            msg=trf("BAG.liveboost.msg", "Kamu memiliki {count} pemain Team of the Week {week}.",
                    count=LIVEBOOST_OWN, week=lb["week"]))
    coach.setdefault("liveboostrewards", []).append(week)
    _save(st)
    return _json({"result": True, "items": [{**it, "staticdata": item_def(it["itemid"])} for it in items]})


ENDPOINTS.update({"/chat/my/channel/message": ep_channel_message,  # global chat
                  "/chat/channel": lambda q, b: ep_channel_join(None, q, b)})
ROUTES += [(re.compile(r"/chat/channel/(\d+)"), ep_channel_join),
           (re.compile(r"/chat/coach/[^/]+/channel/detail"), lambda q, b: _json({"result": True, "channelid": 1, "coachid": ""}))]
ENDPOINTS.update({"/static/db/LIVEBOOST": ep_liveboost_static, "/live/boost/info": ep_liveboost_info,
                  "/live/boost/collecting/rewards": ep_liveboost_reward})
ENDPOINTS.update({  # King of the Hill (issue #36)
    "/static/initialize": lambda q, b: ep_static_initialize(q, b),
    "/static/db/ESPORTS2_BALANCING_DEFAULT": lambda q, b: _json({"divisions": ladder_divisions()}),
    "/esports2/region/seasons/presently": ep_koth_presently, "/esports2/region/igrregion": lambda q, b: _json({"result": True}),
    "/esports2/region/register": ep_koth_register, "/esports2/region/intro": ep_koth_intro, "/esports2/region/reward": ep_koth_reward})
ENDPOINTS.update({"/club/fee/creation": lambda q, b: _json({"fee": CLUB_FEE}), "/club/create": ep_club_create,
                  "/club/me": ep_club_me, "/club/find": ep_club_find, "/club/me/members": ep_club_members,
                  "/club/me/member/leave": ep_club_leave, "/club/me/join/requests": ep_club_requests,
                  "/club/me/posts": ep_club_posts, "/club/me/message": ep_club_message,
                  "/club/me/delete/cancel": ep_club_undelete, "/contact/club": ep_contact_club})
ENDPOINTS.update({"/coach/me/teamvalue/history": ep_tv_history, "/rank/teamvalue/friend": ep_rank_friends,
                  "/rank/teamvalue/club": ep_rank_club, "/coach/me/hiderank": ep_hiderank,
                  "/coach/me/profile": ep_coach_profile})
ENDPOINTS.update({"/achievement/me": ep_achievement_me, "/static/info/ACHIEVEMENT": ep_static_achievement,
                  "/static/db/BADGES": ep_badges, "/static/db/ITEMNAMES": ep_itemnames, "/static/info/request": ep_quest_bank,
                  "/shop/list/GPSHOP": lambda query, body: _json(gp_shop_list() if missions_cfg()["enabled"] else [])})
ENDPOINTS["/coach/me/onready"] = ep_coach_onready
for _slot in (0, 1):  # two coach slots
    ENDPOINTS[f"/coach/{_slot}"] = lambda q, b, s=_slot: ep_create_coach(s, q, b)
    ENDPOINTS[f"/coach/{_slot}/new/step/3"] = lambda q, b, s=_slot: ep_new_team(s, q, b)
    ENDPOINTS[f"/coach/{_slot}/default"] = lambda q, b, s=_slot: ep_default_coach(s, q, b)
ENDPOINTS["/account"] = ep_account
ENDPOINTS["/account/option"] = ep_account_option
ENDPOINTS["/coach/me/squad"] = ep_coach_squad
ENDPOINTS["/static/info/authentic/team/recommendation"] = ep_recommendation
ENDPOINTS["/match/campaign"] = ep_match_campaign
ENDPOINTS["/game/my/tactic/all"] = ep_tactic_all
ENDPOINTS["/game/my/team/captain"] = lambda q, b: ep_team_role(None, q, b)
for _i in range(KICKERS):
    ENDPOINTS[f"/game/my/team/kickers/{_i}"] = lambda q, b, i=_i: ep_team_role(i, q, b)
for _i in range(TACTIC_SLOTS):
    ENDPOINTS[f"/game/my/tactic/{_i}"] = lambda q, b, i=_i: ep_tactic(i, q, b)
ENDPOINTS.update({
    "/league2/me": ep_l2_me, "/league2/reward": ep_l2_reward, "/league2/calendar": ep_l2_calendar,
    "/league2/match": ep_l2_match, "/league2/match/sim": lambda q, b: ep_l2_match(q, b, sim=True),
    "/league2/sleep": ep_l2_sleep, "/league2/end": ep_l2_end, "/league2/abandon": ep_l2_finish,
    "/league2/back": ep_telemetry, "/static/db/SORTTEAM": ep_sortteam,
    "/static/db/SORTNATION": ep_sortnation, "/static/db/SORTLEAGUE": ep_sortleague,
    "/league2/sponsor/achievement": ep_l2_achievement,
    # Rekor liga tabs: Rekorku (player records) and Rekor gabungan (best XI, stat leaders); the
    # league's own cup (cupinfo) is never entered, so its records stay empty
    "/league2/history/players/league": ep_l2_history_players, "/league2/leader/league": ep_l2_leaders,
    "/league2/history/players/cup": lambda q, b: _json([]),
    "/league2/leader/cup": lambda q, b: _json({k: [] for k in (*LINES, "ratings", "goals", "assists", "tackles", "passes", "saves")}),
    "/cup/list": ep_cup_list, "/cup/record": ep_cup_record, "/cup/new": ep_cup_new,
    "/transfer/offer": ep_transfer_offer, "/transfer/my/offer/list": ep_offer_list,
    "/transfer/favorites": ep_transfer_favorites,
    "/transfer/my/boostfactor": lambda q, b: _json(NO_BOOST),
    "/players/trade/proposal": ep_trade_proposal, "/players/trade/contract": ep_trade_contract,
    "/players/trade2/proposal": lambda q, b: trade_proposal(b, trade2_props), "/players/trade2/contract": ep_trade_contract,
    "/players/trade2/info": ep_trade2_info, "/static/db/TRADE": lambda q, b: _json(TRADE2_TABLE),
    "/static/cache/TRADE_SPECIALPLAYERS": lambda q, b: _json(trade2_special()),
    "/account/trade2/usage": lambda q, b: _json({"result": True, "usedcount": 0, "maxcount": 0, "remainsec": 0}),
    "/trade3/contract": ep_trade_contract, "/trade3/proposal": ep_trade3_proposal,
    "/trade3/staticvalues": lambda q, b: _json(TRADE3_STATIC), "/trade3/info": ep_trade3_info,
    "/trade3/notification": lambda q, b: _json({"result": True}),
    "/static/db/PLAYERTRADE": lambda q, b: _json({"playergrade": {str(s): trade_grades(s) for s in range(2, 101)}}),
    "/static/db/EXPPLAYER": lambda q, b: _json(EXPPLAYER), "/static/db/EXPCOACH": lambda q, b: _json(EXPCOACH),
    "/static/db/PE2STATICVALUES": lambda q, b: _json(PE2STATICVALUES),
    "/static/db/LOCKERROOMITEM": lambda q, b: _json(lockerroom_items()),
    "/player/enhance2.5/restore": ep_enhance25_restore,
    "/events": ep_events, "/events/rewards/daily": ep_event_daily, "/events/rewards/dt": ep_event_dt,
    "/static/db/STATICVALUES/max_coachlevel": lambda q, b: _json(COACH_MAX_LEVEL),
    "/static/info/teamcolor": ep_teamcolor,
    "/shop/list": lambda q, b: _json(shop_list(_state())), "/shop/list/STSHOP": ep_stshop,
    "/shop/list/clear": lambda q, b: _json({"changed": SHOP_CHANGED}),
    "/coach/me/level/reward": ep_level_reward, "/static/db/REWARDS/coachlevelup": ep_level_reward_table,
    "/static/db/STAFF": lambda q, b: _json(staff_static()), "/staff/recruit": ep_staff_recruit_list,
    "/static/db/PLAYER_EXTRA_GROWTH": lambda q, b: _json(growth_db()),
    "/staff/recontract/preview": ep_staff_recontract_preview, "/staff/recontract": ep_staff_recontract,
    # the Shop's limited stock, polled each minute while it is open (ShopController.onRemainedChange
    # takes an array; {} raised "Kesalahan UI telah terjadi"): nothing is limited here
    "/shop/remained/limited": lambda q, b: _json([]), "/shop/remained/limited/STSHOP": lambda q, b: _json([]),
    "/specifictarget": ep_specifictarget, "/monthlypack": ep_monthlypack,
    "/shop/purchase": ep_shop_purchase, "/static/cache/item": ep_static_item,
    "/bag": lambda q, b: _json(bag_list(_state())), "/bag/unpackall": ep_bag_unpackall,
    "/items/itemtodepot": ep_item_to_depot, "/item/depot": ep_item_depot,
    "/players/trade/proposal/resend": lambda q, b: _json({"result": False, "reason": "NOT_SUPPORTED_REQUEST"}),
})


# --------------------------------------------------------------------------- #
# Skuad Pinjaman (user: "Pinjam Pemain"): the loan squad event of Tim's menu (LoanSquadScreen;
# LoanSquadController / LoanSquadProxy in data/ui/libs/Module.big, its rows OnLoan*ItemRenderer in
# components/ScrollingList.big). FO3 ID shipped the screen without the event: MenuScreen shows the
# button only while GET /rentalplayer/squad has `target`, and both of its requests got {}.
#   GET /static/db/RENTALPLAYER {formations {<id>: {formationname, position<i>, offset<i>x|y}},
#     config {scout {point: what a transfer costs}, search {grade: the candidates' top grade}}}
#   GET /rentalplayer/squad {target, startdate, enddate (yyyymmdd: periodStr cuts them with
#     substr), scoutpoint, squadvalue (the limit), completed, formationid, players [the 11 of a
#     confirmed squad in slot order, playerid = the card]}
#   GET /rentalplayer/squad/proposal/<formationid> {players [11, slot order]}: the squad a
#     formation opens with (and "Reset")
#   GET /rentalplayer/search/<FW|MF|DF|GK>/<grade> {players}: who may take the clicked slot
#   POST /rentalplayer/squad {formationid, players [{spid, grade}]} -> {result, formationId,
#     resources [{uri, body: the card}]}: the screen takes every resource for one of the 11 cards,
#     so /coach/me cannot ride along; the cards reach CoachProxy by a push (coach_cards_push)
#   PUT /rentalplayer/<card id> -> {result, scoutpoint, price}: "Transfer", the card stays
# Rows are the Market's ({spid, expandme, grade, price}). A rented card has contracttype "rental":
# the client draws its grade with the loan icon and keeps it out of the sale, upgrade and trade
# lists (TransferSaleTabPage, TeamManagementPlayerEnhancementTabPage); "normal" once transferred.
# The original's numbers are lost; these are the server's own. A season is the WIB month. The
# squad may be worth eleven cards rated RENTAL_BUDGET[0] at +RENTAL_BUDGET[1] (so it follows the
# Ekonomi tab's player prices), one card at most RENTAL_SHARE of that. A confirmed squad joins Tim
# inti until the month ends, then the cards leave (rental_expire; the game's own tooltip said
# "reset ke grade 0": LANG_FIXES words it as it is here). A live match of mine pays scout points
# (RENTAL_POINTS) and RENTAL_COST of them make a rented card mine for good, marked "loan": no
# sale, trade or use as upgrade material (card_bound), or a month's squad would be EP (its cards
# are worth far more than a club earns). While cards are rented the club keeps 18 of its own
# (rental_keeps), so the month's end never leaves it short of players.
# --------------------------------------------------------------------------- #
RENTAL_GRADE_MAX = 8  # config.search.grade: candidates come at +1..+8
RENTAL_COST = 100  # config.scout.point: scout points of one transfer
RENTAL_POINTS = (0, 1, 3)  # scout points of a live match of mine: loss, draw, win
RENTAL_BUDGET = (88, 8)  # the squad value limit: eleven cards of this rating at this grade
RENTAL_SHARE = 0.35  # of the limit: the dearest candidate
RENTAL_MIN_OVR = 83  # candidates' lowest rating
RENTAL_ROWS = 8  # candidates per rating (of a line, in a season)
RENTAL_LINE = {i: line for line, r in LINES.items() for i in r}  # Enums.PLAYERPOSITION -> GK|DF|MF|FW


def rental_season(t=None):
    """(sid, first day, last day) of the loan season, the WIB month; the days as yyyymmdd."""
    y, mo = time.gmtime((time.time() if t is None else t) + WIB)[:2]
    return y * 100 + mo, y * 10000 + mo * 100 + 1, y * 10000 + mo * 100 + calendar.monthrange(y, mo)[1]


def rental_price(ovr, grade):
    """card_price of any card with that rating."""
    return sig3(stat_price(ovr) * GRADE_PRICE[grade] * ECONOMY["players"])


def rental_limit():
    return nice_ceil(11 * rental_price(*RENTAL_BUDGET))  # never under the eleven cards it stands for


@functools.lru_cache(maxsize=None)
def rental_pool():
    """{line: {rating: [(spid, position)]}}: the Market's cards rated RENTAL_MIN_OVR or more, by
    the line and the rating of their first position."""
    with closing(_db()) as c:
        pos = dict(c.execute("SELECT spid, preferredposition1 FROM players WHERE spid >= 1000000"))
    spids = sorted(s for s in market_spids() if pos.get(s) in RENTAL_LINE)
    pool = {line: {} for line in LINES}
    for s, ovr in card_ovrs(spids).items():
        if ovr >= RENTAL_MIN_OVR:
            pool[RENTAL_LINE[pos[s]]].setdefault(ovr, []).append((s, pos[s]))
    return pool


def rental_formations():
    """{formationid: entry} of the client's common formations (formation_table)."""
    return {e["formationid"]: e for e in formation_table()["common"]}


def rental_row(spid, grade):
    return {"spid": int(spid), "expandme": "player", "grade": int(grade), "price": card_price(spid, grade)}


def rental_candidates(line, grade, sid=None):
    """A line's candidates at one grade: RENTAL_ROWS cards of every rating a slot can pay, drawn
    for the season (the same cards at every grade)."""
    sid = sid or rental_season()[0]
    cap, out = rental_limit() * RENTAL_SHARE, []
    for ovr, cards in sorted(rental_pool().get(line, {}).items(), reverse=True):
        if rental_price(ovr, grade) <= cap:
            picks = random.Random(f"{sid}/{line}/{ovr}").sample(cards, min(RENTAL_ROWS, len(cards)))
            out += [rental_row(s, grade) for s, _ in picks]
    return out


def rental_proposal(fid, sid=None):
    """Eleven cards for a formation at the budget's grade, drawn for the season: every slot gets
    a card of its position (else of its line) at the best rating a share of 1/11 of the limit
    pays, no player twice. [] for an unknown formation (or no player database)."""
    form = rental_formations().get(int(fid))
    if form is None:
        return []
    rng = random.Random(f"{sid or rental_season()[0]}/{fid}")
    grade, share, pool, taken, out = RENTAL_BUDGET[1], rental_limit() / 11, rental_pool(), set(), []
    for pos in form["positions"]:
        cards = pool[RENTAL_LINE.get(pos, "MF")]
        ovrs = [o for o in sorted(cards, reverse=True) if rental_price(o, grade) <= share] or sorted(cards)[:1]
        pick = None
        for exact, tiers in ((True, ovrs[:3]), (False, ovrs)):
            for o in tiers:
                free = [s for s, p in cards[o] if s % 1000000 not in taken and (p == pos or not exact)]
                if free:
                    pick = rng.choice(free)
                    break
            if pick:
                break
        if pick is None:
            return []
        taken.add(pick % 1000000)
        out.append(rental_row(pick, grade))
    return out


def rental_cards(team):
    return [p for p in team["players"] if p.get("contracttype") == "rental"]


def card_bound(p):
    """A rented card, or one transferred from a loan squad: it cannot be sold, traded or used up."""
    return p.get("contracttype") == "rental" or bool(p.get("loan"))


def rental_keeps(team, leaving=1):
    """May `leaving` cards of my own go? While cards are rented, 18 of the club's own stay."""
    rented = len(rental_cards(team))
    return not rented or len(team["players"]) - rented - leaving >= 18


def rental_expire(st, sid=None):
    """A new season: every manager's rented cards not transferred leave his club, his squad and
    his scout points start over. True when anything changed."""
    sid = sid or rental_season()[0]
    changed = False
    for c in st["coaches"]:
        if c.get("rental") and c["rental"].get("sid") != sid:
            del c["rental"]
            changed = True
        team = st["teams"].get(str(c["slot"])) or {"players": []}
        for p in [p for p in rental_cards(team) if p.get("rental") != sid]:
            remove_player(team, p)
            changed = True
    return changed


def rental_match(st, outcome):
    """Scout points of a finished live match of mine (outcome -1 | 0 | 1) while a squad is rented."""
    r = my_coach(st).get("rental")
    if r and r.get("sid") == rental_season()[0] and r.get("players"):
        r["points"] = r.get("points", 0) + RENTAL_POINTS[outcome + 1]


def rental_info(st):
    """GET /rentalplayer/squad's body for the playing manager."""
    sid, first, last = rental_season()
    coach = my_coach(st)
    r = coach.get("rental") or {}
    # target: the menu button (LoanSquadProxy.isEventValid); none without the client's formations
    info = {"target": bool(rental_formations()), "startdate": first, "enddate": last, "scoutpoint": r.get("points", 0),
            "squadvalue": rental_limit(), "completed": bool(r.get("players"))}
    if info["completed"]:
        cards = {iid(p): p for p in st["teams"][str(coach["slot"])]["players"]}
        # a transferred card released since stays in the list as it was (the 11 are slots)
        info.update(formationid=r["formationid"], players=[
            {**rental_row(p["spid"], grade_of(p)), "id": e["id"], "playerid": e["id"], "contracttype": p.get("contracttype", "normal")}
            for e in r["players"] for p in [cards.get(e["id"]) or {**e, "contracttype": "normal"}]])
    return info


def coach_cards_push(st, slot, ids=(), gone=()):
    """Tell the running game which cards joined (ids) or left (gone) my club when a reply cannot
    carry /coach/me. Whole, a big club is over a push's 64 KB, and a push without a body
    ("[[invalidating]]") only makes the game GET it: that reply goes to the caller and never
    reaches CoachProxy (user: the rented cards were not in Skuad). CoachProxy's CachedResource
    takes a part instead: a push to "/coach/me?path=team.players.$" with {<_id>: card | None}
    replaces, appends or drops by _id (CachedResource.setPartialData), and every reader of a path
    under team.players sees it changed (NetEvent.getDataEx cuts the event's path at the "$")."""
    cards = {p["id"]: p for p in coach_me(st, slot)["team"]["players"] if p["id"] in set(ids)}
    return "/coach/me?path=team.players.$", {**cards, **{i: None for i in gone}}


def ep_rental_static(query, body):
    forms = {str(i): {"formationname": e["formationname"],
                      **{f"position{k}": p for k, p in enumerate(e["positions"])},
                      **{f"offset{k}{a}": o[a] for k, o in enumerate(e["offsets"]) for a in "xy"}}
             for i, e in rental_formations().items()}
    return _json({"formations": forms, "config": {"scout": {"point": RENTAL_COST}, "search": {"grade": RENTAL_GRADE_MAX}}})


def ep_rental_squad(query, body):
    """GET /rentalplayer/squad (the menu at login, the screen when it opens) and POST: confirm."""
    try:
        req = json.loads(body or b"{}")
    except ValueError:
        req = {}
    st = _state()
    if not st["coaches"] or str(_default_slot(st)) not in st["teams"]:
        return _json({})  # no manager yet: no button
    slot = _default_slot(st)
    rented = {iid(p) for p in rental_cards(st["teams"][str(slot)])}
    expired = rental_expire(st)
    if isinstance(req, dict) and "formationid" in req:
        return rental_confirm(st, req)
    if expired:  # the month turned while the game ran: its cards leave the game's lists too
        _save(st)
        gone = rented - {iid(p) for p in rental_cards(st["teams"][str(slot)])}
        if gone:
            messenger_push(*coach_cards_push(st, slot, gone=gone))
            messenger_push("/coach/me?path=team.squad", coach_me(st, slot)["team"]["squad"])
    return _json(rental_info(st))


def rental_confirm(st, req):
    """Rent the squad the screen shows: eleven Market cards of different players at +1..
    +RENTAL_GRADE_MAX within the limit, once a season. They join Tim inti as rented cards."""
    sid = rental_season()[0]
    coach = my_coach(st); team = st["teams"][str(coach["slot"])]
    rows = req.get("players") if isinstance(req.get("players"), list) else []
    try:
        fid = int(req.get("formationid"))
        picks = [(int(p["spid"]), int(p["grade"])) for p in rows]
    except (TypeError, ValueError, KeyError):
        return _json({"result": False, "reason": "INVALID_PARAM"})
    if (coach.get("rental") or {}).get("players"):
        return _json({"result": False, "reason": "RENTAL_SQUAD_POPUP_TEXT_05"})  # one squad a season
    if (fid not in rental_formations() or len(picks) != 11 or len({s % 1000000 for s, _ in picks}) != 11
            or any(not on_market(s) or not 1 <= g <= RENTAL_GRADE_MAX for s, g in picks)
            or sum(card_price(s, g) for s, g in picks) > rental_limit()):
        return _json({"result": False, "reason": "RENTAL_SQUAD_POPUP_TITLE_02"})
    if len(team["players"]) + 11 > MAX_PLAYERS:
        return _json({"result": False, "reason": "Exceed plyer limit"})
    cards = []
    for s, g in picks:
        p = add_player(team, s, g)
        p.pop("team2", None)  # Tim inti: Formasi lists them at once
        p.update(contracttype="rental", rental=sid)
        cards.append(p)
    coach["rental"] = {"sid": sid, "points": (coach.get("rental") or {}).get("points", 0), "formationid": fid,
                       "players": [{"id": iid(p), "spid": p["spid"], "grade": p["grade"]} for p in cards]}
    _save(st)
    uri, mine = coach_cards_push(st, coach["slot"], [iid(p) for p in cards])
    threading.Timer(0.5, messenger_push, (uri, mine)).start()  # after this reply is read
    return _json({"result": True, "formationId": fid,
                  "resources": [{"uri": f"/rentalplayer/{iid(p)}", "body": mine[iid(p)]} for p in cards]})


def ep_rental_proposal(fid, query, body):
    return _json({"players": rental_proposal(fid)})


def ep_rental_search(line, grade, query, body):
    g = int(grade)
    return _json({"players": rental_candidates(line.upper(), g) if 1 <= g <= RENTAL_GRADE_MAX else []})


def ep_rental_transfer(pid, query, body):
    """PUT /rentalplayer/<card id>: RENTAL_COST scout points make a rented card mine."""
    try:
        method = (json.loads(body or b"{}").get("_method") or REQUEST["method"]).upper()
    except (ValueError, AttributeError):
        method = REQUEST["method"]
    if method != "PUT":  # what the path got before
        return (ep_empty if method == "GET" else ep_telemetry)(query, body)
    st = _state(); slot = _default_slot(st); team = st["teams"][str(slot)]
    r = my_coach(st).get("rental") or {}
    p = next((x for x in rental_cards(team) if iid(x) == pid), None)
    if p is None or r.get("sid") != rental_season()[0] or p.get("rental") != r["sid"] or r.get("points", 0) < RENTAL_COST:
        return _json({"result": False, "reason": "INVALID_PARAM"})
    r["points"] -= RENTAL_COST
    p.pop("rental")
    p.update(contracttype="normal", loan=True)
    _save(st)
    return _json({"result": True, "scoutpoint": r["points"], "price": card_price(p["spid"], grade_of(p)),
                  "resources": coach_me_resources(st, slot)})


ENDPOINTS.update({"/static/db/RENTALPLAYER": ep_rental_static, "/rentalplayer/squad": ep_rental_squad})
ROUTES += [(re.compile(r"/rentalplayer/squad/proposal/(\d+)"), ep_rental_proposal),
           (re.compile(r"/rentalplayer/search/(\w+)/(\d+)"), ep_rental_search),
           (re.compile(r"/rentalplayer/(\w+)"), ep_rental_transfer)]


# --------------------------------------------------------------------------- #
# Arena and Survival (user: "lanjutkan fitur berikutnya", then "Ya, commit & Premier"): the client's
# Boxing Day mode (BoxingdayController / BoxingdayProxy in data/ui/libs/Module.big and the
# Boxingday*Screen files). FO3 ID shipped the screens; GET /boxingday/info got {} and
# features.boxingday was not sent, so the lobby never showed the buttons. Of its three types the
# server runs two, which need no other player: "arena" (a run with a drawn club) and "premier"
# (Survival: a win streak with my own squad, in the classes Bronze, Silver and Gold). The third,
# "boxingday", is a ranked tournament.
#   features.boxingday {} (GET /account): MenuScreen.initBoxingday's switch.
#   GET /boxingday/info {rewardedep, rewardlimit, schedules {<boxingid, 1 or more>: {type, state,
#     classlevel, fee, feeitem, pvp, pve, teamselect, schedule {startdate, enddate "YYYYMMDDhhmm",
#     starttime, endtime "hhmm" (both "0000": on at any hour), week [7, Sunday first]}}}}:
#     BoxingdayProxy's cached resource. Its listeners take ON_CHANGE only, which a GET's reply never
#     fires (as with /coach/me, see coach_cards_push), so every GET is answered and then pushed
#     (boxing_feed). The lobby shows one button a type. A class is a schedule of its own (the
#     class screen lists a type's schedules by classlevel). state "playing" = my run is on (the
#     button resumes it), "closed" | "out" = it ended and the reward waits (status Reward: the
#     client sends PUT /boxingday/reward).
#   GET /boxingday/summary {summaries {<id>: {dailyreenter, joincount, maxrewards {money}, type}}}:
#     the class screen (it opens for a schedule with a fee); entrances left = dailyreenter -
#     joincount.
#   POST /boxingday/room {boxingid, type "pvp_boxingday", feetype} -> {result, resources [/room/<id>],
#     boxingid, starting, suggestiveteams [{teamid, grade}], teamid}: the fee is taken here (no other
#     request carries it). For an arena, teamid 0 opens BoxingdayArenaTeamSelectionScreen on
#     suggestiveteams (a carousel of five; grade = stars); anything else the waiting room.
#   PUT /boxingday/room/<roomid>/team {teamid, boxingid} -> {result}: my club for an Arena run (the
#     client sends it only with teamselect "club" or "national").
#   GET /boxingday/<id>/info/pvp {record {win, lose, draw, matches [row]}, accumulate, teamgrade,
#     rewards {win, streak, breakbonus, gradebonus: {money}}, maxrewards {money}, rewardlimit,
#     rewardedep}: the waiting room (BoxingdayMainScreenPremium; the totals are Survival's). row =
#     {rewards {wincount, matchcount, win {money, items}, gradebonus {money, items}}} and, once
#     played, {_id, oppteamid, oppteamgrade, goals, goalsconceded, shootout, shootoutconceded,
#     breakgrade}; a row without oppteamid is to play.
#   GET /boxingday/<id>/alarm {type "pvp", name, win}: its ticker, asked every 10 s.
#   POST /room/<id>/matchmaking ("Game mulai" / "Win streak challenge"): the Rank path
#     (ladder_match, kind "boxing"), match type "Boxing_PvP".
#   PUT /boxingday/<id>/close ("Menyerah", after PUT /room/<id>/leave).
#   PUT /boxingday/reward {boxingid} -> {result, oldstate ("closed": "the matches are over", else
#     "eliminated"), teamid, pvp {rewards {win, streak, breakbonus, gradebonus: lists}}, matches [rows,
#     first match first], accumulate, rewards {...: {money}}}: BoxingdayRewardPremiumScreen; the EP
#     is paid here.
# The original's numbers are lost; these are the server's own. Every schedule is on at any hour,
# BOXING_DAILY runs of each a WIB day; EP amounts follow the Ekonomi tab's player prices. The runs
# are kept with the manager (coach["arena"]).
# Arena: a run costs ARENA_FEE EP and draws five clubs, one of each band of stars (by the best
# eleven, gen_teams.team_grade). The club picked plays up to ARENA_MATCHES matches at its own squad,
# as in Exhibition, against clubs that get stronger (arena_opponent) and harder (ARENA_LEVELS), and
# is out after ARENA_OUT losses. A won match is worth ARENA_WIN_EP times the club's factor (a weaker
# club pays more, as the screen's own line says), plus ARENA_BREAK of it per star the beaten club
# stood above mine ("Break rank"). Giving up forfeits it all, as the client's dialog says.
# Survival: a class costs PREMIER_FEE EP. My own squad meets managers whose Rank rating rises with
# the class and the streak (premier_opponent); a level score goes to extra time and penalties.
# Win n adds PREMIER_WIN_EP (Bronze; the other classes by their fee) to what the run has collected.
# A lost match ends the run with nothing; "Menyerah" ends it with what is collected (the dialog's
# words); PREMIER_WINS wins in a row end it with everything.
# --------------------------------------------------------------------------- #
ARENA_ID = 1  # the Arena schedule's boxingid
ARENA_FEE = 100_000  # EP an Arena run costs
BOXING_DAILY = 3  # runs of one schedule a WIB day
ARENA_BANDS = ((4.0, 5.0), (3.0, 3.5), (2.0, 2.5), (1.0, 1.5), (0.5, 0.5))  # stars of the clubs drawn, one of each
ARENA_OUT = 2  # the losses that end an Arena run
ARENA_WIN_EP = (30_000, 50_000, 70_000, 100_000, 150_000, 200_000, 300_000)  # winning match n; its length = a run's matches
ARENA_LEVELS = (12, 14, 16, 18, 20, 22, 24)  # gamesettings.difficulty of match n (Liga's 10..24)
ARENA_MATCHES = len(ARENA_WIN_EP)
ARENA_BREAK = 0.25  # of a win's EP per star the beaten club stood above mine
PREMIER_IDS = (2, 3, 4)  # Survival's schedules: Bronze, Silver, Gold (classlevel 1..3)
PREMIER_FEE = (50_000, 150_000, 400_000)  # EP a run of each class costs
PREMIER_WIN_EP = (30_000, 40_000, 60_000, 90_000, 140_000)  # Bronze's win n; its length = the streak that ends a run
PREMIER_WINS = len(PREMIER_WIN_EP)
BOXING = {ARENA_ID: {"type": "arena", "classlevel": 1, "fee": ARENA_FEE, "teamselect": "club"},
          **{bid: {"type": "premier", "classlevel": lv, "fee": fee, "teamselect": "user"}
             for lv, (bid, fee) in enumerate(zip(PREMIER_IDS, PREMIER_FEE), 1)}}


def arena_ep(n):
    return nice_price(n * ECONOMY["players"])


def arena_factor(grade):
    """A club's share of ARENA_WIN_EP: five stars 0.6 .. half a star 1.5."""
    return round(1.6 - 0.2 * grade, 2)


def premier_ep(bid, n):
    """EP of win n in a Survival class: Bronze's, times the class's fee over Bronze's."""
    return arena_ep(PREMIER_WIN_EP[n - 1] * BOXING[bid]["fee"] / PREMIER_FEE[0])


@functools.lru_cache(maxsize=1)
def arena_clubs():
    """{teamid: stars} of the clubs a run may draw or meet: the clubs with a kit, no national team."""
    out = {}
    for _, leagues in club_index():
        for lid, teams in leagues:
            if lid not in (gen_teams.NATIONAL_LEAGUE, 2111):
                out.update({t: gen_teams.team_grade(_CLUB_POWER[t]) for t in teams if t in _CLUB_POWER})
    return out


def arena_draw(rng):
    """An Arena run's clubs [{teamid, grade}]: one of each ARENA_BANDS (a band no club is in: the
    nearest stars)."""
    clubs, out = arena_clubs(), []
    for lo, hi in ARENA_BANDS:
        free = sorted(t for t in clubs if t not in {x["teamid"] for x in out})
        pool = [t for t in free if lo <= clubs[t] <= hi] or sorted(free, key=lambda t: (abs(clubs[t] - lo), t))[:5]
        if pool:
            t = rng.choice(pool)
            out.append({"teamid": t, "grade": clubs[t]})
    return out


def arena_data(st):
    """My record of the mode {day, joins {<boxingid>: n}, runs {<boxingid>: run}, wins, draws,
    losses, best}; the day's entrances start over at 00:00 WIB. (A record from before Survival
    held the one Arena run and its count.)"""
    a = my_coach(st).setdefault("arena", {})
    if "run" in a:
        run = a.pop("run")
        if run:
            a.setdefault("runs", {})[str(ARENA_ID)] = {"bid": ARENA_ID, **run}
    if not isinstance(a.get("joins"), dict):
        a["joins"] = {str(ARENA_ID): a["joins"]} if a.get("joins") else {}
    if a.get("day") != today_wib():
        a.update(day=today_wib(), joins={})
    a.setdefault("runs", {})
    return a


def boxing_run(st, bid):
    """My run of schedule bid, or None."""
    return arena_data(st)["runs"].get(str(bid))


def boxing_room_run(st, room):
    """The run a Boxing Day room belongs to (a room from before the classes: the Arena's)."""
    return boxing_run(st, room.get("boxingid", ARENA_ID))


def arena_opponent(run, n):
    """(teamid, stars, virtual manager) of an Arena run's match n: a club one star under mine at
    first and half a star stronger each match, never mine or one already met; his name is a
    manager's."""
    clubs, rng = arena_clubs(), random.Random(f"{run['id']}/{n}")
    want = max(0.5, min(5.0, run["grade"] + (n - 3) * 0.5))
    met = {run["teamid"], *(m["opp"] for m in run["matches"])}
    pool = sorted((t for t in clubs if t not in met), key=lambda t: (abs(clubs[t] - want), t))
    t = rng.choice([x for x in pool if abs(clubs[x] - want) == abs(clubs[pool[0]] - want)])
    return t, clubs[t], rng.choice(virtual_managers())


def premier_opponent(run, n):
    """The virtual manager of a Survival run's match n: the higher the class and the longer the
    streak, the higher his Rank rating (from the crowd's lower fifth up to its top)."""
    vms = sorted(virtual_managers(), key=lambda m: (m["elo"][0], m["_id"]))
    q = min(0.97, 0.2 + 0.15 * (BOXING[run["bid"]]["classlevel"] - 1) + 0.1 * (n - 1))
    return vms[max(0, min(len(vms) - 1, int(q * len(vms)) + random.Random(f"{run['id']}/{n}").randrange(-3, 4)))]


def boxing_level(run):
    """gamesettings.difficulty of the run's next match (Liga's 10..24)."""
    n = len(run["matches"])
    if BOXING[run["bid"]]["type"] == "arena":
        return ARENA_LEVELS[n]
    return min(24, 12 + 2 * (BOXING[run["bid"]]["classlevel"] + n))


def boxing_won(run):
    """(EP of the run's wins, EP of its bonuses) it pays: nothing after an Arena run given up or a
    Survival run lost."""
    if run.get("forfeit") or BOXING[run["bid"]]["type"] == "premier" and run["state"] == "out":
        return 0, 0
    return sum(m["ep"] for m in run["matches"]), sum(m["bonus"] for m in run["matches"])


def boxing_rows(run):
    """The run as the waiting room's list: a row per match, the played ones filled in. A match not
    won shows no EP, nor does a run that pays nothing."""
    arena, rows = BOXING[run["bid"]]["type"] == "arena", []
    void = boxing_won(run) == (0, 0) and run["state"] != "playing"
    for n in range(1, (ARENA_MATCHES if arena else PREMIER_WINS) + 1):
        m = run["matches"][n - 1] if n <= len(run["matches"]) else None
        ep = m["ep"] if m else arena_ep(ARENA_WIN_EP[n - 1] * arena_factor(run["grade"])) if arena else premier_ep(run["bid"], n)
        row = {"rewards": {"wincount": n, "matchcount": n, "win": {"money": 0 if void else ep, "items": []}}}
        if m:
            row.update(_id=f"{run['id']}{n}", oppteamid=m["opp"], oppteamgrade=m["grade"], goals=m["gf"], goalsconceded=m["ga"],
                       shootout=m["sf"], shootoutconceded=m["sa"], breakgrade=int(m["bonus"] > 0 and not void))
            if row["breakgrade"]:
                row["rewards"]["gradebonus"] = {"money": m["bonus"], "items": []}
        rows.append(row)
    return rows


def boxing_record(st, p, mine, theirs, sh, sa):
    """A finished match of a run (ladder_result): its next row. An Arena run is over with its last
    match (state closed) or its ARENA_OUT-th loss (out); a Survival run with its PREMIER_WINS-th
    win (closed) or a match not won (out). The reward waits for PUT /boxingday/reward."""
    a = arena_data(st)
    run = a["runs"].get(str(p.get("boxingid", ARENA_ID)))
    if not run or run["state"] != "playing":
        return
    arena, n = BOXING[run["bid"]]["type"] == "arena", len(run["matches"]) + 1
    if n > (ARENA_MATCHES if arena else PREMIER_WINS):
        return
    res = 1 if (mine, sh) > (theirs, sa) else -1 if (mine, sh) < (theirs, sa) else 0
    ep = 0 if res <= 0 else arena_ep(ARENA_WIN_EP[n - 1] * arena_factor(run["grade"])) if arena else premier_ep(run["bid"], n)
    bonus = nice_price(ep * ARENA_BREAK * max(0, p.get("grade", 0) - run["grade"])) if arena else 0
    run["matches"].append({"opp": p["teamid"], "grade": p.get("grade", 0), "gf": mine, "ga": theirs, "sf": sh, "sa": sa, "res": res,
                           "ep": ep, "bonus": bonus})
    key = ("losses", "draws", "wins")[res + 1]
    a[key] = a.get(key, 0) + 1
    if arena:
        if sum(m["res"] < 0 for m in run["matches"]) >= ARENA_OUT:
            run["state"] = "out"
        elif n >= ARENA_MATCHES:
            run["state"] = "closed"
    elif res <= 0:
        run["state"] = "out"
    elif n >= PREMIER_WINS:
        run["state"] = "closed"


def arena_statistics(coach):
    """/coach/me statistics.boxingday (Info Manager reads pvp and pve without a guard)."""
    a = coach.get("arena") or {}
    row = lambda on: {"wins": a.get("wins", 0) * on, "draws": a.get("draws", 0) * on, "losses": a.get("losses", 0) * on,
                      "maxstreak": a.get("best", 0) * on, "bestrank": 0}
    return {"pvp": row(1), "pve": row(0)}


def boxing_info(st):
    """GET /boxingday/info's body: every schedule with my run's state (none without a manager or the
    clubs' ratings)."""
    if not st["coaches"] or not arena_clubs():
        return {"rewardedep": 0, "rewardlimit": 0, "schedules": {}}
    runs = arena_data(st)["runs"]
    return {"rewardedep": 0, "rewardlimit": 0, "schedules": {str(bid): {
        "type": cfg["type"], "state": (runs.get(str(bid)) or {}).get("state", "none"), "classlevel": cfg["classlevel"],
        "fee": arena_ep(cfg["fee"]), "feeitem": 0, "pvp": True, "pve": False, "teamselect": cfg["teamselect"],
        "schedule": {"startdate": "202001010000", "enddate": "209912312359", "starttime": "0000", "endtime": "0000",
                     "week": [True] * 7}} for bid, cfg in BOXING.items()}}


def boxing_feed(st, delay=0.5):
    """Push /boxingday/info a moment later (after the reply at hand is read): the feed that the
    lobby buttons and the status machine wait for."""
    threading.Timer(delay, messenger_push, ("/boxingday/info", boxing_info(st))).start()


def ep_boxingday_info(query, body):
    st = _state()
    boxing_feed(st)
    return _json(boxing_info(st))


def boxing_best(bid):
    """The most EP a run of schedule bid can win (the class screen's "Best reward")."""
    if BOXING[bid]["type"] == "arena":
        return sum(arena_ep(x * arena_factor(ARENA_BANDS[-1][0])) for x in ARENA_WIN_EP)
    return sum(premier_ep(bid, n) for n in range(1, PREMIER_WINS + 1))


def ep_boxingday_summary(query, body):
    st = _state()
    if not st["coaches"]:
        return _json({"summaries": {}})
    joins = arena_data(st)["joins"]
    return _json({"summaries": {str(bid): {"dailyreenter": BOXING_DAILY, "joincount": joins.get(str(bid), 0),
                                           "maxrewards": {"money": boxing_best(bid)}, "type": cfg["type"]}
                                for bid, cfg in BOXING.items()}})


def arena_room_team(room, run):
    """An Arena run's club on my side of its room (the waiting room's crest reads option.authTeamId)."""
    if run.get("teamid"):
        room["side"]["left"]["authTeamId"] = run["teamid"]
        room["option"] = {**(room.get("option") or {}), "authTeamId": run["teamid"]}


def ep_boxingday_room(query, body):
    """POST /boxingday/room: into my run's room. A new run takes the fee (and an Arena draws its
    clubs); one still on is entered again as it stands."""
    req = json.loads(body or b"{}")
    bid = int(req["boxingid"]) if str(req.get("boxingid")).isdigit() else 0
    st = _state()
    if not st["coaches"] or bid not in BOXING or not arena_clubs():
        return _json({"result": False, "reason": "invalid boxingid"})
    a, cfg = arena_data(st), BOXING[bid]
    fee, run = arena_ep(cfg["fee"]), a["runs"].get(str(bid))
    if run and run["state"] != "playing":
        return _json({"result": False, "reason": "invalid stage"})  # its reward first
    if not run and any(r["state"] == "playing" and BOXING[r["bid"]]["type"] == cfg["type"] for r in a["runs"].values()):
        return _json({"result": False, "reason": "invalid stage"})  # another class's run is on (the client resumes that one)
    if not run and a["joins"].get(str(bid), 0) >= BOXING_DAILY:
        return _json({"result": False, "reason": "exceeds joincount"})  # the client has its own text for this one
    if not run and my_coach(st).get("ep", START_EP) < fee:
        return _json({"result": False, "reason": "NOT_ENOUGH_EP"})
    ep_room(query, json.dumps({"slotsize": 1, "type": "pvp_boxingday"}).encode())
    st = _state()
    a, room = arena_data(st), st["room"]
    room["boxingid"] = bid
    starting = str(bid) not in a["runs"]
    if starting:
        add_ep(st, -fee)
        a["joins"][str(bid)] = a["joins"].get(str(bid), 0) + 1
        rid = os.urandom(4).hex()
        a["runs"][str(bid)] = {"id": rid, "bid": bid, "state": "playing", "fee": fee, "matches": [], "teamid": 0, "grade": 0,
                               **({"teams": arena_draw(random.Random(rid))} if cfg["type"] == "arena" else {})}
    run = a["runs"][str(bid)]
    arena_room_team(room, run)
    _save(st)
    boxing_feed(st)
    return _json({"result": True, "boxingid": bid, "starting": starting,
                  **({"suggestiveteams": run["teams"], "teamid": run["teamid"]} if cfg["type"] == "arena" else {}),
                  "resources": [{"uri": f"/room/{room['roomid']}", "body": room}] + coach_me_resources(st, _default_slot(st))})


def _boxing_team(st, room, req):
    """PUT /boxingday/room/<id>/team {teamid, boxingid}: one of an Arena run's drawn clubs, for the
    whole run."""
    run = boxing_room_run(st, room) or {}
    teamid = int(req.get("teamid") or 0)
    pick = next((t for t in run.get("teams", []) if t["teamid"] == teamid), None)
    if run.get("state") != "playing" or pick is None or run["teamid"] not in (0, teamid):
        return _json({"result": False, "reason": "invalid team"})
    run.update(teamid=teamid, grade=pick["grade"])
    arena_room_team(room, run)


def ep_boxingday_room_info(bid, mode, query, body):
    """GET /boxingday/<id>/info/pvp: the waiting room. A run that is over is fed again, so the
    client's status turns Reward now that the screen is there to ask for it."""
    st = _state()
    run = boxing_run(st, bid) if st["coaches"] and int(bid) in BOXING else None
    if not run:
        return _json({"record": {"win": 0, "lose": 0, "draw": 0, "matches": []}, "accumulate": True})
    if run["state"] != "playing":
        boxing_feed(st)
    res = [m["res"] for m in run["matches"]]
    out = {"record": {"win": res.count(1), "lose": res.count(-1), "draw": res.count(0), "matches": boxing_rows(run)}, "accumulate": True}
    if BOXING[run["bid"]]["type"] == "arena":
        return _json({**out, "teamgrade": run["grade"]})
    money = lambda n: {"money": n}  # Survival: what the run has collected, and what the whole streak is worth
    return _json({**out, "rewards": {"win": money(boxing_won(run)[0]), "streak": money(0), "breakbonus": money(0), "gradebonus": money(0)},
                  "maxrewards": money(boxing_best(run["bid"])), "rewardlimit": 0, "rewardedep": 0})


def ep_boxingday_alarm(bid, query, body):
    """GET /boxingday/<id>/alarm: the waiting room's ticker, now and then a manager's wins."""
    r = random.Random(int(time.time()) // 30)
    if r.random() < 0.5:
        return _json({})
    return _json({"type": "pvp", "name": r.choice(virtual_managers())["name"], "win": r.randint(2, ARENA_MATCHES)})


def ep_boxingday_close(bid, query, body):
    """PUT /boxingday/<id>/close: giving up. An Arena run ends without reward; a Survival run ends
    with what it has collected."""
    st = _state()
    run = boxing_run(st, bid) if st["coaches"] and int(bid) in BOXING else None
    if not run or run["state"] != "playing":
        return _json({"result": False, "reason": "invalid boxingid"})
    if BOXING[run["bid"]]["type"] == "arena":
        run.update(state="out", forfeit=True)
    else:
        run["state"] = "closed"
    _save(st)
    boxing_feed(st)
    return _json({"result": True})


def ep_boxingday_reward(query, body):
    """PUT /boxingday/reward {boxingid}: an ended run pays its EP and is gone; the next can start."""
    req = json.loads(body or b"{}")
    st = _state()
    a = arena_data(st) if st["coaches"] else {"runs": {}}
    run = a["runs"].get(str(req.get("boxingid")))
    if not run or run["state"] == "playing":
        return _json({"result": False, "reason": "invalid boxingid"})
    win, bonus = boxing_won(run)
    add_ep(st, win + bonus)
    a["best"] = max(a.get("best", 0), sum(m["res"] > 0 for m in run["matches"]))
    rows = boxing_rows(run)
    del a["runs"][str(run["bid"])]
    _save(st)
    boxing_feed(st)
    ep, money = lambda n: [{"itemid": EP_ITEM, "count": n}] if n else [], lambda n: {"money": n}
    return _json({"result": True, "oldstate": run["state"], "teamid": run.get("teamid", 0), "matches": rows, "accumulate": True,
                  "pvp": {"rewards": {"win": ep(win), "streak": [], "breakbonus": [], "gradebonus": ep(bonus)}},
                  "rewards": {"win": money(win), "streak": money(0), "breakbonus": money(0), "gradebonus": money(bonus)},
                  "rewardlimit": 0, "rewardedep": 0, "resources": coach_me_resources(st, _default_slot(st))})


ENDPOINTS.update({"/boxingday/info": ep_boxingday_info, "/boxingday/summary": ep_boxingday_summary,
                  "/boxingday/room": ep_boxingday_room, "/boxingday/reward": ep_boxingday_reward})
ROUTES += [(re.compile(r"/boxingday/room/\d+/team"), room_change(_boxing_team)),
           (re.compile(r"/boxingday/(\d+)/info/(pvp|pve)"), ep_boxingday_room_info),
           (re.compile(r"/boxingday/(\d+)/alarm"), ep_boxingday_alarm),
           (re.compile(r"/boxingday/(\d+)/close"), ep_boxingday_close)]


RESPONSES = os.path.join(HERE, "responses")


def from_file(path):
    """responses/<path, '/' -> '_'>.json overrides the handler; re-read every request so
    response shapes can be iterated against the live client without a restart."""
    f = os.path.join(RESPONSES, path.strip("/").replace("/", "_") + ".json")
    if path.startswith("/static/info/authentic/team/") and gen_teams.CURRENT_SEASON != gen_teams.LEGACY_SEASON:
        return None  # gen_teams.py's files hold 2017 squads: ep_recommendation / roster build them
    if os.path.isfile(f):
        with open(f, "rb") as fh:
            data = fh.read()
        edit = {"/static/roster": roster_seasons, "/static/db/STATICVALUES": static_values_out}.get(path)
        return ("application/json", edit(data) if edit else data)


def static_values_out(raw):
    """/static/db/STATICVALUES with max_playerlevel: the Player Growth page lists the cards at that
    level (int(undefined) = 0 listed none) and its cost formula uses the EXPPLAYER table's top.

    condition_item_setting / limit.condition_item_limit drive SquadPlayerConditionFixPopup:

      * the popup walks the setting VALUES as bare itemids (`itemid = setting[key]`), so this
        must be a flat list of ints -- an object there makes the client use an Object as an
        itemid and throws a UI error on the squad screen;
      * the per-match cap is read as `staticValues.limit.condition_item_limit` (see
        createConditionItem in the decompiled popup), NOT as `condition_item_limit.limit`.
        Writing the latter leaves _conditionFixLimit = int(undefined) = 0, so
        `MatchProxy.instance.conditionFixCount >= _conditionFixLimit` is true for a fresh
        match (0 >= 0) and every potion button is disabled with
        CONDITIONITEM_NOTUSED_TOOLTIP1 ("already used the max number this match").

    Keep the existing `limit` keys (preset_squad_count, pvecup_igr) intact."""
    d = json.loads(raw)
    d["max_playerlevel"] = PLAYER_MAX_LEVEL
    d["condition_item_setting"] = list(CONDITION_ITEMS)
    d.setdefault("limit", {})["condition_item_limit"] = CONDITION_FIX_LIMIT
    return json.dumps(d).encode()


def static_initialize_resources():
    """GET /static/initialize resources preloaded into StaticData._data (synchronous fetch).

    StaticData.getData calls back synchronously when _data[uri] is already present, otherwise
    it does a network GET. SquadPlayerConditionFixPopup.createConditionItem() runs
    `StaticData.fetch("STATICVALUES")` and `expandItemsStaticData(_conditionItemList)` in
    Async.parallel; the latter needs the former's result to fill _conditionItemList first.
    With an async STATICVALUES fetch the item list is still empty, expandItemsStaticData()
    no-ops, and every item's `staticdata` stays undefined -> `item.staticdata.type` in
    checkUsable/resetConditionFixButton throws on the first panel open ("Kesalahan UI telah
    terjadi"). Preloading makes the fetch synchronous, exactly like the KOTH balancing table.

    MATCH_RULES is preloaded for a second, independent reason: SquadUtil.needToReject()
    (reached from checkUsable via isRejectedPlayer) does `cards = param1.cards` then
    `cards[...]` in the fetch callback with no null guard. The old stub had no such table,
    so once the TOOLTIP1 short-circuit was fixed, opening the panel raised #1010
    ("A term is undefined and has no properties") and the client showed a UI error.
    """
    resources = [{"uri": "/static/db/ESPORTS2_BALANCING_DEFAULT", "body": {"divisions": ladder_divisions()}}]
    for uri in ("/static/db/STATICVALUES", "/static/db/MATCH_RULES"):
        hit = from_file(uri)
        if hit:
            resources.append({"uri": uri, "body": json.loads(hit[1].decode("utf-8"))})
    return resources


def ep_static_initialize(query, body):
    return _json({"resources": static_initialize_resources()})


@functools.lru_cache(maxsize=None)
def card_seasons():
    """The seasons of FO3's own cards in fifadb (not season 0, not the added ones)."""
    with closing(_db()) as c:
        return sorted(s for (s,) in c.execute("SELECT DISTINCT spid / 1000000 FROM players WHERE spid >= 1000000")
                      if s not in ADDED_SEASONS)


def roster_seasons(raw):
    """/static/roster with the seasons of the client's Market search (TransferUtil): the classic
    world leaves the added ones out, the modern one adds the admin page's own seasons. FO3's own
    seasons the list lacks (26: Kahn, Cafu, Rivaldo...; 32, 38, 41, 57) are added, by their
    TRANSFERMARKET_SEASON_<n> name where the language pack has one, else the number."""
    d = json.loads(raw)
    frame = {k: v for k, v in d["seasons"][0].items() if k in ("open", "close")}
    listed = {v for s in d["seasons"] for v in s["value"]}
    src = asset_path(LANG_PACK)
    names = client_json(src, LANG_ENTRY) if src else {}
    # TODO：暂时不考虑把数据库所有赛季都列出转会市场筛选框
    # d["seasons"] += [{"season": f"$TRANSFERMARKET_SEASON_{s}" if f"TRANSFERMARKET_SEASON_{s}" in names else str(s),
    #                   "value": [s], **frame} for s in card_seasons() if s not in listed]
    if gen_teams.WORLD == "classic":
        d["seasons"] = [s for s in d["seasons"] if not set(s["value"]) & ADDED_SEASONS]
    else:
        d["seasons"] += [{"season": label, "value": list(codes), **frame}
                         for label, codes, _ in FA_SEASONS if codes[0] in CUSTOM_SEASON_CODES]
    return json.dumps(d).encode()


class H(http.server.BaseHTTPRequestHandler):
    def _log(self, body):
        line = (f"{time.strftime('%H:%M:%S')} {self.command} {self.path} "
                f"from {self.client_address[0]} host={self.headers.get('Host')} "
                f"len={len(body)} body={body[:2000]!r}")  # UI error stack traces run long
        print(line, flush=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _respond(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if body[:2] == b"\x1f\x8b":  # the client gzips larger bodies (telemetry, /coach/me/squad)
            body = gzip.decompress(body)
        self._log(body)
        path = self.path.split("?")[0]
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        # Unknown GETs get {}: a wrong shape in AS3 only raises a logged UI error, but []
        # where native code expects an object crashes the client (seen with
        # /static/db/PLAYER_EXTRA_GROWTH), and tables are id->row maps whose values get
        # iterated, so a stray "result": true becomes a bogus row. List endpoints get a
        # responses/ file with []. Unknown POSTs get {"result": true}.
        fallback = ep_telemetry if self.command == "POST" else ep_empty
        if path.startswith("/" + CDN_PREFIX):
            hit = cdn_file(path[len(CDN_PREFIX) + 1:])
            if hit is None:
                self.send_error(404)
                return
            ctype, data = hit
        else:
            try:
                with STATE_LOCK:
                    note_activity()
                    REQUEST["method"] = self.command
                    if b'"_method"' in body:
                        try:
                            REQUEST["method"] = str(json.loads(body).get("_method") or self.command).upper()
                        except (ValueError, AttributeError):
                            pass
                    ctype, data = from_file(path) or (ENDPOINTS.get(path) or route(path) or fallback)(query, body)
            except Exception:
                # an empty reply is a curl error and the client quits (CLIENT_CLOSE); answer
                # something parseable and keep the traceback in the log instead
                import traceback
                self._log(traceback.format_exc().encode())
                ctype, data = _json({"result": False})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _respond
    do_POST = _respond
    do_PUT = _respond  # /game/my/ipaddress is a real PUT; 501 there made the client quit
    do_DELETE = _respond

    def log_message(self, *a):
        pass  # we do our own logging


def warm_vm():
    """Fill the VM caches the Rank screens and matchmaking need, in the background: the first
    /ladder/friends/info (20 vm_ratings) used to take ~10 s cold and hold the Rank screen, and
    the first opponent squad hit the same unmade caches. Only reads static config + players."""
    import traceback
    try:
        virtual_managers()
        vm_theme_keys()
        day = vm_day()
        for m in vm_friends():
            vm_ratings(m["_id"], day)
    except Exception:
        traceback.print_exc()


def init():
    """One-time warm-up before the server takes requests. Keep it synchronous-friendly: the
    caller runs it before serve_forever so the first match request cannot race the warm-up."""
    # team colors are built from 128 per-color player queries (~1.8 s cold). Do it synchronously
    # so the first cup/match request (active_teamcolors twice) cannot stall the client on loading.
    # Only reads static config + players, no state.
    tc_build()
    threading.Thread(target=warm_packs, daemon=True, name="packs").start()
    threading.Thread(target=warm_vm, daemon=True, name="vmwarm").start()
    threading.Thread(target=presence_loop, daemon=True, name="presence").start()
    threading.Thread(target=market_loop, daemon=True, name="market").start()
    if EXTERNAL_NETWORK:
        threading.Thread(target=live_boost_loop, daemon=True, name="liveboost").start()
        threading.Thread(target=news_loop, daemon=True, name="news").start()


if __name__ == "__main__":
    # Windows SO_REUSEADDR lets a second copy bind the same port and split the client's
    # requests between two servers; refuse instead (a second play.bat then just fails)
    http.server.ThreadingHTTPServer.allow_reuse_address = os.name != "nt"
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H)
    if TLS:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(CERT)
        # Lazy handshake: a failed handshake (e.g. client rejects the cert) then
        # surfaces as a logged traceback in the handler thread instead of vanishing.
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    print(f"http config stub on 0.0.0.0:{PORT}{' (https)' if TLS else ''}, log -> {LOG}", flush=True)
    if not os.path.isdir(os.path.join(ASSETS, "externalAssets")):
        print(f"WARNING: no client cache at {ASSETS}: crests, faces and shop images will show the "
              "game's defaults. Set FO3_GAME to your FO3 ID folder (or FO3_ASSETS).", flush=True)
    if ADMIN_PORT:
        import admin
        admin.start(sys.modules[__name__], ADMIN_PORT)
        print(f"admin page on http://127.0.0.1:{ADMIN_PORT}/", flush=True)
    init()
    srv.serve_forever()
