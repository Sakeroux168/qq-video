"""「发过相同视频 / 同批重复视频」的人工放行(用户 2026-12-12:粉圈安利站 4 条被认成内容和已发的一样,人去后台看了没发过,要能放行)。

内容指纹查重是硬拦、不让改名重发;但人看过确认「不是重复的 / 就是要再发一次」时,右键「看过了,不是重复的,放行」:
记在 重复视频放行.json(号 + 标题,去空格标点;视频文件名一直没变就一直放行),软件之后不再按内容指纹拦这一条。
(文件名里不带「日期 / 超长 / 广告」,所以不走局域网同步,只在这台电脑生效。)
"""
from .config import data_dir
from .titleclean import AdOk

_S = None


def store() -> AdOk:
    global _S
    p = str(data_dir() / "重复视频放行.json")
    if _S is None or _S.path != p:
        _S = AdOk(p)
    return _S


def ok(account: str, title: str) -> bool:
    return store().ok(account, title)


def release(account: str, title: str, on: bool = True) -> None:
    store().set(account, title, on)
