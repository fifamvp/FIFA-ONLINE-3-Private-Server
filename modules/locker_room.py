"""更衣室（Locker room）：装备表 /static/db/LOCKERROOMITEM 与 /lockerroom/* 接口。

从 http_config.py 的旧 locker-room region 迁出并修正。旧 `asset` 值大多是猜的：
护腕 67、护膝 1 在客户端没有对应 mesh，球袜长短写反，球鞋多列了 195 个既无图标
也无模型/文案的 code。这里的取值以原版静态表为准
(`G:/Games/FIFAOL3/fo3id-整合包-20261104b/server/responses/static_db_LOCKERROOMITEM.json`)；
链路与证据见 `docs/更衣室.md`。

GET /static/db/LOCKERROOMITEM 每行的 `asset` 被客户端 LockerRoomController 按 category
直接写进 3D 装备字段（WRIST/KNEE/GLOVE 是 mesh 型号，SOCKS/UNIFORMARM 是枚举），
引擎 `player.lua` / `accessory.lua` 是最终口径。造型按 lockerroomid（表 key）存进
卡片 `lr`，所以只改 asset、不改 key，老存档自动套用新映射。

hc 是 http_config，first-use 解析（见 modules/__init__.py）。模块级不能访问 hc：
本模块在 http_config 顶部 import，那一刻它还没执行到 VIP_UNTIL 的定义。
"""
import functools
import json
import os

from modules import hc, language_patches
from modules.localization import tr

# http_config.VIP_UNTIL (2035-01-01, ms)。模块级取不到 hc，复制值并随它同步。
_VIP_UNTIL = 2051222400000

# 门将手套选项名由 config/locker_room_gloves.json 派发到客户端语言包。客户端的
# gkglove_<n>.rx3 mesh 是印尼服旧批次，国服新版语言包把同编号安给了别的款式，
# 于是选项名和实物对不上。JSON 顶层按语言 id 分组：当前 mesh 对应 "ind"，未来
# 换成国服批次时填 "chi" 组并改 _GK_SOURCE_LANG 即可。运行时不读印尼 big。
_GK_NAMES_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "config", "locker_room_gloves.json")
_GK_SOURCE_LANG = "ind"


def gk_glove_names():
    """{LOCKERROOM_GLOVEGK_n: name}，按当前 mesh 批次从 JSON 取，不碰客户端 BIG。"""
    try:
        with open(_GK_NAMES_FILE, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"locker room GK glove names: {e!r}", flush=True)
        return {}
    return data.get(_GK_SOURCE_LANG) or {}


def language_overrides_key():
    """给语言包缓存 key 用的 JSON 状态片段；文件不存在时返回 None。"""
    try:
        st = os.stat(_GK_NAMES_FILE)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, _GK_SOURCE_LANG)


def apply_language_overrides(raw):
    """把 JSON 里的更衣室文案覆盖进 LANGUAGESTRING JSON（bytes）。"""
    names = gk_glove_names()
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
        for sep in (":", ": "):  # 客户端包是紧凑格式，兼容带空格的 JSON
            old = (qk + sep + json.dumps(got, ensure_ascii=False)).encode()
            if old in raw:
                raw = raw.replace(old, (qk + sep + qwant).encode(), 1)
                break
        else:
            # key 干脆不在包里时也补上，不靠印尼 big 的 lang_missing() 兜底
            i = raw.index(b"{") + 1
            raw = raw[:i] + (qk + ":" + qwant).encode() + b"," + raw[i:]
    return raw

LR_TICKET = 801  # 客户端自己的图标 externalAssets/shop/801.png（衣服+球鞋）
# 「Item saya」格子直接打印 staticdata.name、不查客户端语言 key，所以跟随服务端语言。
LR_TICKET_ITEM = {"_id": "lockerroomticket", "id": "lockerroomticket", "itemid": LR_TICKET,
                  "remains": 1, "count": 1, "expireable": True, "expired": False,
                  "createat": 1483228800000, "expireat": _VIP_UNTIL,
                  "staticdata": {"itemid": LR_TICKET, "productid": LR_TICKET,
                                 "name": tr("LOCKERROOM.ticket.name", "Tiket locker room"),
                                 "category": "LOCKERROOM", "type": "LOCKERROOM", "unit": "COUNT",
                                 "itemicon": LR_TICKET}}
LR_COLORS = ",".join(map(str, range(1, 11)))  # LOCKERROOM_COLOR_1..10
LR_GK_GLOVES = (*range(1, 12), *range(91, 117))  # LOCKERROOM_GLOVEGK_<gkglovetypecode>，与原版 37 款一致


def _gk_lockerroomid(n):
    """原版门将手套 lockerroomid：1..11 -> 1010..1020；91..116 -> 1021..1046。"""
    return 1009 + n if n <= 11 else 930 + n

# LOCKERROOM_SHOES_<shoecode> 按品牌分组，取自原版表 419 个 SHOES 行的 option 字段。
# 旧 http_config 的 614 个 code 里 195 个是凭空编的（16/17/18 与 17130../18235.. 号段），
# 客户端没有对应图标、模型、文案；收敛到原表 419 个，品牌 key 才有客户端文案
# （LOCKERROOM_SHOES_BRAND_<brand> 只提供 ADIDAS/NIKE/PUMA/UMBRO/MIZUNO/ETC）。
LR_SHOES = {
    "ETC": ('0 15 19-20 46 58-59 64-69 73 152-153 189-194 196-197 218-219 '
            '14161 14182-14183 14194-14202 15015-15020 15043-15044 15075-15076 '
            '15078-15079 15081 15161 15182-15183 15194-15202 15228-15229 15252-15254'),
    "ADIDAS": ('12 21-36 71-72 74-78 80-81 83-84 87 89 91-93 126-150 198-205 207-211 '
               '14085-14086 14088 14090 14126-14129 14131-14158 14216 14500-14503 '
               '15021-15023 15026 15029 15031-15032 15034-15035 15129-15160 '
               '15205-15213 15215-15227 16131 16147-16148'),
    "NIKE": ('38-45 117 161 224 226 228-232 14101 14168-14181 15045-15047 15049-15062 '
             '15168-15181 15230-15237'),
    "PUMA": ('47-51 109 170-178 14107 14185-14187 15063 15065 15184-15187 15238-15244'),
    "UMBRO": ('52-57 70 182-183 185-186 188 212-217 14188-14193 15067-15070 15072-15073 '
              '15188-15193 15245-15251'),
    "MIZUNO": ('60-63 95-96 154-160 220 14162 14164 14167 15039-15042 15162 15164 '
               '15167 15203-15204 15255'),
}


def _spans(text):
    """'1-3 7' -> 1, 2, 3, 7."""
    for s in text.split():
        a, _, b = s.partition("-")
        yield from range(int(a), int(b or a) + 1)


def _lr_item(kind, category, name, asset, order, **extra):
    return {"type": kind, "visible": True, "category": category, "itemname": "LOCKERROOM_" + name,
            "asset": asset, "order": order, **extra}


# (lockerroomid, type, category, itemname, asset, extra)。原 id 1..17 保持不变；
# 新增的原版选项接在 18..21，order 17..20，老存档里已保存的造型不会错位。
_LR_ROWS = (
    (1, "TOP", "TATTOO", "TOP_TATTOOSHOW", 0, {}),
    (2, "TOP", "TATTOO", "TOP_TATTOOHIDDEN", -1, {}),
    (3, "TOP", "UNIFORMKIND", "TOP_OUTSTYLE", 0, {}),
    (4, "TOP", "UNIFORMKIND", "TOP_INSTYLE", 1, {}),
    (5, "TOP", "UNIFORMKIND", "TOP_TECHSTYLE", 1, {"option": "FIT"}),
    (6, "TOP", "UNIFORMARM", "TOP_UNISHORT", 0, {}),
    (7, "TOP", "UNIFORMARM", "TOP_UNILONG", 1, {}),
    # 原版没有冬衣项；这是自定义选项。引擎 player.lua 的 seasonal 4 = 短袖 + 内搭领/手臂，
    # 即"短袖+内衣"；2 是长袖+内搭脖颈（看着像长袖），别用。
    (8, "TOP", "UNIFORMARM", "TOP_UNIWINTERGEAR", 4, {"option": "WINTERGEAR"}),
    (9, "TOP", "WRIST", "TOP_WRISTHIDDEN", 0, {}),
    # accessory mesh 与款式的对应由引擎决定，不是私服表抄来的 itemname 配对。实机核对后按
    # mesh 外形重排：8=标准护腕、24=护腕型、26=紧身型、6=缠手绷带、22=戒指（原版无此款）。
    (10, "TOP", "WRIST", "TOP_WRISTSHORT", 8, {"color": LR_COLORS}),
    (18, "TOP", "WRIST", "TOP_WRISTSTRAP", 26, {"color": LR_COLORS}),
    (19, "TOP", "WRIST", "TOP_WRISTLONG", 24, {"color": LR_COLORS}),
    (11, "TOP", "GLOVE", "TOP_GLOVEHIDDEN", 0, {"option": "PLAYERGLOVE"}),
    # 真手套是 accessory_16（bbox 126x18x22，与 gkglove 同形的双手手套，走普通
    # accessory 路径、color 1..10 染色）；18 会命中 gkglove 特判走 gkglove_<color>
    # 那套门将款式（几十种），不是这里要的。6 是缠手绷带，给下面的 WRIST 选项用。
    (12, "TOP", "GLOVE", "TOP_GLOVEFIELD", 16, {"option": "PLAYERGLOVE", "color": LR_COLORS}),
    (20, "TOP", "GLOVE", "TOP_GLOVEWRIST", 6, {"option": "PLAYERGLOVE", "color": LR_COLORS}),
    (13, "PANTS", "SOCKS", "PANTS_SOCKSNORMAL", 0, {}),
    (14, "PANTS", "SOCKS", "PANTS_SOCKSSHORT", 2, {}),
    (15, "PANTS", "SOCKS", "PANTS_SOCKSLONG", 1, {}),
    (16, "PANTS", "KNEE", "PANTS_KNEEHIDDEN", 0, {}),
    (17, "PANTS", "KNEE", "PANTS_KNEEPAD", 10, {"color": LR_COLORS}),
    (21, "PANTS", "KNEE", "PANTS_KNEEJOINT", 12, {"color": LR_COLORS}),
)


@functools.lru_cache(maxsize=None)
def lockerroom_items():
    """GET /static/db/LOCKERROOMITEM. 表 key 固定，造型按它存；id: 1..21, GK 1000+n, 球鞋 100000+code."""
    items = {str(rid): _lr_item(kind, category, name, asset, order, **extra)
             for order, (rid, kind, category, name, asset, extra) in enumerate(_LR_ROWS)}
    # 门将手套 id/order 必须照原版：客户端按 order 排 stepper，order 撞普通手套
    # (GLOVEHIDDEN/FIELD/WRIST) 会让选项与实际穿戴错位。原版 GK 隐藏=1009/1014，
    # 37 款 GLOVEGK=1010..1046 / 1015..1051，全局唯一。
    items["1009"] = _lr_item("TOP", "GLOVE", "TOP_GKGLOVEHIDDEN", 0, 1014,
                             option="GKGLOVE", color="0")
    for i, n in enumerate(LR_GK_GLOVES):
        items[str(_gk_lockerroomid(n))] = _lr_item(
            "TOP", "GLOVE", f"GLOVEGK_{n}", 18, 1015 + i, option="GKGLOVE", color=str(n))
    for b, (brand, codes) in enumerate(LR_SHOES.items()):
        for k, code in enumerate(_spans(codes)):
            items[str(100_000 + code)] = _lr_item("SHOES", "SHOES", f"SHOES_{code}", code, b * 1000 + k,
                                                  option=brand)
    return items


def _my_card(pid):
    st = hc._state()
    slot = hc._default_slot(st)
    return st, slot, next((p for p in st["teams"][str(slot)]["players"] if hc.iid(p) == pid), None)


def ep_lockerroom_itemset(pid, query, body):
    """PUT /lockerroom/<_id>/itemset {itemset: {lockerroomid: {id, pos?, clr?}}} ({} = Reset):
    卡片造型。回复的 /coach/me 带上新 lr，客户端再次选中球员时读回。"""
    st, slot, p = _my_card(pid)
    if p is None:
        return hc._json({"result": False})
    items = lockerroom_items()
    itemset = json.loads(body or b"{}").get("itemset") or {}
    lr = {k: v for k, v in itemset.items() if k in items and isinstance(v, dict)}
    if lr:
        p["lr"] = lr
    else:
        p.pop("lr", None)
    hc._save(st)
    return hc._json({"result": True, "resources": hc.coach_me_resources(st, slot)})


def ep_lockerroom_jersey(pid, query, body):
    """PUT /lockerroom/<_id>/jersey {desired, giverplayerid}: 球衣号 1-99，换号时两人对调。"""
    st, slot, p = _my_card(pid)
    n = int(json.loads(body or b"{}").get("desired") or 0)
    if p is None or not 1 <= n <= 99:
        return hc._json({"result": False})
    giver = next((x for x in st["teams"][str(slot)]["players"] if x is not p and x.get("jersey") == n), None)
    if giver is not None:
        giver["jersey"] = p.get("jersey", 0)
    p["jersey"] = n
    hc._save(st)
    return hc._json({"result": True, "resources": hc.coach_me_resources(st, slot)})


# 门将手套文案交给通用语言包入口派发；http_config 不需要知道这条业务。
language_patches.register(apply_language_overrides, language_overrides_key)
