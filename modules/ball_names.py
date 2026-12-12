"""比赛用球选项名由 config/ball_names.json 派发到客户端语言包。

客户端的 ball_<id>.rx3 mesh 是印尼服旧批次，国服新版语言包把同编号安给了别的款式，
于是选项名和场上的实物对不上（如 id 25 中文写 DERBYSTAR，mesh 实际是橙色 Glider）。
和门将手套同一类问题：JSON 顶层按语言 id 分组，"ind" 是当前 mesh 对应的名字，未来
mesh 换成国服批次时填 "chi" 组并改 _BALL_SOURCE_LANG 即可。运行时不读印尼 big。
"""
import json
import os

from modules import language_patches

_BALL_NAMES_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "config", "ball_names.json")
_BALL_SOURCE_LANG = "ind"


def ball_names():
    """{BALL_NAME_TYPE<id>: name}，按当前 mesh 批次从 JSON 取，不碰客户端 BIG。"""
    try:
        with open(_BALL_NAMES_FILE, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"ball names: {e!r}", flush=True)
        return {}
    return data.get(_BALL_SOURCE_LANG) or {}


def language_overrides_key():
    """给语言包缓存 key 用的 JSON 状态片段；文件不存在时返回 None。"""
    try:
        st = os.stat(_BALL_NAMES_FILE)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, _BALL_SOURCE_LANG)


def apply_language_overrides(raw):
    """把 JSON 里的球名覆盖进 LANGUAGESTRING JSON（bytes）。"""
    names = ball_names()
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
            # key 干脆不在包里时也补上，不靠 lang_missing() 兜底
            i = raw.index(b"{") + 1
            raw = raw[:i] + (qk + ":" + qwant).encode() + b"," + raw[i:]
    return raw


language_patches.register(apply_language_overrides, language_overrides_key)
