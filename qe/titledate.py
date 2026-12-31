"""标题里写了日期的(用户 2026-11-03:「标题里面明确了日期的,如果不是今天那就不能要这个视频」;
「最多允许时效性落后一天」;后来又说「明确了日期的将来视频就可以要」):前天以前的不发;
写了月份的将来日期能发;只写几号的只认今天 / 昨天(分不清过去将来)。
视频一读进来就查(不用点「检查」)。认错了(「3号选手」这种)右键「日期没问题,能发」放行。

认的写法:11月27日 / 11月27号 / 27号 / 27日 / 11.27 / 11/27。只写「27号」没写月份的按几号比。
"""
import re
from datetime import date, datetime, timedelta

from .config import bj_now, data_dir
from .titleclean import AdOk

_CN = "零一二三四五六七八九十"
# 「号 / 日」后面跟着这些字的不是日期:「1号位」「3号选手」「7号球衣」「2号服」「3日游」「7日内」
_NOT_DATE = ("位", "选手", "球衣", "玩家", "种子", "机位", "楼", "线", "房", "桌", "队", "车", "门", "球员", "英雄", "角色",
             "技能", "地图", "服", "区", "游", "内", "后", "前", "连", "签", "店", "仓", "包", "窗", "口", "床", "键", "坑")
_MD = re.compile(r"(?<![0-9A-Za-z.])(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_DOT = re.compile(r"(?<![0-9A-Za-z.:/vV])(\d{1,2})[./](\d{1,2})(?![0-9.%/倍版分级:])")
_DAY = re.compile(r"(?<![0-9A-Za-z.月第])(\d{1,2})\s*[日号]")

# 点号小数 / 版本号排除词（如「Kling 4.5 Preview」「GPT 4.5」「虚幻 5.4」「评分 9.8」「2.5D」「1.5万」）
_VER_PREFIX_CN = (
    "版本", "版", "本", "第", "评分", "均分", "豆瓣", "高达", "仅需", "只要", "耗时", "历时",
    "长达", "重达", "胜率", "场均", "赛季", "内测", "公测", "更新至", "升级到", "升级至",
    "可灵", "即梦", "豆包", "通义", "千问", "文心", "混元", "海螺", "生数", "星流", "虚幻",
    "原神", "星铁", "绝区零", "鸣潮", "崩铁",
)
_VER_PREFIX_EN_EXACT = {
    "gpt", "ue", "ai", "dlss", "fsr", "rtx", "gtx", "rx", "ios", "os", "ver", "v", "s",
    "ep", "pt", "no", "ch", "lv", "patch", "beta", "alpha", "rc", "sdk", "api", "ui",
    "cs", "gta", "civ", "fc", "hdr", "fps", "usb", "hdmi", "wifi", "bt",
}
_VER_BEFORE_EN = re.compile(r"([A-Za-z][A-Za-z0-9_-]*)\s*[-_]?\s*$")
_VER_AFTER_EN = re.compile(
    r"\s*(?:preview|pro|max|plus|ultra|mini|lite|turbo|flash|beta|alpha|rc|dev|final|"
    r"patch|update|version|ver|build|edition|model|engine|d|k|w|g|hz|ghz|mhz|fps|ms|"
    r"mm|cm|km|kg|ml|gb|mb|tb|kb|px)\b",
    re.I,
)
_UNIT_AFTER_CN = (
    "万", "亿", "千", "百", "元", "块", "折", "秒", "分", "小时", "米", "厘米", "公里",
    "斤", "克", "千克", "吨", "度", "星", "颗", "次", "岁", "天", "年", "周", "个", "条",
    "层", "楼", "寸", "尺", "匹", "升", "毫升", "瓦", "伏", "帧", "档", "段", "阶",
)


def _is_version_or_decimal(s: str, start: int, end: int, raw: str) -> bool:
    """判断 X.Y 是否是软件/模型版本号或普通小数（不是日历日期）。"""
    before = s[max(0, start - 16):start]
    after = s[end:end + 20]
    b_strip = before.rstrip()
    if b_strip.endswith(_VER_PREFIX_CN):
        return True
    if "." not in raw:
        return False
    # 英文产品/模型名 + 空格 + X.Y（如 Kling 4.5、Claude 3.5、DeepSeek 3.2、GPT 4.5、UE 5.4）
    pm = _VER_BEFORE_EN.search(before)
    if pm:
        w = pm.group(1)
        if any(ch.islower() for ch in w) or w.lower() in _VER_PREFIX_EN_EXACT:
            return True
    # 后面紧跟英文版本/单位词（如 4.5 Preview、3.5 Turbo、2.5D、3.5mm、5.5G）
    if _VER_AFTER_EN.match(after):
        return True
    # 后面紧跟中文小数单位（如 1.5万、9.9元、2.5小时、4.5星）
    if after.lstrip().startswith(_UNIT_AFTER_CN):
        return True
    return False


def dates_in(title: str) -> list[tuple[int | None, int, str]]:
    """标题里的日期:[(月 或 None, 日, 原文)]。"""
    s = str(title or "")
    out, used = [], []
    for m in _MD.finditer(s):
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            out.append((mo, d, m.group(0).strip()))
            used.append(m.span())
    for m in _DOT.finditer(s):
        mo, d = int(m.group(1)), int(m.group(2))
        if _is_version_or_decimal(s, m.start(), m.end(), m.group(0)):
            continue                                     # 「Kling 4.5 Preview」「版本3.5」「1.5万」不是日期
        if 1 <= mo <= 12 and 1 <= d <= 31 and not any(a <= m.start() < b for a, b in used):
            out.append((mo, d, m.group(0)))
            used.append(m.span())
    for m in _DAY.finditer(s):
        if any(a <= m.start() < b for a, b in used):
            continue
        d = int(m.group(1))
        rest = s[m.end():m.end() + 2]
        if 1 <= d <= 31 and not rest.startswith(_NOT_DATE):
            out.append((None, d, m.group(0).strip()))
    return out


def _ok_days(today=None) -> list:
    """今天、昨天(北京时间)。today 可以给 date / datetime(测试用)。"""
    t = today or bj_now()
    if isinstance(t, datetime):
        t = t.date()
    return [t, t - timedelta(days=1)]


def bad_dates(title: str, today=None) -> list[str]:
    """标题里过期的日期(原文)。写了月份的(11月25号 / 11.25):今天、昨天、一个月以内的将来都行,前天以前的、
    一个月以后的不行(用户 2026-11-03 改的:「明确了日期的将来视频就可以要」「将来的日期不能超过一个月」);只写几号的(27号)分不清是过去还是将来,
    只认今天 / 昨天(用户举的例子:3 号那天「27号又开始了」算过期)。"""
    ok = _ok_days(today)
    t, y = ok
    bad = []
    for mo, d, txt in dates_in(title):
        if mo is None:
            if not any(x.day == d for x in ok):
                bad.append(txt)
            continue
        try:
            when = date(t.year, mo, d)
        except ValueError:                               # 2月30号这种:不是日期,不管
            continue
        if when < y and (t - when).days > 183:           # 11 月说「1月5日」:是明年的
            try:
                when = date(t.year + 1, mo, d)
            except ValueError:
                continue
        if when < y or when > _month_later(t):           # 将来的不能超过一个月(用户 2026-11-03)
            bad.append(txt)
    return bad


def _month_later(t: date) -> date:
    """一个月以后的同一天(11.3 → 12.3;1.31 → 2.28)。"""
    y, m = (t.year + 1, 1) if t.month == 12 else (t.year, t.month + 1)
    for d in (t.day, 30, 29, 28):
        try:
            return date(y, m, min(t.day, d))
        except ValueError:
            continue
    return t + timedelta(days=30)


def _store() -> AdOk:
    global _S
    p = str(data_dir() / "标题日期放行.json")
    if _S is None or _S.path != p:
        _S = AdOk(p)
    return _S


_S = None


def store() -> AdOk:
    """人右键「日期没问题,能发」的:号 + 标题。"""
    return _store()


def problem(account: str, title: str, today=None) -> str:
    """标题日期不是今天 / 昨天、人也没放行 → 一句话;否则 ""。"""
    bad = bad_dates(title, today)
    if not bad or store().ok(account, title):
        return ""
    return f"标题日期不对「{'、'.join(bad[:2])}」(前天以前的、一个月以后的不发;不是日期 / 就要发就右键「日期没问题」)"
