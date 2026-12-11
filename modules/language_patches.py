"""客户端语言包补丁注册表。

客户端只从 externalAssets/language_<LANGUAGE>.big 读 UI 文案（LockerRoomController.as:84
→ Localization.getLocalizedString → LANGUAGESTRING_*），所以任何下发文案的覆盖最终都要
落在 language_pack() 生成/下发的那份 big 上。这里给业务模块一个通用入口：模块自己注册
补丁，http_config.language_pack() 只遍历注册表，不认识任何具体业务（门将手套、球衣、道具…）。
"""
_PATCHES = []


def register(apply, cache_key):
    """注册补丁：apply(raw: bytes) -> bytes；cache_key() -> 可 hash 的缓存状态片段。"""
    _PATCHES.append((apply, cache_key))


def apply_all(raw):
    for apply, _ in _PATCHES:
        raw = apply(raw)
    return raw


def cache_key():
    return tuple(key() for _, key in _PATCHES)
