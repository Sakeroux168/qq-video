"""超长视频拦截与放行(用户 2026-11-26 / 2026-12-21):
- 16 个号：时长 > 600 秒(10 分钟)默认标黄先不发；
- 教育号(家长研习空间 / 家长小天地)：时长 > 300 秒(5 分钟)默认标黄先不发，支持一键打回同事重做；
人看过觉得可以发,右键「时长没问题,能发/能摆」放行(记在 超长视频放行.json,支持局域网双机同步)。
设置里「查超长视频」(long_check)取消勾选后不触发。
"""
from .config import data_dir
from .titleclean import AdOk

MAX_SEC = 600.0
EDU_MAX_SEC = 300.0
ENABLED = True
_S = None


def configure(st) -> None:
    global ENABLED
    ENABLED = bool(st.get("long_check", True)) if hasattr(st, "get") else True


def limit_sec(*, max_sec: float | None = None, edu: bool = False) -> float:
    if max_sec is not None:
        return float(max_sec)
    return EDU_MAX_SEC if edu else MAX_SEC


def is_long(dur, *, max_sec: float | None = None, edu: bool = False) -> bool:
    try:
        return float(dur or 0) > limit_sec(max_sec=max_sec, edu=edu)
    except (TypeError, ValueError):
        return False


def fmt_dur(dur) -> str:
    sec = max(0, int(round(float(dur or 0))))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}小时{m:02d}分{s:02d}秒" if h else f"{m}分{s:02d}秒"


def store() -> AdOk:
    global _S
    p = str(data_dir() / "超长视频放行.json")
    if _S is None or _S.path != p:
        _S = AdOk(p)
    return _S


def problem(account: str, title: str, dur, *, max_sec: float | None = None, edu: bool = False) -> str:
    """超过阈值且未放行 → 一句话;否则 ""。"""
    if not ENABLED or not is_long(dur, max_sec=max_sec, edu=edu) or store().ok(account, title):
        return ""
    mins = int(round(limit_sec(max_sec=max_sec, edu=edu) / 60.0))
    if edu:
        return f"超过{mins}分钟({fmt_dur(dur)})(可打回或右键「时长没问题,能摆」)"
    return f"超过{mins}分钟({fmt_dur(dur)})(能发就右键「时长没问题,能发」)"


def names_text(rows: list[tuple[str, str, float]], *, edu: bool = True) -> str:
    """发给同事的超长打回名单:[(号, 标题, 时长秒)] → 按号分组。"""
    mins = int(round((EDU_MAX_SEC if edu else MAX_SEC) / 60.0))
    by: dict[str, list[str]] = {}
    for nick, title, dur in rows:
        d_s = f" ({fmt_dur(dur)})" if dur else ""
        by.setdefault(nick, []).append(f"{title}{d_s}")
    out = [f"这些视频超过 {mins} 分钟了,麻烦重新剪短或重找:"]
    for nick, ts in by.items():
        out.append(f"【{nick}】")
        out.extend(f"· {t}" for t in ts)
    return "\n".join(out)
