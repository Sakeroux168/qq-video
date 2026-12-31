"""接口发的 16 个号(游戏 / 动漫)的素材在哪(2026-10-15 用户说的 + 实地看过):

    X:\\知乎视频\\游戏视频\\<游戏名>--<号的昵称>\\<日期文件夹>\\*.mp4
    X:\\知乎视频\\动漫视频\\<号的昵称>\\<日期文件夹>\\*.mp4

- 日期文件夹叫法很杂:「10.14（星期三）」「10.15」「10.15(20)」「10.15（20）」 —— 只认开头的「月.日」。
- 号的文件夹里还有「不能用」「脏话」「不行」「已发」「游戏资讯」「1」之类,一概不碰(不是日期开头的都不碰)。
- 「2电竞赛事（腾讯系相关游戏赛事）」= 电竞情报馆,视频直接放在最外面(没有日期文件夹)—— 用「给号选文件夹」(picked)。
- 发完挪到 X:\\知乎视频\\内容查看\\<月>月发布视频\\企鹅号\\企鹅号软件发布\\(平铺;用户 2026-10-15 定的,设置里能改)。
"""
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

# 只认「10.15」「10.15(20)」「10.15（20）」「10.14（星期三）」「11.22未改比例」「12.17未改」「11.22（20）未改比例」「11.20(20）（未改比例）」「12.7 可发」「12.7（可发）」:
# 日期后面只能跟空白、括号说明、「未改(比例) / 已改(比例)」或「可发 / 能发」(中间可有空格);
# 仍严格排除「10.15已发」「10.15不能用」「10.15 脏话」「10.150」及括号里写着「待审核 / 正在处理 / 不能用」等的文件夹
DATE_RE = re.compile(
    r"^\s*(\d{1,2})\s*[.．]\s*(\d{1,2})(?![\d.．])"
    r"(?:\s*(?:[（(][^（）()]*[）)]|[未已]\s*改(?:\s*比\s*例)?|可\s*发|能\s*发))*\s*$"
)
_BLOCK_DIR_WORDS = (
    "待审核", "等审核", "待核对", "待检查", "待修改", "等改",
    "不能用", "已发", "脏话", "不行", "废片", "打回", "作废", "不要",
    "先别发", "别发", "不要发", "暂不发", "暂停", "别动", "先别动",
    "正在处理", "处理中", "整理中", "剪辑中", "上传中", "制作中", "下载中", "转码中",
    "未完", "未完成", "还没完", "没弄完", "缺封面", "无封面", "没封面",
)
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".wmv")

DEFAULT_ROOTS = [r"X:\知乎视频\游戏视频", r"X:\知乎视频\动漫视频"]
DEFAULT_ARCHIVE = r"X:\知乎视频\内容查看\{month}月发布视频\企鹅号\企鹅号软件发布"

JUNK_FILES = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
JUNK_DIR_NAMES = frozenset({".meowload", "__pycache__", "@eadir", ".trash", ".tmp"})
BACKUP_DIR_NAMES = frozenset({"横屏原片", "结尾原片", "水印原片", "广告原片", "重复删除"})


def is_junk_file(name: str) -> bool:
    """系统缓存 / 下载器临时文件(发完直接删,不挪进归档也不拦删目录)。"""
    low = (name or "").lower()
    return low in JUNK_FILES or low.startswith("._") or low.endswith((".tmp", ".part", ".crdownload"))


def is_removable_subdir(name: str) -> bool:
    """发空日期文件夹后可随手删掉的附属子目录:软件建的各类原片备份夹 + 已知缓存夹(如 .meowload)。"""
    n = (name or "").strip()
    if not n:
        return False
    return n in BACKUP_DIR_NAMES or n.lower() in JUNK_DIR_NAMES


def is_cleanable_vert_dir(path: str) -> bool:
    """判断「竖屏」子目录是否已发空可随手清理：
    只允许目录名正是「竖屏」、且里面已经没有任何视频文件、也没有任何未知的非空子文件夹
    （只剩软件建的 结尾原片/重复删除/.meowload、空子夹、系统垃圾或残留封面）。"""
    from .vertical import VERT_DIR
    if not path or os.path.basename(path.rstrip("\\/")) != VERT_DIR or not os.path.isdir(path):
        return False
    try:
        names = os.listdir(path)
    except OSError:
        return False
    for name in names:
        fp = os.path.join(path, name)
        if os.path.isdir(fp):
            if is_removable_subdir(name):
                continue
            try:
                if os.listdir(fp):
                    return False
            except OSError:
                return False
        elif os.path.isfile(fp):
            if os.path.splitext(name)[1].lower() in VIDEO_EXTS:
                return False
    return True


@dataclass
class ApiVideo:
    path: str
    title: str                  # = 文件名(不带后缀),旧软件就是这么发的(标题、简介都用它)
    account: str                # 号的昵称
    date: str                   # 「10.15」
    folder: str                 # 日期文件夹
    checks: dict = field(default_factory=dict)   # 发前检查的结果(checks.py 填)


def natural_key(s: str):
    """按数字大小排:「第2条」在「第10条」前面(审查:原来按字排,第10 跑到第1 后面、第2 前面)。"""
    return [(0, int(t), "") if t.isdigit() else (1, 0, t.lower()) for t in re.split(r"(\d+)", str(s or "")) if t]


def date_key(name: str) -> str:
    """「10.14（星期三）」「12.7 可发」→「10.14」「12.7」;不是日期开头、或备注含「待审核 / 正在处理 / 不能用」等拦截词的返回 ""。"""
    s = name or ""
    m = DATE_RE.match(s)
    if not m:
        return ""
    if any(w in s for w in _BLOCK_DIR_WORDS):
        return ""
    return f"{int(m.group(1))}.{int(m.group(2))}"


def nick_of_folder(name: str) -> str:
    """「CSGO--CSGO战神君」「三角洲---三角洲密探君」→「CSGO战神君」「三角洲密探君」;「国漫解说馆z」→ 原样。"""
    s = (name or "").strip()
    if re.search(r"[-—–]{2,}", s):
        return re.split(r"[-—–]{2,}", s)[-1].lstrip("-—– ").strip()
    return s


def account_folders(roots, known=None) -> dict[str, str]:
    """{号的昵称: 号的(第一个)文件夹}。要全部的用 account_folder_list。"""
    return {k: v[0] for k, v in account_folder_list(roots, known).items()}


def account_folder_list(roots, known=None) -> dict[str, list[str]]:
    """{号的昵称: [号的文件夹, …]}。根目录下名字带「--」的、或者下面有日期文件夹的,算一个号。
    known = 搬过来的号的昵称:给了就只认这些(「1疑似脏话」这种不是号的文件夹就不会混进来)。
    同一个号有两个文件夹(「CSGO--X」「CS2--X」/ 两个根目录各一个)都算,不悄悄丢一个。"""
    out: dict[str, list[str]] = {}
    by_folder = {}                                       # 账号管理里「素材文件夹」填的是完整文件夹名的(号名和文件夹里写的不一样时)
    by_prefix = {}                                       # 账号管理里填的是「--」前面前缀名的(如 source_name='光与夜之恋' 配 '光与夜之恋--光与夜心动剧场')
    if known is not None:
        try:
            from . import apiacc
            for a in apiacc.load():
                nk = a.get("nick")
                sn = str(a.get("source_name") or "").strip()
                if nk in known and sn:
                    by_folder[sn] = nk
                    by_prefix.setdefault(sn, nk)
        except Exception:
            by_folder, by_prefix = {}, {}
    def _scan_root(root: str) -> list[tuple[str, str]]:
        hits: list[tuple[str, str]] = []
        try:
            with os.scandir(root) as it:
                entries = sorted((e for e in it if e.is_dir()), key=lambda e: e.name)
        except OSError:
            return hits
        for e in entries:
            n, p = e.name, e.path
            nick = nick_of_folder(n)
            ns = n.strip()
            if known is not None and ns in by_folder and nick not in known:
                hits.append((by_folder[ns], p))
                continue
            if known is not None:
                if nick not in known:
                    # 兼容单横杠 / 多横杠 / 破折号结尾写法:「腾讯系FPS射击游戏-FPS射击游戏馆」「三角洲---三角洲密探君」
                    nick = next((k for k in known if re.search(r"[-—–]+" + re.escape(k) + r"$", ns)), nick)
                if nick not in known and re.search(r"[-—–]{2,}", ns):
                    # 兼容「前缀--简称」写法(如「光与夜之恋--光与夜心动剧场」匹配 source_name='光与夜之恋')
                    pref = re.split(r"[-—–]{2,}", ns)[0].strip()
                    if pref in by_prefix:
                        nick = by_prefix[pref]
                if nick in known:
                    hits.append((nick, p))
            elif "--" in n or any(date_key(x) for x in _subdirs(p)):
                hits.append((nick, p))
        return hits

    root_list = list(roots or [])
    if len(root_list) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(root_list))) as ex:
            chunks = list(ex.map(_scan_root, root_list))
    else:
        chunks = [_scan_root(r) for r in root_list]
    for hits in chunks:
        for nk, p in hits:
            out.setdefault(nk, []).append(p)
    return out


def _subdirs(p: str) -> list[str]:
    """用 os.scandir 一次取回子目录名（避免对 SMB 共享盘逐条再发 isdir 网络往返）。"""
    try:
        with os.scandir(p) as it:
            return [e.name for e in it if e.is_dir()]
    except OSError:
        return []


def dates(roots, known=None) -> list[str]:
    """所有号的日期文件夹合起来有哪些日子(并行 scandir 提速 + 支持跨年按真实时间排)。"""
    from .folders import md_sort_date
    folders = [f for fs in account_folder_list(roots, known).values() for f in fs]
    ds: set[str] = set()
    if len(folders) > 1:
        with ThreadPoolExecutor(max_workers=min(12, len(folders))) as ex:
            for subs in ex.map(_subdirs, folders):
                for x in subs:
                    k = date_key(x)
                    if k:
                        ds.add(k)
    else:
        for folder in folders:
            for x in _subdirs(folder):
                k = date_key(x)
                if k:
                    ds.add(k)

    def _dkey(d: str):
        sd = md_sort_date(d)
        return (0, sd.toordinal(), d) if sd is not None else (1, 0, d)
    return sorted(ds, key=_dkey)


def videos(roots, date: str, known=None, picked=None) -> list[ApiVideo]:
    """这一天每个号要发的视频(并发 scandir 扫描各号目录，大幅减少共享盘卡顿)。
    picked = {号: 文件夹}:手动给号选了文件夹的(像旧软件的「选择」),这个号就只发那个文件夹里的,不自动找。
    2026-12-24:查「今天」时，若同事懒得建日期夹直接把新视频散放在账号根目录（近 48 小时内入盘），一并自动认出来。"""
    import time
    from .config import bj_now
    picked = {k: v for k, v in (picked or {}).items() if v}
    now_bj = bj_now()
    today_md = f"{now_bj.month}.{now_bj.day}"
    now_ts = time.time()

    def _scan_acc(item: tuple[str, list[str]]) -> list[ApiVideo]:
        nick, folders = item
        if nick in picked:
            return []
        acc_out: list[ApiVideo] = []
        for folder in folders:
            for x in sorted(_subdirs(folder)):
                if date_key(x) == date:
                    acc_out += _videos_in(os.path.join(folder, x), nick, date)
            if date == today_md:
                for v in _videos_in(folder, nick, date):
                    try:
                        st_v = os.stat(v.path)
                        vt = max(float(st_v.st_mtime or 0.0), float(st_v.st_ctime or 0.0))
                        if -6 * 3600 <= (now_ts - vt) <= 48 * 3600:
                            acc_out.append(v)
                    except OSError:
                        pass
        return acc_out

    acc_items = list(account_folder_list(roots, known).items())
    out: list[ApiVideo] = []
    if len(acc_items) > 1:
        with ThreadPoolExecutor(max_workers=min(12, len(acc_items))) as ex:
            for chunk in ex.map(_scan_acc, acc_items):
                out.extend(chunk)
    else:
        for item in acc_items:
            out.extend(_scan_acc(item))

    if len(picked) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(picked))) as ex:
            for chunk in ex.map(lambda kv: _videos_in(kv[1], kv[0], date), picked.items()):
                out.extend(chunk)
    else:
        for nick, d in picked.items():
            out += _videos_in(d, nick, date)
    return out


def _videos_in(d: str, nick: str, date: str) -> list[ApiVideo]:
    from .vertical import VERT_DIR
    try:
        with os.scandir(d) as it:
            entries = list(it)
    except OSError:
        return []
    # 若同目录存在「竖屏」子文件夹，发视频时优先认「竖屏\」里的转好版，自动隐藏外面对应的横屏原片
    vmap: dict[str, tuple[str, str]] = {}      # stem.strip().casefold() -> (full_path, stem)
    has_vert_sub = any(e.name == VERT_DIR and e.is_dir() for e in entries)
    vdir = os.path.join(d, VERT_DIR)
    if has_vert_sub and os.path.basename(d.rstrip("\\/")) != VERT_DIR:
        try:
            with os.scandir(vdir) as vit:
                ventries = sorted((ve for ve in vit if ve.is_file()), key=lambda ve: natural_key(ve.name))
            for ve in ventries:
                vstem, vext = os.path.splitext(ve.name)
                if vext.lower() in VIDEO_EXTS and not ve.name.startswith("_处理中_"):
                    vmap.setdefault(vstem.strip().casefold(), (ve.path, vstem))
        except OSError:
            pass
    out = []
    used_v: set[str] = set()
    files = sorted((e for e in entries if e.is_file()), key=lambda e: natural_key(e.name))
    for e in files:
        n = e.name
        stem, ext = os.path.splitext(n)
        if ext.lower() in VIDEO_EXTS and not n.startswith("_处理中_"):
            k = stem.strip().casefold()
            if k in vmap:
                vp, vstem = vmap[k]
                used_v.add(k)
                out.append(ApiVideo(path=vp, title=vstem, account=nick, date=date, folder=d))
            else:
                out.append(ApiVideo(path=e.path, title=stem, account=nick, date=date, folder=d))
    for k, (vp, vstem) in vmap.items():
        if k not in used_v:
            out.append(ApiVideo(path=vp, title=vstem, account=nick, date=date, folder=d))
    return out


def pub_day() -> str:
    """今天(北京时间)= 发出去的那天,「10.17」这样。"""
    from .config import bj_now
    n = bj_now()
    return f"{n.month}.{n.day}"


def archive_dir(st, date: str = "", acc: dict | None = None) -> str:
    """发完挪到哪:企鹅号软件发布 / 发出去的日期(北京时间,用户 2026-10-17:「…/企鹅号软件发布/日期/各个账号/视频和封面」)
    / 游戏名(设置里勾了「按游戏分子文件夹」,默认勾)。{month} 也按发出去的那天算。
    date = 按哪天算(不给就是今天);设置里自己写了 {date} 的,就不再多加一层日期。"""
    day = date or pub_day()
    month = day.split(".")[0] if day else "?"
    tpl = str(st.get("api_archive") or DEFAULT_ARCHIVE)
    d = tpl.replace("{month}", month).replace("{date}", day)
    if "{date}" not in tpl:
        d = os.path.join(d, day)
    if acc is not None and st.get("api_archive_by_game", True):
        d = os.path.join(d, game_folder(acc))
    return d


def game_folder(acc: dict) -> str:
    """号的游戏名文件夹 = 旧软件「账号」那一栏(CSGO / DNF / 光与夜之恋 / 暗区突围 …,
    和用户在「企鹅号软件发布」下面自己建的子文件夹一样,2026-10-15 对过)。"""
    name = str(acc.get("source_name") or acc.get("nick") or "其它").strip()
    return re.sub(r'[<>:"/\\|?*]', "", name) or "其它"


def _move_one_with_covers(path: str, dest_dir: str) -> str:
    from .apicover import find_all
    from .fsops import safe_move_file, unique
    os.makedirs(dest_dir, exist_ok=True)
    covers = find_all(path)
    new = safe_move_file(path, unique(os.path.join(dest_dir, os.path.basename(path))))
    stem = os.path.splitext(os.path.basename(new))[0]
    for cover in covers:
        try:
            safe_move_file(cover, unique(os.path.join(dest_dir, stem + os.path.splitext(cover)[1])))
        except Exception:
            pass
    return new


def move_published(path: str, dest_dir: str) -> str:
    """发完把视频挪到「X月发布视频 / 企鹅号 / 企鹅号软件发布 / 日期 / 游戏名」,所有同名封面跟着挪(含末尾空格差异)。
    2026-12-10:若发的是「竖屏」子文件夹里转好的竖屏版，则：
    - 竖屏版（连封面）挪进 dest_dir\\竖屏\\；
    - 上一级目录对应的横屏原片（连封面）一并挪进 dest_dir\\；
    - 原「竖屏」子文件夹挪空后自动删掉空壳。
    重名加 (2)(封面跟视频用同一个新名字)。返回视频的新位置。
    走 fsops.safe_move_file:被占着就报错留在原处,不会原处和归档各一份;封面挪不动不算失败(视频已经挪了)。"""
    from .vertical import VERT_DIR, paired_orig
    src_dir = os.path.dirname(path)
    if os.path.basename(src_dir) == VERT_DIR:
        orig = paired_orig(path)
        new = _move_one_with_covers(path, os.path.join(dest_dir, VERT_DIR))
        if orig and os.path.isfile(orig):
            try:
                _move_one_with_covers(orig, dest_dir)
            except Exception:
                pass
        try:
            if os.path.isdir(src_dir) and not os.listdir(src_dir):
                os.rmdir(src_dir)
        except OSError:
            pass
        return new
    return _move_one_with_covers(path, dest_dir)