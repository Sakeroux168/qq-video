"""素材文件夹:X:\\知乎视频\\小学生教育\\<日期>\\<号的缩写>\\<员工>\\ 里每条 同名 .mp4 + .png(无字封面,用这个)+ .jpg(原封面,带字,不能用)。
实际每个人放法都不一样 → 界面用 scan_account():号文件夹整个翻一遍,按名字配封面(见下面)。

发完一整天:把 <日期> 文件夹剪切到 X:\\知乎视频\\内容查看\\<月>月发布视频\\企鹅号\\教育\\ 下面。

2026-11-05 起放法改了(用户:「点开小学生教育文件夹进去,直接就是两个账号了」,影视暂时也一样):
    小学生教育\\<号的缩写>\\*.mp4 + 封面            高热剧集二创\\<号>\\<随便一层>\\*.mp4 + 封面
没有日期文件夹了,里面的东西就是「今天」要发的;老的日期文件夹照样认(号文件夹下面的日期文件夹只在选那天时才算)。
"""
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date as _date, timedelta as _timedelta

VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".wmv")
_DATE_RE = re.compile(r"^(\d{1,2})[.\-_月](\d{1,2})日?$")
# 日期文件夹会被人改名加后缀(10.17 真有人把「10.14」改成「10.14（101）」),月 / 日只看开头
_DAY_RE = re.compile(r"^\s*(\d{1,2})[.\-_月](\d{1,2})(?!\d)")
# 一个文件夹是不是日期文件夹:标题文件夹也可能开头是日期(「11.11 省钱攻略」),这里要整个名字都是日期
_DATE_DIR_RE = re.compile(r"^\s*\d{1,2}[.\-_月]\d{1,2}日?\s*(?:[（(][^）)]*[）)])?\s*$")


@dataclass
class Video:
    path: str                  # 视频文件
    title: str                 # 发出去的标题 = 文件名(不带后缀),企鹅号自己也是这么填的
    account: str               # 发到哪个号
    employee: str              # 哪个员工整理的(员工文件夹名)
    date: str                  # 日期文件夹名,如 10.15
    png: str = ""              # 无字封面(用这个)
    vpng: str = ""             # 无字竖封面(员工「梁」的 竖屏9x16.png;有的话将来可以给竖的比例用)
    jpg: str = ""              # 原封面(带字,不用;只是认出来提醒)
    cover: str = ""            # 这次用哪张(cover.decide 填)
    cover_kind: str = ""       # 横 / 竖
    cover_why: str = ""        # 为什么这么选(给人看)
    plan: dict = field(default_factory=dict)   # 裁剪要对准哪(cover.decide 填)
    vcover: str = ""           # 竖的比例(3:4、9:16)改用这张竖图(几个人分得开、横图裁会切掉人时,用无字的 竖屏9x16.png)
    vplan: dict = field(default_factory=dict)  # 竖图上的裁剪对准哪
    warn: bool = False         # 要人看一眼(没认出人 / 缺封面)
    wm: dict | None = None     # 查水印的结果(wmstore.get;没查过 None)
    skip: str = ""             # 不摆它的原因(同号同名只发一条 / 0 字节 / 打不开 / 这个号发过同名的);空 = 正常
    dur: float | None = None   # 视频时长(秒,DimWorker / dimcache 填)


def md_sort_date(d: str, ref: _date | None = None) -> _date | None:
    """把「1.1」「12.31」「1.2（元旦）」按离 ref（默认北京时间今天）最近的公历日期解析，解决跨年排序问题：
    2026-12-31 时 1.1 → 2027-01-01、1.2 → 2027-01-02（排在 12.31 上面）；2027-01-01 时 12.31 → 2026-12-31（排在下面）。"""
    k = day_of(d or "")
    if not k:
        return None
    m, day = (int(x) for x in k.split("."))
    if not (1 <= m <= 12 and 1 <= day <= 31):
        return None
    if ref is None:
        from .config import bj_now
        ref = bj_now().date()
    best: _date | None = None
    best_diff = 99999
    for yr in (ref.year - 1, ref.year, ref.year + 1):
        try:
            cand = _date(yr, m, day)
        except ValueError:
            continue
        diff = abs((cand - ref).days)
        if diff < best_diff:
            best_diff = diff
            best = cand
    return best


def list_dates(root: str) -> list[str]:
    """素材根目录下的日期文件夹(按日期排,新的在后;支持跨年 12.31 → 1.1)。用 scandir 减少共享盘往返。"""
    try:
        with os.scandir(root) as it:
            names = [e.name for e in it if e.is_dir()]
    except OSError:
        return []

    def key(n):
        sd = md_sort_date(n.strip()) if _DATE_RE.match(n.strip()) else None
        return (0, sd.toordinal(), n) if sd is not None else (1, 0, n)
    return sorted(names, key=key)


def month_of(date: str) -> str:
    m = _DAY_RE.match(date)
    return str(int(m.group(1))) if m else ""


def day_of(date: str) -> str:
    """日期文件夹是哪天:「10.14」「10.14（101）」「10-14」都是 10.14;认不出 → ""。"""
    m = _DAY_RE.match(date)
    return f"{int(m.group(1))}.{int(m.group(2))}" if m else ""


def _is_date_dir(name: str) -> bool:
    return bool(_DATE_DIR_RE.match(name or ""))


def today_md() -> str:
    """今天(北京时间),「11.5」这样。"""
    from .config import bj_now
    n = bj_now()
    return f"{n.month}.{n.day}"


def _subdirs(d: str) -> list[str]:
    """d 下面的文件夹名(按名字排)。用 scandir 认:名字末尾带空格的(苹果电脑建的)os.path.isdir 认不出,会悄悄漏掉。"""
    with os.scandir(d) as it:
        return sorted(e.name for e in it if e.is_dir())


def _match_dirs(root: str, date: str, st) -> tuple[dict[str, list[str]] | None, list[str]]:
    """日期下面的文件夹分给各个号。返回 ({号: [号文件夹]}, [不认识的])。日期文件夹打不开 → (None, [])。
    ① 名字(去掉前后空格)正好是号名 / 缩写的,归那个号;
    ② 不是正好,但名字里含某个号的缩写(「研习空间2」「小天地（补）」),而且只含一个号的,也归它;
       名字带「已发 / 不要…」的不这么猜;一个文件夹两个号都像的,不分(算不认识,免得发错号);
    ③ 日期里又套了一层同名日期(归档里见过 10.15\\10.15\\研习空间),里面那层也照样认;
    ④ 今天:素材文件夹下面直接放的号文件夹(11-05 起的放法)也算这天的,认法和①②一样。"""
    out: dict[str, list[str]] = {name: [] for name in st.account_names()}
    films = _film_dirs(date, st)                     # 影视号:自己的文件夹\日期(11-03 加的,放法和教育号反过来)
    base = os.path.join(root, date)
    tops = _flat_names(root) if day_of(date) == today_md() else []
    try:
        subs = _subdirs(base)
    except OSError:
        if not any(films.values()) and not tops:
            return None, []
        subs = []
    for name, ds in films.items():
        out[name] = ds
    alias = _aliases(st)
    unknown: list[str] = []
    places = [(base, s) for s in subs if s.strip() != date.strip()]
    for s in subs:                                   # ③ 套了一层同名日期
        if s.strip() == date.strip():
            try:
                inner = os.path.join(base, s)
                places += [(inner, x) for x in _subdirs(inner)]
            except OSError:
                unknown.append(s)
    for b, s in places:
        hits = _hits(alias, s)
        if len(hits) == 1:
            out[next(iter(hits))].append(os.path.join(b, s))
        else:
            unknown.append(os.path.relpath(os.path.join(b, s), base))
    for s in tops:                                   # ④ 号文件夹直接在素材文件夹下面
        hits = _hits(alias, s)
        if len(hits) == 1:
            out[next(iter(hits))].append(os.path.join(root, s))
        else:
            unknown.append(s)
    return out, unknown


def _aliases(st) -> dict[str, set]:
    """缩写 → 哪些号(只认教育那种放法的号)。"""
    films = film_accounts(st)
    alias: dict[str, set] = {}
    for name in st.account_names():
        if name in films:
            continue
        for a in st.aliases_of(name):
            if a.strip():
                alias.setdefault(a.strip(), set()).add(name)
    return alias


def _hits(alias: dict[str, set], s: str) -> set:
    hits = alias.get(s.strip(), set())
    if not hits and not _skip_dir(s):                # ② 名字里含缩写(缩写至少两个字,免得一个字到处都像)
        hits = {n for a, ns in alias.items() if len(a) >= 2 and a in s for n in ns}
    return hits


def _flat_names(root: str) -> list[str]:
    """素材文件夹下面不是日期的文件夹(「已发 / 重复删除」这种不算)。"""
    try:
        return [s for s in _subdirs(root) if not _is_date_dir(s) and not _skip_dir(s, os.path.join(root, s))]
    except OSError:
        return []


def flat_account_dirs(st) -> list[tuple[str, str]]:
    """教育号直接放在素材文件夹下面的号文件夹:[(号, 文件夹)]。"""
    alias, root, out = _aliases(st), st["material_root"], []
    for s in _flat_names(root):
        hits = _hits(alias, s)
        if len(hits) == 1:
            out.append((next(iter(hits)), os.path.join(root, s)))
    return out


def _film_flat(d: str) -> bool:
    """影视号文件夹下面直接有东西(不只是日期文件夹):11-05 起的放法。"""
    try:
        with os.scandir(d) as it:
            for e in it:
                if e.is_dir():
                    if not _is_date_dir(e.name) and not _skip_dir(e.name, e.path):
                        return True
                elif os.path.splitext(e.name)[1].lower() in VIDEO_EXTS:
                    return True
    except OSError:
        pass
    return False


def in_flat(path: str, st) -> bool:
    """这个视频是不是在号文件夹里(没有日期文件夹这一层):发够了不用挪去明天,留着明天接着发。"""
    p = os.path.normcase(os.path.normpath(path))
    for r in [st["material_root"]] + list(film_accounts(st).values()):
        r = os.path.normcase(os.path.normpath(r))
        if p.startswith(r + os.sep):
            return not _is_date_dir(p[len(r) + 1:].split(os.sep)[0])
    return False


def film_accounts(st) -> dict[str, str]:
    """影视号(用户 2026-11-03:4 个影视号和教育号一样在罐头里发,要调封面):{号: 号自己的文件夹}。
    文件夹是「高热剧集二创\\光影叙集」,下面是日期(11.3),再下面是视频 —— 和教育号「日期\\缩写」反过来。"""
    out = {}
    for a in st.get("accounts") or [] if hasattr(st, "get") else []:
        if a.get("name") and a.get("dir"):
            out[a["name"]] = a["dir"]
    return out


def _film_dirs(date: str, st) -> dict[str, list[str]]:
    """影视号这天的文件夹:号文件夹下面日期是这天的那些(「11.3」「11.3（补）」都算);
    今天算号文件夹本身(11-05 起没有日期文件夹了,里面别的天的日期文件夹 scan_account 不翻)。"""
    day = day_of(date)
    out = {}
    for name, d in film_accounts(st).items():
        try:
            out[name] = [os.path.join(d, s) for s in _subdirs(d) if day and _is_date_dir(s) and day_of(s) == day]
        except OSError:
            out[name] = []
        if day == today_md() and _film_flat(d):
            out[name] = [d]                          # 里面今天的日期文件夹 scan_account 会翻到,不重复算
    return out


def all_dates(st) -> list[str]:
    """日期下拉里有哪些天:素材文件夹的日期文件夹 + 影视号文件夹下的日期(影视那边有、教育这边没有的,按「11.3」这样加进来);
    号文件夹直接放在外面的(11-05 起)算今天,号文件夹本身不是日期,不进下拉。"""
    tops = {os.path.basename(d) for _a, d in flat_account_dirs(st)}
    dates = [d for d in list_dates(st["material_root"]) if d not in tops and (not tops or day_of(d))]
    have = {day_of(d) for d in dates}
    films = film_accounts(st).values()
    for d in films:
        for s in list_dates(d):
            k = day_of(s) if _is_date_dir(s) else ""
            if k and k not in have:
                have.add(k)
                dates.append(k)
    today = today_md()
    if today not in have and (tops or any(_film_flat(d) for d in films)):
        dates.append(today)

    def _k(n: str):
        sd = md_sort_date(n)
        return (0, sd.toordinal(), n) if sd is not None else (1, 0, n)
    return sorted(dates, key=_k)


def account_dirs(root: str, date: str, st) -> dict[str, list[str]]:
    """这一天每个号对应的缩写文件夹(可能有好几个)。认不出的缩写不要(见 _match_dirs)。"""
    out, _unk = _match_dirs(root, date, st)
    return out if out is not None else {}


def unknown_dirs(root: str, date: str, st) -> list[str]:
    """这一天里不认识的缩写文件夹(提醒去设置里加)。"""
    return _match_dirs(root, date, st)[1]


def employees(account_dir: str) -> list[str]:
    try:
        return sorted(n for n in os.listdir(account_dir) if os.path.isdir(os.path.join(account_dir, n)))
    except OSError:
        return []


COVER_DIR = "封面"


def norm_name(s: str) -> str:
    """对名字用:去掉空格、下划线、标点(「C 位」和「C_位」、全角半角冒号、「１２」和「12」算一样)。
    全是符号 / 表情的名字(去完啥也不剩)就用原样,免得「🔥🔥」和「❤❤」互相配上。"""
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"[\W_]+", "", s).lower() or s.strip().lower()


def _loose(s: str) -> str:
    """比 norm_name 严:只把空格和 Windows 文件名里不能有的字(封面工具建文件夹时换成 _)当成一样,标点要一样。
    「三个方法，」和「三个方法。」norm 后一样,这里不一样 —— 同名分不清的时候靠它认准是哪条。"""
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r'[\s<>:"/\\|?*_]+', "_", s).strip(" ._").lower()


def _landscape(path: str) -> bool:
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size[0] >= im.size[1]
    except Exception:
        return False


def covers_from_dir(d: str) -> tuple[str, str]:
    """员工「梁」的放法:<员工>/封面/<视频标题>/ 里 横屏16x9.png / 竖屏9x16.png / 修改 (1).png 是他改过的无字版,
    原图.png 带字不要,_thumb.jpg 是缩略图不要。返回 (横的, 竖的),没有的给 ""。
    好几张横的(真实素材见过:工具跑了几遍「横屏16x9 (2).png」「(3)」,第一遍的 AI 扩图凭空多出个人 / 一面墙;
    他自己改的「修改 (1).png」比「横屏16x9.png」晚)→ 用最后改的那张(文件修改时间最新)。
    别的图只认 .png / .webp 横的(.jpg 在这些放法里都是带字的)。"""
    try:
        files = sorted(os.listdir(d))
    except OSError:
        return "", ""
    imgs = [f for f in files if os.path.splitext(f)[1].lower() in (".png", ".jpg", ".jpeg", ".webp")
            and not f.startswith(("原图", "_thumb", ".", "~$"))]

    def newest(fs):
        def key(f):
            try:
                t = os.path.getmtime(os.path.join(d, f))
            except OSError:
                t = 0
            return t, f.startswith(("修改", "图片修改")), f
        return max(fs, key=key) if fs else ""
    # 「修改 (1).png」「图片修改需求 (16).png」都是改过的无字版(用户 2026-10-24:后一种原来不认,封面就丢了)
    fix = [f for f in imgs if f.startswith(("修改", "图片修改"))]
    fix_h = [f for f in fix if _landscape(os.path.join(d, f))]
    hs = [f for f in imgs if f.startswith("横屏")] + fix_h
    vs = [f for f in imgs if f.startswith("竖屏")] + [f for f in fix if f not in fix_h]
    if not hs:                                  # 没有「横屏 / 修改」:别的横的 png
        hs = [f for f in imgs if f not in vs and os.path.splitext(f)[1].lower() in (".png", ".webp")
              and _landscape(os.path.join(d, f))]
    h, v = newest(hs), newest(vs)
    return (os.path.join(d, h) if h else ""), (os.path.join(d, v) if v else "")


def videos_in(emp_dir: str, account: str, date: str) -> list[Video]:
    """员工文件夹里的视频,带上无字封面。按文件名排。封面两种放法:
    ① 视频旁边同名的 .png(.jpg 是带字的原封面,不用);
    ② <员工>/封面/<视频标题>/横屏16x9.png 等(员工「梁」,标题里空格 / 下划线 / 标点对不齐也认)。"""
    try:
        names = sorted(os.listdir(emp_dir))
    except OSError:
        return []
    by_stem: dict[str, dict] = {}
    for n in names:
        stem, ext = os.path.splitext(n)
        by_stem.setdefault(stem, {})[ext.lower()] = os.path.join(emp_dir, n)
    cdir = os.path.join(emp_dir, COVER_DIR)
    sub = {}
    if os.path.isdir(cdir):
        try:
            sub = {norm_name(d): os.path.join(cdir, d) for d in os.listdir(cdir) if os.path.isdir(os.path.join(cdir, d))}
        except OSError:
            sub = {}
    out = []
    emp = os.path.basename(emp_dir.rstrip("\\/"))
    for stem in sorted(by_stem):
        d = by_stem[stem]
        vid = next((d[e] for e in VIDEO_EXTS if e in d), "")
        if not vid:
            continue
        png, vpng = d.get(".png", ""), ""
        if norm_name(stem) in sub:
            h, vv = covers_from_dir(sub[norm_name(stem)])
            png, vpng = h or png, vv
        v = Video(path=vid, title=stem.strip(), account=account, employee=emp, date=date,
                  png=png, jpg=d.get(".jpg", "") or d.get(".jpeg", ""))
        v.vpng = vpng
        out.append(v)
    return out


# ---------------- 不管怎么放都认(用户 2026-10-16:「跟他们沟通不了的」)----------------
# 每个人放法不一样,每天也不一样:卓金凤「视频\ + 封面\」、51「原\ 横\」、梁「封面\标题\横屏16x9.png」、
# 10.16 干脆没有员工这一层(视频直接在号文件夹里,封面工具的文件夹直接堆在旁边或套在「封面\」里)。
# 所以:号文件夹整个翻一遍,视频按所在的第一层「人名」文件夹分人;封面按名字在整个号文件夹里配。
SKIP_WORDS = ("已发", "不能用", "不要", "脏话", "作废", "废弃", "重复")
_WEAK_WORDS = ("不要", "重复")                       # 标题里也常有(「告知孩子不要随意踩踏井盖」「一周早餐不重复」)
_NEG_RE = re.compile(r"(没|无|未|非|不|不含|不是)$")    # 「没脏话 / 不重复」(脏话检测工具分出来的,正是要发的)
GENERIC_DIRS = {"视频", "原", "横", "竖", "横屏", "竖屏", "原图", "封面", "新建文件夹", "成品", "处理", "已改封面"}
NO_EMP = "没分人"
IMG_EXTS = (".png", ".webp", ".jpg", ".jpeg")
JUNK_PREFIX = ("._", "~$", "_处理中_")                           # 苹果电脑 / Office 留下的小垃圾文件(「._xxx.mp4」不是视频)


def _has_word(name: str, words) -> bool:
    """名字里有这些字,而且前面不是「没 / 无 / 不含」。"""
    for w in words:
        i = name.find(w)
        while i >= 0:
            if not _NEG_RE.search(name[:i]):
                return True
            i = name.find(w, i + 1)
    return False


def _titleish(name: str) -> bool:
    """像一句视频标题(有逗号冒号、字多),不像「31条（已发）」「不要的」这种记号。"""
    return len(norm_name(name)) >= 12 and any(c in name for c in "，,：:！!？?、")


ORIG_DIRS = {"横屏原片", "水印原片", "广告原片", "结尾原片", "重复删除"}       # 转竖屏 / 模糊水印 / 剪结尾后原片放这里(已经处理过的,不能再发一遍);
                                                                # 重复删除 = 按 Delete 删掉的重复视频(11-03,网络盘没有回收站,挪这里)


def _skip_dir(name: str, path: str = "") -> bool:
    """名字带「已发 / 不能用 / 脏话 / 作废 / 废弃 / 不要 / 重复」的文件夹整个不碰。但这些不算(真实素材里见过):
    ①「没脏话 / 无重复」:前面是「没 / 无 / 不含」;
    ②「不要 / 重复」在一句标题里(封面工具按标题建的文件夹:「理性规划课外培训，家长不要盲目给孩子报…」);
    ③ 给了 path 时看一眼里面:有 横屏 / 竖屏 / 原图(封面工具的标题文件夹),或者有和文件夹同名的视频 → 是标题文件夹,不跳
       (「孩子已发烧三天…」这种标题里带「已发」的也认得出)。"""
    if name.strip() in ORIG_DIRS:
        return True
    if not _has_word(name, SKIP_WORDS):
        return False
    if not _has_word(name, tuple(w for w in SKIP_WORDS if w not in _WEAK_WORDS)) and _titleish(name):
        return False
    if path:
        try:
            files = os.listdir(path)
        except OSError:
            files = []
        n = norm_name(name)
        for f in files:
            stem, ext = os.path.splitext(f)
            if f.startswith(("横屏", "竖屏", "原图")) or (ext.lower() in VIDEO_EXTS and n and norm_name(stem) == n):
                return False
    return True


def _generic(name: str) -> bool:
    """「视频 / 原 / 横 / 封面」这种不是人名的文件夹。纯数字不算(「51」是个人;梁的「梁/1/」第一层已经是梁了)。"""
    return name.strip() in GENERIC_DIRS


def _emp_of(parts: list[str], stem: str) -> str:
    """视频归谁:路径里第一层不是「视频 / 原 / 封面」、不是日期(号文件夹里又套了「10.16」)、
    也不是这条视频自己的标题文件夹(<号>\\<标题>\\<标题>.mp4)的文件夹名;都不是就「没分人」。"""
    n = norm_name(stem)
    for x in parts:
        if _generic(x) or _DATE_RE.match(x.strip()) or (n and norm_name(x) == n):
            continue
        return x.strip()
    return NO_EMP


# 封面工具出的文件:横屏16x9.png、横屏16x9 (2).png、竖屏9x16.png、横屏.png、修改 (1).png、原图.png、_thumb.jpg
# Windows 重复复制/合并可能叠加多层括号(如「图片修改需求 (5) (2) (2).png」),末尾允许 0 个或多个「(数字)」
_TOOL_FILE = re.compile(r"^(横屏|竖屏|修改|原图|图片修改需求|图片修改)\s*(\d+\s*[x×X:：]\s*\d+)?(?:\s*[(（]\s*\d+\s*[)）])*$|^_thumb$")
# Windows 重复复制/合并时自动追加的副本后缀:「xxx (2)」「xxx（2）」(逐层剥离,支持「xxx (2) (2)」)
_COPY_SUFFIX_RE = re.compile(r"\s*[（(]\s*\d{1,2}\s*[）)]\s*$")


def _is_tool_dir(files: list[str]) -> bool:
    """封面工具按标题建的文件夹:里面有 横屏 / 竖屏 / 修改 / 原图 这些图,或者 质检报告.json。
    (只有「修改 (1).png + 原图.png」没有横屏竖屏的也算 —— 真实素材里梁有 9 条是这样,原来认不出,封面就丢了)"""
    for f in files:
        stem, ext = os.path.splitext(f)
        if f == "质检报告.json" or (ext.lower() in IMG_EXTS and _TOOL_FILE.match(stem)):
            return True
    return False


def _pick(cands: list[tuple], vpath: str, stem: str, emp: str, crowded: bool):
    """同名的封面(图片 / 封面工具的文件夹)好几个,挑给这条视频的那个;挑不准就不给 —— 宁可没封面让人看一眼,也不能配错。
    cands = [(路径, 员工, 原名)];返回挑中的那个,没有给 None。
    ① 只要本人文件夹里的;本人那里没有,才要「没分人」的(号文件夹里直接放的、号\\封面\\ 里的);别的员工的一律不要
       (乙的视频不能拿甲的同名封面:可能是两个人起了一样名字的两条视频);
    ② 名字原样对得上的优先(只差空格 / 下划线 / 文件名不能有的字也算原样,见 _loose);
    ③ 这个号里有好几条视频去掉标点后同名(「三个方法，」和「三个方法。」):只认原样对得上的,对不上就不给;
    ④ 还剩好几个:同一个文件夹的优先,再是路径挨得最近的。"""
    pool = [c for c in cands if c[1] == emp] or ([c for c in cands if c[1] == NO_EMP] if emp != NO_EMP else [])
    exact = [c for c in pool if _loose(c[2]) == _loose(stem)]
    if exact:
        pool = exact
    elif crowded:
        return None
    if not pool:
        return None
    vd = os.path.dirname(vpath)
    return min(pool, key=lambda c: (os.path.dirname(c[0]) != vd, -len(os.path.commonpath([c[0], vpath])), c[0]))


def _count_videos(d: str) -> int:
    n = 0
    for _c, _ds, fs in os.walk(d):
        n += sum(1 for f in fs if os.path.splitext(f)[1].lower() in VIDEO_EXTS and not f.startswith(JUNK_PREFIX))
    return n


def scan_account(acc_dir: str, account: str, date: str, report: list | None = None) -> list[Video]:
    """号文件夹里所有视频(翻到底),配好封面,employee = 所在第一层不是「视频 / 原 / 横 / 1」这类的文件夹名;
    直接放在号文件夹(或只套了「视频」这种)的算「没分人」。名字带「已发 / 不能用」的文件夹不碰(见 _skip_dir)。
    report:给了就往里记「跳过了哪个文件夹几条」「哪个文件夹打不开」,界面上说给人听(不悄悄漏掉)。
    0 字节 / 打不开(路径太长)的视频照样列出来,skip 里写原因,不摆。"""
    vids: list[tuple[str, str]] = []                 # (视频路径, 员工)
    imgs: dict[str, list[tuple]] = {}                # 名字(norm) → [(同名图片, 员工, 原名)]
    tools: dict[str, list[tuple]] = {}               # 名字(norm) → [(封面工具的文件夹, 员工, 文件夹名)](横屏16x9.png / 竖屏9x16.png / 修改 (1).png)
    base = os.path.normpath(acc_dir)
    rep = report if report is not None else []
    # 号文件夹没有套在日期下面(11-05 起的放法):它里面别的天的日期文件夹(「剧讯幕后社\\11.4」)选那天才看
    flat = not (day_of(os.path.basename(base)) or day_of(os.path.basename(os.path.dirname(base))))
    for cur, dirs, files in os.walk(base, onerror=lambda e: rep.append(("打不开", getattr(e, "filename", "") or str(e), 0))):
        keep = []
        for d in sorted(dirs):
            if flat and cur == base and _is_date_dir(d) and day_of(d) != day_of(date):
                continue
            if _skip_dir(d, os.path.join(cur, d)):
                rep.append(("跳过", os.path.join(cur, d), _count_videos(os.path.join(cur, d))))
            else:
                keep.append(d)
        dirs[:] = keep
        rel = os.path.relpath(cur, base)
        parts = [] if rel == "." else rel.split(os.sep)
        tool = bool(parts) and _is_tool_dir(files)
        if tool:                                     # 封面工具的文件夹:文件夹名 = 标题;归谁看它上面几层(不算它自己)
            tools.setdefault(norm_name(parts[-1]), []).append((cur, _emp_of(parts[:-1], parts[-1]), parts[-1]))
        for f in files:
            stem, ext = os.path.splitext(f)
            e = ext.lower()
            if f.startswith(JUNK_PREFIX):
                continue
            if e in VIDEO_EXTS:
                vids.append((os.path.join(cur, f), _emp_of(parts, stem)))
            elif e in IMG_EXTS and not _TOOL_FILE.match(stem) and not (tool and stem.startswith(("原图", "_thumb", "横屏", "竖屏", "修改", "图片修改"))):
                imgs.setdefault(norm_name(stem), []).append((os.path.join(cur, f), _emp_of(parts, stem), stem))

    crowd: dict[str, int] = {}                       # 这个号里 norm 后同名的视频有几条
    for path, _e in vids:
        k = norm_name(os.path.splitext(os.path.basename(path))[0])
        crowd[k] = crowd.get(k, 0) + 1

    out = []
    for path, emp in vids:
        stem = os.path.splitext(os.path.basename(path))[0]
        n = norm_name(stem)
        same = imgs.get(n, [])
        crowded = crowd.get(n, 0) > 1
        p = _pick([c for c in same if c[0].lower().endswith((".png", ".webp"))], path, stem, emp, crowded)
        j = _pick([c for c in same if c[0].lower().endswith((".jpg", ".jpeg"))], path, stem, emp, crowded)
        t = _pick(tools.get(n, []), path, stem, emp, crowded)
        if not p and not t:
            # 兜底:视频名末尾带了 Windows 副本后缀「 (2)」「 (2) (2)」但封面文件夹没带,逐层剥离且确保没有不带后缀的同名视频抢封面
            cur_stem = stem
            while True:
                base_stem = _COPY_SUFFIX_RE.sub("", cur_stem).strip()
                if not base_stem or base_stem == cur_stem:
                    break
                cur_stem = base_stem
                base_n = norm_name(cur_stem)
                if base_n and crowd.get(base_n, 0) == 0:
                    same2 = imgs.get(base_n, [])
                    p = _pick([c for c in same2 if c[0].lower().endswith((".png", ".webp"))], path, cur_stem, emp, False)
                    t = _pick(tools.get(base_n, []), path, cur_stem, emp, False)
                    if p or t:
                        break
        png, jpg, vpng = (p[0] if p else ""), (j[0] if j else ""), ""
        if t and not (p and p[1] == emp and t[1] != emp):      # 工具文件夹优先;但它是别处(没分人)的、同名 png 就在本人这里,用本人的
            h, vv = covers_from_dir(t[0])
            png, vpng = h or png, vv
        v = Video(path=path, title=stem.strip(), account=account, employee=emp, date=date, png=png, jpg=jpg)
        v.vpng = vpng
        try:                                         # 0 字节(没拷完 / 坏的)、打不开(路径超过 260 字)的不摆
            if os.stat(path).st_size == 0:
                v.skip = "0 字节,视频是坏的(没拷完?),让员工重新放"
        except OSError:
            v.skip = "软件打不开这个文件(路径太长?),让员工把文件夹名 / 文件名改短"
        out.append(v)
    # 2026-12-10:若某目录保留了横屏原片、且在同目录「竖屏\」里有同名转好版，列表只认「竖屏\」那份（继承封面，不重复列原片）
    vert_by_orig: dict[tuple[str, str], Video] = {}
    for v in out:
        pdir = os.path.dirname(v.path)
        if os.path.basename(pdir) == "竖屏":
            parent_dir = os.path.normcase(os.path.dirname(pdir))
            stem_k = os.path.splitext(os.path.basename(v.path))[0].strip().casefold()
            vert_by_orig[(parent_dir, stem_k)] = v
    if vert_by_orig:
        kept = []
        for v in out:
            pdir = os.path.dirname(v.path)
            if os.path.basename(pdir) != "竖屏":
                k = (os.path.normcase(pdir), os.path.splitext(os.path.basename(v.path))[0].strip().casefold())
                vv = vert_by_orig.get(k)
                if vv is not None:
                    if not vv.png and v.png:
                        vv.png = v.png
                    if not vv.vpng and v.vpng:
                        vv.vpng = v.vpng
                    if not vv.jpg and v.jpg:
                        vv.jpg = v.jpg
                    continue
            kept.append(v)
        out = kept
    out.sort(key=lambda v: (v.employee, v.title, v.path))
    return out


def dup_key(v: Video) -> tuple[str, str]:
    """同号同名的判断:号 + 标题(去掉空格标点;全是表情去光了就用原标题)。"""
    return v.account, (norm_name(v.title) or v.title)


def mark_dups(videos: list[Video], prefer=None) -> int:
    """同一个号里标题一样的视频(员工放了两份:卓金凤13\\ 和 卓金凤14\\ 各一条、原\\ 和 横\\ 各一条…)只发一条,
    别的写上 skip。留哪条:prefer(v) 为真的(已经发了 / 摆了的)优先,再是有人名的、按人名和路径排第一的。
    已经有 skip 的(0 字节)不算数,免得坏的那条把好的挤掉。返回标了几条。"""
    first: dict = {}
    n = 0
    cnt: dict = {}
    for v in videos:
        if not v.skip:
            cnt[dup_key(v)] = cnt.get(dup_key(v), 0) + 1
    for v in sorted(videos, key=lambda v: (not (prefer and prefer(v)), v.employee == NO_EMP, v.employee, v.path)):
        if v.skip:
            continue
        k = dup_key(v)
        if k in first:
            v.skip = f"同一天有{cnt[k]}条同名"                 # 用户 2026-11-03:备注写短
            n += 1
        else:
            first[k] = v
    return n


def groups(videos: list[Video]) -> list[tuple[str, int]]:
    """一个号下面分几个人:[(员工, 条数)],「没分人」放最后。"""
    cnt: dict[str, int] = {}
    for v in videos:
        cnt[v.employee] = cnt.get(v.employee, 0) + 1
    return sorted(cnt.items(), key=lambda kv: (kv[0] == NO_EMP, kv[0]))


def emp_dir(acc_dir: str, emp: str) -> str:
    """员工文件夹(打开所在文件夹用);没分人 / 找不到就给号文件夹。"""
    if emp and emp != NO_EMP:
        for cur, dirs, _f in os.walk(acc_dir):
            for d in dirs:
                if d.strip() == emp:
                    return os.path.join(cur, d)
            break
    return acc_dir


_PURE_DAY_RE = re.compile(r"^\s*0*(\d{1,2})\s*(?:号|日)?(?:\s*([（(][^（）()]*[）)]))?\s*$")


def _resolve_archive_month_day(date: str) -> tuple[str, str]:
    """解析归档月份与目标文件夹名：
    - 已带月份（如 '12.16' / '12.16(50)'）→ 保持原样；
    - 纯日期（如 '16' / '16号' / '16(50)'）→ 按当前北京时间自动补月份（如 '12', '12.16'；月初挪月底自动算上个月）；
    - 认不出日期 → ('', date)。"""
    m = month_of(date)
    if m:
        return m, date
    dm = _PURE_DAY_RE.match(date or "")
    if dm:
        day_i = int(dm.group(1))
        if 1 <= day_i <= 31:
            from .config import bj_now
            now = bj_now()
            mon = now.month
            if now.day <= 5 and day_i >= 25:
                mon = 12 if mon == 1 else mon - 1
            tail = (dm.group(2) or "").strip()
            return str(mon), f"{mon}.{day_i}{tail}"
    return "", date


def archive_target(st, date: str) -> str:
    mon, folder = _resolve_archive_month_day(date)
    root = str(st.get("archive_root") or "").replace("{month}", mon or "?")
    return os.path.join(root, folder)


def move_flat(st, date: str, sent: list, on_file=None) -> tuple[int, list[str]]:
    """号文件夹直接放在素材文件夹下面的(11-05 起):没有日期文件夹可以整个挪,只挪已发的(连同封面)到
    归档\\<日期>\\<号文件夹>\\…,没发的留着明天接着发,号文件夹不动。sent = [(号文件夹, 视频)]。返回 (挪了几条, 挪不动的)。"""
    from .fsops import MoveError, move_tree, safe_move_file, unique
    from .redo import extras
    if not str(st.get("archive_root") or "").strip():
        raise MoveError("设置里「发完挪到」是空的,先填好再挪")
    dst = archive_target(st, date)
    n, errs = 0, []
    for acc_dir, v in sent:
        rel = os.path.relpath(os.path.dirname(v.path), acc_dir)
        to = os.path.normpath(os.path.join(dst, os.path.basename(acc_dir), rel))
        more = extras(v.path)
        try:
            safe_move_file(v.path, unique(os.path.join(to, os.path.basename(v.path))))
        except OSError as e:
            errs.append(f"{os.path.basename(v.path)}:{e}")
            continue
        n += 1
        if on_file:
            on_file(v.path)
        for p, _k, r in more:
            try:
                if os.path.isdir(p):
                    errs += move_tree(p, os.path.join(to, r))[1]
                else:
                    safe_move_file(p, unique(os.path.join(to, r)))
            except OSError as e:
                errs.append(f"{os.path.basename(p)}:{e}")
    return n, errs


def move_date(st, date: str, merge: bool = False, on_file=None) -> str:
    """把整个日期文件夹剪切到归档那里。目标已经有同名文件夹:merge=False 抛 FileExistsError(界面上问人);
    merge=True 把里面的东西挪进去(同名文件不覆盖,改名加 (2))。返回目标路径。
    一个文件一个文件挪(qe/fsops.move_tree):被占着的留在原处、报出来,不会两边各一份;关掉占用的再点一次接着挪。"""
    from .fsops import MoveError, move_tree
    src = os.path.join(st["material_root"], date)
    mon, _folder = _resolve_archive_month_day(date)
    if not mon:
        raise MoveError(f"「{date}」这个文件夹名认不出日期(要像 12.16 或 16 这样),没挪")
    if not str(st.get("archive_root") or "").strip():
        raise MoveError("设置里「发完挪到」是空的,先填好再挪")
    dst = archive_target(st, date)
    if not os.path.isdir(src):
        raise FileNotFoundError(src)
    if os.path.exists(dst) and not merge:
        raise FileExistsError(dst)
    n, errs = move_tree(src, dst, on_file=on_file)
    if errs:
        nl = "\n"
        raise MoveError(f"挪了 {n} 个文件,还有 {len(errs)} 个挪不动(留在原处,没有重复):{nl}" + nl.join(errs[:5]) +
                        (f"{nl}…" if len(errs) > 5 else "") + f"{nl}{nl}关掉占着的程序后再点一次「挪走」,会接着挪剩下的。")
    return dst