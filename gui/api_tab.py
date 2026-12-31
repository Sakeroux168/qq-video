"""「接口发(16个号)」页:游戏 / 动漫 16 个号,用企鹅号官方接口直接发(不用罐头)。

先检查(横屏 / 标题里有别的平台 / 话题问题)→ 横屏一键转竖、整理话题(写法固定规矩改 + 多个的 AI 留一个)/
批量改成指定话题(都能撤销)、平台名你自己改 → 发布:传视频 → 发布 → 发成了挪到「X月发布视频\\企鹅号\\企鹅号软件发布\\游戏名」,
记进「记录」。列表按号分组,每个号能收起 / 展开。

规矩(用户 2026-10-15):选了东西,下面每个按钮都只管选中的(选号 = 这个号全部);没选就管列表里看得见的全部。
发布永远要人点「发」确认(这个软件里没有自动发布)。
"""
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QThread, QTimer, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
                               QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
                               QSizePolicy, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from qe import apiacc, apisrc, audiocheck, checkline, checks, cropcheck, outrocheck, plan, sharp, titleclean, topic, vertical, wmstore
from qe.config import bj_now, bj_str, data_dir
from qe.records import pkey
from html import escape as html_escape

COLS = ["号 / 标题(= 文件名)", "画面", "要处理的", "状态", "检查"]
YELLOW, RED, GREEN, ORANGE = QColor("#fff3c4"), QColor("#ffd6d6"), QColor("#d9f2d9"), QColor("#ffd9a8")
GREY = QColor("#999999")
ROW = Qt.ItemDataRole.UserRole            # 视频那一行:存它在 self.videos 里的下标;号那一行:存 -1
NICK = Qt.ItemDataRole.UserRole + 1       # 号那一行:存号的昵称
CLEAR = "-"                               # emit(i, CLEAR):把这行的状态清掉(回到按检查结果显示)
PROGRESS = -2                             # emit(PROGRESS, 文字):发布进度,写在下面那行绿字里
def unsend_to_today(st, rec, row: dict) -> tuple[str, int]:
    """「改回没发」(16 个号页 / 数据记录页):视频连封面挪进今天该发的文件夹(审查 2026-10-26:原来挪回老日期文件夹,
    今天的页面看不到),记录改成没发成;补发以前哪天的给今天加 1 条额度。视频找不到也把记录改成没发,说清楚。
    返回 (提醒的话 或 "", 加了几条额度)。"""
    from qe import redo
    n = bj_now()
    out = {}
    new, why = redo.pull_back(st, rec, row, f"{n.month}.{n.day}", out)
    if why.startswith("找不到这个视频"):
        rec.mark_unsent(row["id"], "(人手动改回没发;视频没找到,要重发得自己放回去)")
        return "记录改成没发了,但视频没找到(要重发得自己把视频放进今天的文件夹)", 0
    if why:
        return why, 0
    return ";".join(out.get("warn") or []), out.get("room", 0)


EDU_TAG = "(教育号 · 只查不发)"                # 登录取钥匙名单里教育号的后缀(用户 2026-10-26)
FAILED = ("没发成", "没发:", "转竖屏失败")      # 「没发:号的密钥坏了」= 原来的「没轮到」


def friendly(e) -> tuple[str, str]:
    """出错 → (行里显示的大白话, 日志里写的:大白话 + 下一步)。原始报错放在鼠标悬停里。"""
    from qe.omapi import ApiError
    s = str(e)
    code = getattr(e, "code", "") if isinstance(e, ApiError) else ""
    if getattr(e, "fatal", False):
        return "没发成:号的密钥不对", "这个号的密钥不对或过期了 —— 去左下角「设置」里点「登录取钥匙…」,扫码登录这个号,软件会自己换上新钥匙"
    if code == "40023" or "invalid_file_upload" in s:
        return "没发成:平台不收这个文件", "平台不收这个视频文件(可能坏了 / 格式不对)—— 先双击打开看能不能播,重新导出再发"
    if "网络连不上" in s or "超时" in s:
        return "没发成:网断了", "网络有问题 —— 网好了再点「现在发布」,会接着发没发的(发过的不会重发)"
    if "标题" in s and ("长" in s or "字" in s):
        return "没发成:标题不合格", f"平台说标题不行({s})—— 右键「改标题」改短一点再发"
    # 11-03:X 盘(网络盘)断了,和平精英上分君 13 条全是「OSError: [Errno 22] Invalid argument」—— 读视频文件读不了
    # 11-09:QQ飞车漂移课堂一条「FileNotFoundError」,素材盘好好的 —— 软件读完列表以后,视频被人改短了名字(原来的名字超过 64 字),
    # 软件还拿老名字去读。文件夹还在、就这个文件没了 = 改名 / 挪走了,不是素材盘断了
    if isinstance(e, FileNotFoundError) and not _is_net_error(e):
        d = os.path.dirname(str(getattr(e, "filename", "") or ""))
        if d and os.path.isdir(d):
            return "没发成:视频找不到了(改名 / 挪走了?)", ("这条视频的文件名变了或者被挪走了(软件读完列表以后有人改了名?)—— "
                                                       "点「刷新」重新读一遍,再点「再发一次没发成的」")
    if isinstance(e, OSError) and not _is_net_error(e):
        return "没发成:视频读不了(素材盘断了?)", ("读不了视频文件,多半是素材盘(X 盘这种网络盘)断了 —— 在「此电脑」里双击打开素材盘,"
                                               "能打开了再点「再发一次没发成的」;盘好好的就双击视频看能不能播")
    return "没发成", s


def _is_net_error(e) -> bool:
    """requests 的网络错误也是 OSError,不能当成读不了文件。"""
    try:
        import requests
        return isinstance(e, requests.RequestException)
    except ImportError:
        return False


# 全页重编码工位池(转竖屏 / 模糊水印 / 剪广告 / 剪结尾共用):防止多个号同时跑把电脑拉死
ENCODE_SEM = threading.Semaphore(3)


def _take_encode_slot(emit, obj, stopped) -> bool:
    """拿一个编码工位;3 个工位全忙时先把这行写成「排队等电脑空位…」再等。停了返回 False。"""
    if ENCODE_SEM.acquire(blocking=False):
        return True
    emit(obj, "排队等电脑空位…")
    while not stopped():
        if ENCODE_SEM.acquire(timeout=0.25):
            return True
    return False


class Job(QThread):
    """在后台跑 fn(emit, stopped);emit(obj, 状态文字) 刷新那一行(obj 可为 Video 或行号),emit(-1, 文字) 写日志,emit(-2, 文字) 写进度。"""
    row = Signal(object, str)
    done = Signal(str)

    def __init__(self, fn, parent=None, kind: str = "", accounts=None, folders=None, title: str = "",
                 quiet: bool = False, gen: int = 0):
        super().__init__(parent)
        self.fn = fn
        self.kind = kind
        self.accounts = set(accounts or ())
        self.folders = set(folders or ())
        self.title = title
        self.quiet = quiet
        self.gen = gen
        self.on_done = None
        self.settled = False
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        try:
            msg = self.fn(lambda i, t: self.row.emit(i, t), self._stop.is_set)
            self.done.emit(msg or "")
        except Exception as e:
            self.done.emit(f"出错:{type(e).__name__}: {e}")


class _Taken(Exception):
    """要发的时候发现这个文件别的号已经发过 / 正在发(两个号手选了同一个文件夹)。"""


class _QuotaFull(Exception):
    """两台电脑加起来已经发到这个号今天的规定条数上限了。"""


def _num(x, default: int) -> int:
    """设置里手写坏了的数字(「5秒」)也不让发布按钮没反应。"""
    try:
        return int(float(str(x).strip().rstrip("秒")))
    except (TypeError, ValueError):
        return default


def _retry(fn, n: int = 3):
    """记录库偶尔被别的程序锁住:等一下再试几次。"""
    import sqlite3
    for k in range(n):
        try:
            return fn()
        except sqlite3.OperationalError:
            if k == n - 1:
                raise
            time.sleep(2)


def ask(parent, title: str, text: str, yes: str = "好", no: str = "先不", detail: str = "", default_no: bool = False,
        head: str = "", extra: str = "", on_extra=None, danger: bool = False, slide: bool = False) -> bool:
    """中文按钮的确认框(审查:Yes / No 是英文)。detail = 点「显示详细信息」才看得到的细节(确认框别太长)。
    head = 第一行红字加粗(要人一眼看到的:「现在马上发出去」「这次会自动点发布」);
    extra = 第三个按钮(比如「改成定时…」),点了调 on_extra(),返回 False;danger = 「好」那个按钮画红(会真发出去的);
    slide = True 时使用液态玻璃向右滑动确认弹窗(彻底防手滑/回车误触)。"""
    if slide:
        from gui.widgets import SlideConfirmDialog
        dlg = SlideConfirmDialog(
            parent, title, text, yes=yes, no=no, detail=detail,
            head=head, extra=extra, on_extra=on_extra, danger=danger,
        )
        dlg.exec()
        return dlg.confirmed_by_slide()
    box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.NoButton, parent)
    if head:
        import html
        box.setTextFormat(Qt.TextFormat.RichText)
        from gui.theme import cur
        box.setText(f'<p style="color:{cur()["danger"]};font-weight:bold">{html.escape(head)}</p>'
                    + html.escape(text).replace("\n", "<br>"))
    b_yes = box.addButton(yes, QMessageBox.ButtonRole.YesRole)
    if danger:
        b_yes.setObjectName("danger")
    b_extra = box.addButton(extra, QMessageBox.ButtonRole.ActionRole) if extra else None
    b_no = box.addButton(no, QMessageBox.ButtonRole.NoRole)
    if detail:
        box.setDetailedText(detail)
    box.setDefaultButton(b_no if default_no else b_yes)
    box.setEscapeButton(b_no)
    box.exec()
    if b_extra is not None and box.clickedButton() is b_extra and on_extra:
        on_extra()
    return box.clickedButton() is b_yes


class _SayBox:
    """定时发布没人看着:代替 QMessageBox,要弹的话写进日志(最后一句记在 last,定时没发成时说清楚为什么)。"""

    def __init__(self, say):
        self._say = say
        self.last = ""

    def information(self, _parent, title, text):
        self.last = f"{title}:" + str(text).replace("\n", " ")
        self._say("⚠ " + self.last)

    warning = information


class _DropTree(QTreeWidget):
    """支持直接把资源管理器里的文件夹拖到某个账号行松手导入(用户 2026-11-26 方向 C)。"""
    folderDropped = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    @staticmethod
    def _first_dir(mime) -> str:
        if not mime or not mime.hasUrls():
            return ""
        for u in mime.urls():
            p = u.toLocalFile()
            if p and os.path.isdir(p):
                return os.path.normpath(p)
        return ""

    def _nick_at(self, pos) -> str:
        it = self.itemAt(pos)
        if it is None:
            return ""
        if it.data(0, ROW) == -1:
            return str(it.data(0, NICK) or "")
        p = it.parent()
        return str(p.data(0, NICK) or "") if p is not None else ""

    def dragEnterEvent(self, e):
        if self._first_dir(e.mimeData()):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        pos = e.position().toPoint() if hasattr(e, "position") else e.pos()
        if self._first_dir(e.mimeData()) and self._nick_at(pos):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        pos = e.position().toPoint() if hasattr(e, "position") else e.pos()
        d = self._first_dir(e.mimeData())
        nick = self._nick_at(pos)
        if d and nick:
            e.acceptProposedAction()
            self.folderDropped.emit(nick, d)
        else:
            e.ignore()


class ApiTab(QWidget):
    _unsure_got = Signal(list)                    # 后台查「结果不明」的回来了:[(记录, probe_status 结果 或 None, 出错原因)]
    _unsure_repub_done = Signal(str)              # 后台自动重发某号结束:刷新该号状态与进度
    _cdup_ready = Signal(object, object)          # 后台算完内容指纹查重回主线程:(ckey, cdups)
    AUTO_UNSURE = True                            # 自动去企鹅号查「结果不明」(测试里关掉,免得拿假钥匙去调真接口)
    COVER_CHECK = True                            # 发之前看罐头里企鹅号登没登着(测试里关掉,免得连到这台电脑上真开着的罐头)

    def __init__(self, st, rec, say, parent=None):
        super().__init__(parent)
        self.st, self.rec, self._say_main = st, rec, say
        self.videos: list[apisrc.ApiVideo] = []
        self.state: dict[int, str] = {}           # 行号 → 状态文字(发布中 / 已发 / 没发成 …)
        self.why: dict[int, str] = {}             # 行号 → 原始报错(鼠标悬停看)
        self.items: dict[int, QTreeWidgetItem] = {}
        self.groups: dict[str, QTreeWidgetItem] = {}
        self.open_accounts: set[str] = set()      # 展开着的号(换日期 / 刷新后还展开着)
        self.cache: dict[str, tuple] = {}         # 检查结果:pkey(路径) → ((大小, 修改时间), checks);刷新 / 撤销后不用重新检查
        self.job: Job | None = None
        self.jobs: list[Job] = []
        self._gen: int = 0                        # 整表重读(load)代数:部分重刷不加代数
        self._id_row: dict[int, int] = {}         # id(Video) → 当前行号(支持别的号选文件夹重刷不影响正在跑的号)
        self._quiet = False
        self.ledger = topic.Ledger(data_dir() / "话题改名台账.json")
        self._auto = ""                           # 定时发布:"" / "等检查"(到点了,等自动检查做完)/ "发"(正在发)
        self._blocked: dict[str, int] = {}        # 这天可能整批放错了的号(像别的游戏的条数),人确认前整批不发
        self._dups: dict[int, str] = {}           # 重复的(发过同名的 / 同一天同名的):不发
        self._dup_ref: dict[int, str] = {}        # 内容指纹重复的那条“和谁一样”(放行确认框里给人看)
        self._cdup_cache_key = None               # (videos对象/未发路径列表/历史指纹版本号) → 避免 _update_sum 反复扫共享盘卡死 UI
        self._cdup_cache: dict[int, tuple[str, str]] = {}
        self._cdup_detail: dict[int, dict] = {}
        self._cdup_pending = None
        self._cdup_gen = 0
        self._cdup_ready.connect(self._on_cdup_ready)
        self._cdup_timer = QTimer(self)
        self._cdup_timer.setSingleShot(True)
        self._cdup_timer.setInterval(450)
        self._cdup_timer.timeout.connect(self._run_cdup_async)
        self._dirty_groups: set[str] = set()      # 后台逐条检查/发布时攒 600ms 统一刷新分组与汇总，避免 300+ 条把主线程卡死
        self._grp_timer = QTimer(self)
        self._grp_timer.setSingleShot(True)
        self._grp_timer.setInterval(600)
        self._grp_timer.timeout.connect(self._flush_dirty_groups)
        self._sent_keys: dict = {}
        from qe import gamecheck, longcheck
        gamecheck.configure(st)
        longcheck.configure(st)
        self._build()
        from gui.schedule import Scheduler
        self.sched = Scheduler(self.st, "api", self.say, self._sched_fire, self._sched_changed, self,
                               problem=self._sched_note, ready=lambda: not self._auto and not self.busy())
        self._notice0 = bool(((self.st.get("sched_notice") or {}).get("api") or {}).get("msg"))   # 打开时就有的才弹(含刚错过的)
        self._sched_changed()
        self.reload_dates()
        QTimer.singleShot(1500, self._pop_notice)     # 上次定时没开始 / 没发成:打开软件弹一次

    # ---------------- 界面 ----------------
    def _build(self):
        """用户 2026-10-18 选的「G 一键驾驶舱」:最上面一句大字(37 条可以发了)+ 大按钮;问题做成卡片,点了就处理;
        「看每个号的明细」点开才出列表(展开 / 收起有动画,记住上次)。按钮还是原来那些按钮,只是换了地方。"""
        from gui.widgets import Hero, MenuButton, PillDelegate, ProbCard, Segmented, StatCards
        v = QVBoxLayout(self)
        v.setContentsMargins(24, 18, 24, 14)
        v.setSpacing(12)
        self._gap = QWidget()                            # 明细收起时大字往下放一点(居中好看)
        self._gap.setFixedHeight(0)
        v.addWidget(self._gap)
        self.hero = Hero(open_=False)
        m = self.hero.meta
        m.addWidget(QLabel("要发哪天的:"))
        self.c_date = QComboBox()
        self.c_date.setMinimumWidth(130)
        self.c_date.currentIndexChanged.connect(self.load)
        m.addWidget(self.c_date)
        self.b_reload = b = QPushButton("刷新")
        b.setObjectName("link")
        b.setToolTip("重新读一遍素材文件夹(F5)")
        b.clicked.connect(self.reload_dates)
        m.addWidget(b)
        self.lab = QLabel("")
        self.lab.setObjectName("heroMeta")
        self.lab.setMaximumWidth(380)
        m.addWidget(self.lab)
        self.b_pick = b = QPushButton("给号选文件夹…")
        b.setObjectName("link")
        b.setToolTip("像旧软件的「选择」:手动给一个号挑这天要发的文件夹(比如电竞情报馆的「2电竞赛事」)。\n"
                     "选了以后这个号这天只发那个文件夹里的视频,不再自动找。右键列表里的号 / 视频也能选 / 取消。")
        b.clicked.connect(lambda: self.pick_folder())
        m.addWidget(b)
        self.b_workers = b = QPushButton("算力节点")
        b.setObjectName("link")
        b.setToolTip("查看局域网纯后台算力子端（空置电脑 / 同事电脑），一键生成免安装子端包或按账号指派节点。")
        b.clicked.connect(self.open_workers)
        m.addWidget(b)
        self._worker_timer = QTimer(self)
        self._worker_timer.timeout.connect(self._refresh_worker_badge)
        self._worker_timer.start(4000)
        self._refresh_worker_badge()
        self.b_prev = b = QPushButton("")                # 「昨天 10.20 还剩 6 条没发 · 看看」(打开默认选今天以后,昨天剩的单独说)
        b.setObjectName("link")
        b.setProperty("tone", "warn")
        b.clicked.connect(lambda: self.set_day(self._prev[0]) if getattr(self, "_prev", None) else None)
        b.hide()
        m.addWidget(b)
        # 大按钮那一排:定时离「现在发布」远一点(用户 2026-10-17 想定时点成了发布,10 条提前发出去只能去后台删)
        a = self.hero.acts
        self.b_sched = QPushButton("到点自动发…")
        self.b_sched.setObjectName("pill")
        self.b_sched.setMinimumHeight(36)
        self.b_sched.setToolTip("选哪天的素材、几点开始:到点软件自己点「发布」(全部,不管选中),发到完为止。\n"
                                "话题、标准竖屏先处理好;到点还有问题的不发。电脑别关机,软件和创作罐头开着(传封面要用罐头)。")
        self.b_sched.clicked.connect(self.schedule_clicked)
        a.addWidget(self.b_sched)
        self.lab_sched = QLabel("")
        self.lab_sched.setObjectName("warnText")
        self.lab_sched.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lab_sched.mousePressEvent = self._ack_notice
        a.addWidget(self.lab_sched)
        a.addSpacing(28)
        self.b_unsel = QPushButton("")                  # 选中了东西时出来:「选中 1 条 × 取消选中」(老手 / 新员工试用 2026-10-21)
        self.b_unsel.setObjectName("pill")              # 和「到点自动发…」一样的圆胶囊,橙色字
        self.b_unsel.setProperty("sel", True)
        self.b_unsel.setToolTip("现在只管选中的;点一下(或按 Esc)取消选中,按钮回到管全部")
        self.b_unsel.clicked.connect(lambda: self.tree.clearSelection())
        self.b_unsel.hide()
        a.addWidget(self.b_unsel)
        self.b_pub = QPushButton("现在发布")
        self.b_pub.setMinimumHeight(40)
        self.b_pub.setObjectName("primary")          # 主题里给它主色(gui/theme.py)
        self.b_pub.setToolTip("没有问题的(竖屏、标题里没别的平台、话题对、没发过的)用接口发出去;有问题的不发。点了会先弹框确认。\n"
                              "发成了挪到「X月发布视频\\企鹅号\\企鹅号软件发布\\游戏名」(设置里能改)。")
        self.b_pub.clicked.connect(lambda: self.run_publish())
        a.addWidget(self.b_pub)
        self.b_stop = QPushButton("停")
        self.b_stop.setObjectName("danger")
        self.b_stop.setMinimumHeight(34)
        self.b_stop.clicked.connect(self.stop)
        a.addWidget(self.b_stop)
        self._head = QWidget()                           # 大字 + 卡片 + 「看明细」:收起时收在中间一栏(用户 2026-10-18:铺满太散,高级感没了)
        # 发布进度(用户 2026-10-19 选的 B):纸飞机进度条 + 每秒网速 + 正在发哪条 + 成功 / 没发成 + 还要多久;平时藏着
        from gui.widgets import BusyDots, PubStrip
        self.pub_strip = PubStrip()
        self.hero.extra.addWidget(self.pub_strip)
        self.dots = BusyDots()
        self.dots.hide()
        self.hero.meta.addWidget(self.dots)
        self._pub = None
        self._fun = ""
        self._pub_timer = QTimer(self)
        self._pub_timer.setInterval(1000)                # 每秒量一次网速
        self._pub_timer.timeout.connect(self._pub_tick)
        self._fun_timer = QTimer(self)
        self._fun_timer.setInterval(7000)                # 小字 7 秒换一句
        self._fun_timer.timeout.connect(self._fun_next)
        # 「结果不明」的自己去企鹅号查(用户 2026-10-26,选了 B):每分钟看一眼,到时候的去查
        self._unsure_last: dict[int, float] = {}         # 记录 id → 上次查的时间
        self._unsure_hint: dict[str, str] = {}           # pkey → 提示(「后台没找到,多半没发上」)
        self._unsure_retries: dict[str, int] = {}        # pkey → 本次运行期间已自动重发次数（防新行重置计数）
        self._unsure_thread = None
        self._unsure_got.connect(self._unsure_apply)
        self._unsure_repub_done.connect(lambda nk: self._refresh_accounts({nk}) if nk else None)
        self._unsure_timer = QTimer(self)
        self._unsure_timer.setInterval(60_000)
        self._unsure_timer.timeout.connect(lambda: self.check_unsure())
        if self.AUTO_UNSURE:
            self._unsure_timer.start()
        hv = QVBoxLayout(self._head)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.setSpacing(14)
        hv.addWidget(self.hero)
        v.addWidget(self._head)

        # 问题卡片:问题和处理它的按钮放一起(原来一排 8 个按钮一样大,不知道点哪个)
        self.b_check = MenuButton("检查")              # 鼠标挪上去弹出:普通检查 / 高级检查(用户 2026-10-16)
        self.b_check.setToolTip("普通检查:是不是竖屏、标题里有没有别的平台的名字、话题对不对(换日期 / 刷新会自动做)。\n"
                                "高级检查:再查一遍有没有别的平台的水印 / 广告图标(B站、抖音、快手、得物、转转 …),慢一些。")
        self.b_check.add("普通检查", lambda: self.run_check(),
                         "竖屏、标题里的平台名、话题。换日期 / 刷新以后会自动做")
        self.b_check.add("高级检查(再查水印)", lambda: self.run_check(deep=True),
                         "普通检查 + 查水印 / 广告图标。普通检查过的只查水印;查过水印、文件没变的不再查")
        self.b_check.add("查口播广告", lambda: self.run_ads(),
                         "把视频里说的话转成文字,找「点击下方链接」「扫码」「得物」这类广告词,标出第几秒。转过的不再转")
        self.b_vert = QPushButton("转标准竖屏")
        self.b_vert.setToolTip("横屏、偏方(3:4 / 正方形)的转成标准竖屏 1080×1920:上下黑边、中间原画面。\n"
                               "原片保留在原目录，转好的放进同目录「竖屏」文件夹里发布；发完后原片与竖屏一起挪到归档。")
        self.b_vert.clicked.connect(lambda: self.run_vertical())
        self.b_blur = MenuButton("去水印 / 广告")
        self.b_blur.setToolTip("查到的水印糊掉、查到的口播广告剪掉。原片都留着(「水印原片」「广告原片」),不删。")
        self.b_blur.add("模糊水印", lambda: self.run_blur(),
                        "高级检查查到水印的,把水印那块糊掉(只糊水印出现的那几段)。原片挪进同文件夹的「水印原片」")
        self.b_blur.add("剪掉口播广告", lambda: self.run_cut(),
                        "查口播广告查到的那几句剪掉(前后各多剪 0.3 秒)。原片挪进同文件夹的「广告原片」")
        self.b_topic = QPushButton("整理标题")
        self.b_topic.setToolTip("一键把标题弄干净:\n· 莫名其妙的乱码尾巴(一长串数字英文符号)、「@某某 / @某平台」那段删掉,不用 AI;\n· 话题写法不对的(结尾空格、「# 话题」「##话题」、话题前粘的 n、重复的)按固定规矩改,不用 AI;\n"
                                "· 挂了好几个话题的,AI 挑最好搜的留一个(游戏 / 剧 / 电影 / 动漫名优先)。\n改文件名,同名封面跟着改。能撤销。")
        self.b_topic.clicked.connect(lambda: self.run_topic())
        self.b_settopic = QPushButton("批量改话题…")
        self.b_settopic.setToolTip("话题全换成你填的那一个,比如填「英雄联盟」→ 结尾变成 #英雄联盟。原来没话题的就接在后面。能撤销。\n"
                                   "这个必须先选(选号 = 这个号全部),免得把别的游戏 / 动漫的号也改了。")
        self.b_settopic.clicked.connect(lambda: self.set_topic())
        self.b_undo = QPushButton("撤销上次改名")
        self.b_undo.clicked.connect(self.undo_topic)
        cards = QHBoxLayout()
        cards.setSpacing(10)
        self.card_v = ProbCard("rotate", "横屏 / 偏方", [self.b_vert])
        from gui.widgets import help_dot
        self.card_v.add_help("偏方")
        self.b_dupname = QPushButton("处理重名")
        self.b_dupname.setToolTip("重名的(发过同名 / 同一天有几条同名):AI 照原标题改一个意思相近的新标题,先给你看,点「改」才改。\n"
                                  "确实是重复的视频:点一下那条,按键盘 Delete 删掉(挪进「重复删除」文件夹)。")
        self.b_dupname.clicked.connect(lambda: self.run_dupname())
        self.card_t = ProbCard("tag", "标题 / 话题", [self.b_topic, self.b_dupname])
        self.card_w = ProbCard("scan", "水印 / 口播广告", [self.b_check, self.b_blur])
        for c in (self.card_v, self.card_t, self.card_w):
            cards.addWidget(c, 1)
        hv.addLayout(cards)
        # 封面传不上(用户 2026-11-03;2026-12-29 支持独立网页传封面,彻底摆脱创作罐头):亮红提醒,不弹窗;平时藏着
        self.b_cov_login = QPushButton("登录独立网页…")
        self.b_cov_login.setToolTip("打开专属浏览器，用任意一个企鹅号扫码登录一次，全部 16+ 个接口号通用，不用开创作罐头")
        self.b_cov_login.clicked.connect(self._login_cover_and_retry)
        self.b_cov_retry = QPushButton("登好了,接着发")
        self.b_cov_retry.clicked.connect(lambda: self.run_publish(self._cov_rows()))
        self.b_cov_skip = QPushButton("这次不要封面,直接发")
        self.b_cov_skip.clicked.connect(self._publish_no_cover)
        self.card_cov = ProbCard("warn", "", [self.b_cov_login, self.b_cov_retry, self.b_cov_skip])
        self.card_cov.hide()
        self._cov_only = None                            # 亮红那次点「现在发布」时发的是哪些(右键只发某个号的)
        self._nocover_once = False                       # 「这次不要封面」:只管下一次发布
        hv.addWidget(self.card_cov)
        # 发完查到的黑封面(用户 2026-11-06:我好去修改);平时藏着
        self.b_black = QPushButton("看看是哪几条")
        self.b_black.clicked.connect(lambda: self.window().show_black())
        self.card_black = ProbCard("warn", "", [self.b_black])
        self.card_black.hide()
        hv.addWidget(self.card_black)
        # 字幕被裁(用户 2026-11-07:检测出来,打回去让同事重找);平时藏着
        self.b_crop = QPushButton("打回")
        self.b_crop.setToolTip("视频连封面挪进素材盘的「打回视频\\账号名」文件夹,你再跟同事说重新处理")
        self.b_crop.clicked.connect(lambda: self.crop_back())
        self.card_crop = ProbCard("warn", "", [self.b_crop])
        self.card_crop.hide()
        hv.addWidget(self.card_crop)
        # 结尾求关注 / 别人账号 / 二维码(用户 2026-11-16:剪前给人看、剪完照样发,原片留底);平时藏着
        self.b_outro = QPushButton("剪掉结尾")
        self.b_outro.setToolTip("先给你看截帧和剪切时间,确认后把求关注那几秒剪掉;原片挪进旁边的「结尾原片」")
        self.b_outro.clicked.connect(lambda: self.cut_outro())
        self.card_outro = ProbCard("warn", "", [self.b_outro])
        self.card_outro.hide()
        hv.addWidget(self.card_outro)
        # 清晰度 / 字幕被裁 / 结尾求关注查到哪了 + 手动再查一次(用户 2026-11-07:我要知道他有没有过这道工序,也要能自己让它再查)
        ck = QHBoxLayout()
        self.lab_check = QLabel("")
        self.lab_check.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        ck.addWidget(self.lab_check, 1)
        self.b_recheck = QPushButton("重新检查")
        self.b_recheck.setToolTip("不管查没查过,再查一遍清晰度、字幕被裁和结尾求关注。跟着选中走,没选管全部。你点过「没问题」的还算数。")
        self.b_recheck.clicked.connect(lambda: self.recheck())
        self.b_recheck.hide()
        ck.addWidget(self.b_recheck)
        hv.addLayout(ck)
        self._recheck_paths: set[str] = set()            # 人点了「重新检查」、还没查到的
        self._ck_cfg = None
        self._check_timer = QTimer(self)                 # 一条一条刷的时候攒一下再算
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(300)
        self._check_timer.timeout.connect(self._check_line)

        self.b_detail = QPushButton("")
        self.b_detail.setObjectName("toggle")
        self.b_detail.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_detail.clicked.connect(lambda: self.set_detail(self.detail.isHidden()))
        hv.addWidget(self.b_detail, 0, Qt.AlignmentFlag.AlignHCenter)

        # ---------- 明细(点「看每个号的明细」才出来) ----------
        self.detail = QWidget()
        dv = QVBoxLayout(self.detail)
        dv.setContentsMargins(0, 0, 0, 0)
        dv.setSpacing(8)
        self.cards = StatCards([("all", "这天的视频"), ("ok", "能发"), ("bad", "要处理"), ("sent", "已发"), ("accs", "今天达标")],
                               clickable=("bad", "ok"))
        self.cards.clicked.connect(self._card_clicked)
        self.cards.hide()                                # 数字都在大字和「全部 / 要处理 / 能发 / 已发」上了
        dv.addWidget(self.cards)
        view = QHBoxLayout()
        view.setSpacing(8)
        self.seg = Segmented([("all", "全部"), ("bad", "要处理"), ("ok", "能发"), ("sent", "已发")])
        self.seg.changed.connect(self._seg_changed)
        view.addWidget(self.seg)
        from gui.widgets import help_dot
        view.addWidget(help_dot("要处理"))
        self.k_undone = QPushButton("只看没发完的号")
        self.k_undone.setObjectName("toggle")
        self.k_undone.setCheckable(True)
        self.k_undone.setToolTip("发完的号(能发的都发了 / 今天发够了)先藏起来;发完的号本来就沉在最下面")
        self.k_undone.toggled.connect(lambda _on: self._apply_filter())
        view.addWidget(self.k_undone)
        self.k_bad = QCheckBox("只看有问题的")
        self.k_bad.setToolTip("只显示要处理的(横屏 / 标题有别的平台 / 话题问题 / 没发成 / 结果不明)")
        self.k_bad.toggled.connect(self._kbad_toggled)
        self.k_bad.hide()                                # 就是「要处理」那一格
        view.addWidget(self.k_bad)
        view.addStretch(1)
        self.lab_sum = QLabel("")
        self.lab_sum.setObjectName("muted")
        view.addWidget(self.lab_sum)
        self.e_find = QLineEdit()
        self.e_find.setObjectName("search")
        self.e_find.setPlaceholderText("搜标题…(Ctrl+F)")
        self.e_find.setClearButtonEnabled(True)
        self.e_find.setMaximumWidth(220)
        self.e_find.textChanged.connect(lambda t: (None if t.strip() else self.tree.clearSelection(), self._apply_filter()))
        view.addWidget(self.e_find)
        self.b_more = MenuButton("更多")
        self.b_more.setToolTip("不常用的:全部展开 / 收起、批量改话题、撤销上次改名")
        self.b_more.menu_.aboutToShow.connect(self._more_menu)
        view.addWidget(self.b_more)
        dv.addLayout(view)

        panel = QFrame()
        panel.setObjectName("panel")
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(1, 1, 1, 1)
        self.tree = _DropTree()
        self.tree.folderDropped.connect(self._apply_pick)
        self.tree.setColumnCount(len(COLS))
        self.tree.setHeaderLabels(COLS)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setToolTip("点号前面的小三角(或双击号)展开 / 收起;按住 Ctrl / Shift 多选;选中号 = 选中这个号的全部视频。\n"
                             "点账号后面的「导入 ▾」快速选文件夹,或直接把文件夹拖到对应账号行松手导入。\n"
                             "双击一条视频:打开它所在的文件夹。右键:检查 / 整理标题 / 改标题 / 发布 / 换文件夹。")
        self.tree.itemDoubleClicked.connect(self._double)
        self.tree.itemExpanded.connect(lambda it: self._remember(it, True))
        self.tree.itemCollapsed.connect(lambda it: self._remember(it, False))
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.setUniformRowHeights(False)          # 号那一行高一点(头像)、视频那一行矮一点
        self.tree.setAnimated(True)
        self.tree.setIndentation(20)
        from gui.widgets import ApiTreeDelegate
        self.tree.setItemDelegate(ApiTreeDelegate(self.tree))
        hh = self.tree.header()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hh.setStretchLastSection(False)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        for i, wd in ((1, 96), (2, 250), (3, 230), (4, 260)):
            self.tree.setColumnWidth(i, wd)
        pl.addWidget(self.tree)
        dv.addWidget(panel, 1)

        # 这次管哪些(绿字)+ 取消选择 + 最近一句日志
        scope = QHBoxLayout()
        self.lab_scope = QLabel("")
        self.lab_scope.setObjectName("scope")
        self.lab_scope.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        scope.addWidget(self.lab_scope, 3)
        self.b_clear = QPushButton("取消选择")
        self.b_clear.setToolTip("不选了:下面的按钮回到管全部(Esc)")
        self.b_clear.clicked.connect(self.tree.clearSelection)
        scope.addWidget(self.b_clear)
        self.lab_last = QLabel("")
        self.lab_last.setObjectName("muted")
        self.lab_last.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        scope.addWidget(self.lab_last, 2)
        self.b_log = QPushButton("展开日志")
        self.b_log.setObjectName("link")
        self.b_log.clicked.connect(self._toggle_log)
        scope.addWidget(self.b_log)
        dv.addLayout(scope)
        self.logbox = QPlainTextEdit()
        self.logbox.setObjectName("log")
        self.logbox.setReadOnly(True)
        self.logbox.setMaximumBlockCount(3000)
        self.logbox.setMaximumHeight(200)
        self.logbox.hide()                               # 平时只露最近一句(体验报告:日志太占地方),「展开日志」看全
        dv.addWidget(self.logbox)
        v.addWidget(self.detail, 1)
        self._filler = QWidget()                         # 明细收起时把上面的东西顶在上面
        v.addWidget(self._filler, 1)
        self.tree.itemSelectionChanged.connect(self._update_scope)
        self.on_badge = None                             # 主窗口给:左边导航「16 个号」后面的数字
        self.set_detail(bool(self.st.get("api_detail_open", False)), animate_=False)

        # 快捷键
        for key, owner, fn in (("F5", self, self.reload_dates),
                               ("Ctrl+F", self, lambda: (self.set_detail(True), self.e_find.setFocus(), self.e_find.selectAll())),
                               ("Escape", self.tree, self.tree.clearSelection),
                               ("Delete", self.tree, self.delete_dups),   # 用户 2026-11-03
                               ("F2", self.tree, self._edit_current)):
            sc = QShortcut(QKeySequence(key), owner)
            sc.activated.connect(fn)
        self._busy(False)

    def set_detail(self, on: bool, animate_: bool = True):
        """看每个号的明细 / 收起:大字区跟着变大变小,列表从下面拉开(用户 2026-10-18 要丝滑)。"""
        from gui.widgets import animate, slide
        on = bool(on)
        if self.st.get("api_detail_open", False) != on:
            self.st["api_detail_open"] = on
        self.hero.set_open(on, animate_=animate_)
        self._filler.setVisible(not on)
        self._head.layout().setSpacing(14 if on else 30)
        self.lab.setVisible(on)                          # 收起时上面只留日期:一长串说明 / 给号选文件夹 展开才露(「更多」里也有)
        self.b_pick.setVisible(on)
        self.b_pub.setMinimumHeight(40 if on else 50)
        self.b_sched.setMinimumHeight(36 if on else 46)
        self.b_stop.setMinimumHeight(36 if on else 46)
        self.b_stop.setMinimumWidth(72 if on else 96)
        self._fit_head()
        if animate_ and self.isVisible():
            slide(self.detail, on)
            animate(self._gap, "gap", self._gap.height(), 0 if on else self._gap_h(), 360, lambda h: self._gap.setFixedHeight(int(h)))
        else:
            self.detail.setVisible(on)
            self._gap.setFixedHeight(0 if on else self._gap_h())
        self._detail_text()

    # ---------------- 发布进度(大字区下面那块) ----------------
    @staticmethod
    def _net_sent():
        """整台电脑一共往外传了多少字节(用户 2026-10-19 选的:每秒量整台电脑,别的程序在传也会算进去)。"""
        try:
            import psutil
            return psutil.net_io_counters().bytes_sent
        except Exception:
            return None

    def _pub_begin(self, total: int):
        from gui.widgets import fun_line
        self._pub = {"total": total, "done": 0, "ok": 0, "fail": 0, "t0": time.time(), "cur": None, "pct": "", "end": False}
        self._net = (self._net_sent(), time.time())
        s = self.pub_strip
        s.track.done = False
        s.track._set(0)
        s.track.set_running(True)
        s.spark.vals = []
        s.set_speed(None)
        s.set_numbers(0, 0, "准备上传第一条…", "算一下要多久…")
        self.hero._extra_w.show()
        self.dots.show()
        self._fun = fun_line()
        self._pub_timer.start()
        self._fun_timer.start()

    def _pub_progress(self, t: str):
        import re
        p = self._pub
        m = re.match(r"正在发 (\d+)/(\d+) · 成功 (\d+) · 没发成 (\d+)", t or "")
        if not p or p["end"] or not m:
            return
        p["done"], p["total"], p["ok"], p["fail"] = (int(x) for x in m.groups())
        self.pub_strip.track.set_value(p["done"] / max(1, p["total"]))
        self._pub_show()

    def _pub_show(self):
        p = self._pub
        cur = ""
        i = self._row_of(p.get("cur"))
        if i is not None:
            v = self.videos[i]
            title = v.title if len(v.title) <= 16 else v.title[:16] + "…"
            cur = f"正在发 <b>{html_escape(v.account)}</b> · 《{html_escape(title)}》 {p.get('pct', '')}"
        if p["done"]:
            rem = (time.time() - p["t0"]) / p["done"] * (p["total"] - p["done"])
            eta = "不到 1 分钟" if rem < 60 else f"还要大约 {round(rem / 60)} 分钟"
        else:
            eta = "算一下要多久…"
        self.pub_strip.set_numbers(p["ok"], p["fail"], cur or "准备上传…", eta)

    def _pub_tick(self):
        """每秒:量一次网速、更新正在发哪条 / 还要多久。"""
        if not self._pub or self._pub["end"]:
            return
        now, (b0, t0) = time.time(), self._net
        b = self._net_sent()
        if b is not None and b0 is not None and now > t0:
            self.pub_strip.set_speed((b - b0) / (now - t0) / 1024 / 1024)
        self._net = (b, now)
        self._pub_show()

    def _fun_next(self):
        from gui.widgets import fade_in, fun_line
        if not self._pub or self._pub["end"]:
            return
        self._fun = fun_line()
        self.hero.sub.setText(self._fun)
        fade_in(self.hero.sub, 450)

    def _pub_end(self, msg: str):
        p = self._pub
        if not p or p["end"]:
            return
        p["end"] = True
        self._pub_timer.stop()
        self._fun_timer.stop()
        self.dots.hide()
        s = self.pub_strip
        s.track.set_running(False)
        s.track.done = p["fail"] == 0 and p["done"] >= p["total"]
        s.track.set_value(p["done"] / max(1, p["total"]))
        s.set_speed(None)
        mins = (time.time() - p["t0"]) / 60
        took = "用时不到 1 分钟" if mins < 1 else f"用时 {round(mins)} 分钟"
        if "停下了没发" in msg:
            line = "停好了,发过的都记着呢"
        elif p["fail"]:
            line = "差一点点全中,没发成的再点一下「再发一次没发成的」就好"
        else:
            line = "全部收工,今天也很高效"
        s.set_numbers(p["ok"], p["fail"], line, took)
        if p["ok"]:
            try:
                from qe import wecom_sheet as _ws
                _ws.schedule_auto_fill(self.st, self.rec)
            except Exception:
                pass
        if p["ok"] and self.isVisible():
            from gui.widgets import Confetti
            Confetti(self.hero)                         # 发完撒一把彩带

    def _spill(self, nick: str, emit=None, only_day: str = "") -> int:
        """这个号今天发够了:列表里它还没发的(没发过 / 没发成的)连同同名封面挪到明天的日期文件夹(没有就建,和这天的放一起)。
        手选的是号的总文件夹(没有日期)的,挪进它里面明天的日期文件夹;别的手选文件夹不挪。only_day = 只挪这个日期文件夹里的(打开页面时自动挪用)。返回挪了几条。"""
        tmr = plan.tomorrow_folder()
        n = 0
        # 用户 2026-10-27:「既然今天的发完了,赶紧搞到明天的文件夹去呗,在这里占着多难看」——
        # 手选的是号的总文件夹(视频直接放在里面、没有日期文件夹,DNF 那种)也挪:挪进 号文件夹\<明天>(明天页面自动认得出)
        acc_dirs = {os.path.normcase(os.path.normpath(x)) for x in
                    apisrc.account_folder_list(self.roots(), self.known()).get(nick, [])}
        for i, v in enumerate(self.videos):
            if v.account != nick or self.state.get(i, "").startswith("已发") or self.rec.status_of(v.path) or not os.path.isfile(v.path):
                continue
            d = os.path.dirname(v.path)
            dk = apisrc.date_key(os.path.basename(d))
            if not dk and os.path.normcase(os.path.normpath(d)) in acc_dirs:
                dst = os.path.join(d, tmr)                # 号的总文件夹:明天的放进它里面的日期文件夹
            elif not dk or (only_day and dk != only_day) or os.path.basename(d) == tmr:
                continue
            else:
                dst = os.path.join(os.path.dirname(d), tmr)
            try:
                stem = os.path.splitext(os.path.basename(v.path))[0].strip()
                covers = [os.path.join(d, x) for x in os.listdir(d)          # 同名封面:名字前后多个空格也认(2026-10-20 实测有)
                          if os.path.splitext(x)[1].lower() in (".jpg", ".jpeg", ".png", ".webp") and os.path.splitext(x)[0].strip() == stem]
                for f in [v.path] + covers:
                    plan.move_noclobber(f, dst)
                n += 1
                if emit:
                    emit(v, f"挪到明天({tmr})")
            except OSError as e:
                (emit or (lambda *_a: None))(-1, f"「{v.title}」挪不到明天的文件夹:{e}")
        if n:
            (emit or (lambda _i, m: self.say(m)))(-1, f"「{nick}」今天发够规定条数了,还没发的 {n} 条挪到明天的文件夹 {tmr}")
        return n

    def _auto_spill(self) -> bool:
        """打开 / 刷新时:今天已经发够规定条数的号,它在今天日期文件夹里还没发的,自动挪到明天(用户 2026-10-20:
        「pubg 这里面剩的咋还没放到下一个文件夹里面」—— 原来只有点了发布才挪)。挪了返回 True(要重读列表)。"""
        if self.st.get("quota_open", False) or self.busy() or getattr(self, "_spilling", False):
            return False
        from qe.config import bj_now
        today_md = f"{bj_now().month}.{bj_now().day}"
        sent = getattr(self, "today_sent", None) or {}
        full = sorted({v.account for v in self.videos if plan.left_today(self.rec, self.st, v.account, sent=sent) == 0})
        return sum(self._spill(n, only_day=today_md) for n in full) > 0

    def unsend_rows(self, rows: list[int]):
        """已发的改回没发(用户 2026-10-24):视频挪进今天的文件夹、记录改成没发成;之后刷新再发。"""
        from qe import verify
        rows = self._idle_rows(rows, "改回没发")
        if not rows:
            return
        recs = [(i, self.rec.sent_row(self.videos[i].path)) for i in rows]
        recs = [(i, r) for i, r in recs if r]
        if not recs:
            QMessageBox.information(self, "改回没发", "选中的里没有记成已发的。")
            return
        if not ask(self, "改回没发", f"这 {len(recs)} 条记成已发的,其实没发上?\n\n" +
                   "\n".join(f"· {self.videos[i].title[:30]}" for i, _r in recs[:8]) + ("\n…" if len(recs) > 8 else "") +
                   "\n\n视频连封面挪进今天的文件夹、记录改成没发成,之后能再发(不会自己发)。", "改回没发", "先不", default_no=True):
            return
        nicks = {self.videos[i].account for i, _r in recs}
        notes, room = [], 0
        for _i, r in recs:
            m, got = unsend_to_today(self.st, self.rec, r)   # 挪进今天的文件夹(和核对的「拎回来」一样;额度在里面加)
            if m:
                notes.append(f"{r['title'][:20]}:{m}")
            room += got
        self.say(f"{len(recs)} 条改回没发" + (";" + ";".join(notes) if notes else "") + " —— 点刷新以后能再发" +
                 (f";补发的 {room} 条今天另外加了额度" if room else ""))
        if notes:
            QMessageBox.information(self, "改回没发", "\n".join(notes))
        self._refresh_accounts(nicks)

    def delete_remote_row(self, i: int):
        """已发的视频：直接弹出三层防误删确认框，在企鹅号删掉并按勾选同步本地记录/挪回重发。"""
        if not (0 <= i < len(self.videos)):
            return
        v = self.videos[i]
        if self.busy(v.account):
            QMessageBox.information(self, "删稿", f"「{v.account}」正在干活，等它停下来再删。")
            return
        row = self.rec.sent_row(v.path)
        if not row:
            QMessageBox.information(self, "删稿", "软件里没有查到这条的已发记录，请到左侧「后台管理」页查出来删。")
            return
        from gui.remote_tab import confirm_and_delete_single
        def _done(_res):
            self._refresh_accounts({v.account})
        confirm_and_delete_single(self, self.st, self.rec, row, nick_fallback=v.account, on_done=_done)

    def _today_sent_ids(self, nick: str) -> list[dict]:
        """这个号今天(北京时间)记着的「已发」(接口发的),给「清除今天的已发记录」用。"""
        day = bj_now().strftime("%Y-%m-%d")
        try:
            rows = self.rec.rows(account=nick)
        except Exception:
            return []
        return [r for r in rows if r.get("status") == "已发" and r.get("employee") == "接口"
                and str(r.get("published_at") or "").startswith(day)]

    def _today_sent_count(self, nick: str) -> int:
        return len(self._today_sent_ids(nick))

    def void_today_sent(self, nick: str):
        """清除这个号今天的「已发」记录(用户 2026-12-12:同事把国漫趣谈的视频放进国漫解说馆发出去了,后台删完以后软件还显示
        50 条发完了,没地方清)。只作废软件记录、不碰任何视频文件、不碰企鹅号:今天的规定条数名额空出来、
        不再拦「发过同名」、「去企鹅号核对」也不会再报丢失。"""
        if self.busy(nick):
            return
        rows = self._today_sent_ids(nick)
        if not rows:
            QMessageBox.information(self, "清除已发记录", f"「{nick}」今天没有记成已发的。")
            return
        names = "\n".join(f"· {r['title'][:30]}" for r in rows[:6]) + ("\n…" if len(rows) > 6 else "")
        if not ask(self, "清除已发记录",
                   f"把「{nick}」今天记着的 {len(rows)} 条「已发」记录全部清掉?\n\n{names}\n\n"
                   "只清软件里的记录,不动任何视频文件、不碰企鹅号:\n"
                   "· 今天的规定条数名额会空出来;\n"
                   "· 这些标题不再被当成「发过同名」;\n"
                   "· 「去企鹅号核对」不会再报它们丢失。\n\n"
                   "(请先确认你已经在企鹅号后台把它们删了。放错号的视频还在归档里,没有挪走。)",
                   "清除", "先不", default_no=True):
            return
        n = 0
        try:
            for r in rows:
                n += int(self.rec.void_sent_by_id(r["id"], "(后台已删,人手动清除今天的已发记录,仅作废记录不挪文件)") or 0)
        except Exception as e:
            QMessageBox.warning(self, "清除已发记录", f"清除到一半出错:{e}")
        self.say(f"「{nick}」今天的已发记录清掉了 {n} 条(没动视频文件)")
        self._refresh_accounts({nick})

    def verify_one(self, nick: str):
        """去企鹅号核对这一个号今天的(只读);没发上的能拎回来重发。"""
        from gui.verify_dialog import VerifyDialog
        VerifyDialog(self.rec, plan.today(), self, nicks=[nick], st=self.st).exec()
        self._refresh_accounts({nick})

    def add_extra_today(self, nick: str, n: int | None = None) -> int:
        """今天临时多发几条(用户 2026-10-23):今天这个号上限加 n(明天照旧);发够以后挪到明天文件夹里的,挪 n 条回今天的文件夹。
        返回挪回来几条。n 不给就问。"""
        if self.busy(nick):
            return 0
        if n is None:
            q = plan.quota_on(self.st, nick)
            n, ok = QInputDialog.getInt(self, "今天临时多发", f"「{nick}」今天规定 {q} 条,临时再多发几条?\n"
                                        "(只管今天,明天还是原来的条数;已经挪到明天文件夹的,挪这么多条回今天的文件夹)", 5, 1, 500, 1)
            if not ok:
                return 0
        total = plan.add_extra(self.st, nick, n)
        moved = self._pull_back(nick, n)
        self.say(f"「{nick}」今天临时多发 {total} 条(今天一共 {plan.quota_on(self.st, nick)} 条)" +
                 (f";从明天的文件夹挪回 {moved} 条" if moved else ""))
        self._refresh_accounts({nick})
        return moved

    def _pull_back(self, nick: str, n: int) -> int:
        """把这个号明天文件夹里最前面 n 条(连同名封面)挪回今天的日期文件夹(没有就建)。"""
        tmr = plan.tomorrow_folder()
        today_md = f"{bj_now().month}.{bj_now().day}"
        moved = 0
        for folder in apisrc.account_folder_list(self.roots(), self.known()).get(nick, []):
            src = os.path.join(folder, tmr)
            if moved >= n or not os.path.isdir(src):
                continue
            dst = os.path.join(folder, today_md)
            for v in apisrc._videos_in(src, nick, tmr):
                if moved >= n:
                    break
                if self.rec.status_of(v.path):
                    continue
                stem = os.path.splitext(os.path.basename(v.path))[0].strip()
                try:
                    covers = [os.path.join(src, x) for x in os.listdir(src)
                              if os.path.splitext(x)[1].lower() in (".jpg", ".jpeg", ".png", ".webp") and os.path.splitext(x)[0].strip() == stem]
                    for f in [v.path] + covers:
                        plan.move_noclobber(f, dst)
                    moved += 1
                except OSError as e:
                    self.say(f"「{v.title[:24]}」挪不回今天的文件夹:{e}")
        return moved

    def _quota_cap(self, idxs) -> tuple[int, int]:
        """这些能发的里,按每个号今天还能发几条,真正会发几条;多出来几条(发够以后挪到明天)。"""
        sent = getattr(self, "today_sent", None) or {}
        by: dict[str, int] = {}
        for i in idxs:
            by[self.videos[i].account] = by.get(self.videos[i].account, 0) + 1
        n = extra = 0
        for nick, c in by.items():
            left = plan.left_today(self.rec, self.st, nick, sent=sent)
            k = c if left is None else min(c, left)
            n, extra = n + k, extra + c - k
        return n, extra

    def _gap_h(self) -> int:
        """明细收起时大字往下放多少:窗口高的一成多一点,看着在中间偏上。"""
        content = (self.hero.sizeHint().height() + self.card_v.sizeHint().height() + self.b_detail.sizeHint().height() + 40)
        return max(24, int((self.height() - content) * 0.42))

    def _fit_head(self):
        """收起时大字 + 卡片收在中间一栏(最宽 920);展开时铺满。"""
        lay = self.layout()
        if self._filler.isHidden():
            self._head.setMinimumWidth(0)
            self._head.setMaximumWidth(16777215)
            lay.setAlignment(self._head, Qt.AlignmentFlag(0))
        else:
            self._head.setFixedWidth(min(920, max(560, self.width() - 48)))
            lay.setAlignment(self._head, Qt.AlignmentFlag.AlignHCenter)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "_filler"):
            self._fit_head()
            if self._filler.isVisible():
                self._gap.setFixedHeight(self._gap_h())

    def _detail_text(self):
        n = len(self.videos)
        self.b_detail.setText("︿  收起明细" if not self.detail.isHidden() and self._filler.isHidden()
                              else f"﹀  看每个号的明细({n} 条)" if n else "﹀  看每个号的明细")

    def _more_menu(self):
        mm = self.b_more.menu_
        mm.clear()
        for text, fn, ok, tip in ((self.b_pick.text(), self.b_pick.click, self.b_pick.isEnabled(), self.b_pick.toolTip()),
                                  ("找视频重发…", lambda: self.window().open_find() if hasattr(self.window(), "open_find") else None,
                                   True, "发过的视频要删了重发:输入标题,从发布归档里找出来挪回今天的文件夹;还能在企鹅号上删掉"),
                                  ("全部展开", lambda: self.expand_all(True), True, ""),
                                  ("全部收起", lambda: self.expand_all(False), True, ""),
                                  (self.b_settopic.text(), self.b_settopic.click, self.b_settopic.isEnabled(), self.b_settopic.toolTip()),
                                  ("批量替换标题里的字…", lambda: self.replace_titles(),
                                   bool(self.items) and any(not self.busy(v.account) for v in self.videos),
                                   "比如标题里都有「快手热门」:一次换掉 / 删掉(先给你看会改成什么样,改完能撤销)"),
                                  (self.b_undo.text(), self.b_undo.click, self.b_undo.isEnabled(), self.b_undo.toolTip())):
            act = mm.addAction(text, fn)
            act.setEnabled(ok)
            if tip:
                act.setToolTip(tip)

    def _seg_changed(self, k: str):
        """「全部 / 要处理 / 能发 / 已发」:要处理 = 原来的「只看有问题的」。"""
        self._segk = k if k in ("ok", "sent") else "all"
        self.tree.clearSelection()                       # 换了看哪些:原来选中的多半看不见了,别留着悄悄管按钮
        self.k_bad.blockSignals(True)
        self.k_bad.setChecked(k == "bad")
        self.k_bad.blockSignals(False)
        self._apply_filter()

    def _kbad_toggled(self, on: bool):
        if on:
            self._segk = "all"
            self.seg.select("bad")
            if self.detail.isHidden():
                self.set_detail(True)
        elif self.seg.key() == "bad":
            self.seg.select("all")
        self._apply_filter()

    def _hero_update(self, n, sent, checked, ok, bad, fail, unsure, gone, cats):
        """大字:一句话说现在怎么样;下面一行说接下来干什么。按钮就在旁边。"""
        if not hasattr(self, "hero"):
            return
        quota = self._quota_sub()
        if not self.day():
            big, sub, tone = "先选要发哪天的", "在上面「要发哪天的」里挑一天", ""
        elif self._is_publishing() and self._pub and not self._pub["end"]:
            p = self._pub
            big, sub, tone = f"正在发布 · {min(p['done'] + 1, p['total'])} / {p['total']}", self._fun, ""
        elif self._is_publishing():
            prog = self.lab_scope.text()
            big, sub, tone = "正在发布…", prog, ""
        elif any(not j.quiet for j in self.running_jobs()):
            act = [j for j in self.running_jobs() if not j.quiet]
            busy_n = sum(len(j.accounts) for j in act)
            first_t = (act[-1].title or "正在处理").rstrip("…")
            big = f"{first_t}…" if len(act) == 1 else f"{len(act)} 项后台任务运行中…"
            sub = f"正在处理 {busy_n} 个号，其它空闲的号照常能选文件夹、改标题、检查或单独发"
            tone = ""
        elif not n and not gone and not apiacc.nicks():
            big, sub, tone = "还没有号", "去左下角「设置」→「从旧软件搬账号…」把号搬过来", ""
        elif not n and not gone:
            big, sub, tone = "这天没有视频", "换一天看看,或者点「给号选文件夹…」", ""
        elif fail:
            big, tone = f"{fail} 条没发成", "bad"
            sub = "点「再发一次没发成的」再试;为什么没发成:列表里鼠标放在状态上看"
        elif unsure:
            big, tone = f"{unsure} 条不确定发没发", "warn"
            sub = "去企鹅号后台看一眼,回来在列表里双击它标「发了 / 没发」"
        elif checked < n:
            big, sub, tone = f"正在检查 {n} 条…", f"检查完 {checked} / {n} 条,马上就好", ""
        elif ok:
            big, tone = f"{ok} 条可以发了", ""
            sub = f"还有 {bad} 条有点小问题,处理好能多发 {bad} 条" if bad else "都检查过了,没有问题"
            if getattr(self, "_over", 0):
                sub += f" · 另外 {self._over} 条超过今天的规定条数,发够以后挪到明天"
        elif n + gone and sent + gone >= n + gone:
            big, sub, tone = "这天的都发完了 √", "", "good"
        elif getattr(self, "_over", 0) and not self._is_today():
            big, tone = f"这天 {self._over} 条能发:用「到点自动发…」", ""
            sub = "「现在发布」是马上发、算今天的条数,今天各号都发够了;要发这天的就点「到点自动发…」定到这天"
        elif getattr(self, "_over", 0):
            big, tone = "今天都发够了 √", "good"
            sub = f"还没发的 {self._over} 条发够以后挪到明天"
            if bad:
                sub += f" · 另有 {bad} 条要处理"
        elif bad:
            big, tone = f"{bad} 条要先处理一下", "warn"
            sub = "处理好就能发(用下面的卡片)"
        else:
            big, sub, tone = "没有能发的", "", ""
        sel = self.selected_rows() if self.day() and not self._is_publishing() else []
        if sel:
            sub = f"现在选中了 {len(sel)} 条 —— 旁边的按钮只管这 {len(sel)} 条(按 Esc 或点「× 取消选中」回到全部)" + ("\n" + sub if sub else "")
        if self._blocked and not self.busy():
            bl = "、".join(f"{k}({c} 条像别的游戏)" for k, c in self._blocked.items())
            sub += ("\n" if sub else "") + (f"可能整批放错了,这些号先不发:{bl} —— 先看一眼:放错了右键那条「放错了:挪到…」;"
                                             "真没放错才右键号「这批确认没放错」")
            tone = tone or "warn"
        if cats.get("o") and not self.busy():
            sub += ("\n" if sub else "") + f"其中 {cats['o']} 条标题里有别的平台的名字,要你自己改(列表里右键「改标题」)"
        if quota and self.day() and not (self.busy() and not self._quiet_only()) and sub != self._fun \
                and not big.startswith(("今天都发够了", "这天 ")):
            sub = (sub + " · " if sub else "") + quota
        self.hero.set(big, sub, tone)
        idle = not n or checked < n or not self.day()
        self.card_v.set(f"{cats['v']} 条横屏 / 偏方" if cats["v"] else ("横屏 / 偏方:还没查" if idle else "没有横屏 / 偏方"),
                        "warn" if cats["v"] else ("" if idle else "done"))
        self.card_t.set(f"{cats['t']} 条标题 / 话题要整理" if cats["t"] else ("标题 / 话题:还没查" if idle else "标题 / 话题都没问题"),
                        "warn" if cats["t"] else ("" if idle else "done"))
        self.card_w.set(f"{cats['w']} 条有水印 / 广告" if cats["w"] else "查水印 / 口播广告", "warn" if cats["w"] else "")
        for k, text in (("all", f"全部 {n}"), ("bad", f"要处理 {bad + fail + unsure}"), ("ok", f"能发 {ok}"), ("sent", f"已发 {sent}")):
            self.seg.set_text(k, text)
        self._detail_text()
        if self.on_badge:
            self.on_badge(bad + fail + unsure)

    def say(self, m: str):
        """日志写在这页下面(两页各记各的;体验报告:教育页日志里全是 [接口] 的)。"""
        self.logbox.appendPlainText(f"[{bj_str()[11:]}] {m}")
        if hasattr(self, "lab_last"):
            last = m.strip().splitlines()[0] if m.strip() else ""
            self.lab_last.setText(f"最近 {bj_str()[11:16]}:{last}")
            self.lab_last.setToolTip(m)

    def _toggle_log(self):
        big = self.logbox.isHidden()
        self.logbox.setVisible(big)
        self.b_log.setText("收起日志" if big else "展开日志")
        if big:
            self.logbox.verticalScrollBar().setValue(self.logbox.verticalScrollBar().maximum())

    def _card_clicked(self, key: str):
        """点「要处理」卡片 = 只看有问题的;点「能发」= 取消过滤看全部。"""
        self.k_bad.setChecked(key == "bad")

    def running_jobs(self) -> list[Job]:
        return [j for j in getattr(self, "jobs", []) if j and (j.isRunning() or not j.settled)]

    def _is_publishing(self) -> bool:
        return any(j.kind == "pub" for j in self.running_jobs())

    def _quiet_only(self) -> bool:
        r = self.running_jobs()
        return bool(r) and all(j.quiet for j in r)

    def _acc_folders(self, nicks) -> set[str]:
        ns = set(nicks or ())
        if not ns:
            return set()
        out = {pkey(os.path.dirname(v.path)) for v in self.videos if v.account in ns and v.path}
        pk = self.picked(self.day())
        for n in ns:
            if pk.get(n):
                out.add(pkey(pk[n]))
        return out

    def busy(self, nick: str = "") -> bool:
        r = self.running_jobs()
        if not nick:
            return bool(r)
        fs = self._acc_folders({nick})
        return any((not j.quiet) and (nick in j.accounts or bool(fs & j.folders)) for j in r)

    def busy_accounts(self) -> dict[str, str]:
        out = {}
        for j in self.running_jobs():
            if not j.quiet:
                for n in j.accounts:
                    out[n] = j.title or "处理中…"
        return out

    def _row_of(self, obj) -> int | None:
        if isinstance(obj, int):
            return obj if 0 <= obj < len(self.videos) else None
        i = self._id_row.get(id(obj))
        if i is not None and 0 <= i < len(self.videos) and self.videos[i] is obj:
            return i
        for k, v in enumerate(self.videos):
            if v is obj:
                self._id_row[id(obj)] = k
                return k
        return None

    def _idle_rows(self, rows: list[int], what: str = "操作") -> list[int]:
        """过滤掉正在忙的号:如果全是忙号就弹窗提醒;部分忙就在日志说明、只管空闲的(防止串行)。"""
        idle = [i for i in rows if not self.busy(self.videos[i].account)]
        if len(idle) == len(rows):
            return idle
        bus = sorted({self.videos[i].account for i in rows if self.busy(self.videos[i].account)})
        if not idle:
            QMessageBox.information(self, what, f"「{'、'.join(bus[:3])}」正在后台干活,等它做完(或点「停」)再做。")
            return []
        self.say(f"{what}:跳过正在忙的「{'、'.join(bus[:3])}{'等' if len(bus) > 3 else ''}」,先处理其它 {len(idle)} 条")
        return idle

    def _stop_quiet(self):
        qs = [j for j in self.running_jobs() if j.quiet]
        for j in qs:
            j.stop()
        for j in qs:
            j.wait()
            j.settled = True
            if j in self.jobs:
                self.jobs.remove(j)

    def _busy_ui(self):
        self.jobs = self.running_jobs()
        self._quiet = self._quiet_only()
        pub_on = self._is_publishing()
        active = [j for j in self.jobs if not j.quiet]
        any_active = bool(active)
        has = bool(self.items)
        has_idle = any(not self.busy(v.account) for v in self.videos) if has else False
        nicks = apiacc.nicks()
        has_idle_pick = any(not self.busy(n) for n in nicks) if nicks else (not pub_on)
        for b in (self.b_check, self.b_vert, self.b_blur, self.b_topic, self.b_settopic, self.b_recheck,
                  self.b_crop, self.b_outro):
            b.setEnabled(has and has_idle)
        self.b_pub.setEnabled((not pub_on) and has and has_idle)
        self.b_undo.setEnabled((not pub_on) or has_idle)
        self.b_clear.setEnabled(True)
        for b in (self.c_date, self.b_reload):
            b.setEnabled(not any_active)
        self.b_pick.setEnabled(has_idle_pick)
        self.b_stop.setEnabled(bool(self.jobs))
        self.b_stop.setVisible(any_active)
        self.b_stop.setText("停" if pub_on or len(active) <= 1 else f"停全部({len(active)})")
        self.b_pub.setVisible(not pub_on)
        if pub_on:
            self.b_unsel.hide()
        self._update_scope()
        if hasattr(self, "hero"):
            self._update_sum()

    def _busy(self, _on: bool = False):
        self._busy_ui()

    def filtering(self) -> bool:
        return (self.k_bad.isChecked() or bool(self.e_find.text().strip()) or getattr(self, "_segk", "all") != "all"
                or (hasattr(self, "k_undone") and self.k_undone.isChecked()))

    def target_rows(self, only: list[int] | None = None) -> list[int]:
        """这次要管哪些:给了就是给的;没给 → 选中的;没选 → 列表里看得见的全部(「只看有问题的」/ 搜索过滤掉的不算)。"""
        if only is not None:
            return [i for i in only if 0 <= i < len(self.videos)]
        return self.selected_rows() or [i for i, it in self.items.items() if not it.isHidden()]

    def _can_send(self, i: int) -> bool:
        v = self.videos[i]
        return (bool(v.checks) and not checks.problems(v) and not self._sent(i) and not self._blocked.get(v.account)
                and i not in self._dups)

    # ---------------- 查重:号 + 标题(用户 2026-10-24:16 个号也要「发过同名的不发、同一天同名只发一条」,和教育号一样) ----------------
    @staticmethod
    def _dkey(account: str, title: str) -> tuple[str, str]:
        """号 + 标题:去掉话题、空格、标点(「xxx #和平精英」和「xxx」算同一条)。"""
        from qe.folders import norm_name
        body = topic.split_topics(title)["body"] or title
        return account, (norm_name(body) or norm_name(title) or title)

    def _load_sent_keys(self):
        """记录里每个号发过的标题(已发的)。走轻量 SQL 列查询，避免全表扫 3 万行占内存。"""
        keys: dict = {}
        try:
            if hasattr(self.rec, "sent_title_meta"):
                accs = [a.get("nick") for a in (getattr(self, "accounts", None) or []) if a.get("nick")]
                for acc, title, date_s, path_s in self.rec.sent_title_meta(accs or None):
                    keys.setdefault(self._dkey(acc, title), {"date": date_s, "path": path_s})
            else:
                for r in self.rec.rows():
                    if r["status"] == "已发":
                        keys.setdefault(self._dkey(r["account"], r["title"]), {"date": r["date"], "path": r["path"]})
        except Exception:
            pass
        self._sent_keys = keys
        try:
            accs = [a.get("nick") for a in (getattr(self, "accounts", None) or []) if a.get("nick")]
            self._sent_fps = self.rec.sent_fps_by_account(accs or None) if hasattr(self.rec, "sent_fps_by_account") else {}
        except Exception:
            self._sent_fps = {}

    def _refresh_dups(self):
        """哪几条不发(重复):① 这个号以前发过同名的;② 列表里同一个号同名的,只留第一条;
        ③ 视频文件内容指纹完全相同的重复副本（不管带不带 (2)、改没改标题，硬拦不发且不给 AI 改名）。{行: 为什么}。"""
        from qe.records import find_content_dups
        out, first = {}, {}
        keys = getattr(self, "_sent_keys", {})
        cnt: dict = {}
        for v in self.videos:
            k = self._dkey(v.account, v.title)
            cnt[k] = cnt.get(k, 0) + 1
        for i, v in enumerate(self.videos):
            if self._sent(i):
                continue
            k = self._dkey(v.account, v.title)
            r = keys.get(k)
            if r and pkey(r.get("path") or "") != pkey(v.path):
                out[i] = "发过同名"                          # 用户 2026-11-03:备注写短
                continue
            if k in first:
                out[i] = f"同一天有{cnt[k]}条同名"
                continue
            first[k] = i
        # 第二层：按文件内容指纹（大小预筛 + 头中尾各64KB哈希）拦截一模一样的副本（保留真正的 (2)/(3) 集数）
        # 2026-12-21 性能根治：转竖屏/改名每完成 1 条都会改变 v.path；把耗时的共享盘 SMB stat+读盘完全移出 Qt 主线程，
        # 主线程只读最新缓存（0.1ms），彻底消灭每 1.5 秒卡顿 0.7~2 秒的掉帧感！
        sent_fps = getattr(self, "_sent_fps", None)
        unsent_sig = tuple((i, v.account, v.path) for i, v in enumerate(self.videos) if not self._sent(i))
        fp_sig = (len(sent_fps), sum(len(x) for x in sent_fps.values())) if isinstance(sent_fps, dict) else (0, 0)
        ckey = (id(self.videos), unsent_sig, fp_sig)
        if getattr(self, "_cdup_cache_key", None) != ckey:
            entries = [(i, v.account, v.path, v.title) for i, v in enumerate(self.videos) if not self._sent(i)]
            if not self.SHARP_CHECK:
                # 单元测试环境同步跑，保证断言立即可见
                det: dict = {}
                self._cdup_cache = find_content_dups(entries, sent_fps, detail=det)
                self._cdup_detail = det
                self._cdup_cache_key = ckey
            else:
                # 真实界面：若 videos 换了一整批（切日期/重读），先清掉旧批缓存，再交给后台防抖线程异步算
                if getattr(self, "_cdup_cache_key", None) is None or self._cdup_cache_key[0] != ckey[0]:
                    self._cdup_cache = {}
                    self._cdup_detail = {}
                self._cdup_pending = (ckey, entries, sent_fps)
                if not self._cdup_timer.isActive():
                    self._cdup_timer.start()
        cdups = self._cdup_cache
        from qe import dupok
        self._dup_ref = {}
        for i, (ckind, _cref) in cdups.items():
            if i >= len(self.videos) or self._sent(i):
                continue
            if dupok.ok(self.videos[i].account, self.videos[i].title):    # 人看过确认不是重复的:放行
                continue
            # 文件内容完全相同比单纯同名更严重，优先标为「发过相同视频 / 同批重复视频」
            self._dup_ref[i] = _cref
            out[i] = "发过相同视频" if ckind == "history" else "同批重复视频"
        self._dups = out

    def _run_cdup_async(self):
        pend = self._cdup_pending
        self._cdup_pending = None
        if not pend:
            return
        ckey, entries, sent_fps = pend
        if id(self.videos) != ckey[0]:
            return
        self._cdup_gen += 1
        gen = self._cdup_gen

        def _bg():
            from qe.records import find_content_dups
            det: dict = {}
            try:
                res = find_content_dups(entries, sent_fps, detail=det)
            except Exception:
                res, det = {}, {}
            if gen == self._cdup_gen:
                self._cdup_ready.emit(ckey, (res, det))

        threading.Thread(target=_bg, daemon=True, name="qe-cdup").start()

    def _on_cdup_ready(self, ckey, payload):
        if id(self.videos) != ckey[0]:
            return
        if isinstance(payload, tuple) and len(payload) == 2:
            result, detail = payload
        else:
            result, detail = payload, {}
        old_cache = dict(self._cdup_cache)
        self._cdup_cache = dict(result or {})
        self._cdup_detail = dict(detail or {})
        self._cdup_cache_key = ckey
        if old_cache != self._cdup_cache:
            self._refresh_dups()
            changed = set(old_cache.keys()) | set(self._cdup_cache.keys())
            for i in changed:
                if i in self.items:
                    self._fill(i, group=False)
            self._schedule_sum()

    def _refresh_blocked(self):
        """一个号这天有 3 条以上(或超过一成)标题像别的游戏 → 可能整批放错了,人点「确认没放错」前整批不发(用户 2026-10-20)。"""
        from qe import gamecheck
        s, day = gamecheck.store(), self.day()
        by: dict[str, list[int]] = {}
        for i, v in enumerate(self.videos):
            if not self._sent(i):
                by.setdefault(v.account, []).append(i)
        out = {}
        for nick, idx in by.items():
            if not gamecheck.account_game(nick) or s.batch_ok(nick, day):
                continue
            n = sum(1 for i in idx if gamecheck.alien(nick, self.videos[i].title))
            if gamecheck.is_batch_blocked(n, len(idx)):
                out[nick] = n
        old, self._blocked = self._blocked, out
        for nick in {k for k in set(old) | set(out) if old.get(k) != out.get(k)}:   # 变了的号:那几行和号那一行重画
            for i in self.rows_of(nick):
                self._fill(i, group=False)
            self._fill_group(nick)

    def _update_scope(self):
        pub_on = self._is_publishing()
        self._crop_card()
        self._outro_card()
        undo = self.ledger.last()
        self.b_undo.setToolTip("把上一次改话题 / 批量改话题 / 改标题改回去" +
                               (f"\n上一次:{topic.Ledger.label(undo)}" if undo else "\n(现在没有能撤销的)"))
        if not self.day():
            self.lab_scope.setText("先在左上角选「要发哪天的」")
            self.b_clear.setVisible(False)
            self.b_pub.setText("现在发布")
            return
        sel = self.selected_rows()
        rows = self.target_rows()
        idle_rows = [i for i in rows if not self.busy(self.videos[i].account)]
        if not pub_on:
            self.lab_scope.setProperty("sel", bool(sel))
            self.lab_scope.style().unpolish(self.lab_scope)
            self.lab_scope.style().polish(self.lab_scope)
            if sel:
                accs = sorted({self.videos[i].account for i in sel})
                who = accs[0] if len(accs) == 1 else f"{len(accs)} 个号"
                self.lab_scope.setText(f"只管选中的:{who} {len(sel)} 条(按钮都只管这些;Esc 取消选择)")
            elif self.filtering():
                self.lab_scope.setText(f"过滤中:只管看得见的 {len(rows)} 条(要管全部:点上面「全部」/ 清空搜索)")
            else:
                self.lab_scope.setText(f"没选:管全部 {len(rows)} 条" if rows else "这天没有视频")
        self.b_clear.setVisible(bool(sel))
        n, _over = self._quota_cap([i for i in idle_rows if self._can_send(i) and not self.state.get(i, "").startswith(FAILED)])
        # 重试:号的密钥坏了的不算(再点也必然失败,体验报告)
        retry = sum(1 for i in idle_rows if self._can_send(i) and self.state.get(i, "").startswith(FAILED)
                    and "密钥" not in self.state.get(i, ""))
        all_busy = bool(rows) and not idle_rows
        if not pub_on:
            if all_busy:
                self.b_pub.setText("选中的号正在忙…")
            elif sel:                                        # 选中了:大按钮写「只发选中的」、换颜色(原来悄悄变成只管 1 条,试用的人都被坑)
                self.b_pub.setText(f"只发选中的 {n} 条" + (f" + 重发 {retry} 条" if retry else "") if n else
                                   (f"选中的重发 {retry} 条" if retry else "选中的没有能发的"))
            elif self.filtering() and not n and not retry:
                self.b_pub.setText("点「全部」再发")
            else:
                self.b_pub.setText(f"现在发布 {n} 条" + (f" + 再发一次没发成的 {retry} 条" if retry else "") if n else
                                   (f"再发一次没发成的 {retry} 条" if retry else "今天都发够了" if _over else "没有能发的"))
            self.b_pub.setEnabled(bool(n or retry) and not all_busy)
            from gui.widgets import repolish
            repolish(self.b_pub, sel=bool(sel))
            self.b_pub.setMinimumWidth(min(240, self.b_pub.sizeHint().width()))   # 收起时字被切(「在发布 393」);太长的照旧能缩
            self.b_unsel.setText("× 取消选中")
            self.b_unsel.setVisible(bool(sel) and not self.b_pub.isHidden())
        for b, base in ((self.b_vert, "转标准竖屏"), (self.b_topic, "整理标题")):
            b.setText(f"{base}(选中 {len(sel)} 条)" if sel else base)
        self._check_line()
        self.b_settopic.setText("批量改话题…" if sel else "批量改话题…(先选)")
        if getattr(self, "_hero_args", None) and not pub_on:
            self._hero_update(*self._hero_args)

    def roots(self) -> list[str]:
        return list(self.st.get("api_roots") or apisrc.DEFAULT_ROOTS)

    def known(self):
        ns = apiacc.nicks()
        return set(ns) if ns else None

    # ---------------- 读素材 ----------------
    def reload_dates(self):
        if self._quiet_only():
            self._stop_quiet()
            self._busy_ui()
        if any(not j.quiet for j in self.running_jobs()):
            return
        from datetime import timedelta
        from gui.widgets import fill_dates, newest_first
        ds = apisrc.dates(self.roots(), self.known())
        has = set(ds) | {k for k, v in (self.st.get("api_picked") or {}).items() if v}
        now = bj_now()
        today = f"{now.month}.{now.day}"
        tomorrow = plan.tomorrow_folder()
        dat = now + timedelta(days=2)
        day_after = f"{dat.month}.{dat.day}"
        # 刚打开:今天的文件夹在就选今天(试用的人早上打开都停在昨天);没有才回到上次选的那天
        cur = self.day() or (today if today in has else str(self.st.get("api_last_date") or ""))
        self._prev = self._leftover(ds, has, today)
        # 手选过文件夹的日子、今天、明天、后天:没有日期文件夹也能选(方便节假日提前处理与定时)
        for x in list((self.st.get("api_picked") or {}).keys()) + [today, tomorrow, day_after]:
            if x and x not in ds:
                ds.append(x)
        # 和教育号页一样:最新的在上面(支持跨年 1.2/1.1 在 12.31 上方)、今天/明天/后天标出来、没日期文件夹的灰掉
        fill_dates(self.c_date, newest_first(ds), cur, empty={d for d in ds if d not in has})
        self.load()

    def _leftover(self, ds, has, today) -> tuple[str, int] | None:
        """今天之前最近的那天还剩几条没发(文件夹里还在、记录里不是已发的;支持跨年 1.1 认出 12.31)。没有 / 读不了 = None。"""
        from qe.folders import md_sort_date
        t = md_sort_date(today)
        if t is None:
            return None
        older = [d for d in ds if d in has and (sd := md_sort_date(d)) is not None and sd < t]
        if not older:
            return None
        d = max(older, key=lambda x: md_sort_date(x))
        try:
            vs = apisrc.videos(self.roots(), d, self.known(), (self.st.get("api_picked") or {}).get(d))
        except OSError:
            return None
        n = sum(1 for v in vs if not str(self.rec.status_of(v.path) or "").startswith("已发"))
        return (d, n) if n else None

    def day(self) -> str:
        """现在选的是哪天(「10.19」;下拉里的字可能多了「(今天)」,日期存在数据里)。"""
        d = self.c_date.currentData()
        return d if isinstance(d, str) else self.c_date.currentText()

    def set_day(self, date: str) -> bool:
        """选到这天(换了会自己重读);下拉里没有返回 False。"""
        i = self.c_date.findData(date)
        if i < 0:
            i = self.c_date.findText(date)
        if i < 0:
            return False
        self.c_date.setCurrentIndex(i)
        return True

    def _show_prev(self):
        p = getattr(self, "_prev", None)
        on = bool(p) and self.day() == f"{bj_now().month}.{bj_now().day}"
        if on:
            self.b_prev.setText(f"昨天还剩 {p[1]} 条 ›")
            self.b_prev.setToolTip(f"{p[0]} 的文件夹里还有 {p[1]} 条没发出去;点一下切过去看")
        self.b_prev.setVisible(on)

    def _show_source(self, d: str):
        """上面那行:素材到底从哪来(短说;完整的放鼠标悬停里)。"""
        n = len(apiacc.load())
        if not n:
            self.lab.setText("还没搬账号:去左下角「设置」里点「从旧软件搬账号…」")
            return
        pk = self.picked(d) if d else {}
        auto = "、".join(self.roots())
        if not pk:
            self.lab.setText(f"{n} 个号 · 素材:自动找")
            self.lab.setToolTip(f"按日期文件夹自动找:{auto}")
            return
        rest = n - len(pk)
        self.lab.setText(f"{n} 个号 · {len(pk)} 个用手选的文件夹" + (f",{rest} 个自动找" if rest > 0 else ""))
        self.lab.setToolTip("手选的文件夹:\n" + "\n".join(f"{k} → {v}" for k, v in sorted(pk.items())) +
                            (f"\n\n其余的自动找:{auto}" if rest > 0 else ""))

    @staticmethod
    def _sig(path: str):
        try:
            s = os.stat(path)
            return (s.st_size, int(s.st_mtime))
        except OSError:
            return None

    @staticmethod
    def _attach_wm(v):
        """查过水印 / 口播广告的(记在硬盘上,关了再开也在)挂到 checks 上;文件变了 / 没查过就没有。"""
        if v.checks is not None:
            for k, store in (("wm", wmstore.WM), ("ads", wmstore.ADS), ("crop", wmstore.CROP), ("outro", wmstore.OUTRO)):
                w = store.get(v.path)
                if w is not None:
                    v.checks[k] = w
                else:
                    v.checks.pop(k, None)

    def _remember_check(self, v):
        sig = self._sig(v.path)
        if not (sig and v.checks):
            return
        # 2026-12-09:绝不缓存 bad_read(读不出来)结果，避免共享盘瞬间抖动一次后点刷新也一直卡在「视频读不出来」
        if v.checks.get("bad_read"):
            self.cache.pop(pkey(v.path), None)
            return
        self.cache[pkey(v.path)] = (sig, dict(v.checks))

    def load(self):
        self._show_prev()
        if not self.busy() and hasattr(self, "pub_strip"):   # 换日期 / 刷新:上一轮的发布进度收起来
            self.hero._extra_w.hide()
            self._pub = None
        if self._quiet_only():                               # 只是后台自动检查:停掉它,重读
            self._stop_quiet()
            self._busy_ui()
        if any(not j.quiet for j in self.running_jobs()):    # 有号在干活:不能整张重读,只能局部刷新别的号
            return
        if hasattr(self.rec, "sync_now"):
            self.rec.sync_now(strict=False)
        self._gen += 1
        d = self.day()
        if d and self.st.get("api_last_date") != d:
            self.st["api_last_date"] = d
            self.st.save()
        self._show_source(d)
        self.videos = apisrc.videos(self.roots(), d, self.known(), self.picked(d)) if d else []
        self.state, self.why = {}, {}
        words = self.st.get("api_platform_words") or None
        todo = []
        for i, v in enumerate(self.videos):
            s = self.rec.status_of(v.path)
            if s:
                self.state[i] = s
            # 用户 2026-11-09「刷新后程序会把检查好了的再次自动检查一次…检查过的就不要再检查」:
            # 查过清晰度的(记在硬盘上、文件没变)直接挂上,不进后台那一轮(原来每条都排队「查中」再去硬盘读一遍)
            v.sharp = sharp.STORE.get(v.path)
            v.audio = audiocheck.STORE.get(v.path)
            hit = self.cache.get(pkey(v.path))
            if hit and hit[0] == self._sig(v.path):      # 检过的、文件没变:不用重新检查(标题可能改过,话题 / 平台名重算)
                v.checks = dict(hit[1])
                v.checks["tags"] = topic.split_topics(v.title)["tags"]
                v.checks["platform"] = checks.platform_hits(v.title, words)
                self._attach_wm(v)
            elif not s.startswith("已发"):
                todo.append(i)
        self._load_sent_keys()
        self._refresh_dups()
        # 这天已经发出去、挪走了的(列表里没有了,但记录里有):号那一行和上面卡片要算上
        from qe.lansync import LanError
        try:
            self.today_sent = self.rec.sent_on(plan.today())
            self.day_sent = self.today_sent if self._is_today() else self.rec.sent_on(self._qday())
            rec_rows = self.rec.rows(d) if d else []
        except LanError as e:
            self.today_sent = self.rec.mirror_sent_on(plan.today()) if hasattr(self.rec, "mirror_sent_on") else {}
            self.day_sent = self.today_sent if self._is_today() else (
                self.rec.mirror_sent_on(self._qday()) if hasattr(self.rec, "mirror_sent_on") else {})
            rec_rows = self.rec._mirror.rows(d) if (d and hasattr(self.rec, "_mirror") and self.rec.mirror_ready()) else []
            self.say(f"⚠ {e}")
        self.archived = {}
        if d:
            here = {pkey(v.path) for v in self.videos}
            seen = set()
            for r in rec_rows:
                if r["employee"] == "接口" and r["status"] == "已发" and pkey(r["path"]) not in here and pkey(r["path"]) not in seen:
                    seen.add(pkey(r["path"]))
                    self.archived[r["account"]] = self.archived.get(r["account"], 0) + 1
        new_day = d != getattr(self, "_shown_day", None)
        self._shown_day = d
        self._build_tree()
        if new_day:
            self.tree.scrollToTop()                       # ②5 换了日期回到最上面
        if d:
            accs = sorted({v.account for v in self.videos})
            unsure = sum(1 for x in self.state.values() if x == "结果不明")
            if unsure:
                self.say(f"⚠ 有 {unsure} 条「结果不明」(发布请求发出去了没收到回话,或者上次发到一半软件被关了)。"
                         "软件这就去企鹅号查：查到了自动记成已发；确认后台没发上的会自动解锁并重新发一次。")
                if self.AUTO_UNSURE:
                    QTimer.singleShot(2000, lambda: self.check_unsure(force=True))
            missing = [n for n in apiacc.nicks() if n not in accs]
            self.say(f"接口发 {d}:{len(self.videos)} 条,{len(accs)} 个号" +
                     (f";这天没找到视频的号:{'、'.join(missing)}" if missing else "") + "。")
            if self._auto_spill():                    # 今天发够的号:今天文件夹里没发的先挪到明天,再重读
                self._spilling = True
                try:
                    self.load()
                finally:
                    self._spilling = False
                return
            if todo:
                self.run_check(todo, quiet=True)          # 新出现的自动检查(审查:原来每次刷新都要重新点「检查」)

    def _refresh_accounts(self, nicks: set[str]):
        """有别的号在后台干活时只重扫这几个空闲号;全空闲时照旧整表重读(兼容原行为)。"""
        if not any(not j.quiet for j in self.running_jobs()):
            self.load()
            return
        self._reload_accounts(set(nicks))

    def _reload_accounts(self, nicks: set[str]):
        """局部重扫 nicks 这些空闲号:保留其它号在内存里的 Video 对象与运行中状态,完全不打扰正在转竖屏/干活的号。"""
        d = self.day()
        if not d or not nicks:
            return
        if hasattr(self.rec, "sync_now"):
            self.rec.sync_now(strict=False)
        self._sharp_stop()
        words = self.st.get("api_platform_words") or None
        sel_ids = {id(self.videos[i]) for i in self.selected_rows()}
        kept = [(v, self.state.get(i, ""), self.why.get(i, ""))
                for i, v in enumerate(self.videos) if v.account not in nicks]
        fresh_raw = [v for v in apisrc.videos(self.roots(), d, self.known(), self.picked(d)) if v.account in nicks]
        fresh_items = []
        for v in fresh_raw:
            s = self.rec.status_of(v.path)
            v.sharp = sharp.STORE.get(v.path)
            v.audio = audiocheck.STORE.get(v.path)
            hit = self.cache.get(pkey(v.path))
            if hit and hit[0] == self._sig(v.path):
                v.checks = dict(hit[1])
                v.checks["tags"] = topic.split_topics(v.title)["tags"]
                v.checks["platform"] = checks.platform_hits(v.title, words)
                self._attach_wm(v)
            fresh_items.append((v, s or "", ""))
        by_acc: dict[str, list[tuple]] = {}
        order: list[str] = []
        for nick in [v.account for v, _, _ in kept] + sorted(nicks):
            if nick not in by_acc:
                by_acc[nick] = []
                order.append(nick)
        for v, s, w in kept:
            by_acc[v.account].append((v, s, w))
        for item in fresh_items:
            by_acc[item[0].account].append(item)
        new_vs, new_st, new_why = [], {}, {}
        todo = []
        fresh_ids = {id(v) for v, _, _ in fresh_items}
        for nick in order:
            for v, s, w in by_acc[nick]:
                idx = len(new_vs)
                new_vs.append(v)
                if s:
                    new_st[idx] = s
                if w:
                    new_why[idx] = w
                if id(v) in fresh_ids and not v.checks and not s.startswith("已发"):
                    todo.append(idx)
        self.videos, self.state, self.why = new_vs, new_st, new_why
        self._load_sent_keys()
        self._refresh_dups()
        from qe.lansync import LanError
        try:
            self.today_sent = self.rec.sent_on(plan.today())
            self.day_sent = self.today_sent if self._is_today() else self.rec.sent_on(self._qday())
            rec_rows = self.rec.rows(d)
        except LanError:
            self.today_sent = self.rec.mirror_sent_on(plan.today()) if hasattr(self.rec, "mirror_sent_on") else {}
            self.day_sent = self.today_sent if self._is_today() else (
                self.rec.mirror_sent_on(self._qday()) if hasattr(self.rec, "mirror_sent_on") else {})
            rec_rows = self.rec._mirror.rows(d) if hasattr(self.rec, "_mirror") and self.rec.mirror_ready() else []
        here = {pkey(v.path) for v in self.videos}
        seen = set()
        self.archived = {}
        for r in rec_rows:
            if r["employee"] == "接口" and r["status"] == "已发" and pkey(r["path"]) not in here and pkey(r["path"]) not in seen:
                seen.add(pkey(r["path"]))
                self.archived[r["account"]] = self.archived.get(r["account"], 0) + 1
        self._build_tree()
        for i, v in enumerate(self.videos):
            if id(v) in sel_ids and i in self.items:
                self.items[i].setSelected(True)
        self._sharp_start()
        if todo:
            self.run_check(todo, quiet=True)

    def _build_tree(self):
        self._id_row = {id(v): i for i, v in enumerate(self.videos)}
        self.tree.setUpdatesEnabled(False)
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            self.items, self.groups = {}, {}
            bold = QFont()
            bold.setBold(True)

            def group(nick):
                g = QTreeWidgetItem([nick])
                g.setData(0, ROW, -1)
                g.setData(0, NICK, nick)
                for c in range(len(COLS)):
                    g.setFont(c, bold)
                self.tree.addTopLevelItem(g)
                self.groups[nick] = g
                return g
            for i, v in enumerate(self.videos):
                g = self.groups.get(v.account) or group(v.account)
                it = QTreeWidgetItem([v.title])
                it.setData(0, ROW, i)
                g.addChild(it)
                self.items[i] = it
                self._fill(i, group=False)
            if self.day():                     # 这天没找到视频的号也列出来(灰的),一眼看出少了谁
                for nick in apiacc.nicks():
                    if nick not in self.groups:
                        g = group(nick)
                for nick, g in self.groups.items():
                    if not g.childCount():
                        gone = self.archived.get(nick, 0)
                        if gone:
                            g.setText(0, f"{nick}  这天已发 {gone} 条(发完挪走了)")
                            g.setText(3, self._quota_text(nick) or f"已发 {gone}")
                            g.setToolTip(0, "这天的视频都发出去了,已经挪到「企鹅号软件发布」里")
                            for c in range(len(COLS)):
                                g.setBackground(c, GREEN)
                            continue
                        g.setText(0, f"{nick}  这天没找到视频")
                        g.setToolTip(0, "这个号这天没有日期文件夹 / 文件夹里没视频。员工放错地方了?可以右键「给这个号选文件夹」")
                        for c in range(len(COLS)):
                            g.setForeground(c, QBrush(GREY))
                        g.setFont(0, QFont())
            for nick, g in self.groups.items():
                if g.childCount():
                    g.setExpanded(nick in self.open_accounts)
                    self._fill_group(nick, update_sum=False)
                self._attach_import_btn(g, nick)
        finally:
            self.tree.blockSignals(False)
            self.tree.setUpdatesEnabled(True)
        self._reorder(update_sum=False)
        self._update_sum()
        self._apply_filter()
        self._busy(self.busy())

    def _attach_import_btn(self, g: QTreeWidgetItem, nick: str):
        """在每个账号分组行第 1 列放一个紧凑「导入 ▾」按钮(不挤占标题/状态列)。"""
        w = QWidget()
        w.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay = QHBoxLayout(w)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(0)
        b = QPushButton("导入 ▾")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setFixedHeight(24)
        b.setStyleSheet("padding:1px 8px;font-size:12px;")
        pk = self.picked(self.day()).get(nick) or ""
        b.setToolTip((f"已手选:{pk}\n" if pk else "") + f"点一下列出「{nick}」目录下的子文件夹快速导入(也支持直接把文件夹拖到这一行)")
        b.clicked.connect(lambda _c=False, n=nick, btn=b: self._open_import_menu(n, btn))
        lay.addWidget(b, 0, Qt.AlignmentFlag.AlignCenter)
        self.tree.setItemWidget(g, 1, w)

    def _is_today(self) -> bool:
        return self.day() == f"{bj_now().month}.{bj_now().day}"

    def _full_today(self, nick: str) -> bool:
        sent = getattr(self, "today_sent", None) or {}
        return plan.left_today(self.rec, self.st, nick, sent=sent) == 0

    def _done(self, nick: str) -> bool:
        """这个号这天发完了:能发的都发了(列表里的都已发 / 发完挪走了);看的是今天的文件夹时,今天发够规定条数了也算。
        (用户 2026-10-24:切到 25 号准备定明天的,全都显示「发完了」—— 原来不管看哪天都按今天发够了算)"""
        g = self.groups.get(nick)
        if g is None:
            return False
        rows = [g.child(k).data(0, ROW) for k in range(g.childCount())]
        if not rows:
            return bool(self.archived.get(nick))
        if all(self._sent(i) for i in rows):
            return True
        return self._is_today() and self._full_today(nick)

    def _reorder(self, update_sum: bool = True):
        """发完的号沉到下面、收起来、名字后面写「发完了」(用户 2026-10-23:abcde 里 abd 发完了 → c e a b d)。
        没发完的照原来的顺序在上面。"""
        if not self.groups:
            return
        cur = [self.tree.topLevelItem(k) for k in range(self.tree.topLevelItemCount())]
        done = {g.data(0, NICK): self._done(g.data(0, NICK)) for g in cur}
        want = [g for g in cur if not done[g.data(0, NICK)]] + [g for g in cur if done[g.data(0, NICK)]]
        self.tree.setUpdatesEnabled(False)
        self.tree.blockSignals(True)
        try:
            if want != cur:
                opened = {g.data(0, NICK) for g in cur if g.isExpanded()}
                sel = self.selected_rows()
                for g in cur:
                    self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(g))
                for g in want:
                    self.tree.addTopLevelItem(g)
                    g.setExpanded(g.data(0, NICK) in opened and not done[g.data(0, NICK)])
                    self._attach_import_btn(g, str(g.data(0, NICK) or ""))
                for i in sel:
                    if i in self.items:
                        self.items[i].setSelected(True)
            for g in want:
                nick = g.data(0, NICK)
                if g.childCount():
                    self._fill_group(nick, update_sum=False)     # 名字后面写「· 发完了」
                    if done[nick]:
                        g.setExpanded(False)
        finally:
            self.tree.blockSignals(False)
            self.tree.setUpdatesEnabled(True)
        if update_sum:
            self._update_sum()

    def _remember(self, it: QTreeWidgetItem, on: bool):
        if it.data(0, ROW) == -1:
            (self.open_accounts.add if on else self.open_accounts.discard)(it.data(0, NICK))

    def expand_all(self, on: bool):
        for nick, g in self.groups.items():
            g.setExpanded(on)
        self.open_accounts = set(self.groups) if on else set()

    def _double(self, it: QTreeWidgetItem, _col: int):
        i = it.data(0, ROW)
        if not (isinstance(i, int) and i >= 0):
            return
        if self.state.get(i) == "结果不明" and not self.busy(self.videos[i].account):   # 双击「不确定发没发」的:直接问(体验报告)
            v = self.videos[i]
            hint = self._unsure_hint.get(pkey(v.path))
            box = QMessageBox(QMessageBox.Icon.Question, "这条发出去了吗?",
                              f"「{v.title[:40]}」\n\n发布请求发出去了,但没收到企鹅号的回话。\n" +
                              (f"{hint}。\n\n改成没发出去,之后就能再发。" if hint else
                               "软件过几分钟会自己去企鹅号查;着急的话去后台看一眼,这条有没有发出去?"),
                              QMessageBox.StandardButton.NoButton, self)
            b1 = box.addButton("发出去了", QMessageBox.ButtonRole.YesRole)
            b2 = box.addButton("没发出去(可以再发)", QMessageBox.ButtonRole.NoRole)
            box.addButton("还没去看", QMessageBox.ButtonRole.RejectRole)
            if hint:
                box.setDefaultButton(b2)
            box.exec()
            if box.clickedButton() in (b1, b2):
                self.resolve_unsure(i, box.clickedButton() is b1)
            return
        self.reveal(i)

    def _edit_current(self):
        it = self.tree.currentItem()
        i = it.data(0, ROW) if it else -1
        if isinstance(i, int) and i >= 0 and not self.busy(self.videos[i].account):
            self.edit_title(i)

    def _status_text(self, i: int) -> tuple[str, list]:
        v = self.videos[i]
        c = v.checks or {}
        probs = checks.problems(v) if c else []
        st = self.state.get(i, "")
        if st == "结果不明":
            if self._unsure_hint.get(pkey(v.path)):
                return "后台没找到,多半没发上 · 双击确认", probs
            return "不确定发没发 · 软件在查(也能双击确认)", probs
        if st:
            return st, probs
        if c and probs:
            return "要处理", probs
        if c and i in self._dups:
            return "要处理", [self._dups[i]]
        if c and self._blocked.get(v.account):
            return "要处理", [f"这个号整批先不发({self._blocked[v.account]} 条像别的游戏,可能放错了)"]
        if c and not probs:
            return ("能发(已转竖屏)" if c.get("converted") else "能发"), probs
        return "", probs

    def _fill(self, i: int, group: bool = True):
        v = self.videos[i]
        it = self.items.get(i)
        if it is None:
            return
        c = v.checks or {}
        st, probs = self._status_text(i)
        res = (f"{c['w']}×{c['h']}" if c.get("w") else "") if c else "没检查"
        from qe import gamecheck
        hint = gamecheck.ai_hint(v.account, v.title) if c and not self._sent(i) else ""
        note = "、".join(probs) if c else ""
        if hint:
            note = (note + "、" if note else "") + f"(AI 觉得像《{hint}》,不拦)"
        fuzzy = sharp.text(getattr(v, "sharp", None)) if c and not self._sent(i) else ""
        if fuzzy:
            note = (note + "、" if note else "") + fuzzy
        mute = audiocheck.text(getattr(v, "audio", None)) if c and not self._sent(i) else ""
        if mute:
            note = (note + "、" if note else "") + mute
        pair = self._check_pair(i)
        for col, t in enumerate([v.title, res, note, st, checkline.cell(pair)]):
            it.setText(col, t)
            it.setToolTip(col, v.path if col == 0 else (self.why.get(i) or t) if col == 3 else checkline.tip(pair) if col == 4 else t)
        if mute and not (c.get("wm") or {}).get("hits") and not (c.get("ads") or {}).get("hits") and not (c.get("outro") or {}).get("hits"):
            it.setToolTip(2, audiocheck.detail(getattr(v, "audio", None)) + "\n只是提醒,不拦发布。看过没问题:右键「声音没问题」")
        ad = c.get("ads") or {}
        if ad.get("hits") and not (c.get("wm") or {}).get("hits"):     # 鼠标放上去看是哪几句
            it.setToolTip(2, "查到的口播广告" + ("(已经剪掉了)" if ad.get("blurred") else "(你标过:不是广告)" if ad.get("ok") else "") +
                          ":\n" + "\n".join(f"{int(x['start']) // 60}:{int(x['start']) % 60:02d}  {x['text']}" for x in ad["hits"][:8]))
        wm = c.get("wm") or {}
        outro = c.get("outro") or {}
        if wm.get("hits") and wm.get("shot") and os.path.isfile(wm["shot"]):   # 鼠标放上去看查到水印的那一帧(红框)
            from PySide6.QtCore import QUrl
            src = QUrl.fromLocalFile(wm["shot"]).toString()
            it.setToolTip(2, f"<b>{checks.wm_text(wm)}</b>" + ("(已经糊掉了)" if wm.get("blurred") else "(你标过:不用管)" if wm.get("ok") else "") +
                          f"<br><img src='{src}' width='300'><br>不是水印:右键「没水印 / 不用管,这条能发」")
        elif outro.get("hits"):
            oh = outrocheck.hit_info(outro) or {}
            st_s = outrocheck.fmt_time(oh.get("start", 0))
            tail_txt = ("(已经剪掉了)" if outro.get("blurred") else "(你标过:没问题)" if outro.get("ok")
                        else f"从 {st_s} 剪到最后(约 {oh.get('cut', 0):.1f} 秒)")
            tip_html = (f"<b>{outrocheck.TEXT}({html_escape(str(oh.get('kind') or '求关注'))})</b> {html_escape(tail_txt)}"
                        + (f"<br>{html_escape(str(oh.get('reason')))} " if oh.get("reason") else ""))
            shot = outro.get("shot") or ""
            if shot and os.path.isfile(shot):
                from PySide6.QtCore import QUrl
                tip_html += f"<br><img src='{QUrl.fromLocalFile(shot).toString()}' width='300'>"
            if not outro.get("blurred") and not outro.get("ok"):
                tip_html += "<br>误报:右键「结尾没问题,这条能发」"
            it.setToolTip(2, tip_html)
        if i in self._dups and self._dups[i] in ("发过相同视频", "同批重复视频"):
            ref = (self._dup_ref or {}).get(i, "")
            it.setToolTip(2, f"{self._dups[i]}" + (f"：和《{ref}》视频内容完全一致" if ref else "") + "\n看过确认不是重复的可右键「看过了,不是重复的,放行」")
        bg = GREEN if st.startswith("已发") else ORANGE if st == "结果不明" else RED if st.startswith(FAILED) \
            else YELLOW if probs else None
        for col in range(len(COLS)):
            it.setBackground(col, bg if bg else QColor(0, 0, 0, 0))
        if group:
            self._fill_group(v.account)
            self._apply_filter(only=it)

    def _fill_group(self, nick: str, update_sum: bool = True):
        g = self.groups.get(nick)
        if g is None or not g.childCount():
            return
        rows = [g.child(k).data(0, ROW) for k in range(g.childCount())]
        n = len(rows)
        sent = sum(1 for i in rows if self.state.get(i, "").startswith("已发"))
        checked = [i for i in rows if self.videos[i].checks]
        bad = sum(1 for i in checked if (checks.problems(self.videos[i]) or self._blocked.get(self.videos[i].account)
                                         or i in self._dups) and not self._sent(i))
        fail = sum(1 for i in rows if self.state.get(i, "").startswith(FAILED[:2]))
        unsure = sum(1 for i in rows if self.state.get(i, "") == "结果不明")
        ok = sum(1 for i in rows if self._can_send(i) and not self.state.get(i, "").startswith(FAILED))
        pk = "(手选文件夹)" if nick in self.picked(self.day()) else ""
        b_lbl = self.busy_accounts().get(nick, "")
        g.setText(0, f"{nick}  {n} 条{pk}" + (f" · {b_lbl}" if b_lbl else (" · 发完了" if self._done(nick) else "")))
        g.setText(1, "")
        parts = []
        if not checked:
            parts.append("没检查")
        if bad:
            parts.append(f"有问题 {bad}")
        if fail:
            parts.append(f"没发成 {fail}")
        if unsure:
            parts.append(f"结果不明 {unsure}")
        if self._blocked.get(nick):
            parts.insert(0, f"可能放错了 {self._blocked[nick]}")
        g.setText(2, " · ".join(parts))
        base = "发完了" if n and sent == n else (f"能发 {ok}" if checked else "")
        q = self._quota_text(nick)
        g.setText(3, " · ".join(x for x in (base, q) if x))
        g.setToolTip(3, "「今天 X / Y」= 今天(按发出去的时间)已经发了 X 条,规定每天 Y 条")
        g.setText(4, checkline.group_text([self._check_pair(i) for i in rows if not self._sent(i)]))
        g.setToolTip(4, g.text(4))
        g.setToolTip(0, self.picked(self.day()).get(nick, "") or nick)
        col = GREEN if n and sent == n else ORANGE if unsure else YELLOW if bad or fail else None
        for c in range(len(COLS)):
            g.setBackground(c, col if col else QColor(0, 0, 0, 0))
        if update_sum:
            self._update_sum()

    def _qday(self) -> str:
        """看的这天是哪天(2026-10-25);没选 / 认不出 → 今天。"""
        from datetime import date
        try:
            m, d = (int(x) for x in str(self.day() or "").split(".")[:2])
            n = bj_now()
            y = n.year + 1 if m < n.month - 6 else n.year - 1 if m > n.month + 6 else n.year
            return date(y, m, d).strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            return plan.today()

    def _day_sent(self) -> dict:
        """这天每个号发了几条(看今天就是今天的)。"""
        return (getattr(self, "today_sent", {}) or {}) if self._is_today() else (getattr(self, "day_sent", {}) or {})

    def _quota_text(self, nick: str) -> str:
        """号那一行的进度:看哪天就是哪天发了几条 / 这天规定几条。"""
        q = plan.quota_on(self.st, nick, self._qday())
        t = self._day_sent().get(nick, 0)
        tag = "今天" if self._is_today() else (self.day() or "今天")
        if q and plan.is_free(self.st, nick):            # 有多少发多少(电竞情报馆,用户 2026-10-27):不卡条数
            return f"{tag} {t} · 有多少发多少"
        if not q:
            return f"{tag} {t}" if t else ""
        return f"{tag} {t}/{q}" + (" √" if t >= q else "")

    def _quota_nicks(self) -> list[tuple[str, int]]:
        """有规定条数的号:[(号, 每天几条)]。账号还没搬(nicks 空)就用列表里出现的号(审查 14:原来没号可算时写「都发够了」)。"""
        names = apiacc.nicks() or sorted({v.account for v in self.videos})
        return [(n, q) for n in names for q in (plan.quota_on(self.st, n, self._qday()),) if q
                and not plan.is_free(self.st, n)]             # 有多少发多少的号不算「达标没达标」(电竞情报馆)

    def _quota_card(self):
        """「今天达标」卡片:有规定的号里这天发够了几个(按发出去的时间算)。"""
        got = self._day_sent()
        qs = self._quota_nicks()
        if not qs:
            return "–"
        ok = sum(1 for n, q in qs if got.get(n, 0) >= q)
        return (f"{ok} / {len(qs)}", "good" if ok == len(qs) else "")

    def _quota_sub(self) -> str:
        got = self._day_sent()
        qs = self._quota_nicks()
        if not qs:
            return "没有规定条数的号"
        short = sum(max(0, q - got.get(n, 0)) for n, q in qs)
        tag = "今天" if self._is_today() else (self.day() or "今天")
        return f"{tag}还差 {short} 条" if short else f"{tag}都发够了 √"

    def _update_sum(self):
        self._refresh_dups()
        self._refresh_blocked()
        n = len(self.videos)
        sent = sum(1 for i in range(n) if self.state.get(i, "").startswith("已发"))
        checked = [i for i in range(n) if self.videos[i].checks]
        n_done = sum(1 for i in range(n) if self.videos[i].checks or self._sent(i))
        ok, self._over = self._quota_cap([i for i in range(n) if self._can_send(i) and not self.state.get(i, "").startswith(FAILED)])
        bad = sum(1 for i in checked if (checks.problems(self.videos[i]) or self._blocked.get(self.videos[i].account)
                                         or i in self._dups) and not self._sent(i))
        fail = sum(1 for i in range(n) if self.state.get(i, "").startswith(FAILED[:2]))
        accs = {}
        for i, v in enumerate(self.videos):
            accs.setdefault(v.account, []).append(self.state.get(i, "").startswith("已发"))
        arch = getattr(self, "archived", {}) or {}
        for nick in arch:
            accs.setdefault(nick, [])                     # 发完挪走了的号:列表里没视频,算发完
        done = sum(1 for xs in accs.values() if all(xs))
        unsure = sum(1 for i in range(n) if self.state.get(i, "") == "结果不明")
        gone = sum(arch.values())
        self.lab_sum.setText("" if n_done >= n or not n else f"{n - n_done} 条还没检查完…")
        subs = [x for x in ((f"不确定发没发 {unsure}" if unsure else ""), (f"没发成 {fail}" if fail else ""),
                            (f"有问题 {bad}" if bad else "")) if x]
        self.cards.set(all=n + gone, ok=(ok, "good" if ok else ""), bad=(bad + fail + unsure, "warn" if bad + fail + unsure else ""),
                       sent=sent + gone, accs=self._quota_card(),
                       bad_sub=" · ".join(subs),
                       ok_sub="点「现在发布」发这些" if ok else "",
                       sent_sub=f"其中 {gone} 条已挪走" if gone else "", all_sub="", accs_sub=self._quota_sub())
        cats = {"v": 0, "t": 0, "w": 0, "o": 0}
        for i in checked:
            if self._sent(i):
                continue
            ps = checks.problems(self.videos[i])
            if any(p in ("横屏", "偏方要转竖屏") for p in ps):
                cats["v"] += 1
            if any("话题" in p or "空格" in p or "要删" in p for p in ps):
                cats["t"] += 1
            if any("水印" in p or "广告" in p for p in ps):
                cats["w"] += 1
            if any(p.startswith("标题有「") and "要删" not in p for p in ps):
                cats["o"] += 1
        self._hero_args = (n, sent, n_done, ok, bad, fail, unsure, gone, cats)
        self._hero_update(*self._hero_args)

    def _hidden(self, i: int) -> bool:
        if getattr(self, "k_undone", None) is not None and self.k_undone.isChecked() and self._done(self.videos[i].account):
            return True
        key = self.e_find.text().strip().lower()
        if key and key not in self.videos[i].title.lower():
            return True
        seg = getattr(self, "_segk", "all")
        if seg == "ok":
            return not (self._can_send(i) and not self.state.get(i, "").startswith(FAILED))
        if seg == "sent":
            return not self.state.get(i, "").startswith("已发")
        if self.k_bad.isChecked():
            st, probs = self._status_text(i)
            return not (probs or st.startswith(FAILED) or st == "结果不明") or st.startswith("已发")
        return False

    def _apply_filter(self, only: QTreeWidgetItem | None = None):
        if only is not None:
            only.setHidden(self._hidden(only.data(0, ROW)))
            return
        for i, it in self.items.items():
            it.setHidden(self._hidden(i))
        for nick, g in self.groups.items():
            if not g.childCount():
                g.setHidden(self.filtering())
                continue
            vis = any(not g.child(k).isHidden() for k in range(g.childCount()))
            g.setHidden(not vis)
            if self.filtering() and vis:
                g.setExpanded(True)
        self._update_scope()

    def selected_rows(self) -> list[int]:
        """选中的视频;选中号 = 这个号的全部(过滤掉了看不见的不算)。"""
        out = set()
        for it in self.tree.selectedItems():
            i = it.data(0, ROW)
            if i == -1:
                out |= {it.child(k).data(0, ROW) for k in range(it.childCount()) if not it.child(k).isHidden()}
            elif isinstance(i, int):
                out.add(i)
        return sorted(out)

    def rows_of(self, nick: str) -> list[int]:
        return [i for i, x in enumerate(self.videos) if x.account == nick]

    # ---------------- 手动给号选文件夹(旧软件的「选择」) ----------------
    def picked(self, date: str) -> dict:
        return dict((self.st.get("api_picked") or {}).get(date) or {})

    def _set_pick(self, date: str, nick: str, folder: str):
        allp = dict(self.st.get("api_picked") or {})
        day = dict(allp.get(date) or {})
        if folder:
            day[nick] = folder
        else:
            day.pop(nick, None)
        if day:
            allp[date] = day
        else:
            allp.pop(date, None)
        self.st["api_picked"] = allp
        self.st.save()

    def _refresh_worker_badge(self):
        try:
            from qe import worker_hub
            hub = worker_hub.active_hub()
            ws = hub.list_workers() if hub else []
            online = [w for w in ws if w.get("online")]
            if online:
                busy_n = sum(1 for w in online if w.get("busy_tasks"))
                self.b_workers.setText(f"算力: {len(online)}台在线" + (f"({busy_n}忙)" if busy_n else ""))
            else:
                self.b_workers.setText("算力节点")
        except Exception:
            pass

    def open_workers(self):
        from .worker_dlg import WorkerDialog
        dlg = WorkerDialog(self.st, parent=self, on_saved=self._refresh_worker_badge)
        dlg.exec()
        self._refresh_worker_badge()

    def pick_folder(self, nick: str = ""):
        if self._quiet_only():
            self._stop_quiet()
        if nick and self.busy(nick):
            QMessageBox.information(self, "给号选文件夹", f"「{nick}」正在后台干活,做完或点「停」以后再换文件夹。")
            return
        d = self.day()
        if not d:
            QMessageBox.information(self, "给号选文件夹", "先在左上角选是哪天的。")
            return
        if not nick:
            names = [n for n in apiacc.nicks() if not self.busy(n)]
            if not names:
                all_n = apiacc.nicks()
                QMessageBox.information(self, "给号选文件夹", "这几个号都在后台干活呢,等做完或点「停」再换。" if all_n else "还没搬账号。")
                return
            nick, ok = QInputDialog.getItem(self, "给号选文件夹", f"{d} 给哪个号选文件夹?", names, 0, False)
            if not ok:
                return
        if self.busy(nick):
            QMessageBox.information(self, "给号选文件夹", f"「{nick}」正在后台干活,做完或点「停」以后再换文件夹。")
            return
        start = apisrc.account_folders(self.roots(), {nick}).get(nick) or self.picked(d).get(nick) or (self.roots() or [""])[0]
        f = QFileDialog.getExistingDirectory(self, f"{nick}:{d} 要发的视频在哪个文件夹", start)
        if not f:
            return
        self._apply_pick(nick, f)

    def _apply_pick(self, nick: str, f: str) -> bool:
        """统一入口:行内菜单、系统选框、拖拽文件夹都走这里(带防串号保护)。"""
        if self._quiet_only():
            self._stop_quiet()
        d = self.day()
        if not d:
            QMessageBox.information(self, "给号选文件夹", "先在左上角选是哪天的。")
            return False
        if self.busy(nick):
            QMessageBox.information(self, "给号选文件夹", f"「{nick}」正在后台干活,做完或点「停」以后再换文件夹。")
            return False
        f = os.path.normpath(f)
        why = self._bad_pick(d, nick, f)
        if why:
            QMessageBox.warning(self, "给号选文件夹", why)
            return False
        self._set_pick(d, nick, f)
        n = len(apisrc._videos_in(f, nick, d))
        self.say(f"{d}「{nick}」只发这个文件夹里的 {n} 条:{os.path.basename(f)}")
        self._refresh_accounts({nick})
        return True

    _SKIP_SUB = ("横屏原片", "水印原片", "广告原片", "结尾原片", "重复删除", "打回视频")

    def _candidate_folders(self, nick: str) -> list[tuple[str, str, int]]:
        """列出该作者根目录下的可选文件夹:[(显示名, 绝对路径, 视频数)],最新日期与最近修改排前面。"""
        from gui.widgets import newest_first
        roots = apisrc.account_folder_list(self.roots(), {nick}).get(nick) or []
        d = self.day() or ""
        out: list[tuple[str, str, int]] = []
        seen: set[str] = set()
        for r in roots:
            kr = pkey(r)
            if kr not in seen:
                n_root = len(apisrc._videos_in(r, nick, d))
                if n_root > 0:
                    seen.add(kr)
                    out.append((f"本作者根目录 ({os.path.basename(r)})", r, n_root))
            subs = []
            for x in apisrc._subdirs(r):
                if x in self._SKIP_SUB or any(w in x for w in ("已发", "不能用", "脏话", "不行")):
                    continue
                full = os.path.join(r, x)
                kf = pkey(full)
                if kf in seen:
                    continue
                seen.add(kf)
                subs.append((x, full))
            dated = [x for x, _ in subs if apisrc.date_key(x)]
            order_d = {name: idx for idx, name in enumerate(newest_first(dated))}
            def _key(item):
                nm, full = item
                if nm in order_d:
                    return (0, order_d[nm], 0.0)
                try:
                    mt = -os.path.getmtime(full)
                except OSError:
                    mt = 0.0
                return (1, 0, mt)
            for nm, full in sorted(subs, key=_key)[:16]:
                out.append((nm, full, len(apisrc._videos_in(full, nick, d))))
        return out

    def _open_import_menu(self, nick: str, btn: QPushButton):
        """点账号行「导入 ▾」弹出该作者子文件夹快捷清单(2 下搞定,附「其它目录…」和「恢复自动」)。"""
        d = self.day()
        if not d:
            QMessageBox.information(self, "导入文件夹", "先在左上角选是哪天的。")
            return
        if self.busy(nick):
            QMessageBox.information(self, "导入文件夹", f"「{nick}」正在后台干活,做完或点「停」以后再换文件夹。")
            return
        m = QMenu(self)
        cur = self.picked(d).get(nick) or ""
        cur_k = pkey(cur) if cur else ""
        cands = self._candidate_folders(nick)
        if cands:
            for label, path, cnt in cands:
                mark = "✓ " if cur_k and pkey(path) == cur_k else ""
                m.addAction(f"{mark}{label}  ({cnt} 条)", lambda p=path, n=nick: self._apply_pick(n, p))
        else:
            a = m.addAction("(该作者目录下暂无子文件夹)")
            a.setEnabled(False)
        m.addSeparator()
        m.addAction("选择其它文件夹…", lambda n=nick: self.pick_folder(n))
        if cur:
            m.addAction("恢复自动识别（取消手选）", lambda n=nick: self.unpick(n))
        m.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _bad_pick(self, d: str, nick: str, f: str) -> str:
        """这个文件夹不能给这个号:返回原因;能用返回 ""。"""
        k = pkey(f)
        base = os.path.basename(f)
        if any(w in base for w in ("已发", "不能用", "脏话", "不行")):
            return f"「{base}」看名字是不发的(已发 / 不能用 / 脏话),不能选它。"
        arch = str(self.st.get("api_archive") or apisrc.DEFAULT_ARCHIVE).split("{")[0].rstrip("\\/")
        if arch and (k == pkey(arch) or k.startswith(pkey(arch) + os.sep)):
            return "这是发完挪过去的「已发布」文件夹,里面的都发过了,不能再选。"
        for other, path in self.picked(d).items():
            if other != nick and pkey(path) == k:
                return f"这个文件夹已经给「{other}」用了。一个文件夹只能给一个号,不然同一条视频会发到两个号。"
        for other, paths in apisrc.account_folder_list(self.roots(), self.known()).items():
            if other != nick and any(k == pkey(p) or k.startswith(pkey(p) + os.sep) for p in paths):
                return f"这个文件夹是「{other}」的素材文件夹,不能给「{nick}」。"
        return ""

    def unpick(self, nick: str):
        if self._quiet_only():
            self._stop_quiet()
        if self.busy(nick):
            return
        d = self.day()
        self._set_pick(d, nick, "")
        self.say(f"{d}「{nick}」不用手选的文件夹了,回到自动找")
        self._refresh_accounts({nick})

    def _menu(self, pos):
        it = self.tree.itemAt(pos)
        m = QMenu(self)
        pub_busy = self._is_publishing()
        if it is not None:
            if not it.isSelected():
                self.tree.clearSelection()
                it.setSelected(True)
            i = it.data(0, ROW)
            nick = it.data(0, NICK) if i == -1 else self.videos[i].account
            acc_busy = self.busy(nick)
            sel = self.selected_rows()
            sel_ok = not sel or any(not self.busy(self.videos[r].account) for r in sel)
            mine = self.rows_of(nick)
            if acc_busy and not pub_busy:
                m.addAction(f"⏹ 停掉「{nick}」正在干的活", lambda: self.stop(nick))
                m.addSeparator()
            if i != -1 and self.state.get(i) == "结果不明" and len(sel) == 1:
                # 不确定发没发的:只给这几项(体验报告:原来埋在 21 项菜单中间)
                m.addAction("我去后台看了:发出去了", lambda: self.resolve_unsure(i, True)).setEnabled(not acc_busy)
                m.addAction("我去后台看了:没发出去(可以再发)", lambda: self.resolve_unsure(i, False)).setEnabled(not acc_busy)
                m.addSeparator()
                m.addAction("复制标题(去后台搜)", lambda: self._copy(self.videos[i].title))
                m.exec(self.tree.viewport().mapToGlobal(pos))
                return
            # 老手试用 2026-10-21:原来 21 项、一屏放不下,常用的埋在下面 → 常用的放上面,不常用的收进子菜单,发布放最底下
            n_s = len(sel)
            if i != -1 and self.state.get(i, "").startswith("已发") or (i != -1 and self.rec.sent_row(self.videos[i].path)):
                m.addAction("改回没发(拎回来重发)…", lambda: self.unsend_rows(sel or [i])).setEnabled(sel_ok)
                if len(sel) <= 1:
                    m.addAction("在企鹅号删掉这条…", lambda: self.delete_remote_row(i)).setEnabled(not acc_busy)
                m.addSeparator()
            dup_rows = [r for r in (sel or ([i] if i != -1 else [])) if self._dups.get(r) in ("发过相同视频", "同批重复视频")]
            has_any_dup = (i != -1 and bool(self._dups.get(i)))
            if has_any_dup or dup_rows:
                if has_any_dup:
                    m.addAction("对比原片…（看看是不是同一个）", lambda: self.compare_dup_file(i))
                if dup_rows:
                    m.addAction(f"看过了,不是重复的,放行(选中 {len(dup_rows)} 条)", lambda: self.release_dup_file(dup_rows)).setEnabled(not acc_busy)
                m.addSeparator()
            if i != -1:
                from qe import apicover
                if apicover.find(self.videos[i].path):
                    m.addAction("看封面(员工放的)", lambda: self._open_file(apicover.find(self.videos[i].path)))
                else:
                    m.addAction("看封面 / 换一帧…(没放封面,软件自动挑的)", lambda: self.auto_cover_dialog(i))
                m.addAction("改标题…(F2)", lambda: self.edit_title(i)).setEnabled(not acc_busy and not self._sent(i))
                m.addAction("复制标题", lambda: self._copy(self.videos[i].title))
                m.addAction("打开所在文件夹", lambda: self.reveal(i))
            if sel:
                m.addAction(f"转标准竖屏(选中 {n_s} 条)", lambda: self.run_vertical(sel)).setEnabled(sel_ok)
                m.addAction(f"整理标题(选中 {n_s} 条)", lambda: self.run_topic(sel)).setEnabled(sel_ok)
            from qe import gamecheck
            if i != -1 and not self._sent(i) and gamecheck.account_game(nick):
                g0 = gamecheck.by_words(nick, self.videos[i].title)[0] or gamecheck.ai_hint(nick, self.videos[i].title)
                hint = gamecheck.ai_hint(nick, self.videos[i].title)
                if hint and not gamecheck.alien(nick, self.videos[i].title):
                    home = self._game_home(hint)
                    if home:
                        m.addSeparator()
                        d = os.path.basename(os.path.dirname(self.videos[i].path))
                        m.addAction(f"AI 觉得像《{hint}》:真放错了就挪到「{home[0]}」的 {d}",
                                    lambda: self.move_to_game(i)).setEnabled(not acc_busy)
                if gamecheck.store().ok(nick, self.videos[i].title):
                    m.addSeparator()
                    m.addAction("其实不是这个号的游戏(先不发)", lambda: self.set_game_ok(i, False)).setEnabled(not acc_busy)
                elif gamecheck.alien(nick, self.videos[i].title):
                    # 新员工试用 2026-10-21:原来只有「能发」一条路,真放错了没地方点。放错了排第一个
                    m.addSeparator()
                    m.addAction(f"标题像《{g0}》的").setEnabled(False)
                    home = self._game_home(g0)
                    if home:
                        d = os.path.basename(os.path.dirname(self.videos[i].path))
                        m.addAction(f"放错了:挪到「{home[0]}」的 {d}", lambda: self.move_to_game(i)).setEnabled(not acc_busy)
                    m.addAction("先不发,留在这", lambda: self.set_game_ok(i, False)).setEnabled(not acc_busy)
                    m.addAction("看过了,是这个号的,能发", lambda: self.confirm_game_ok(i)).setEnabled(not acc_busy)
            if gamecheck.account_game(nick):
                day = self.day()
                if self._blocked.get(nick):
                    m.addSeparator()
                    m.addAction(f"「{nick}」这批确认没放错,能发", lambda: self.set_batch_ok(nick, True)).setEnabled(not acc_busy)
                elif gamecheck.store().batch_ok(nick, day):
                    m.addSeparator()
                    m.addAction(f"「{nick}」取消「确认没放错」(这批先不发)", lambda: self.set_batch_ok(nick, False)).setEnabled(not acc_busy)
            if i != -1 and not self._sent(i) and titleclean.ad_words(self.videos[i].title):
                m.addSeparator()
                if titleclean.store().ok(self.videos[i].account, self.videos[i].title):
                    m.addAction("标题广告:其实还没剪(先不发)", lambda: self.set_title_ad_ok(i, False)).setEnabled(not acc_busy)
                else:
                    m.addAction("标题有广告词:视频里的广告剪好了 / 不是广告,能发", lambda: self.set_title_ad_ok(i, True)).setEnabled(not acc_busy)
            if i != -1 and not self._sent(i):
                from qe import titledate
                v0 = self.videos[i]
                if titledate.store().ok(v0.account, v0.title):
                    m.addSeparator()
                    m.addAction("标题日期:其实过期了(先不发)", lambda: self.set_title_date_ok(i, False)).setEnabled(not acc_busy)
                elif titledate.bad_dates(v0.title):
                    m.addSeparator()
                    m.addAction("标题日期没问题(不是日期 / 就要发),能发", lambda: self.set_title_date_ok(i, True)).setEnabled(not acc_busy)
                from qe import longcheck
                dur0 = (v0.checks or {}).get("dur")
                if longcheck.is_long(dur0):
                    m.addSeparator()
                    if longcheck.store().ok(v0.account, v0.title):
                        m.addAction(f"超10分钟({longcheck.fmt_dur(dur0)}):先不发", lambda: self.set_long_ok(i, False)).setEnabled(not acc_busy)
                    elif self.st.get("long_check", True):
                        m.addAction(f"时长没问题({longcheck.fmt_dur(dur0)}),能发", lambda: self.set_long_ok(i, True)).setEnabled(not acc_busy)
            ad = (self.videos[i].checks or {}).get("ads") if i != -1 else None
            if ad and ad.get("hits") and not self._sent(i):
                m.addSeparator()
                if ad.get("blurred"):
                    m.addAction("口播广告已经剪掉了(原片在「广告原片」里)").setEnabled(False)
                elif ad.get("ok"):
                    m.addAction("其实是广告(先不发)", lambda: self.set_ad_ok(i, False)).setEnabled(not acc_busy)
                else:
                    m.addAction("不是广告,这条能发", lambda: self.set_ad_ok(i, True)).setEnabled(not acc_busy)
            wm = (self.videos[i].checks or {}).get("wm") if i != -1 else None
            if wm and wm.get("hits") and not self._sent(i):
                m.addSeparator()
                if wm.get("shot"):
                    m.addAction("看水印截图", lambda: self._open_file(wm["shot"]))
                if wm.get("blurred"):
                    m.addAction("水印已经糊掉了(原片在「水印原片」里)").setEnabled(False)
                elif wm.get("ok"):
                    m.addAction("其实有水印(先不发)", lambda: self.set_wm_ok(i, False)).setEnabled(not acc_busy)
                else:
                    m.addAction("没水印 / 不用管,这条能发", lambda: self.set_wm_ok(i, True)).setEnabled(not acc_busy)
            if i != -1 and sharp.flagged(getattr(self.videos[i], "sharp", None)):
                m.addSeparator()
                m.addAction("清晰度没问题", lambda: self.set_sharp_ok(i))
            if i != -1 and not self._sent(i) and audiocheck.flagged(getattr(self.videos[i], "audio", None)):
                m.addSeparator()
                m.addAction("声音没问题", lambda: self.set_audio_ok(i))
            crop = (self.videos[i].checks or {}).get("crop") if i != -1 else None
            if crop and crop.get("hits") and not self._sent(i):
                m.addSeparator()
                if crop.get("ok"):
                    m.addAction("其实字幕被裁了(先不发)", lambda: self.set_crop_ok(i, False)).setEnabled(not acc_busy)
                else:
                    m.addAction("没被裁,这条能发", lambda: self.set_crop_ok(i, True)).setEnabled(not acc_busy)
            outro = (self.videos[i].checks or {}).get("outro") if i != -1 else None
            if outro and outro.get("hits") and not self._sent(i):
                m.addSeparator()
                if outro.get("shot"):
                    m.addAction("看结尾截图", lambda: self._open_file(outro["shot"]))
                if outro.get("blurred"):
                    m.addAction("求关注结尾已经剪掉了(原片在「结尾原片」里)").setEnabled(False)
                elif outro.get("ok"):
                    m.addAction("其实结尾要求关注(先不发)", lambda: self.set_outro_ok(i, False)).setEnabled(not acc_busy)
                else:
                    m.addAction("结尾没问题,这条能发", lambda: self.set_outro_ok(i, True)).setEnabled(not acc_busy)
            m.addSeparator()
            if sel:
                mc = m.addMenu("检查")
                mc.addAction(f"检查选中的 {n_s} 条", lambda: self.run_check(sel)).setEnabled(sel_ok)
                mc.addAction(f"高级检查选中的 {n_s} 条(再查水印)", lambda: self.run_check(sel, deep=True)).setEnabled(sel_ok)
                mc.addAction(f"查口播广告(选中 {n_s} 条)", lambda: self.run_ads(sel)).setEnabled(sel_ok)
                mw = m.addMenu("水印 / 口播广告")
                mw.addAction(f"模糊水印(选中 {n_s} 条)", lambda: self.run_blur(sel)).setEnabled(sel_ok)
                mw.addAction(f"剪掉口播广告(选中 {n_s} 条)", lambda: self.run_cut(sel)).setEnabled(sel_ok)
                mt = m.addMenu("标题 / 话题")
                mt.addAction(f"只整理写法、不用 AI(选中 {n_s} 条)", lambda: self.tidy_titles(sel)).setEnabled(sel_ok)
                mt.addAction(f"批量改话题(选中 {n_s} 条)…", lambda: self.set_topic(sel)).setEnabled(sel_ok)
                mt.addAction(f"批量替换标题里的字(选中 {n_s} 条)…", lambda: self.replace_titles(sel)).setEnabled(sel_ok)
            ma = m.addMenu(f"「{nick}」这个号")
            ma.addAction(f"只检查「{nick}」的 {len(mine)} 条", lambda: self.run_check(mine)).setEnabled(not acc_busy)
            ma.addAction(f"去企鹅号核对「{nick}」今天发了几条…", lambda: self.verify_one(nick)).setEnabled(not acc_busy)
            n_today = self._today_sent_count(nick)
            ma.addAction(f"清除「{nick}」今天的已发记录(后台已删了要重发)…" + (f" 现在记着 {n_today} 条" if n_today else ""),
                         lambda: self.void_today_sent(nick)).setEnabled(not acc_busy and n_today > 0)
            ma.addAction(f"给「{nick}」换个文件夹…", lambda: self.pick_folder(nick)).setEnabled(not acc_busy)
            if nick in self.picked(self.day()):
                ma.addAction(f"「{nick}」不用手选的文件夹了(自动找)", lambda: self.unpick(nick)).setEnabled(not acc_busy)
            if plan.quota_of(self.st, nick):
                ma.addAction(f"今天临时多发几条…(今天规定 {plan.quota_on(self.st, nick)} 条)",
                             lambda: self.add_extra_today(nick)).setEnabled(not acc_busy)
            ma.addSeparator()
            ma.addAction(f"只发「{nick}」的…", lambda: self.run_publish(mine)).setEnabled((not pub_busy) and (not acc_busy))
            mo = m.addMenu("其它")
            mo.addAction("给别的号选文件夹…", lambda: self.pick_folder()).setEnabled(self.b_pick.isEnabled())
            mo.addAction("全部展开", lambda: self.expand_all(True))
            mo.addAction("全部收起", lambda: self.expand_all(False))
            if sel:
                m.addSeparator()
                m.addAction(f"发布选中的 {n_s} 条…", lambda: self.run_publish(sel)).setEnabled((not pub_busy) and sel_ok)
            m.exec(self.tree.viewport().mapToGlobal(pos))
            return
        m.addAction("给别的号选文件夹…", lambda: self.pick_folder()).setEnabled(self.b_pick.isEnabled())
        m.addAction("全部展开", lambda: self.expand_all(True))
        m.addAction("全部收起", lambda: self.expand_all(False))
        m.exec(self.tree.viewport().mapToGlobal(pos))

    @staticmethod
    def _open_file(path: str):
        try:
            os.startfile(path)
        except OSError:
            pass

    def set_wm_ok(self, i: int, ok: bool):
        """人看过截图:ok=True 是误报(没水印 / 不用管)→ 能发;False 确实有水印 → 不发。选了好几条一起标。"""
        rows = [r for r in (self.selected_rows() or [i]) if (self.videos[r].checks or {}).get("wm", {}).get("hits")]
        for r in rows or [i]:
            v = self.videos[r]
            wmstore.set_ok(v.path, ok)
            if v.checks and v.checks.get("wm"):
                v.checks["wm"]["ok"] = ok
            self._remember_check(v)
            self._fill(r)
        self.say(f"{len(rows) or 1} 条标成" + ("「没水印,能发」" if ok else "「有水印,先不发」"))
        self._update_scope()

    @staticmethod
    def _copy(t: str):
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(t)

    AUTO_REPUBLISH_UNSURE = True                      # 2026-12-30: 查后台确认没发上时自动解锁并重发（同一条最多自动重发 2 次）

    def check_unsure(self, force: bool = False):
        """「结果不明 / 发布中」的去企鹅号查一下(后台线程,只读)。开始发 2 分钟以后才查;15 分钟以内每 3 分钟一次,
        之后每 15 分钟一次,超过一天的只在 force(打开 / 刷新)时查。正在发布的时候不查(不跟发布抢)。"""
        import threading
        import time as _time
        from qe import unsure
        if self.busy() or (self._unsure_thread and self._unsure_thread.is_alive()):
            return
        now = bj_now().replace(tzinfo=None)
        accs = {a["nick"]: a for a in apiacc.load()}
        due = []
        for r in self.rec.unsure_paths():
            if r["account"] not in accs:
                continue
            m = unsure.elapsed_min(r, now)
            last = self._unsure_last.get(r["id"])
            gap = 3 if m < unsure.WAIT_MIN else 15
            if m < 2 or (m > 24 * 60 and not force):
                continue
            if not force and last and _time.time() - last < gap * 60:
                continue
            due.append(r)
        if not due:
            return

        def run():
            from qe import omapi
            out = []
            for r in due:
                if self.busy():                          # 开始发布了:先停,下回再查
                    break
                try:
                    a = accs[r["account"]]
                    cl = omapi.Client(a["client_id"], apiacc.unseal(a["secret"]))
                    res = unsure.probe_status(cl, r, nick=r["account"], now=now)
                    out.append((r, res, ""))
                except Exception as e:
                    out.append((r, None, str(e)[:80]))
            self._unsure_got.emit(out)
        for r in due:
            self._unsure_last[r["id"]] = _time.time()
        self._unsure_thread = threading.Thread(target=run, daemon=True)
        self._unsure_thread.start()

    def _spawn_unsure_republish(self, by_acc: dict[str, list]):
        """把查后台确认没发上的视频按账号丢给全自动引擎静默重发，并同步点亮 AI 助手看板。"""
        import threading
        from qe import aplog, autopilot as AP
        day_iso = bj_now().strftime("%Y-%m-%d")
        win = self.window() if hasattr(self, "window") else None
        hub = getattr(win, "assistant_hub", None) if win is not None else None
        for nick, vs in by_acc.items():
            if not vs:
                continue
            aplog.write("结果不明自动重发", f"后台查无这 {len(vs)} 条视频，已自动解锁并开始重发", level="INFO", account=nick, day_iso=day_iso)
            if hub is not None and hasattr(hub, "notify_external_start"):
                try:
                    hub.notify_external_start(nick, len(vs))
                except Exception:
                    pass

            def _go(nk=nick, vlist=list(vs)):
                rep, err_s = None, ""
                try:
                    rep = AP.run(self.st, self.rec, day=day_iso, accounts=[nk], explicit_videos=vlist)
                except Exception as e:
                    err_s = str(e)
                    aplog.write("结果不明自动重发", f"自动重发异常：{e}", level="ERROR", account=nk, day_iso=day_iso)
                finally:
                    if hub is not None and hasattr(hub, "notify_external_done"):
                        try:
                            hub.notify_external_done(nk, rep, err_s)
                        except Exception:
                            pass
                    try:
                        self._unsure_repub_done.emit(nk)
                    except Exception:
                        pass

            threading.Thread(target=_go, daemon=True, name=f"unsure_repub_{nick}").start()

    def _unsure_apply(self, out: list):
        """查回来了：
        - 后台查到（已发布/加工中/审核中/定时）：自动记成已发并归档，绝不重发；
        - 后台确认没有（网页实时满3分钟 / 接口同步满5分钟 / 满15分钟）：自动解锁并重新发一次（同一条最多自动重发 2 次）。"""
        from qe import aplog, unsure
        now = bj_now().replace(tzinfo=None)
        md_now = f"{now.month}.{now.day}"
        by_key = {pkey(v.path): i for i, v in enumerate(self.videos)}
        accs_map = {a["nick"]: a for a in apiacc.load()}
        found = missing = requeued = 0
        to_republish: dict[str, list[apisrc.ApiVideo]] = {}

        for r, res, err in out:
            if err or not isinstance(res, dict):
                continue
            k = pkey(r["path"])
            outcome = str(res.get("outcome") or "")
            if outcome == "found_on":
                if hasattr(self.rec, "resolve_snapshot"):
                    changed = self.rec.resolve_snapshot(
                        int(r["id"]),
                        str(r.get("status") or ""),
                        int(r.get("sync_rev") or 0),
                        True,
                        str(res.get("pub_time") or ""),
                        str(res.get("aid") or ""),
                        str(res.get("vid") or ""),
                    )
                    if not changed:
                        continue
                else:
                    self.rec.resolve_found(
                        r["id"],
                        str(res.get("pub_time") or ""),
                        str(res.get("aid") or ""),
                        str(res.get("vid") or ""),
                    )
                self._unsure_hint.pop(k, None)
                found += 1
                path = str(r.get("path") or "")
                acc_obj = accs_map.get(str(r.get("account") or ""))
                if path and os.path.isfile(path) and acc_obj:
                    try:
                        new_p = apisrc.move_published(path, apisrc.archive_dir(self.st, "", acc_obj))
                        if hasattr(self.rec, "mark_moved"):
                            self.rec.mark_moved(int(r["id"]), new_p)
                    except OSError:
                        pass
                i = by_key.get(k)
                if i is not None:
                    self.state[i] = "已发"
                    self._fill(i)
                lbl = str(res.get("flag_label") or "已发布")
                self.say(f"「{r['title'][:30]}」软件去企鹅号查到了({lbl} {str(res.get('pub_time') or '')[5:16]}),已记成已发")
            elif outcome == "found_rejected":
                why = str(res.get("flag_label") or res.get("flag") or "未通过")
                msg = f"后台显示「{why}」，不自动重发"
                if k not in self._unsure_hint:
                    missing += 1
                    self.say(f"「{str(r.get('title') or '')[:30]}」{msg}")
                self._unsure_hint[k] = msg
                self.rec.note_once(r["id"], f"({msg})")
                i = by_key.get(k)
                if i is not None:
                    self._fill(i)
            elif outcome == "confirmed_missing":
                path = str(r.get("path") or "")
                nick = str(r.get("account") or "")
                title = str(r.get("title") or "")
                tried = max(
                    str(r.get("note") or "").count(unsure.AUTO_RETRY_TAG),
                    self._unsure_retries.get(k, 0),
                    int(r.get("retry_count") or 0),
                )
                age_m = unsure.elapsed_min(r, now)
                can_auto = (
                    self.AUTO_REPUBLISH_UNSURE
                    and tried < 2
                    and age_m <= 24 * 60
                    and bool(path and os.path.isfile(path))
                )
                if can_auto:
                    if hasattr(self.rec, "resolve_snapshot"):
                        if not self.rec.resolve_snapshot(
                            int(r["id"]),
                            str(r.get("status") or ""),
                            int(r.get("sync_rev") or 0),
                            False,
                        ):
                            continue
                    else:
                        try:
                            self.rec.resolve_unsure(path, sent=False, note_tag=unsure.AUTO_RETRY_TAG)
                        except TypeError:
                            self.rec.resolve_unsure(path, sent=False)
                    self._unsure_retries[k] = tried + 1
                    self._unsure_hint.pop(k, None)
                    requeued += 1
                    i = by_key.get(k)
                    if i is not None:
                        self.state[i] = "没发成"
                        self._fill(i)
                    v_obj = apisrc.ApiVideo(
                        path=path,
                        title=os.path.splitext(os.path.basename(path))[0] or title,
                        account=nick,
                        date=str(r.get("date") or md_now),
                        folder=os.path.dirname(path),
                    )
                    to_republish.setdefault(nick, []).append(v_obj)
                    self.say(f"「{title[:30]}」后台确认没发上，已自动解锁并安排重新发布")
                    aplog.write("结果不明复查", f"后台确认没发上，已自动解锁重发：《{title}》", level="INFO", account=nick)
                else:
                    if k not in self._unsure_hint:
                        missing += 1
                        tip_why = f"已自动重发 {tried} 次仍结果不明" if tried >= 2 else f"发出去 {int(age_m)} 分钟了,企鹅号后台还没有这条"
                        self.say(f"「{title[:30]}」{tip_why},多半没发上 —— 双击它确认「没发出去」就能再发")
                    self._unsure_hint[k] = "软件去企鹅号查过,后台一直没有这条,多半没发上"
                    self.rec.note_once(r["id"], unsure.MISSING_NOTE)
                    i = by_key.get(k)
                    if i is not None:
                        self._fill(i)
        if to_republish:
            self._spawn_unsure_republish(to_republish)
        if found or missing or requeued:
            self._update_scope()

    def resolve_unsure(self, i: int, sent: bool):
        v = self.videos[i]
        self.rec.resolve_unsure(v.path, sent)
        self.state[i] = "已发" if sent else "没发成"
        self.say(f"「{v.title}」记成" + ("已发(你去后台看过了)" if sent else "没发(你去后台看过了,可以再发)"))
        self._fill(i)
        self.tree.clearSelection()                       # 右键标完别留着一个看不见的选择(体验报告)
        self._update_scope()

    def reveal(self, row: int):
        if 0 <= row < len(self.videos):
            from gui.window import MainWindow
            MainWindow.reveal(self.videos[row].path)

    # ---------------- 后台活 ----------------
    # ---------------- 查清晰度(只提醒,不拦)----------------
    SHARP_CHECK = True                                # 测试里关掉

    def _sharp_stop(self):
        w = getattr(self, "sharp_worker", None)
        if w and w.isRunning():
            w.stop = True

    def _sharp_start(self):
        """空闲的号在后台顺便查清晰度 / 字幕 / 结尾;正忙的号(发布 / 转竖屏 / 改标题…)跳过,干完再接着查。"""
        if not self.SHARP_CHECK or self._is_publishing():
            return
        w = getattr(self, "sharp_worker", None)
        if w and w.isRunning():
            return
        want = bool(self.st.get("sharp_check", True))
        want_audio = bool(self.st.get("audio_check", True))
        from qe import aiconf
        ai = aiconf.vision(self.st)                   # 自己的模型认得图才用它
        key = ai if self.st.get("crop_check", True) and ai.key else ""
        outro_key = ai if self.st.get("outro_check", True) and ai.key else ""
        rows = [i for i, v in enumerate(self.videos) if not self.busy(v.account) and not self._sent(i)
                and (v.path in self._recheck_paths or (v.checks and
                     ((want and getattr(v, "sharp", None) is None) or (want_audio and getattr(v, "audio", None) is None)
                      or (key and self._crop_todo(v)) or (outro_key and self._outro_todo(v)))))]
        if not rows:
            return
        from gui.sharp_worker import SharpWorker
        w = SharpWorker(self.videos, rows, self, want_sharp=want, crop_key=key, need_crop=self._crop_todo, asker=self.CROP_ASKER,
                        force=self._recheck_paths, outro_key=outro_key, need_outro=self._outro_todo, outro_asker=self.OUTRO_ASKER,
                        skip=lambda v: self.busy(v.account), want_audio=want_audio, st=self.st)
        w.one.connect(lambda i, w=w: self._sharp_row(w, i))
        w.finished.connect(lambda w=w: self._sharp_done(w))
        self.sharp_worker = w
        w.start()
        self._check_refresh()

    def _sharp_row(self, w, i: int):
        if w.videos is self.videos and i in self.items:
            self._fill(i, group=False)
            self._schedule_sum(self.videos[i].account)
            self._check_timer.start()

    def _sharp_done(self, w):
        if w.stop:
            self._sharp_start()
            self._check_refresh()
            return
        if self.sharp_worker is w:                       # 人刚点了重新检查、又起了新的一轮:别把它要查的划掉
            self._recheck_paths.clear()
        self._check_refresh()
        if w.n_bad:
            self.say(f"查了清晰度:{w.n_bad} 条疑似模糊,不拦发布,看一下备注那一格")
        if w.n_audio:
            self.say(f"查了声音:{w.n_audio} 条没有声音或疑似无声,不拦发布,看一下备注那一格")
        if w.n_crop:
            self.say(f"查到 {w.n_crop} 条字幕被裁:这些先不发,点上面的「打回」")
        if w.n_outro:
            self.say(f"查到 {w.n_outro} 条结尾求关注:这些先不发,点上面的「剪掉结尾」")
        if w.errors:
            self.say(f"⚠ 查字幕被裁:{len(w.errors)} 条没查成({w.errors[0]}),下次再查")
        if w.outro_errors:
            self.say(f"⚠ 查结尾求关注:{len(w.outro_errors)} 条没查成({w.outro_errors[0]}),下次再查")
        self._update_scope()

    # ---------------- 「检查」那一格、进度、重新检查(用户 2026-11-07)----------------
    def _check_cfg(self, fresh: bool = False) -> tuple[bool, bool, bool, bool, bool]:
        """(清晰度开着, 字幕被裁开着, 结尾求关注开着, 声音开着, 有 Key)。ai_key 可能要读文件,不每行都读。"""
        if fresh or self._ck_cfg is None:
            from qe import aiconf
            self._ck_cfg = (bool(self.st.get("sharp_check", True)), bool(self.st.get("crop_check", True)),
                            bool(self.st.get("outro_check", True)), bool(self.st.get("audio_check", True)),
                            bool(aiconf.vision(self.st).key))
        return self._ck_cfg

    def _check_pair(self, i: int) -> tuple:
        v = self.videos[i]
        c = v.checks or {}
        crop = c.get("crop") or getattr(v, "crop", None)
        outro = c.get("outro") or getattr(v, "outro", None)
        sharp_on, crop_on, outro_on, audio_on, has_key = self._check_cfg()
        return checkline.pair(v, getattr(self, "sharp_worker", None), crop, self._sent(i), True,
                              sharp_on, crop_on, has_key, outro=outro, outro_on=outro_on,
                              audio=getattr(v, "audio", None), audio_on=audio_on)

    def _check_refresh(self):
        """一下子变了很多条(开始查 / 查完):只刷「检查」那一格和进度。"""
        self._check_cfg(fresh=True)
        for i, it in self.items.items():
            p = self._check_pair(i)
            it.setText(4, checkline.cell(p))
            it.setToolTip(4, checkline.tip(p))
        for nick, g in self.groups.items():
            rows = [g.child(k).data(0, ROW) for k in range(g.childCount())]
            g.setText(4, checkline.group_text([self._check_pair(i) for i in rows if not self._sent(i)]))
            g.setToolTip(4, g.text(4))
        self._check_line()

    def _check_line(self):
        rows = [i for i in range(len(self.videos)) if not self._sent(i)]
        self.lab_check.setText(checkline.progress([self._check_pair(i) for i in rows]))
        n = len(self._recheck_rows())
        self.b_recheck.setText(f"重新检查 {n} 条")
        self.b_recheck.setVisible(bool(n))

    def _recheck_rows(self) -> list[int]:
        return [i for i in self.target_rows() if not self._sent(i)]

    def recheck(self):
        """人点的:不管查没查过,再查一遍(跟着选中走,没选管全部空闲的)。你点过「没问题」的还算数。"""
        rows = self._idle_rows(self._recheck_rows(), "重新检查")
        if not rows:
            return
        want, crop_on, outro_on, audio_on, has_key = self._check_cfg(fresh=True)
        crop = crop_on and has_key
        outro = outro_on and has_key
        if not want and not crop and not outro and not audio_on:
            QMessageBox.information(self, "重新检查", "清晰度、字幕被裁、结尾求关注和声音检查都没开(或者没填阿里百炼 Key),去「设置」里打开。")
            return
        if len(rows) > 30 and (crop or outro) and not ask(self, "重新检查", f"重新查这 {len(rows)} 条?\n\n字幕被裁 / 结尾求关注要问 AI,条数多会花点时间和额度。"
                                                          "后台查,不耽误你干别的。", "重新检查", "先不"):
            return
        for i in rows:
            v = self.videos[i]
            v.sharp_err = v.crop_err = v.outro_err = v.audio_err = False
            self._recheck_paths.add(v.path)
        self.say(f"重新检查 {len(rows)} 条,进度看上面那一行")
        w = getattr(self, "sharp_worker", None)
        if w and w.isRunning():
            w.stop = True                                 # 手上这一轮停下来,接着从人点的这些查(_sharp_done 会接上)
        else:
            self._sharp_start()
        self._check_refresh()

    # ---------------- 字幕被裁:打回同事重找(用户 2026-11-07)----------------
    CROP_ASKER = None                                 # 测试里换掉(绝不真问 AI)

    @staticmethod
    def _crop_todo(v) -> bool:
        return "crop" not in (v.checks or {})

    def _crop_rows(self, rows=None) -> list[int]:
        pool = range(len(self.videos)) if rows is None else rows
        return [i for i in pool if not self._sent(i) and wmstore.blocks((self.videos[i].checks or {}).get("crop"))]

    def _crop_card(self):
        total = self._crop_rows()
        self.card_crop.setVisible(bool(total))
        if total:
            n = len(self._crop_rows(self.target_rows())) or len(total)
            self.card_crop.set(f"{len(total)} 条字幕被裁,先不发,打回让同事重新处理", "bad")
            self.b_crop.setText(f"打回 {n} 条")

    def crop_back(self):
        """选中的 / 没选就全部:视频连封面挪进 打回视频\\账号名,名单放进剪贴板(用户自己去跟同事说)。"""
        rows = self._crop_rows(self.target_rows()) or self._crop_rows()
        rows = self._idle_rows(rows, "打回")
        if not rows:
            return
        vs = [self.videos[i] for i in rows]
        names = "\n".join(f" · {v.title[:30]}" for v in vs[:6]) + ("\n …" if len(vs) > 6 else "")
        if not ask(self, "打回", f"打回这 {len(vs)} 条(连同名封面)?\n\n{names}\n\n挪进素材盘的「打回视频\\账号名」文件夹,不会发、不删。"
                                 "AI 可能看错,不确定的先点开看一眼。", "打回", "先不", default_no=True):
            return
        done, nicks = [], {v.account for v in vs}
        for v in vs:
            try:
                cropcheck.send_back(v.path, cropcheck.back_dir(self.st["material_root"], v.account))
                done.append((v.account, v.title))
            except OSError as e:
                self.say(f"「{v.title[:24]}」挪不动:{e.strerror or e}")
        if done:
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.clipboard().setText(cropcheck.names_text(done))
        self.say(f"打回了 {len(done)} 条,在「{cropcheck.FOLDER}」文件夹里,名单也复制好了")
        self._refresh_accounts(nicks)

    def set_crop_ok(self, i: int, ok: bool):
        v = self.videos[i]
        wmstore.CROP.set_ok(v.path, ok)
        self._attach_wm(v)
        self._remember_check(v)
        self._fill(i)
        self._update_scope()

    def set_sharp_ok(self, i: int):
        v = self.videos[i]
        sharp.STORE.set_ok(v.path, True)
        v.sharp = sharp.STORE.get(v.path)
        self._fill(i)

    def set_audio_ok(self, i: int):
        rows = [r for r in (self.selected_rows() or [i]) if audiocheck.flagged(getattr(self.videos[r], "audio", None))] or [i]
        for r in rows:
            v = self.videos[r]
            audiocheck.STORE.set_ok(v.path, True)
            v.audio = audiocheck.STORE.get(v.path)
            self._fill(r)
        self._check_refresh()

    # ---------------- 结尾求关注 / 别人账号 / 二维码(用户 2026-11-16):剪前给你看,剪完照样发 ----------------
    OUTRO_ASKER = None                                # 测试里换掉(绝不真问 AI)
    OUTRO_DIALOG = None                               # 测试里可替换对话框

    @staticmethod
    def _outro_todo(v) -> bool:
        return "outro" not in (v.checks or {})

    def _outro_rows(self, rows=None) -> list[int]:
        pool = range(len(self.videos)) if rows is None else rows
        return [i for i in pool if not self._sent(i) and wmstore.blocks((self.videos[i].checks or {}).get("outro"))]

    def _outro_card(self):
        total = self._outro_rows()
        self.card_outro.setVisible(bool(total))
        if total:
            n = len(self._outro_rows(self.target_rows())) or len(total)
            self.card_outro.set(f"{len(total)} 条结尾有求关注 / 别人账号,先不发,剪掉就能发", "bad")
            self.b_outro.setText(f"剪掉结尾 {n} 条")

    def set_outro_ok(self, i: int, ok: bool, single: bool = False):
        rows = [i] if single else ([r for r in (self.selected_rows() or [i])
                                    if (self.videos[r].checks or {}).get("outro", {}).get("hits")] or [i])
        for r in rows:
            v = self.videos[r]
            wmstore.OUTRO.set_ok(v.path, ok)
            self._attach_wm(v)
            self._remember_check(v)
            self._fill(r)
        self.say(f"{len(rows)} 条标成" + ("「结尾没问题,能发」" if ok else "「结尾要求关注,先不发」"))
        self._update_scope()

    def cut_outro(self, only: list[int] | None = None):
        rows = self._outro_rows(self.target_rows(only)) or self._outro_rows()
        rows = self._idle_rows(rows, "剪掉结尾")
        if not rows:
            return
        items = []
        for i in rows:
            v = self.videos[i]
            oh = outrocheck.hit_info((v.checks or {}).get("outro")) or {}
            dur = float((v.checks or {}).get("dur") or oh.get("dur") or 0)
            start = float(oh.get("start") or max(0.5, dur - 2.5))
            items.append({"row": i, "title": v.title, "account": v.account, "path": v.path, "start": start, "dur": dur,
                          "kind": oh.get("kind") or "求关注", "reason": oh.get("reason") or "",
                          "shot": ((v.checks or {}).get("outro") or {}).get("shot") or ""})
        if self.OUTRO_DIALOG is not None:
            plan_cut = self.OUTRO_DIALOG(items, self)
        else:
            from gui.outro_dialog import OutroDialog
            dlg = OutroDialog(items, self, on_ok=lambda r: self.set_outro_ok(r, True, single=True))
            plan_cut = dlg.chosen() if dlg.exec() == dlg.DialogCode.Accepted else []
        if not plan_cut:
            return
        plan_vs = [(self.videos[i], start_sec) for i, start_sec in plan_cut]
        ff = vertical.ffmpeg_path()
        words = self.st.get("api_platform_words") or None

        def one(pair, emit, stopped):
            v, start_sec = pair
            old_path = v.path
            old_outro = dict((v.checks or {}).get("outro") or {})
            old_sharp = sharp.STORE.get(old_path)
            old_audio = audiocheck.STORE.get(old_path)
            old_crop = wmstore.CROP.get(old_path)
            if not _take_encode_slot(emit, v, stopped):
                return
            emit(v, "剪结尾中…")
            try:
                new, _orig, gone = outrocheck.cut(old_path, start_sec, ff, stop=stopped)
            except Exception as e:
                if stopped() or str(e) == "停下了":
                    emit(v, "停下了,没剪")
                    return
                emit(v, CLEAR)
                emit(-1, f"「{v.title}」剪结尾失败:{e}")
                return
            finally:
                ENCODE_SEM.release()
            v.path = new
            checks.check_one(v, words, ff)
            hits = old_outro.get("hits") or [{"start": start_sec, "cut": gone}]
            wmstore.OUTRO.put(new, {"hits": hits, "shot": old_outro.get("shot") or ""}, ok=True, blurred=True)
            try:
                from qe import aplog as _aplog
                _aplog.record_event(v.account, v.title, "outro", source="手动", ok=True, path=new, cut_sec=float(gone or 0), worker="本机")
            except Exception:
                pass
            if old_sharp and not sharp.flagged(old_sharp):
                sharp.STORE.move(old_path, new)
            if old_audio and not audiocheck.flagged(old_audio):
                audiocheck.STORE.move(old_path, new)
            if old_crop and not wmstore.blocks(old_crop):
                wmstore.CROP.move(old_path, new)
            v.sharp = sharp.STORE.get(new)
            v.audio = audiocheck.STORE.get(new)
            self._attach_wm(v)
            self._remember_check(v)
            emit(v, CLEAR)
            emit(-1, f"「{v.title}」剪掉了 {gone} 秒求关注结尾")

        def fn(emit, stopped):
            with ThreadPoolExecutor(2) as ex:
                list(ex.map(lambda p: None if stopped() else one(p, emit, stopped), plan_vs))
            return f"剪结尾做完了(原片在各自文件夹的「{outrocheck.ORIG_DIR}」里)"
        accs = {v.account for v, _ in plan_vs}
        self._start(fn, f"剪掉求关注结尾:{len(plan_vs)} 条", kind="outro", accounts=accs)

    def _start(self, fn, title: str, quiet: bool = False, kind: str = "", accounts=None, on_done=None):
        accs = set(accounts or ())
        if kind == "pub" and self._is_publishing():
            return False
        if not quiet:
            self._stop_quiet()
            if accs and any(self.busy(a) for a in accs):
                return False
        else:
            accs = {a for a in accs if not self.busy(a)}
            if not accs:
                return False
        if not quiet:
            self._sharp_stop()
        short_t = (title.split(":")[0].split("(")[0].rstrip("…") + "…") if title else ""
        self._job_title = short_t
        if title:
            self.say(title)
        j = Job(fn, self, kind=kind, accounts=accs, folders=self._acc_folders(accs),
                title=short_t, quiet=quiet, gen=self._gen)
        j.row.connect(lambda o, t, j=j: self._on_row(j, o, t))
        j.done.connect(lambda m, j=j: self._on_done(j, m))
        self.jobs.append(j)
        if kind == "pub" or not self._is_publishing():
            self.job = j
        j.start()
        for n in accs:
            self._fill_group(n, update_sum=False)
        self._update_sum()
        self._busy_ui()
        return True

    def _stale(self, job: Job | None = None) -> bool:
        """信号是不是从换日期 / 整表重刷前的旧任务来的:是就不理,免得刷到新列表的别的行上。"""
        j = job or self.sender()
        return isinstance(j, Job) and j.gen != self._gen

    def _schedule_sum(self, nick: str = ""):
        if nick:
            self._dirty_groups.add(nick)
        if not self._grp_timer.isActive():
            self._grp_timer.start()

    def _flush_dirty_groups(self):
        if self._grp_timer.isActive():
            self._grp_timer.stop()
        dirty = list(self._dirty_groups)
        self._dirty_groups.clear()
        for n in dirty:
            self._fill_group(n, update_sum=False)
        self._update_sum()
        self._crop_card()
        self._outro_card()

    def _on_row(self, job: Job, obj, t: str):
        if self._stale(job):
            return
        if isinstance(obj, int):
            if obj == PROGRESS:
                if job.kind == "pub" or not self._is_publishing():
                    self.lab_scope.setText(t)
                if job.kind == "pub":
                    self._pub_progress(t)
                self._schedule_sum()
                return
            if obj < 0:
                self.say(t)
                return
        i = self._row_of(obj)
        if i is None:
            return
        if t.startswith("__WHY__:"):
            self.why[i] = t[8:]
            return
        if job.kind == "pub" and self._pub and not self._pub["end"] and t.startswith("上传"):
            self._pub["cur"], self._pub["pct"] = obj, t.split("%")[0].replace("上传", "").strip() + "%"
        if t == CLEAR:
            self.state.pop(i, None)
        elif t:
            if t.startswith("已发") and not self.state.get(i, "").startswith("已发"):
                self.today_sent = self.rec.mirror_sent_on(plan.today()) if hasattr(self.rec, "mirror_sent_on") else self.rec.sent_on(plan.today())
                self.day_sent = self.today_sent if self._is_today() else (
                    self.rec.mirror_sent_on(self._qday()) if hasattr(self.rec, "mirror_sent_on") else self.rec.sent_on(self._qday()))
                v0 = self.videos[i]
                self._sent_keys.setdefault(self._dkey(v0.account, v0.title), {"date": v0.date, "path": v0.path})
            self.state[i] = t
            # 不再跟着滚到正在发的那条(用户 2026-10-18:发布的时候列表一直往回跳,没法上下翻看别的);进度看下面那行绿字
        if i in self.items:
            self._fill(i, group=False)
            self._apply_filter(only=self.items[i])
            self._schedule_sum(self.videos[i].account)

    def _on_done(self, job: Job, msg: str):
        job.settled = True
        if job in self.jobs:
            self.jobs.remove(job)
        running = self.running_jobs()
        if self.job is job and running:
            self.job = running[-1]
        if self._stale(job):
            if job.kind == "pub" and self._auto == "发":
                self._sched_end("定时发布期间列表已刷新，请核对发布结果。" + (msg or ""), problem=True)
            self._busy_ui()
            return
        if self._dirty_groups or self._grp_timer.isActive():
            self._flush_dirty_groups()
        if msg:
            self.say(msg)
        if job.kind == "topic":
            self._refresh_dups()
            for idx, _v in enumerate(self.videos):
                if idx in self.items:
                    self._fill(idx, group=False)
        if job.kind == "pub":
            p = getattr(self, "_pub", None)
            self._pub_end(msg or "")
            if p and p.get("ok") and hasattr(self.window(), "schedule_black_scan"):
                self.window().schedule_black_scan()       # 等平台处理好封面,再去查有没有黑的
            was_auto = bool(self._auto)
            if self._auto == "发":
                pop = getattr(self, "_popup", None)
                stopped = self._sched_user_stopped or job._stop.is_set()
                self._sched_end(("⏹ 定时已停止 " if stopped else "⏰ 定时结束 ") + self._sched_date + " · " + (msg or ""),
                                problem=stopped or not pop or pop[2])
            if getattr(self, "_show_bad_after", False):
                self._show_bad_after = False
                if not was_auto:
                    self.k_bad.setChecked(True)           # 发完有失败的:直接只看有问题的
            nocov, self._cov_after = getattr(self, "_cov_after", None), None
            if nocov:                                     # 发的时候封面没传上(罐头中途掉线了):卡片亮红,下次发之前登好
                self._cover_red(f"这次有 {len(nocov)} 条封面没传上(平台自己截的),罐头里的企鹅号多半掉线了", None)
            pop = getattr(self, "_popup", None)
            self._popup = None
            if pop and not was_auto:                      # 定时无人值守，不弹阻塞窗口
                QMessageBox.warning(self, pop[0], pop[1]) if pop[2] else QMessageBox.information(self, pop[0], pop[1])
            self._clean_empty_dirs()                      # 发空了的文件夹删掉(发了的已经在归档里,列表上「已发」照旧看得见,不用重读)
            self._sched_changed()
            self._reorder()                               # 发完的号沉底
            spilled_nicks = getattr(self, "_spilled_nicks", set())
            self._spilled_nicks = set()
            if getattr(self, "_reload_after", False):
                self._reload_after = False
                if any(not j.quiet for j in self.running_jobs()):
                    self._reload_accounts(spilled_nicks or job.accounts)
                else:
                    self.load()
        for n in job.accounts:
            self._fill_group(n)
        self._busy_ui()
        self._sharp_start()

    JUNK = ("thumbs.db", "desktop.ini", ".ds_store")

    def _clean_empty_dirs(self) -> int:
        """发完:这次发出去的视频原来所在的文件夹,视频都没了 → 剩下的图(和别的零碎文件)挪进发布归档,再删掉这个空文件夹
        (用户 2026-10-21:「每次发完视频该文件夹空了后自动把该文件夹删除」;选的:剩下的图挪走再删、16 个号的日期文件夹 + 手选的文件夹)。
        号的总文件夹、素材根目录、里面还有子文件夹 / 视频的,都不动。返回删了几个。"""
        dirs = dict(getattr(self, "_pub_dirs", {}) or {})
        self._pub_dirs = {}
        if not dirs:
            return 0
        roots = {os.path.normcase(os.path.abspath(r)) for r in self.roots()}
        acc_dirs = {os.path.normcase(os.path.abspath(p)) for ps in apisrc.account_folder_list(self.roots()).values() for p in ps}
        picked = {os.path.normcase(os.path.abspath(p)): (day, nick) for day, m in (self.st.get("api_picked") or {}).items()
                  for nick, p in (m or {}).items() if p}
        from qe import folder_intent as FI
        cand_dirs: dict[str, dict] = {}
        for d, acc in dirs.items():
            if not d:
                continue
            cand_dirs[d] = acc
            if os.path.basename(d.rstrip("\\/")) == vertical.VERT_DIR:
                parent_d = os.path.dirname(d.rstrip("\\/"))
                if parent_d:
                    cand_dirs.setdefault(parent_d, acc)
        n = 0
        for d, acc in sorted(cand_dirs.items(), key=lambda kv: len(kv[0]), reverse=True):
            key = os.path.normcase(os.path.abspath(d))
            if key in roots or key in acc_dirs or not os.path.isdir(d):
                continue
            parent_key = os.path.normcase(os.path.dirname(os.path.abspath(d)))
            if parent_key in roots:
                continue                                  # 直接在素材根目录下的(「2电竞赛事」这种号常年用的文件夹)不删
            base_d = os.path.basename(d)
            is_direct_vert = (base_d == vertical.VERT_DIR and parent_key in acc_dirs)
            is_casual = FI.classify_undated_folder(base_d, day_iso=plan.today())["kind"] == "casual"
            is_sun = FI.is_sunday_folder(base_d)[0]
            if not (apisrc.date_key(base_d) or FI.parse_date_and_remark(base_d)[0] or key in picked or is_casual or is_sun or is_direct_vert):
                continue                                  # 名字不是日期、也不是手选/敷衍/周末夹:不动
            try:
                names = os.listdir(d)
            except OSError:
                continue
            paths = [os.path.join(d, x) for x in names]
            if any(os.path.splitext(x)[1].lower() in apisrc.VIDEO_EXTS and os.path.isfile(os.path.join(d, x)) for x in names):
                continue                                  # 还有视频:没空
            # 子文件夹:只拦用户自己的非空子目录;下载器隐藏夹(.meowload)、原片备份夹、发空的「竖屏」子夹和空子目录随手清掉
            subdirs = [p for p in paths if os.path.isdir(p)]
            vert_subs: list[str] = []
            keep_sub = False
            for sp in subdirs:
                sn = os.path.basename(sp)
                if apisrc.is_removable_subdir(sn):
                    continue
                if sn == vertical.VERT_DIR and apisrc.is_cleanable_vert_dir(sp):
                    vert_subs.append(sp)
                    continue
                try:
                    if os.listdir(sp):
                        keep_sub = True
                        break
                except OSError:
                    keep_sub = True
                    break
            if keep_sub:
                continue
            files = [p for p in paths if os.path.isfile(p)]
            rest = [p for p in files if not apisrc.is_junk_file(os.path.basename(p))]
            junk_files = [p for p in files if apisrc.is_junk_file(os.path.basename(p))]
            try:
                dest = apisrc.archive_dir(self.st, "", acc)
                for vp_sub in vert_subs:
                    v_dest = os.path.join(dest, vertical.VERT_DIR)
                    for vn in list(os.listdir(vp_sub)):
                        vfp = os.path.join(vp_sub, vn)
                        if os.path.isfile(vfp) and not apisrc.is_junk_file(vn):
                            plan.move_noclobber(vfp, v_dest)
                for p in rest:
                    plan.move_noclobber(p, dest)          # 剩下的封面图挪进归档(同一天、同一个游戏文件夹),不删
                for p in junk_files:
                    os.remove(p)                          # Thumbs.db / 临时文件删掉
                for sp in subdirs:
                    shutil.rmtree(sp)                     # .meowload / 结尾原片 / 已发空竖屏 等残留子目录清掉
                os.rmdir(d)                               # 只删空的;里面又有了东西就删不掉,不硬删
            except OSError as e:
                self.say(f"「{d}」发完了,但文件夹没删掉:{e.strerror or e}")
                continue
            n += 1
            extra_s = []
            if rest:
                extra_s.append(f"剩下 {len(rest)} 个文件挪进了发布归档")
            if subdirs:
                extra_s.append(f"清了 {len(subdirs)} 个残留子夹")
            self.say(f"「{d}」发完空了,删了" + (f"({', '.join(extra_s)})" if extra_s else ""))
            # 手选的文件夹删了:手选那条留着(这天这个号就没东西了),不回到自动找 —— 免得把别的日期文件夹(10.1)的视频列出来顺手发了
        return n

    def stop(self, nick: str = ""):
        if self._auto and (not nick or any(nick in j.accounts for j in self.running_jobs())):
            self._sched_user_stopped = True
            if self._auto == "等检查":
                self._sched_end("已停止定时发布，不再自动补发。")
        rs = self.running_jobs()
        hit = [j for j in rs if not nick or nick in j.accounts] if rs else []
        for j in hit:
            j.stop()
        if hit:
            if nick:
                self.say(f"正在停「{nick}」…(手上这条做完就停)")
            else:
                self.lab_scope.setText("正在停…等手上这条做完(上传大文件可能要一会儿)")
                self.b_stop.setEnabled(False)
                self.say("正在停…(手上这条做完就停)")

    def run_check(self, only: list[int] | None = None, quiet: bool = False, deep: bool = False):
        """deep = 高级检查:普通检查 + 查水印。普通检查过的(文件没变)不再做一遍,只查水印;水印查过的也不再查。"""
        raw_rows = self.target_rows(only)
        rows = ([i for i in raw_rows if not self.busy(self.videos[i].account)] if quiet
                else self._idle_rows(raw_rows, "高级检查" if deep else "检查"))
        if not rows:
            return
        words = self.st.get("api_platform_words") or None
        ff = vertical.ffmpeg_path()
        if deep:
            rows = [i for i in rows if not self._sent(i)]          # 发过的不用查水印了
            if not rows:
                QMessageBox.information(self, "高级检查", "这些都发过了,不用查水印。")
                return
        vs = [self.videos[i] for i in rows]
        sent_paths = {self.videos[i].path for i in rows if self._sent(i)}

        def fn(emit, stopped):
            done = [0]
            lock = threading.Lock()

            def one(v):
                if stopped():
                    return
                if not (deep and v.checks):               # 高级检查:普通检查过的就不再做一遍
                    checks.check_one(v, words, ff)
                    if v.checks.get("has_audio") is False and self.st.get("audio_check", True) and audiocheck.STORE.get(v.path) is None:
                        v.audio = audiocheck.STORE.put(v.path, {"hits": [{"kind": "none"}]})
                    self._attach_wm(v)
                    self._remember_check(v)
                    emit(v, "")
                with lock:
                    done[0] += 1
                    k = done[0]
                if not deep and (k % 10 == 0 or k == len(vs)):
                    emit(PROGRESS, f"检查中 {k}/{len(vs)}…")
            with ThreadPoolExecutor(3) as ex:            # 本机检查限 3 路低优先级读参，避免把主机 CPU/SMB 打卡
                list(ex.map(one, vs))
            if stopped():
                return "检查停下了"
            if not deep:
                self._ai_games_vs([v for v in vs if v.path not in sent_paths], emit, stopped)
            if deep:
                self._scan_wm_vs(vs, emit, stopped, ff)
                if stopped():
                    return "查水印停下了(查完的记着,下次接着查没查的)"
            land = sum(1 for v in vs if checks.needs_vertical(v.checks))
            plat = sum(1 for v in vs if v.checks.get("platform"))
            many = sum(1 for v in vs if len(v.checks.get("tags") or []) > 1)
            fmt = sum(1 for v in vs if len(v.checks.get("tags") or []) <= 1 and topic.bad_format(v.title))
            unread = sum(1 for v in vs if v.checks.get("bad_read"))
            ok = sum(1 for v in vs if not checks.problems(v))
            wm = sum(1 for v in vs if checks.wm_blocks(v.checks.get("wm")))
            from qe import gamecheck
            alien = sum(1 for v in vs if gamecheck.alien(v.account, v.title))
            return (("高级检查完" if deep else "检查完") + f":{len(vs)} 条,能发 {ok};横屏 / 偏方 {land} · 标题有别的平台 {plat}(要你自己改)· "
                    f"多个话题 {many} · 话题写法 / 结尾空格 {fmt}" + (f" · 视频读不出来 {unread}" if unread else "") +
                    (f" · 有水印 {wm}(鼠标放在「要处理的」上看截图;不是水印就右键「没水印,能发」)" if deep else "") +
                    (f" · 标题像别的游戏 {alien}(是这个号的就右键「是这个号的,能发」)" if alien else "") +
                    ("" if ok == len(vs) or deep else "。标题乱码 / @ / 话题问题点「整理标题」一键改"))
        accs = {v.account for v in vs}
        self._start(fn, "" if quiet else (f"高级检查中…({self._who(rows)})" if deep else f"检查中…({self._who(rows)})"),
                    quiet=quiet, kind="quiet" if quiet else ("deep" if deep else "check"), accounts=accs)

    def _ai_games_vs(self, vs_list, emit, stopped) -> int:
        # 用户 2026-11-30：停用 AI 看标题猜游戏，仅由程序按标题关键词精准识别
        return 0

    def _ai_games(self, rows: list[int], emit, stopped) -> int:
        """关键词看不出是哪个游戏的标题(「哈哈哈」「G镇六个苟分点」),按号一批问 AI(百炼),答案记在 游戏判断.json。
        没填 Key / 出错:只按关键词查,写一句日志。返回问了几条。"""
        vs = [self.videos[i] for i in rows if not self._sent(i)]
        return self._ai_games_vs(vs, emit, stopped)

    def _game_home(self, game: str) -> tuple[str, str] | None:
        """这个游戏的号和它的素材文件夹(「三角洲行动」→(三角洲密探君, …\三角洲行动--三角洲密探君));没有就 None。"""
        from qe import gamecheck
        folders = apisrc.account_folders(self.roots(), self.known())
        for nick, g in gamecheck.ACCOUNT_GAME.items():
            if g == game and folders.get(nick):
                return nick, folders[nick]
        return None

    def move_to_game(self, i: int):
        """标题像别的游戏、真放错了:视频连同名封面挪到那个游戏号同一天的文件夹(没有就建)。选了好几条就挪选中的里像别的游戏的。"""
        from qe import gamecheck
        rows = [r for r in (self.selected_rows() or [i]) if not self._sent(r)]
        moved, miss = [], []
        for r in rows:
            v = self.videos[r]
            g = gamecheck.alien(v.account, v.title) or gamecheck.ai_hint(v.account, v.title)
            home = self._game_home(g) if g else None
            if not home:
                miss.append(v.title)
                continue
            d = os.path.dirname(v.path)
            dst = os.path.join(home[1], os.path.basename(d))
            stem = os.path.splitext(os.path.basename(v.path))[0].strip()
            try:
                covers = [os.path.join(d, x) for x in os.listdir(d)
                          if os.path.splitext(x)[1].lower() in (".jpg", ".jpeg", ".png", ".webp") and os.path.splitext(x)[0].strip() == stem]
                for f in [v.path] + covers:
                    plan.move_noclobber(f, dst)
                moved.append(f"{v.title[:20]} → {home[0]}")
            except OSError as e:
                miss.append(f"{v.title[:20]}({e})")
        if moved:
            self.say(f"放错了的挪走了 {len(moved)} 条:" + ";".join(moved[:5]) + ("…" if len(moved) > 5 else ""))
        if miss:
            QMessageBox.warning(self, "挪走", f"{len(miss)} 条没挪(找不到那个游戏的号的文件夹 / 挪不动):\n" + "\n".join(miss[:8]))
        if moved:
            self.tree.clearSelection()
            self.load()

    def confirm_game_ok(self, i: int):
        """右键「看过了,是这个号的,能发」:直接标(用户 2026-10-21:原来还要再确认一次、默认「先不」,
        点完菜单以为好了,其实没标上,还是「要处理」)。菜单里这一项本身就是确认;「放错了:挪到…」排在它前面。"""
        self.set_game_ok(i, True)

    def set_game_ok(self, i: int, ok: bool):
        """标题像别的游戏、人看过:是这个号的(能发)/ 其实不是(先不发)。选了好几条一起标。"""
        from qe import gamecheck
        rows = self.selected_rows() or [i]
        for r in rows:
            gamecheck.store().set_ok(self.videos[r].account, self.videos[r].title, ok)
            self._fill(r)
        self.say(f"{len(rows)} 条标成" + ("「是这个号的,能发」" if ok else "「不是这个号的,先不发」"))
        self._update_sum()                               # 大字「还有 N 条有点小问题」、号那一行一起更新
        self._update_scope()

    def set_batch_ok(self, nick: str, ok: bool):
        """可能整批放错了的号:人看过,确认没放错(这天整批放行)/ 取消确认。"""
        from qe import gamecheck
        gamecheck.store().set_batch_ok(nick, self.day(), ok)
        self.say(f"「{nick}」{self.day()}:" + ("确认没放错,这批能发了" if ok else "取消确认,这批先不发"))
        self._refresh_blocked()
        for i in self.rows_of(nick):
            self._fill(i, group=False)
        self._fill_group(nick)
        self._update_scope()

    def _scan_wm_vs(self, vs_list: list, emit, stopped, ff: str):
        """查水印(后台线程里):查过、文件没变的不再查;3 条一起查(解码 + 找 logo 吃 CPU)。"""
        from qe import watermark as WM
        todo = []
        for v in vs_list:
            w = wmstore.get(v.path)
            if w is not None:
                v.checks["wm"] = w
                emit(v, "")
            else:
                todo.append(v)
        if not todo:
            return
        done = [0]
        lock = threading.Lock()
        emit(PROGRESS, f"查水印 0/{len(todo)}…(一条几秒,点「停」随时停,查完的记着)")

        def one(v):
            if stopped():
                return
            emit(v, "查水印中…")
            try:
                info = {"w": v.checks.get("w", 0), "h": v.checks.get("h", 0), "dur": v.checks.get("dur", 0)}
                res = WM.detect(v.path, ff, info, stop=stopped)
            except Exception as e:                      # 查不了不拦着(和没查一样),日志里说一声
                emit(-1, f"「{v.title}」查水印出错:{type(e).__name__} {e}")
                emit(v, CLEAR)
                return
            if stopped():
                emit(v, CLEAR)
                return
            v.checks["wm"] = wmstore.put(v.path, res)
            self._remember_check(v)
            emit(v, CLEAR)
            with lock:
                done[0] += 1
                k = done[0]
            emit(PROGRESS, f"查水印 {k}/{len(todo)}…")
        with ThreadPoolExecutor(3) as ex:
            list(ex.map(one, todo))

    def _scan_wm(self, rows: list[int], emit, stopped, ff: str):
        self._scan_wm_vs([self.videos[i] for i in rows], emit, stopped, ff)

    def _who(self, rows: list[int]) -> str:
        accs = sorted({self.videos[i].account for i in rows})
        return f"{accs[0]} 的 {len(rows)} 条" if len(accs) == 1 else f"{len(accs)} 个号 {len(rows)} 条"

    def run_vertical(self, only: list[int] | None = None):
        raw = [i for i in self.target_rows(only) if checks.needs_vertical(self.videos[i].checks) and not self._sent(i)]
        if not raw:
            QMessageBox.information(self, "横屏转竖屏", "这些里没有横屏 / 偏方的(没检查过的先点「检查」)。")
            return
        rows = self._idle_rows(raw, "横屏转竖屏")
        if not rows:
            return
        if not ask(self, "横屏转竖屏", f"{self._who(rows)}转成标准竖屏(1080×1920)?横屏、偏方(3:4 / 正方形)的都转。\n\n原片保留在原目录不动，转好的放进同目录「竖屏」文件夹里发；发完后原片和竖屏一起挪到归档(转失败的不动)。", "转", "先不"):
            return
        target_vs = [self.videos[i] for i in rows]
        ff = vertical.ffmpeg_path()
        words = self.st.get("api_platform_words") or None

        from qe import worker_hub as _wh_mod
        _hub0 = _wh_mod.active_hub()
        _rem_cap0 = _hub0.remote_vert_capacity() if _hub0 is not None else 0
        # 主机保持满速 3 路 + 空置电脑满速 3 路 = 最高 6 路并行（界面卡顿已由 600ms 攒批刷新 + 远程分担检查解决）
        _local_cap = 3
        _local_sem = threading.Semaphore(_local_cap)

        def one(v, emit, stopped):
            from qe import aplog, omapi, worker_hub
            _hub = worker_hub.active_hub()
            _rwid = _hub.pick_worker(v.account, "vertical", self.st) if _hub is not None else None
            _t0_v = time.monotonic()
            _orig_b = os.path.getsize(v.path) if os.path.isfile(v.path) else 0
            _c0 = v.checks or {}
            _orig_w, _orig_h = int(_c0.get("w") or 0), int(_c0.get("h") or 0)
            _orig_dur = float(_c0.get("dur") or 0.0)
            _orig_res = f"{_orig_w}×{_orig_h}" if (_orig_w > 0 and _orig_h > 0) else ""
            _orig_k = int(_c0.get("kbps") or 0) or (int(_orig_b * 8 / _orig_dur / 1000) if (_orig_b > 0 and _orig_dur > 0.5) else 0)
            _cq_used = vertical.clamp_cq(self.st.get("vertical_cq", vertical.DEFAULT_CQ))
            _used_wk = "本机"
            new = ""
            if _rwid and _hub is not None:
                _rwname = _hub.worker_name(_rwid)
                emit(v, f"[{_rwname}]转竖屏中…")
                try:
                    new, _orig = _hub.run_vertical(
                        self.st, v.path, account=v.account, title=v.title,
                        cq=_cq_used,
                        keep_orig=True, worker_id=_rwid, stopped=stopped,
                    )
                    _used_wk = _rwname
                except omapi.Stopped:
                    emit(v, "停下了,没转")
                    return
                except worker_hub.WorkerLostError as we:
                    emit(-1, f"「{v.title}」子端[{_rwname}]中断({we})，自动改由本机转")
                    new = ""
            if not new:
                if not _local_sem.acquire(timeout=0.05):
                    # 本机槽忙时再看看子端是不是刚腾出空位
                    _rwid2 = _hub.pick_worker(v.account, "vertical", self.st) if _hub is not None else None
                    if _rwid2 and _hub is not None:
                        _rwname = _hub.worker_name(_rwid2)
                        emit(v, f"[{_rwname}]转竖屏中…")
                        try:
                            new, _orig = _hub.run_vertical(
                                self.st, v.path, account=v.account, title=v.title,
                                cq=_cq_used,
                                keep_orig=True, worker_id=_rwid2, stopped=stopped,
                            )
                            _used_wk = _rwname
                        except omapi.Stopped:
                            emit(v, "停下了,没转")
                            return
                        except worker_hub.WorkerLostError:
                            new = ""
                else:
                    try:
                        if not _take_encode_slot(emit, v, stopped):
                            return
                        emit(v, "转竖屏中…")
                        try:
                            new, _orig = vertical.to_vertical(
                                v.path, ff, stop=stopped, keep_orig=True,
                                cq=_cq_used,
                                out_subdir=vertical.VERT_DIR,
                            )   # 用户 2026-12-10:保留原片，转好放同目录「竖屏」文件夹里发，发完一并归档
                        except Exception as e:
                            if stopped() or str(e) == "停下了":
                                emit(v, "停下了,没转")
                                return
                            aplog.record_event(v.account, v.title, "vertical", source="手动", ok=False, path=v.path, orig_bytes=_orig_b, orig_res=_orig_res, orig_kbps=_orig_k, worker="本机", reason=str(e)[:120])
                            emit(v, "转竖屏失败")
                            emit(-1, f"「{v.title}」转竖屏失败:{e}")
                            return
                        finally:
                            ENCODE_SEM.release()
                    finally:
                        _local_sem.release()
            if not new:
                # 若上面子端也没空位，排队等本机槽
                while not stopped() and not _local_sem.acquire(timeout=0.25):
                    pass
                if stopped():
                    emit(v, "停下了,没转")
                    return
                try:
                    if not _take_encode_slot(emit, v, stopped):
                        return
                    emit(v, "转竖屏中…")
                    try:
                        new, _orig = vertical.to_vertical(
                            v.path, ff, stop=stopped, keep_orig=True,
                            cq=_cq_used,
                            out_subdir=vertical.VERT_DIR,
                        )
                    except Exception as e:
                        if stopped() or str(e) == "停下了":
                            emit(v, "停下了,没转")
                            return
                        aplog.record_event(v.account, v.title, "vertical", source="手动", ok=False, path=v.path, orig_bytes=_orig_b, orig_res=_orig_res, orig_kbps=_orig_k, worker="本机", reason=str(e)[:120])
                        emit(v, "转竖屏失败")
                        emit(-1, f"「{v.title}」转竖屏失败:{e}")
                        return
                    finally:
                        ENCODE_SEM.release()
                finally:
                    _local_sem.release()
            v.path = new
            _el_v = max(0.1, time.monotonic() - _t0_v)
            _new_b = os.path.getsize(new) if os.path.isfile(new) else 0
            checks.check_one(v, words, ff)
            v.checks["converted"] = True
            _new_k = int((v.checks or {}).get("kbps") or 0) or (int(_new_b * 8 / _orig_dur / 1000) if (_new_b > 0 and _orig_dur > 0.5) else 0)
            aplog.record_event(
                v.account, v.title, "vertical", source="手动", ok=True, path=new,
                orig_bytes=_orig_b, new_bytes=_new_b, orig_res=_orig_res, new_res="1080×1920",
                orig_kbps=_orig_k, new_kbps=_new_k, cq=_cq_used, worker=_used_wk, elapsed_sec=_el_v,
            )
            self._remember_check(v)
            emit(v, CLEAR)

        def fn(emit, stopped):
            from qe import worker_hub
            t0, done, lock = time.time(), [0], threading.Lock()
            emit(PROGRESS, f"转竖屏:已转 0 / {len(target_vs)} 条…")

            def step(v):
                if stopped():
                    return
                one(v, emit, stopped)
                with lock:
                    done[0] += 1
                    k = done[0]
                left = (time.time() - t0) / k * (len(target_vs) - k)    # 老手试用:113 条转 7 分半,原来只写「转竖屏…」不知道还要多久
                emit(PROGRESS, f"转竖屏:已转 {k} / {len(target_vs)} 条" +
                     ("" if k == len(target_vs) else f" · 还要约 {max(1, round(left / 60))} 分钟" if left >= 60 else " · 马上好"))
            _hub = worker_hub.active_hub()
            _rem_cap = _hub.remote_vert_capacity() if _hub is not None else 0
            with ThreadPoolExecutor(_local_cap + _rem_cap) as ex:
                list(ex.map(step, target_vs))
            return "转竖屏做完了"
        accs = {v.account for v in target_vs}
        self._start(fn, f"转竖屏:{self._who(rows)}", kind="vert", accounts=accs)

    def run_blur(self, only: list[int] | None = None):
        """查到水印的糊掉(高级检查查出来的框、只糊出现的那几段)。原片挪进「水印原片」。"""
        from qe import blur
        raw = [i for i in self.target_rows(only) if checks.wm_blocks((self.videos[i].checks or {}).get("wm"))
               and not self._sent(i) and blur.boxes_of(self.videos[i].checks["wm"])]
        if not raw:
            QMessageBox.information(self, "模糊水印", "这些里没有查到水印的(还没查的先点「检查 → 高级检查」)。")
            return
        rows = self._idle_rows(raw, "模糊水印")
        if not rows:
            return
        if not ask(self, "模糊水印", f"{self._who(rows)}:把查到的水印糊掉(只糊水印出现的那几段)?\n\n"
                   "原片挪进同一个文件夹里的「水印原片」,不删。糊完鼠标放在那条上能看截图对不对。", "糊掉", "先不"):
            return
        target_vs = [self.videos[i] for i in rows]
        ff = vertical.ffmpeg_path()
        words = self.st.get("api_platform_words") or None

        def one(v, emit, stopped):
            wm = dict(v.checks["wm"])
            if not _take_encode_slot(emit, v, stopped):
                return
            emit(v, "糊水印中…")
            try:
                new, _orig = blur.blur(v.path, blur.boxes_of(wm), ff, stop=stopped)
            except Exception as e:
                if stopped() or str(e) == "停下了":
                    emit(v, "停下了,没糊")
                    return
                emit(v, CLEAR)
                emit(-1, f"「{v.title}」模糊水印失败:{e}")
                return
            finally:
                ENCODE_SEM.release()
            v.path = new
            checks.check_one(v, words, ff)
            v.checks["wm"] = wmstore.put(new, wm, ok=True, blurred=True)   # 糊过的不再拦
            self._remember_check(v)
            emit(v, CLEAR)
            emit(-1, f"「{v.title}」糊掉了:{checks.wm_text(wm)}")

        def fn(emit, stopped):
            with ThreadPoolExecutor(2) as ex:
                list(ex.map(lambda v: None if stopped() else one(v, emit, stopped), target_vs))
            return "模糊水印做完了(原片在各自文件夹的「水印原片」里)"
        accs = {v.account for v in target_vs}
        self._start(fn, f"模糊水印:{len(target_vs)} 条", kind="blur", accounts=accs)

    def run_ads(self, only: list[int] | None = None):
        """查口播广告:转文字(本地模型,转过的不再转)→ 找广告词。查到的标「口播广告 N 处」不发。"""
        from qe import asr
        if not asr.model_dir():
            QMessageBox.information(self, "查口播广告", "这台电脑上没有语音识别模型(ainame 的 sense-voice),查不了。")
            return
        rows = self._idle_rows([i for i in self.target_rows(only) if not self._sent(i)], "查口播广告")
        if not rows:
            return
        target_vs = [self.videos[i] for i in rows]
        ff = vertical.ffmpeg_path()
        words = self.st.get("api_platform_words") or None
        from qe import ads
        kw = ads.split_keywords(self.st.get("ad_keywords") or ads.DEFAULT_KEYWORDS)

        def fn(emit, stopped):
            T = asr.shared(ff)
            n = [0]
            for v in target_vs:
                if stopped():
                    return "查口播广告停下了(查完的记着)"
                if not v.checks:
                    checks.check_one(v, words, ff)
                    self._attach_wm(v)
                old = wmstore.ADS.get(v.path)
                if old is None:
                    emit(v, "听广告中…")
                    try:
                        sents = T.transcribe(v.path, stop=stopped)
                    except Exception as e:
                        emit(v, CLEAR)
                        emit(-1, f"「{v.title}」查口播广告出错:{e}")
                        continue
                    if stopped():
                        emit(v, CLEAR)
                        return "查口播广告停下了(查完的记着)"
                    old = wmstore.ADS.put(v.path, {"hits": ads.groups(sents, kw)})
                v.checks["ads"] = old
                self._remember_check(v)
                emit(v, CLEAR)
                n[0] += 1
                emit(PROGRESS, f"查口播广告 {n[0]}/{len(target_vs)}…")
            bad = sum(1 for v in target_vs if checks.wm_blocks(v.checks.get("ads")))
            return (f"查口播广告完了:{len(target_vs)} 条,有广告 {bad}(鼠标放在「要处理的」上看是哪几句;"
                    "要剪就点「去水印 / 广告 → 剪掉口播广告」,不是广告就右键「不是广告,能发」)")
        accs = {v.account for v in target_vs}
        self._start(fn, f"查口播广告:{self._who(rows)}(一条几秒,转过的不再转)", kind="ads", accounts=accs)

    def run_cut(self, only: list[int] | None = None):
        """把查到的口播广告那几句剪掉。原片挪进「广告原片」。"""
        from qe import ads, cut
        raw = [i for i in self.target_rows(only) if checks.wm_blocks((self.videos[i].checks or {}).get("ads"))
               and not self._sent(i)]
        if not raw:
            QMessageBox.information(self, "剪掉口播广告", "这些里没有查到口播广告的(还没查的先点「检查 → 查口播广告」)。")
            return
        rows = self._idle_rows(raw, "剪掉口播广告")
        if not rows:
            return
        lines = []
        for i in rows[:6]:
            h = self.videos[i].checks["ads"]["hits"]
            lines.append(f"· {self.videos[i].title[:20]}:" + ";".join(f"{int(x['start']) // 60}:{int(x['start']) % 60:02d}「{x['text'][:14]}」"
                                                                       for x in h[:2]))
        if not ask(self, "剪掉口播广告", f"{self._who(rows)}:把这些广告句剪掉(前后各多剪 0.3 秒)?\n\n" + "\n".join(lines) +
                   ("\n…" if len(rows) > 6 else "") + "\n\n原片挪进同一个文件夹里的「广告原片」,不删。", "剪掉", "先不"):
            return
        target_vs = [self.videos[i] for i in rows]
        ff = vertical.ffmpeg_path()
        words = self.st.get("api_platform_words") or None

        def one(v, emit, stopped):
            hits = list(v.checks["ads"]["hits"])
            if not _take_encode_slot(emit, v, stopped):
                return
            emit(v, "剪广告中…")
            try:
                new, _orig, gone = cut.cut(v.path, hits, ff, stop=stopped, st=self.st, account=v.account)
            except Exception as e:
                if stopped() or str(e) == "停下了":
                    emit(v, "停下了,没剪")
                    return
                emit(v, CLEAR)
                emit(-1, f"「{v.title}」剪广告失败:{e}")
                return
            finally:
                ENCODE_SEM.release()
            v.path = new
            checks.check_one(v, words, ff)
            v.checks["ads"] = wmstore.ADS.put(new, {"hits": hits}, ok=True, blurred=True)   # 剪过的不再拦
            self._remember_check(v)
            emit(v, CLEAR)
            emit(-1, f"「{v.title}」剪掉了 {gone} 秒口播广告")

        def fn(emit, stopped):
            with ThreadPoolExecutor(2) as ex:
                list(ex.map(lambda v: None if stopped() else one(v, emit, stopped), target_vs))
            return "剪口播广告做完了(原片在各自文件夹的「广告原片」里)"
        accs = {v.account for v in target_vs}
        self._start(fn, f"剪掉口播广告:{len(target_vs)} 条", kind="cut", accounts=accs)

    def set_title_ad_ok(self, i: int, ok: bool):
        """标题有广告词的(视频里八成有广告):人剪好了 / 看过不是广告 → 能发。选了好几条就一起标。"""
        rows = [r for r in (self.selected_rows() or [i]) if titleclean.ad_words(self.videos[r].title)] or [i]
        for r in rows:
            v = self.videos[r]
            titleclean.store().set(v.account, v.title, ok)
            self._fill(r)
        self.say(f"{len(rows)} 条标题有广告词的标成" + ("「剪好了,能发」" if ok else "「还没剪,先不发」"))
        self._update_scope()

    def set_title_date_ok(self, i: int, ok: bool):
        """标题日期认错了(「3号选手」)/ 就要发 → 能发;选了好几条就一起标。"""
        from qe import titledate
        rows = [r for r in (self.selected_rows() or [i]) if titledate.bad_dates(self.videos[r].title)] or [i]
        for r in rows:
            v = self.videos[r]
            titledate.store().set(v.account, v.title, ok)
            self._fill(r)
        self.say(f"{len(rows)} 条标题日期标成" + ("「没问题,能发」" if ok else "「过期了,先不发」"))
        self._update_sum()
        self._update_scope()

    def compare_dup_file(self, row: int):
        """并排对比当前视频和历史已发/同批重复原片，确认不是重复后可直接放行（纯同名则引导改标题）。"""
        if not (0 <= row < len(self.videos)):
            return
        from gui.dup_compare_dlg import DupCompareDialog, RESULT_RELEASE, resolve_ref_info
        from qe import dupok
        v = self.videos[row]
        dup_tag = self._dups.get(row, "")
        det = (getattr(self, "_cdup_detail", None) or {}).get(row)
        # 如果是「同一天有N条同名」，找出同批另一条的路径做对比
        if not det and dup_tag.startswith("同一天有"):
            dk = self._dkey(v.account, v.title)
            for j, ov in enumerate(self.videos):
                if j != row and self._dkey(ov.account, ov.title) == dk:
                    det = {"kind": "batch", "title": ov.title, "path": ov.path, "date": ov.date, "published_at": ""}
                    break
        ref_hint = (self._dup_ref or {}).get(row, "") or v.title
        ref_info = resolve_ref_info(self.st, self.rec, v.account, v.path, det, ref_title_hint=ref_hint)
        is_content_dup = dup_tag in ("发过相同视频", "同批重复视频")
        dlg = DupCompareDialog(
            account=v.account,
            cur_title=v.title,
            cur_path=v.path,
            ref_info=ref_info,
            release_label="不是重复，放行能发" if is_content_dup else "不是同一个，去改标题发",
            show_trash=False,
            parent=self,
        )
        dlg.exec()
        if dlg.action_result == RESULT_RELEASE:
            if is_content_dup:
                dupok.release(v.account, v.title, True)
                self._refresh_dups()
                self._fill(row)
                self.say(f"「{v.title[:28]}」已对比确认不是重复，放行能发")
                self._update_sum()
                self._update_scope()
            else:
                self.edit_title(row)

    def release_dup_file(self, rows: list[int]):
        """「发过相同视频 / 同批重复视频」人看过确认不是重复的 → 放行(记住这个号 + 标题,以后不再按内容指纹拦)。"""
        from qe import dupok
        rows = [r for r in rows if 0 <= r < len(self.videos) and self._dups.get(r) in ("发过相同视频", "同批重复视频")]
        if not rows:
            return
        lines = []
        for r in rows[:6]:
            v = self.videos[r]
            ref = (self._dup_ref or {}).get(r, "")
            lines.append(f"· {v.title[:28]}" + (f"  ← 和《{ref[:24]}》是同一个视频" if ref else ""))
        if not ask(self, "放行", f"这 {len(rows)} 条被认成「和已发的视频内容一模一样」,你看过确实不是重复的 / 就要再发一次?\n\n"
                   + "\n".join(lines) + ("\n…" if len(rows) > 6 else "") +
                   "\n\n放行后这几条就能发了(注意:如果真是同一个视频改了标题再发,企鹅号可能会当作搬运重复)。", "放行", "先不", default_no=True):
            return
        for r in rows:
            v = self.videos[r]
            dupok.release(v.account, v.title, True)
        self._refresh_dups()
        for r in rows:
            self._fill(r)
        self.say(f"{len(rows)} 条「发过相同视频」看过了,放行能发")
        self._update_sum()
        self._update_scope()

    def set_long_ok(self, i: int, ok: bool):
        """超过 10 分钟的视频人确认能发 / 改回先不发;选了好几条就一起标。"""
        from qe import longcheck
        rows = [r for r in (self.selected_rows() or [i]) if longcheck.is_long((self.videos[r].checks or {}).get("dur"))] or [i]
        for r in rows:
            v = self.videos[r]
            longcheck.store().set(v.account, v.title, ok)
            self._fill(r)
        self.say(f"{len(rows)} 条超长视频标成" + ("「时长没问题,能发」" if ok else "「超10分钟,先不发」"))
        self._update_sum()
        self._update_scope()

    def set_ad_ok(self, i: int, ok: bool):
        rows = [r for r in (self.selected_rows() or [i]) if (self.videos[r].checks or {}).get("ads", {}).get("hits")]
        for r in rows or [i]:
            v = self.videos[r]
            wmstore.ADS.set_ok(v.path, ok)
            if v.checks and v.checks.get("ads"):
                v.checks["ads"]["ok"] = ok
            self._remember_check(v)
            self._fill(r)
        self.say(f"{len(rows) or 1} 条标成" + ("「不是广告,能发」" if ok else "「是广告,先不发」"))
        self._update_scope()

    def _sent(self, i: int) -> bool:
        """已发 / 结果不明:不能再发、不能再改名(改名会让防重发认不出来)。"""
        st = self.state.get(i, "")
        return st.startswith("已发") or st == "结果不明"

    # ---------------- 改名(话题 / 标题),都记台账能撤销 ----------------
    @staticmethod
    def _op(what: str) -> str:
        """台账的批次:一次操作一批(审查:原来按秒分批,同一秒的两次操作会被一起撤销)。"""
        return f"{bj_str()}¦{what}¦{uuid.uuid4().hex[:6]}"

    def _after_rename(self, v, moves):
        old = v.path
        v.path = moves[0][1]
        v.title = os.path.splitext(os.path.basename(v.path))[0]
        if v.checks:
            v.checks["tags"] = topic.split_topics(v.title)["tags"]
            v.checks["platform"] = checks.platform_hits(v.title, self.st.get("api_platform_words") or None)
        hit = self.cache.pop(pkey(old), None)
        wmstore.move(old, v.path)                        # 查水印 / 口播广告 / 结尾 / 声音的结果跟着新名字走
        wmstore.ADS.move(old, v.path)
        wmstore.CROP.move(old, v.path)
        wmstore.OUTRO.move(old, v.path)
        sharp.STORE.move(old, v.path)
        audiocheck.STORE.move(old, v.path)
        if hit:
            self._remember_check(v)

    def _rename_rows(self, rows: list[int], make, what: str, note=None) -> int:
        """在界面线程里直接改(只是改文件名,很快)。make(标题) → 新标题 / None。返回改了几条。"""
        at = self._op(what)
        n = 0
        for i in rows:
            v = self.videos[i]
            if self._sent(i):
                continue
            new = make(v.title)
            if not new:
                continue
            try:
                moves = topic.rename_logged(v.path, new, self.ledger, at)
            except OSError as e:
                self.say(f"「{v.title}」{what}失败:{e.strerror or e}")
                continue
            old = v.title
            self._after_rename(v, moves)
            self._fill(i)
            try:
                from qe import aplog as _aplog
                _aplog.record_event(v.account, v.title, "rename", source="手动", ok=True, path=v.path, old_title=old, new_title=v.title, reason=what)
            except Exception:
                pass
            self.say(f"{what}:{old} → {v.title}" + (f"({note(old)})" if note and note(old) else ""))
            n += 1
        if n:                                            # 改了名:重复的可能变了(改成不同名就能发了)
            self._refresh_dups()
            for k in range(len(self.videos)):
                self._fill(k, group=False)
            self._update_sum()
        self._update_scope()
        return n

    DUP_ASKER = None                                     # 测试里换掉(绝不真问 AI)

    def run_dupname(self):
        """处理重名(用户 2026-11-03):重名的(发过同名 / 同一天有几条同名)让 AI 照原标题改一个意思相近的
        (「记住意思必须相近,不能有其他风格」),先列「原 → 新」给人看,点「改」才改;同名封面跟着改,能撤销。"""
        from qe import dupname
        raw = [i for i in self.target_rows() if i in self._dups and not self._sent(i)
               and self._dups[i] not in ("发过相同视频", "同批重复视频")]
        if not raw:
            has_cdup = any(i in self._dups and self._dups[i] in ("发过相同视频", "同批重复视频") for i in self.target_rows())
            tip = ("只有内容完全相同的重复视频副本（不能改名重发，请选中按 Delete 移进「重复删除」）。"
                   if has_cdup else "没有重名的视频" + ("(选中的里面)" if self.selected_rows() else "") + "。")
            QMessageBox.information(self, "处理重名", tip)
            return
        rows = self._idle_rows(raw, "处理重名")
        if not rows:
            return
        from qe import aiconf
        key = aiconf.text(self.st)                    # 填了「自己的模型」就问它
        if not key.key and self.DUP_ASKER is None:
            QMessageBox.warning(self, "处理重名", "要 AI 改标题,先在「设置」里填阿里百炼 Key(或者「自己的模型」)。")
            return
        used = set(getattr(self, "_sent_keys", {})) | {self._dkey(v.account, v.title) for v in self.videos}
        lock = threading.Lock()
        res: dict[int, str] = {}

        def one(i):
            v = self.videos[i]

            def taken(full, acc=v.account):
                with lock:
                    k = self._dkey(acc, full)
                    if k in used:
                        return True
                    used.add(k)
                    return False
            try:
                res[i] = dupname.new_title(v.title, taken, key, asker=self.DUP_ASKER)
            except Exception as e:
                res[i] = ""
                self.say(f"「{v.title[:24]}」AI 没改出来:{e}")
        from concurrent.futures import ThreadPoolExecutor
        from PySide6.QtWidgets import QApplication, QProgressDialog
        dlg = QProgressDialog(f"AI 在给 {len(rows)} 条重名的想新标题…", "", 0, len(rows), self)
        dlg.setCancelButton(None)
        dlg.setWindowTitle("处理重名")
        dlg.setMinimumDuration(300)
        with ThreadPoolExecutor(4) as ex:
            futs = [ex.submit(one, i) for i in rows]
            while not all(f.done() for f in futs):
                dlg.setValue(sum(f.done() for f in futs))
                QApplication.processEvents()
                time.sleep(0.05)
        dlg.close()
        got = [(i, res.get(i, "")) for i in rows if res.get(i)]
        if not got:
            QMessageBox.information(self, "处理重名", "AI 没想出合适的新标题(日志里有原因),这次没改。")
            return
        ex_lines = "\n".join(f"{self.videos[i].title[:30]}\n   → {new[:30]}" for i, new in got[:6])
        detail = "\n".join(f"{self.videos[i].title}  →  {new}" for i, new in got)
        if not ask(self, "处理重名", f"{len(got)} 条重名的,AI 改了意思相近的新标题" +
                   (f"({len(rows) - len(got)} 条没想出来,不改)" if len(got) < len(rows) else "") +
                   f":\n\n{ex_lines}\n\n改文件名,同名封面跟着改。改错了点「撤销上次改名」。", "改", "先不", detail=detail):
            return
        seq = iter(new for _i, new in got)
        self._rename_rows([i for i, _n in got], lambda _t: next(seq, None), "处理重名")

    def delete_dups(self):
        """按 Delete(用户 2026-11-03:「我看了后这个视频确实重复了,单击它按 delete 可以删除,文件夹里的也删掉」):
        选中的没发的视频连同名封面挪进旁边的「重复删除」文件夹(网络盘没有回收站,挪走不真删)。"""
        from qe import dupname
        raw = [i for i in self.selected_rows() if not self._sent(i) and not self.rec.blocked(self.videos[i].path)]
        if not raw:
            if self.selected_rows():
                QMessageBox.information(self, "删除", "选中的都已经发了(或结果不明),不能这样删。")
            return
        rows = self._idle_rows(raw, "删除")
        if not rows:
            return
        names = "\n".join(f" · {self.videos[i].title[:30]}" for i in rows[:6]) + ("\n …" if len(rows) > 6 else "")
        if not ask(self, "删除", f"删掉这 {len(rows)} 条视频(连同名封面)?\n\n{names}\n\n"
                                 "挪进同一个文件夹下面的「重复删除」文件夹,软件不再读它们;删错了去那里拿回来。",
                   "删掉", "先不", default_no=True):
            return
        n, nicks = 0, {self.videos[i].account for i in rows}
        for i in rows:
            v = self.videos[i]
            try:
                orig = vertical.paired_orig(v.path)
                dupname.trash(v.path)
                if orig and os.path.isfile(orig):
                    try:
                        dupname.trash(orig)
                    except OSError:
                        pass
                n += 1
            except OSError as e:
                self.say(f"「{v.title[:24]}」删不掉:{e.strerror or e}")
        self.say(f"删了 {n} 条(挪进了「重复删除」文件夹)")
        self._refresh_accounts(nicks)

    def set_topic(self, rows: list[int] | None = None):
        rows = self.selected_rows() if rows is None else rows
        raw = [i for i in rows if not self._sent(i)]
        if not raw:
            QMessageBox.information(self, "批量改话题", "先在列表里选要改的(点号那一行 = 这个号全部;按住 Ctrl 可以多选)。")
            return
        rows = self._idle_rows(raw, "批量改话题")
        if not rows:
            return
        last = str(self.st.get("api_last_topic") or "")
        # 现成的选项:这些视频上已经挂着的话题(按出现次数),再加上次填的;也能直接打字(体验报告)
        cnt: dict[str, int] = {}
        for i in rows:
            for t in topic.split_topics(self.videos[i].title)["tags"]:
                cnt[t] = cnt.get(t, 0) + 1
        opts = [t for t, _n in sorted(cnt.items(), key=lambda x: -x[1])][:12]
        if last and last not in opts:
            opts.insert(0, last)
        tag, ok = QInputDialog.getItem(self, "批量改话题", f"{self._who(rows)},结尾的话题全换成(可以选,也可以直接打字,不用打 #):",
                                       opts or [""], 0, True)
        tag = topic.clean_tag(tag) if ok else ""
        if not tag:
            return
        ex = next((topic.with_topic(self.videos[i].title, tag) for i in rows if topic.with_topic(self.videos[i].title, tag)), None)
        if not ex:
            QMessageBox.information(self, "批量改话题", f"选中的已经都是 #{tag} 了。")
            return
        if not ask(self, "批量改话题", f"{self._who(rows)}的话题全换成 #{tag}?\n\n比如:\n{ex}\n\n同名封面跟着改。改错了点「撤销上次改名」。",
                   "改", "先不"):
            return
        self.st["api_last_topic"] = tag
        self.st.save()
        n = self._rename_rows(rows, lambda t: topic.with_topic(t, tag), f"批量改成 #{tag}")
        self.say(f"批量改话题:{n} 条改成 #{tag}")

    @staticmethod
    def _tidy_one(old: str) -> str | None:
        base = titleclean.clean(old) or old
        out = topic.tidy(base) or base
        return None if out == old else out

    @staticmethod
    def _tidy_note(old: str) -> str:
        new = ApiTab._tidy_one(old)
        return "去掉结尾空格" if new is not None and new == old.rstrip() else ""

    def tidy_titles(self, only: list[int] | None = None):
        raw = [i for i in self.target_rows(only) if self._tidy_one(self.videos[i].title) is not None and not self._sent(i)]
        if not raw:
            QMessageBox.information(self, "整理写法", "这些里没有要删的杂字或话题写法问题。")
            return
        rows = self._idle_rows(raw, "整理写法")
        if not rows:
            return
        ex = "\n".join(f"{self.videos[i].title!r}\n  → {self._tidy_one(self.videos[i].title)!r}" for i in rows[:3])
        if not ask(self, "整理写法", f"{self._who(rows)}删掉标题里的杂字 / 联系人 / 孤立 n、修好话题写法,一键改好?(不用 AI)\n\n比如:\n{ex}\n\n"
                                     "同名封面跟着改。改错了点「撤销上次改名」。", "改", "先不"):
            return
        n = self._rename_rows(rows, self._tidy_one, "整理写法", note=self._tidy_note)
        self.say(f"整理写法:改了 {n} 条")

    def edit_title(self, i: int):
        if not (0 <= i < len(self.videos)) or self._sent(i):
            return
        v = self.videos[i]
        if self.busy(v.account):
            QMessageBox.information(self, "改标题", f"「{v.account}」正在后台干活,做完或点「停」再改。")
            return
        hits = (v.checks or {}).get("platform") or []
        t, ok = self._ask_title("标题(= 文件名)" + (f",里面有「{'、'.join(hits)}」" if hits else "") + ":", v.title)
        t = topic.sanitize(t) if ok else ""
        if not t or t == v.title:
            return
        self._rename_rows([i], lambda _old: t, "改标题")
        self.tree.clearSelection()                       # 改完别留着选中(老手试用:按钮一直只管这 1 条)
        self._goto_next_problem(i)

    def _ask_title(self, label: str, text: str) -> tuple[str, bool]:
        """改标题的框:宽到能看全一整行(老手试用:原来 200 多像素,40 字的标题只看得到结尾)。"""
        d = QInputDialog(self)
        d.setWindowTitle("改标题")
        d.setLabelText(label)
        d.setTextValue(text)
        d.setMinimumWidth(min(760, max(520, self.fontMetrics().horizontalAdvance(text) + 120)))
        ok = d.exec() == QInputDialog.DialogCode.Accepted
        return d.textValue(), ok

    def _goto_next_problem(self, i: int):
        """改完一条:光标(不是选中)跳到它后面下一条要处理的,按 F2 接着改(老手试用:原来光标停在看不见的行上)。"""
        order = [self.tree.topLevelItem(k).child(j).data(0, ROW) for k in range(self.tree.topLevelItemCount())
                 for j in range(self.tree.topLevelItem(k).childCount())]
        if i not in order:
            return
        k = order.index(i)
        for r in order[k + 1:] + order[:k]:
            it = self.items.get(r)
            if it is None or it.isHidden() or self._sent(r):
                continue
            st, probs = self._status_text(r)
            if probs:
                from PySide6.QtCore import QItemSelectionModel
                self.tree.setCurrentItem(it, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
                self.tree.scrollToItem(it)
                return

    def replace_titles(self, rows: list[int] | None = None):
        """批量替换标题里的字:「快手热门」换成别的 / 删掉。管选中的,没选管看得见的全部;先预览,改完能撤销(老手试用)。"""
        from PySide6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QVBoxLayout
        raw = [i for i in self.target_rows(rows) if not self._sent(i)]
        if not raw:
            QMessageBox.information(self, "批量替换", "没有能改的(发过的不改)。")
            return
        rows = self._idle_rows(raw, "批量替换")
        if not rows:
            return
        d = QDialog(self)
        d.setWindowTitle("批量替换标题里的字")
        d.resize(620, 460)
        v = QVBoxLayout(d)
        f = QFormLayout()
        e_find, e_to = QLineEdit(), QLineEdit()
        e_find.setPlaceholderText("比如:快手热门")
        e_to.setPlaceholderText("空着 = 删掉")
        f.addRow("把", e_find)
        f.addRow("换成", e_to)
        v.addLayout(f)
        lab = QLabel(f"管:{self._who(rows)}(发过的不改)")
        lab.setObjectName("muted")
        v.addWidget(lab)
        pv = QPlainTextEdit()
        pv.setReadOnly(True)
        v.addWidget(pv, 1)
        bb = QDialogButtonBox()
        b_ok = bb.addButton("改", QDialogButtonBox.ButtonRole.AcceptRole)
        bb.addButton("先不", QDialogButtonBox.ButtonRole.RejectRole)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        v.addWidget(bb)

        def make(t: str):
            a = e_find.text()
            if not a or a not in t:
                return None
            new = topic.sanitize(" ".join(t.replace(a, e_to.text()).split()))
            return new if new and new != t else None

        def show():
            hit = [(self.videos[i].title, make(self.videos[i].title)) for i in rows]
            hit = [(o, n) for o, n in hit if n]
            pv.setPlainText("\n".join(f"{o}\n  → {n}" for o, n in hit[:40]) + (f"\n…还有 {len(hit) - 40} 条" if len(hit) > 40 else "")
                            if hit else ("没有标题里有这几个字的" if e_find.text() else "上面填要换掉的字"))
            b_ok.setText(f"改这 {len(hit)} 条")
            b_ok.setEnabled(bool(hit))
        e_find.textChanged.connect(lambda _t: show())
        e_to.textChanged.connect(lambda _t: show())
        show()
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        n = self._rename_rows(rows, make, "批量替换")
        self.say(f"批量替换:改了 {n} 条(「{e_find.text()}」→「{e_to.text() or '删掉'}」;点「更多 → 撤销」能改回去)")

    def run_topic(self, only: list[int] | None = None):
        """整理标题:删乱码尾巴 / @ / 含平台词的话题(不用 AI);正文含平台词用 AI 照原意改写去掉平台名;话题写法不对的按规矩改;多话题 AI 留一个。"""
        only = self._idle_rows(self.target_rows(only), "整理标题")
        if not only:
            return
        pwords = self.st.get("api_platform_words") or None

        def base(v):                                 # 先删乱码尾巴 / @ 那段 + 含平台词的 #话题(不用 AI),再看正文和话题
            s = titleclean.clean(v.title) or v.title
            s, _ = titleclean.strip_platform_tags(s, pwords)
            return s

        def body_plat(v):
            return bool(titleclean.body_platform_hits(base(v), pwords))

        def multi(v):
            return len(topic.split_topics(base(v))["tags"]) > 1

        def needs_ai(v):
            return multi(v) or body_plat(v)

        rows = [i for i in only if (needs_ai(self.videos[i]) or topic.bad_format(base(self.videos[i]))
                                    or base(self.videos[i]) != self.videos[i].title) and not self._sent(i)]
        if not rows:
            QMessageBox.information(self, "整理标题", "这些里标题都没问题(没有乱码、@、平台词、话题问题)。")
            return
        n_ai_topic = sum(1 for i in rows if multi(self.videos[i]))
        n_ai_plat = sum(1 for i in rows if body_plat(self.videos[i]))
        n_ai = sum(1 for i in rows if needs_ai(self.videos[i]))
        n_junk = sum(1 for i in rows if base(self.videos[i]) != self.videos[i].title)
        n_fmt = sum(1 for i in rows if not multi(self.videos[i]) and topic.bad_format(base(self.videos[i])))
        from qe import aiconf
        key = aiconf.text(self.st, str(self.st.get("topic_model") or "qwen-plus"))   # 填了「自己的模型」就问它
        no_key = 0
        if n_ai and not key.key:                         # 新员工试用:原来没 Key 就整个不改 → 不用 AI 的先改,只跳过要 AI 的
            no_key, n_ai, n_ai_topic, n_ai_plat = n_ai, 0, 0, 0
            rows = [i for i in rows if not needs_ai(self.videos[i])]
            if not rows:
                QMessageBox.warning(self, "整理标题", f"这 {no_key} 条要 AI 挑话题或改写去掉平台名,先在「设置」里填阿里百炼 Key。")
                return
        model = str(self.st.get("topic_model") or "qwen-plus")
        lines = []
        if no_key:
            lines.append(f"· {no_key} 条要 AI 挑话题或去正文平台名,还没填阿里百炼 Key,这次先不改(设置里填了再点)")
        if n_junk:
            ex = next(self.videos[i] for i in rows if base(self.videos[i]) != self.videos[i].title)
            lines.append(f"· {n_junk} 条标题有乱码 / @ / 含平台词的话题:直接删掉(比如「{ex.title[:30]}」→「{base(ex)[:30]}」)")
        if n_ai_plat:
            lines.append(f"· {n_ai_plat} 条标题正文含别的平台名:AI 照原意改写去掉平台名")
        if n_fmt:
            lines.append(f"· {n_fmt} 条话题写法不对 / 结尾多空格:按固定规矩改(不用 AI)")
        if n_ai_topic:
            lines.append(f"· {n_ai_topic} 条挂了好几个话题:AI 各留一个最好搜的(游戏 / 电视剧 / 电影 / 动漫名优先)")
        if not ask(self, "整理标题", f"{self._who(only)}里面:\n" + "\n".join(lines) +
                   "\n\n改文件名,同名的封面图跟着改。改错了可以点「撤销上次改名」。", "整理", "先不"):
            return
        target_vs = [self.videos[i] for i in rows]
        at = self._op("整理标题")
        lock = threading.Lock()

        def one(v, emit, stopped):
            if stopped():
                return
            if not os.path.isfile(v.path):
                emit(v, "")
                emit(-1, f"「{v.title}」文件已经不在原位置了(可能被改名或挪走),先点一下顶部「刷新」")
                return
            try:
                name = None
                b0 = base(v)
                plat_note = ""
                if titleclean.body_platform_hits(b0, pwords):
                    res_p, hits, kept_np = titleclean.resolve_platform_title(b0, key, words=pwords)
                    if not kept_np and res_p and res_p != b0:
                        b0 = res_p
                        plat_note = f"去掉平台词({'/'.join(hits[:2])})"
                is_multi = len(topic.split_topics(b0)["tags"]) > 1
                if not is_multi:
                    name = topic.tidy(b0)                # 只是写法不对:固定规矩改,不问 AI
                else:
                    for k in range(2):                   # 读不出顺序再问一次
                        try:
                            name = topic.new_name(b0, lambda b, t: topic.ask_ai(b, t, key, model), platform_words=pwords)
                            break
                        except RuntimeError:
                            if k:
                                raise
                if not name and b0 != v.title:          # 只删了乱码 / @ / 含平台词话题 / AI 改写去平台词
                    name = b0
                if not name:
                    emit(v, "")
                    return
                note = plat_note or (self._tidy_note(v.title) if not is_multi else "")
                with lock:
                    moves = topic.rename_logged(v.path, name, self.ledger, at)
                old = v.title
                self._after_rename(v, moves)
                emit(v, "")
                emit(-1, f"整理标题:{old} → {v.title}" + (f"({note})" if note else ""))
            except Exception as e:
                emit(-1, f"「{v.title}」整理标题失败:{e}")

        def fn(emit, stopped):
            with ThreadPoolExecutor(4) as ex:
                list(ex.map(lambda v: one(v, emit, stopped), target_vs))
            return "整理标题做完了"
        accs = {v.account for v in target_vs}
        self._start(fn, f"整理标题:{len(target_vs)} 条" + (f"(其中 {n_ai} 条问 AI)" if n_ai else ""),
                    kind="topic", accounts=accs)

    def undo_topic(self):
        b = self.ledger.last()
        if not b:
            QMessageBox.information(self, "撤销", "没有能撤销的改名。")
            return
        paths = {pkey(p) for g in topic.Ledger.groups_of(b) for p, _ in g}
        touched = {v.account for v in self.videos if pkey(v.path) in paths}
        if any(self.busy(a) for a in touched):
            QMessageBox.information(self, "撤销", "上次改名涉及的号正在后台干活,等做完再撤销。")
            return
        n = len(topic.Ledger.groups_of(b))
        if not ask(self, "撤销", f"撤销「{topic.Ledger.label(b)}」:把那次改的 {n} 条视频(和跟着改的封面)改回原名?\n\n"
                                 "已经发了的不改回去(免得被当成新视频再发一次)。", "撤销", "先不"):
            return
        ok, bad, skipped = self.ledger.undo_last(skip=self.rec.blocked)
        self.say(f"撤销「{topic.Ledger.label(b)}」:改回 {ok} 个文件" + (f",{bad} 个改不回(文件不在了或原名被占)" if bad else "") +
                 (f";{skipped} 条已经发了(或结果不明),不改回去" if skipped else ""))
        self._refresh_accounts(touched)

    # ---------------- 封面传不传得上(罐头里企鹅号登没登着) ----------------
    def _cover_check(self) -> str:
        """传得上 → "";传不上 → 原因。查的时候出了没想到的错不拦(照旧发,传不上的发完会列出来)。"""
        from PySide6.QtWidgets import QApplication
        from qe import omcover
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            return omcover.check()
        except Exception:
            return ""
        finally:
            QApplication.restoreOverrideCursor()

    def _cover_red(self, why: str, only, held: bool = False):
        """封面传不上:卡片亮红,提供「登录独立网页」「登好了接着发」「这次不要封面直接发」。不弹窗(用户 2026-11-03)。
        held = 这次因为它先没发(人点的「现在发布」)。"""
        # 只发某几条的:记文件,不记行号(登录的工夫里列表可能刷新过,行号会变)
        self._cov_only = None if only is None else {self.videos[i].path for i in only if 0 <= i < len(self.videos)}
        self.card_cov.set(f"封面传不上:{why}。点「登录独立网页…」扫一次码（全部号通用，不用开罐头），或者这次不要封面", "bad")
        self.card_cov.show()
        if held:
            self.say(f"⚠ 封面传不上:{why}。这次先没发 —— 点「登录独立网页…」扫一次码即可通用（或登好后点「登好了,接着发」），"
                     "或者点「这次不要封面,直接发」")

    def _login_cover_and_retry(self):
        if self.login_cover_web(self):
            self.card_cov.hide()
            if self._cov_only is not None or self.videos:
                self.run_publish(self._cov_rows())

    def login_cover_web(self, parent=None, fresh: bool = False) -> bool:
        """登录独立传封面网页:打开专属 Edge 浏览器，扫任意一个企鹅号，16+ 个接口号全部通用，无需创作罐头。"""
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from qe import omcover, omlogin

        parent = parent or self
        try:
            proc, port = omcover.launch_standalone_login(fresh=fresh)
        except Exception as e:
            QMessageBox.warning(parent, "登录独立传封面网页", f"浏览器打不开:{e}")
            return False

        res = {}

        class _WaitCoverThread(QThread):
            def run(self_):
                res["r"] = omcover.wait_standalone_login(
                    port, proc=proc, stopped=lambda: res.get("stop", False), timeout=600.0
                )

        t = _WaitCoverThread(self)
        base_text = (
            "已在刚打开的专属浏览器里打开企鹅号网页。\n"
            "请用任意一个企鹅号扫码登录（所有 16+ 个接口号全部通用，之后完全不用开创作罐头）。\n"
            "登录进后台后，软件会自动记住登录态并关掉这个浏览器窗口。"
            + ("\n（已清空旧登录状态，请扫码登录新号）" if fresh else "")
        )
        omcover.LAST_LOGIN["detail"] = "正在等浏览器打开…"
        dlg = QProgressDialog(base_text, "取消", 0, 0, parent)
        dlg.setWindowTitle("登录独立传封面网页")
        dlg.setMinimumDuration(0)
        dlg.setValue(0)
        dlg.setMinimumWidth(520)
        dlg.canceled.connect(lambda: res.__setitem__("stop", True))
        dlg.show()
        t.start()
        shown = ""
        while not t.wait(200):
            QApplication.processEvents()
            cur = omcover.LAST_LOGIN.get("detail", "")
            if cur != shown:
                shown = cur
                dlg.setLabelText(base_text + (f"\n\n现在:{cur}" if cur else ""))
        dlg.close()
        from qe import eduweb
        eduweb.graceful_close(proc, port)
        status, nick = res.get("r", ("停下了", ""))
        if status != "已登录":
            why = {"停下了": "已取消", "关闭了": "你关掉了浏览器窗口", "超时": "等待登录超时"}.get(status, status)
            self.say(f"登录独立传封面网页:{why}")
            return False
        omcover.save_standalone_meta(nick)
        self.card_cov.hide()
        who = nick or "企鹅号"
        self.say(f"✓ 独立传封面网页已登录（{who}），所有 16+ 个接口号通用，不用开创作罐头")
        QMessageBox.information(
            parent,
            "登录成功",
            f"独立传封面网页登录好了（{who}）！\n\n"
            "以后发视频传封面会在后台静默自动完成，完全不用开创作罐头。\n"
            "所有 16+ 个接口号全部通用。",
        )
        return True

    def _cov_rows(self):
        if self._cov_only is None:
            return None
        return [i for i, v in enumerate(self.videos) if v.path in self._cov_only]

    def _publish_no_cover(self):
        self._nocover_once = True
        self.run_publish(self._cov_rows())

    # ---------------- 发布 ----------------
    def _scheduled_rows(self, scope, fill):
        """同账号先用正常素材，明确允许的软问题只在缺额时补位。"""
        normal, reserve = [], []
        for i in scope:
            v = self.videos[i]
            if (not v.checks or v.checks.get("bad_read") or self._sent(i) or i in self._dups
                    or self._blocked.get(v.account) or self.rec.blocked(v.path)):
                continue
            if not checks.problems(v):
                normal.append(i)
            elif fill and not checks.problems(v, allow_soft=True):
                reserve.append(i)
        return normal, reserve

    def _locked_candidates(self, nick, videos):
        # 列表上的内容查重是异步缓存。拿锁、同步之后再核对一次最新记录。
        from qe import dupok
        from qe.records import find_content_dups
        keys = {self._dkey(a, t) for a, t, _, _ in self.rec.sent_title_meta([nick])}
        entries = [(i, nick, v.path, v.title) for i, v in enumerate(videos)]
        duplicates = find_content_dups(entries, self.rec.sent_fps_by_account([nick]))
        result = []
        for i, v in enumerate(videos):
            key = self._dkey(nick, v.title)
            if key in keys or (i in duplicates and not dupok.ok(nick, v.title)):
                continue
            keys.add(key)
            result.append(v)
        return result

    def run_publish(self, only: list[int] | None = None, auto: bool = False, force_all: bool = False):
        """定时返回 started / full 或未启动，不能从界面是否忙碌推测发布结果。"""
        if self._auto and not auto:
            self.say("定时发布进行中，请先停止定时再手动发布。")
            return
        publish_day = plan.today()
        issues = []
        reserves = set()
        no_cov, self._nocover_once = self._nocover_once, False     # 红卡片上点了「这次不要封面」:只管这一次
        d = self.day()
        if not d or self._is_publishing():
            return
        if auto:
            QMessageBox = self._auto_box = _SayBox(self.say)   # noqa: N806 定时发布没人看着:要弹的框改成写日志
        else:
            from PySide6.QtWidgets import QMessageBox
        picked = only is not None or bool(self.selected_rows())
        if not hasattr(self, "_pub_dirs") or self._pub_dirs is None:
            self._pub_dirs = {}                          # 这次发出去的视频原来在哪个文件夹 → 号(发完看空没空,空了删)
        raw_scope = self.target_rows(only)
        if not raw_scope and not auto:
            return
        scope = [i for i in raw_scope if not self.busy(self.videos[i].account)] if auto else self._idle_rows(raw_scope, "发布")
        if not scope and not auto:
            return
        unchecked = [i for i in scope if not self.videos[i].checks and not self._sent(i)]
        if unchecked and auto:
            self.say(f"⚠ 有 {len(unchecked)} 条没检查出来(文件打不开?),这次不发")
        elif unchecked and not auto:
            QMessageBox.information(self, "发布", f"还有 {len(unchecked)} 条没检查完,等检查完(或点「检查」)再发。")
            return
        from qe.lansync import LanError
        try:
            if hasattr(self.rec, "sync_now"):
                self.rec.sync_now(strict=True)
        except LanError as e:
            if auto:
                QMessageBox.warning(self, "共享账本同步失败", str(e))
            else:
                QMessageBox.warning(self, "连不上主机", f"{e}\n\n为防止两台电脑重发或超发,先不发。")
            return
        try:
            if auto:
                normal, reserve = self._scheduled_rows(scope, force_all)
                rows = normal + reserve
                reserves = {id(self.videos[i]) for i in reserve}
            else:
                rows = [i for i in scope if self._can_send(i) and not self.rec.blocked(self.videos[i].path)]
        except LanError as e:
            if auto:
                QMessageBox.warning(self, "无法核对发布记录", str(e))
            else:
                QMessageBox.warning(self, "连不上主机", f"{e}\n\n为防止两台电脑重发或超发,先不发。")
            return
        if not rows and not auto:
            if not picked and self.filtering():
                QMessageBox.information(self, "发布", "现在开着「只看有问题的」/ 搜索,看得见的这些里没有能发的。\n\n"
                                                    "要发全部:先取消勾选「只看有问题的」、清空搜索。")
            else:
                QMessageBox.information(self, "发布", "选的这些里没有能发的(有问题的 / 发过的不发)。" if picked else "没有能发的。")
            return
        accs = {a["nick"]: a for a in apiacc.load()}
        # 硬闸(审查 2026-10-26):教育号只在创作罐头里发,不管名单里怎么来的,接口绝不发它
        edu = {x for g in plan.plan(self.st) if g.get("cat") in plan.CZGT_CATS for x in (g.get("accounts") or {})}
        edu |= set(self.st.account_names()) if hasattr(self.st, "account_names") else set()   # 罐头那页的号(教育 / 影视)
        if auto:
            # 单个账号缺密钥不应拖住其他账号。
            invalid = {self.videos[i].account for i in rows
                       if self.videos[i].account in edu or
                       not all(accs.get(self.videos[i].account, {}).get(k) for k in ("client_id", "secret"))
                       or not accs[self.videos[i].account].get("enabled", True)}
            if invalid:
                issues.append("账号不可用:" + "、".join(sorted(invalid)))
                rows = [i for i in rows if self.videos[i].account not in invalid]
        elif any(self.videos[i].account in edu for i in rows):
            QMessageBox.warning(self, "发布", "这里面有教育号的视频(" + "、".join(sorted({self.videos[i].account for i in rows
                                                                              if self.videos[i].account in edu})) +
                                ")。教育号只在创作罐头里发,这里不发。")
            return
        miss = sorted({self.videos[i].account for i in rows if self.videos[i].account not in accs})
        if miss:
            QMessageBox.warning(self, "发布", "这些号还没搬账号:" + "、".join(miss))
            return
        nokey = sorted({self.videos[i].account for i in rows if not (accs[self.videos[i].account].get("client_id")
                                                                     and accs[self.videos[i].account].get("secret"))})
        if nokey:                                        # 账号管理里新加的号,还没扫码取钥匙
            QMessageBox.warning(self, "发布", "这些号还没取钥匙:" + "、".join(nokey) +
                                "\n\n去「设置」→「登录取钥匙…」选这个号,用手机扫码登录它的企鹅号。")
            return
        seen: dict[str, str] = {}
        dup = []
        for i in rows:
            k, acc = pkey(self.videos[i].path), self.videos[i].account
            if k in seen and seen[k] != acc:
                dup.append((self.videos[i].title, seen[k], acc))
            seen.setdefault(k, acc)
        if dup:
            t, a1, a2 = dup[0]
            QMessageBox.warning(self, "发布", f"有 {len(dup)} 条视频同时挂在两个号下面(比如「{t[:24]}」在「{a1}」和「{a2}」),"
                                             "一条视频只能发一个号。\n\n多半是两个号手选了同一个文件夹:右键号 →「换个文件夹」改对了再发。")
            return
        held = sum(1 for i in scope if not self._sent(i)) - len(rows)
        retry = sum(1 for i in rows if self.state.get(i, "").startswith(FAILED[:2]))
        by_acc: dict[str, list[int]] = {}
        for i in rows:
            by_acc.setdefault(self.videos[i].account, []).append(i)
        # 每天规定条数的闸(用户 2026-10-20 PUBG 多发了 21 条):每个号最多发到规定条数;没发成的拿下一条补;
        # 发够了这个号还没发的挪到明天的文件夹。设置里「开闸」才不管
        try:
            sent0 = self.rec.sent_on(plan.today())
        except LanError as e:
            if auto:
                QMessageBox.warning(self, "无法核对每日额度", str(e))
            else:
                QMessageBox.warning(self, "连不上主机", f"{e}\n\n先不发。")
            return
        targets = set(by_acc)
        if auto:
            targets.update(n for n, a in accs.items() if a.get("enabled", True) and n not in edu)
        left_of = {n: plan.left_today(self.rec, self.st, n, day=publish_day, sent=sent0) for n in targets}
        if auto:
            for n in sorted(targets - set(by_acc)):
                if left_of[n]:
                    issues.append(f"{n} 还差 {left_of[n]} 条，没有可用素材")
            if not rows:
                if not issues and targets and all(left_of[n] == 0 for n in targets):
                    return "full"
                QMessageBox.information(self, "发布", "没有能发的。" + "；".join(issues))
                return
        cap_of = {n: (None if left_of.get(n) is None else sent0.get(n, 0) + left_of[n]) for n in by_acc}
        full = [n for n in by_acc if left_of[n] == 0]
        for n in full:
            by_acc.pop(n)
        tmr = plan.tomorrow_folder()
        if not by_acc:
            if auto:
                if issues:
                    QMessageBox.warning(self, "部分账号未发满", "；".join(issues))
                    return
                return "full"
            moved = sum(self._spill(n) for n in full)
            QMessageBox.information(self, "发布", f"这些号今天已经发够规定条数了:{'、'.join(full)}。这次不发。" +
                                    (f"\n\n它们还没发的 {moved} 条挪到了明天的文件夹({tmr})。" if moved else "") +
                                    "\n\n真要多发:去「设置」里打开「开闸:允许超过每天规定条数」。")
            if moved:
                self._refresh_accounts(set(full))
            return
        plan_n = sum(len(idx) if left_of[n] is None else min(len(idx), left_of[n]) for n, idx in by_acc.items())
        over = sum(len(idx) for idx in by_acc.values()) - plan_n
        quota_line = (("⚠ 闸开着:不管每天规定条数,能发的都发。\n" if self.st.get("quota_open", False) else "") +
                      (f"按每天规定条数:" + "、".join(f"{n} 还能发 {left_of[n]} 条" for n, idx in by_acc.items()
                                               if left_of[n] is not None and len(idx) > left_of[n]) +
                       f",多的 {over} 条发够以后挪到明天的文件夹({tmr})。\n" if over else "") +
                      (f"今天已经发够的号这次不发:{'、'.join(full)}(它们没发的也挪到明天)。\n" if full else ""))
        if self.SHARP_CHECK:
            todo = checkline.unchecked_text([self._check_pair(i) for i in rows])
            if todo:
                quota_line += todo + "\n"
        par = max(1, _num(self.st.get("api_threads"), 1))
        per_acc = max(1, min(5, _num(self.st.get("api_per_acc"), 1)))   # 同一个号一次传几条(用户 2026-10-19,默认 1)
        gap = max(0.0, float(_num(self.st.get("api_interval"), 5)))
        by_game = bool(self.st.get("api_archive_by_game", True))
        dest = apisrc.archive_dir(self.st)                 # 按发出去的那天(北京时间)分
        per = "\n".join(f"  · {n}:{len(idx)} 条 · {apiacc.CATEGORIES.get(accs[n].get('category'), accs[n].get('category'))}" +
                        (f" → {apisrc.game_folder(accs[n])}" if by_game else "") for n, idx in by_acc.items())
        mins = max(1, round(plan_n * (gap + 25) / 60 / par / min(per_acc, 3)))   # 一条大概传 + 发 25 秒,加上间隔(同时传 3 条以上网就满了)
        # 确认框:第一行大白话;号多就写个概要,细节放「显示详细信息」(体验报告:15 行号列表 + 声明细节太长)
        names = [f"{n} {len(idx)}" for n, idx in by_acc.items()]
        brief = "、".join(names) if len(names) <= 5 else "、".join(names[:4]) + f" … 等 {len(names)} 个号"
        catn: dict[str, int] = {}
        for n in by_acc:
            c = str(apiacc.CATEGORIES.get(accs[n].get("category"), accs[n].get("category")))
            catn[c] = catn.get(c, 0) + 1
        cat_line = "分类:" + "、".join(f"{c} {k} 个号" for c, k in catn.items())
        today = f"{bj_now().month}.{bj_now().day}"
        warn_day = f"⚠ 注意:这是 {d} 的,不是今天({today})!\n\n" if d != today else ""
        msg = (warn_day + f"发 {d} 的 {plan_n} 条 · {len(by_acc)} 个号 · 大概 {mins} 分钟\n\n{brief}\n{cat_line}\n\n" + quota_line +
               (f"其中 {retry} 条是上次没发成的,再试一次。\n" if retry else "") +
               (f"有问题的 {held} 条这次不发。\n" if held else "") + "\n发吗?")
        from qe import apicover
        cmode = str(self.st.get("api_cover") or "原样")
        if no_cov:
            cmode = "不传"
        elif cmode != "不传" and self.COVER_CHECK:
            # 发之前看一眼罐头里企鹅号登没登着(用户 2026-11-03:10.28 罐头里没登录,122 条没带封面发出去了)
            why = self._cover_check()
            if why and not auto:
                self._cover_red(why, only, held=True)
                return
            if why:                                      # 定时发布没人看着:照样发,平台自己截;卡片亮红、发完列出来
                self._cover_red(why, None)
                self.say(f"⚠ 定时发布:{why},封面传不上 —— 照样发,封面平台自己截;发完列出哪几条没带封面")
            else:
                self.card_cov.hide()
        ncov = 0 if cmode == "不传" else sum(1 for i in rows if apicover.find(self.videos[i].path))
        cov_line = (("封面:这次不要封面,平台自己截" if no_cov else "封面:不传,平台自己截") if cmode == "不传" else
                    f"封面:{ncov} 条有同名封面会传上去({cmode})" +
                    (f",{len(rows) - ncov} 条没放封面,软件自动挑一帧不黑的传上去" if ncov < len(rows) else ""))
        msg = msg.replace("\n\n发吗?", f"\n{cov_line}\n\n发吗?")
        detail = (f"每个号:\n{per}\n\n标题、简介 = 文件名;自主声明「无需标注」;AI 声明「非 AI 生成」;{cov_line}。\n"
                  f"{'一条一条发' if par == 1 else f'{par} 个号一起发'}" + (f",同一个号一次传 {per_acc} 条,这组发完歇 {gap:g} 秒再下一组。\n" if per_acc > 1 else
                                                                             f",上一条发完歇 {gap:g} 秒再发下一条。\n") +
                  f"发成了挪到:{dest}" + ("\\游戏名" if by_game else "") + "(同名封面跟着挪)")
        if auto:
            self.say("⏰ 定时发布:" + msg.replace("\n", " ").replace("发吗?", "").strip())
        elif not ask(self, "现在发布", msg, "现在发出去", "先不发", detail=detail, default_no=True,   # 默认永远「先不发」
                     head="现在马上发出去(不是定时),发了只能去后台删",
                     extra="改成定时…", on_extra=self.schedule_clicked, danger=True, slide=True):
            return
        by_acc_vs = {n: [self.videos[i] for i in idx] for n, idx in by_acc.items()}
        gate = {"last": 0.0}
        glock = threading.Lock()
        upsem = threading.Semaphore(8 if per_acc > 1 else 10 ** 6)       # 全局最多 8 路同时上传视频数据(只锁上传阶段,等处理/归档不占带宽)
        stats = {"ok": 0, "fill": 0, "fail": 0, "unsure": 0, "skip": 0, "done": 0,
                 "bad_acc": [], "fails": [], "acc_ok": {}, "nocov": [], "spilled": 0}
        slock = threading.Lock()

        def bump(k, n=1):
            with slock:
                stats[k] += n

        def wait_turn(stopped) -> bool:
            """上一条发完(成功失败都算)以后歇够 gap 秒再发下一条(和旧软件一样;几个号一起发也算总的)。停了返回 False。"""
            with glock:
                while time.time() < gate["last"] + gap:
                    if stopped():
                        return False
                    time.sleep(0.2)
            return not stopped()

        def done_one(emit, stopped):
            with glock:
                gate["last"] = time.time()
            bump("done")
            if stopped():
                return
            emit(PROGRESS, f"正在发 {min(stats['done'], plan_n)}/{plan_n} · 成功 {stats['ok']} · 没发成 {stats['fail']}" +
                 (f" · 结果不明 {stats['unsure']}" if stats["unsure"] else "") + "(点「停」:手上这条做完就停)")

        from qe import sharedsync
        sync_root = sharedsync.sync_dir(self.st, create=False) if auto else None

        def acc_job(nick, idx_vs, emit, stopped):
            if stopped():
                return
            lock_grp = sharedsync.AccountLockGroup(self.st, [nick], task="定时接口发布" if auto else "手动接口发布")
            acq, blk = lock_grp.acquire()
            if not acq:
                peer = blk.get(nick) or {}
                who = peer.get("host") or "另一台电脑"
                for v in idx_vs:
                    emit(v, f"已跳过({who}正在发)")
                emit(-1, f"「{nick}」正在被另一台电脑({who})处理，为防重复发布已自动跳过")
                if auto:
                    issues.append(f"{nick} 正由其他电脑处理")
                return
            try:
                if auto:
                    lock_grp.verify(nick, sync_root)
                    if hasattr(self.rec, "sync_now"):
                        self.rec.sync_now(strict=True)
                    for attempt in range(3):
                        try:
                            sharedsync.sync_from_shared(self.st, self.rec, strict=True)
                            break
                        except OSError:
                            if attempt == 2 or stopped():
                                raise
                            time.sleep(1)
                            lock_grp.verify(nick, sync_root)
                    fresh = self.rec.sent_on(publish_day)
                    left = plan.left_today(self.rec, self.st, nick, day=publish_day, sent=fresh)
                    left_of[nick] = left
                    cap_of[nick] = None if left is None else fresh.get(nick, 0) + left
                    if left == 0:
                        return
                    before = len(idx_vs)
                    idx_vs = self._locked_candidates(nick, idx_vs)
                    if before != len(idx_vs):
                        emit(-1, f"「{nick}」同步后排除 {before - len(idx_vs)} 条重复视频")
                else:
                    sharedsync.sync_from_shared(self.st, self.rec)
                _acc_job_locked(nick, idx_vs, emit, stopped, lock_grp)
                if auto and not stopped() and cap_of[nick] is not None and plan.today() == publish_day:
                    # 只有账本确认发满才结转，结果不明仍占名额但不算成功。
                    if self.rec.sent_on(publish_day).get(nick, 0) >= cap_of[nick]:
                        lock_grp.verify(nick, sync_root)
                        bump("spilled", self._spill(nick, emit))
            finally:
                lock_grp.release_all()

        def _acc_job_locked(nick, idx_vs, emit, stopped, lock_grp):
            from qe.omapi import ApiError, Client, Stopped, Unknown, redact
            a = accs[nick]
            try:
                cl = Client(a["client_id"], apiacc.unseal(a["secret"]))
            except Exception as e:
                for v in idx_vs:
                    emit(v, "没发成:账号密钥读不出来")
                emit(-1, f"「{nick}」账号密钥读不出来(换了电脑 / Windows 用户?点「搬账号…」重新搬):{type(e).__name__}")
                bump("fail", len(idx_vs))
                return
            try:
                cat = int(a.get("category"))
            except (TypeError, ValueError):
                for v in idx_vs:
                    emit(v, "没发成:号的分类不对")
                emit(-1, f"「{nick}」的分类不对({a.get('category')!r}),先不发 —— 去「设置」里重新「从旧软件搬账号…」")
                bump("fail", len(idx_vs))
                return
            pub_lock = threading.Lock()
            pub_last = [0.0]
            pub_pace = (min(gap, max(1.0, gap / per_acc)) if (gap > 0 and per_acc > 1) else 0.0)

            def one(k, v, turn=True):
                """发一条:返回 "ok" / "next"(这条跳过或没发成,接着下一条)/ "stop"(停了)/ "quota"(到规定条数了)/ "fatal"(号的密钥坏了,这个号后面的别发)。"""
                if stopped():
                    return "stop"
                if auto and plan.today() != publish_day:
                    issues.append(f"{nick} 已跨天，停止发布")
                    return "stop"
                from qe.lansync import LanError
                try:
                    if self.rec.blocked(v.path):              # 防重发:已发 / 结果不明都不发
                        emit(v, self.rec.status_of(v.path))
                        return "next"
                except LanError:
                    if auto:
                        issues.append(f"{nick} 无法确认发布记录")
                    emit(v, "没发成:连不上主机")
                    emit(-1, f"「{nick}」{v.title}:连不上主机,先停下(防重发)")
                    return "stop"
                if turn and not wait_turn(stopped):
                    return "stop"
                rid = {}

                def begin(vid, v=v, rid=rid):
                    if pub_pace > 0:
                        with pub_lock:
                            while time.time() < pub_last[0] + pub_pace:
                                if stopped():
                                    raise Stopped("停下了")
                                time.sleep(min(0.15, max(0.02, (pub_last[0] + pub_pace) - time.time())))
                            pub_last[0] = time.time()
                    if auto:
                        if stopped() or plan.today() != publish_day:
                            raise Stopped("已停止或跨天")
                        try:
                            lock_grp.verify(nick, sync_root)
                        except OSError as e:
                            raise LanError(str(e)) from e
                    cap = cap_of.get(nick)
                    got = _retry(lambda: self.rec.try_begin(v, f"vid={vid}", day=publish_day if auto else plan.today(), cap=cap))
                    if got == -1:
                        raise _QuotaFull()
                    if got is None:
                        raise _Taken()
                    rid["id"] = got
                    rid["vid"] = vid
                from qe import apicover, aplog as _aplog, autocover, blackcover, omcover
                _t_pub0 = time.monotonic()
                try:
                    _pub_b = os.path.getsize(v.path)
                    if auto and (_pub_b <= 0 or (id(v) in reserves and _pub_b <= 1024)):
                        raise OSError("空文件或补位文件过小")
                except OSError as e:
                    emit(v, f"文件不可读:{e}")
                    emit(-1, f"「{nick}」{v.title} 文件读取失败，换下一条")
                    bump("fail")
                    done_one(emit, stopped)
                    return "next"
                _pc = v.checks or {}
                _pw, _ph = int(_pc.get("w") or 0), int(_pc.get("h") or 0)
                _pdur = float(_pc.get("dur") or 0.0)
                _pres = f"{_pw}×{_ph}" if (_pw > 0 and _ph > 0) else ""
                _pkbps = int(_pc.get("kbps") or 0) or (int(_pub_b * 8 / _pdur / 1000) if (_pub_b > 0 and _pdur > 0.5) else 0)
                _src_lbl = "定时" if auto else "手动"
                src = apicover.find(v.path) if cmode != "不传" else ""
                if src and blackcover.is_black(src):      # 员工放的封面是黑的(截了黑的第一帧,11-06 查到的黑封面都是这样):换一帧
                    emit(-1, f"「{v.title}」放的封面是黑的,换成软件挑的一帧")
                    src = ""
                elif src and blackcover.is_blurry(src):   # 员工放的封面太模糊(11-16 查到的模糊封面都是同名 .jpg 本身糊):换一帧
                    emit(-1, f"「{v.title}」放的封面太模糊,换成软件挑的一帧")
                    src = ""
                auto_cov = False
                if not src and cmode != "不传":
                    # 员工没放封面:软件自己挑一帧不黑、不糊的(用户 2026-10-26:平台拿第一帧,很多是黑屏;选了全自动)
                    try:
                        src = autocover.pick(v.path, st=self.st, account=v.account)
                        auto_cov = bool(src)
                    except Exception:
                        src = ""
                try:
                    cimg = apicover.prepare(src, cmode) if src else ""
                except Exception as e:
                    cimg = ""
                    emit(-1, f"「{v.title}」封面图读不出来({type(e).__name__}),这条用平台截的")
                try:
                    for attempt in range(2):
                        try:
                            r = cl.send(v.path, v.title.strip(), cat, stop=stopped, before_publish=begin, cover=cimg,
                                        cover_upload=omcover.upload, upload_sem=upsem if per_acc > 1 else None,
                                        on_progress=lambda o, s, v=v: emit(v, f"上传 {o * 100 // max(1, s)}%({o >> 20}/{s >> 20}MB)"),
                                        log=lambda m, v=v: emit(v, m + "…"))
                            break
                        except (Unknown, Stopped):
                            raise
                        except ApiError as exc:
                            # 仅上传阶段网络错误可重传一次。进过发布回调、平台拒绝或凭证失效均不重试。
                            if auto and rid and not exc.code:
                                raise Unknown("已进入发布阶段，平台未明确拒绝") from exc
                            if not (auto and force_all) or attempt or rid or exc.code or exc.fatal:
                                raise
                            emit(-1, f"「{nick}」{v.title} 上传暂时失败，稍后重传一次")
                            for _ in range(15):
                                if stopped() or plan.today() != publish_day:
                                    raise Stopped("停下了")
                                time.sleep(0.2)
                        except Exception as exc:
                            if auto and rid:
                                raise Unknown(f"提交后异常({type(exc).__name__})，需核对回执") from exc
                            raise
                except Stopped:
                    emit(v, "停下了,没发")
                    return "stop"
                except _QuotaFull:
                    emit(v, "今天规定条数已够(另一台已发满)")
                    emit(-1, f"「{nick}」今天规定条数已够(另一台刚发满),这个号剩下的先不发")
                    return "quota"
                except LanError as e:
                    emit(v, "没发成:连不上主机")
                    emit(-1, f"「{nick}」{v.title}:{e}")
                    bump("fail")
                    done_one(emit, stopped)
                    return "stop"
                except _Taken:                            # 别的号刚发过 / 正在发同一个文件:这条不发
                    emit(v, self.rec.status_of(v.path) or "已发")
                    emit(-1, f"「{nick}」{v.title}:这个文件别的号已经发了 / 正在发,这次不发")
                    done_one(emit, stopped)
                    return "next"
                except Unknown as e:                      # 发布请求发出去了没收到回话:可能发了,不能自动再发
                    keep = f"vid={rid['vid']};" if rid.get("vid") else ""    # 视频编号留着:软件之后按它去企鹅号查发没发
                    if "id" in rid:
                        self.rec.api_finish(rid["id"], "结果不明", keep + str(e))
                    else:
                        self.rec.api_result(v, "结果不明", keep + str(e))
                    emit(v, f"__WHY__:{e}")
                    with slock:
                        stats["fails"].append((v.title, "结果不明(去后台看一眼)"))
                    emit(v, "结果不明")
                    _aplog.record_event(nick, v.title, "unsure", source=_src_lbl, ok=False, path=v.path, new_bytes=_pub_b, orig_res=_pres, orig_kbps=_pkbps, reason=str(e)[:120])
                    emit(-1, f"「{nick}」{v.title}:结果不明 —— 软件过几分钟自己去企鹅号查,查到了自动记成已发")
                    bump("unsure")
                    done_one(emit, stopped)
                    return "unsure"                       # 可能已经发了:算进今天的条数(宁可少发也不多发)
                except Exception as e:
                    raw = redact(str(e)) if isinstance(e, ApiError) else f"{type(e).__name__}: {redact(str(e))}"
                    short, tip = friendly(e)
                    with slock:
                        stats["fails"].append((v.title, short.replace("没发成:", "") or "没发成"))
                    if "id" in rid:
                        self.rec.api_finish(rid["id"], "没发成", raw)
                    else:
                        self.rec.api_result(v, "没发成", raw)
                    emit(v, f"__WHY__:{raw}")
                    emit(v, short)
                    _aplog.record_event(nick, v.title, "fail", source=_src_lbl, ok=False, path=v.path, new_bytes=_pub_b, orig_res=_pres, orig_kbps=_pkbps, reason=raw[:120])
                    emit(-1, f"「{nick}」{v.title}:{tip}")         # 原话放鼠标悬停里(界面不放开发者话)
                    bump("fail")
                    done_one(emit, stopped)
                    if getattr(e, "fatal", False):        # 换不到 token:这个号后面的都别试了,标出来
                        return "fatal"
                    return "next"
                apicover.cleanup(cimg, src)
                note = f"article_id={r['article_id']} vid={r['vid']}" + ("" if r["status"] == "成功" else "(平台还在处理)") + \
                    (f";封面{r.get('cover')}" if r.get("cover") else "") + (";封面是软件自动挑的一帧" if auto_cov else "")
                if str(r.get("cover") or "").startswith(("没传上", "平台不收")):
                    emit(-1, f"「{v.title}」发了,但封面{r['cover']}")
                    with slock:
                        stats["nocov"].append(f"{nick}:{v.title}")
                bump("ok")
                if id(v) in reserves:
                    bump("fill")
                try:
                    if "id" in rid:
                        _retry(lambda: self.rec.api_finish(rid["id"], "已发", note))
                    else:
                        _retry(lambda: self.rec.api_result(v, "已发", note))
                except Exception as e:                    # 记录库写不进去(被别的程序锁住):「发布中」那笔还在,不会重发
                    if auto:
                        issues.append(f"{nick} 已发布但写入记录失败，请核对")
                    emit(v, "已发(但没记上,去后台核对)")
                    emit(-1, f"「{v.title}」发出去了,但发布记录写不进去({type(e).__name__}),先不挪文件。软件不会再发它;去后台核对一下")
                    done_one(emit, stopped)
                    return "ok"
                try:
                    old = v.path
                    v.path = apisrc.move_published(v.path, apisrc.archive_dir(self.st, "", a))
                    old_dir = os.path.dirname(old)
                    self._pub_dirs[old_dir] = a
                    if os.path.basename(old_dir.rstrip("\\/")) == vertical.VERT_DIR:
                        parent_od = os.path.dirname(old_dir.rstrip("\\/"))
                        if parent_od:
                            self._pub_dirs[parent_od] = a
                    if "id" in rid:                       # 记下新位置:之后在归档里再看到它也认得出发过
                        _retry(lambda: self.rec.mark_moved(rid["id"], v.path))
                except OSError as e:
                    emit(-1, f"「{v.title}」发了,但挪不走:{e}(发过的记着呢,不会重发)")
                except Exception:
                    pass
                emit(v, "已发" if r["status"] == "成功" else "已发(平台处理中)")
                _aplog.record_event(
                    nick, v.title, "publish", source=_src_lbl, ok=True, path=v.path,
                    new_bytes=_pub_b, orig_res=_pres, orig_kbps=_pkbps,
                    worker="本机", elapsed_sec=max(0.1, time.monotonic() - _t_pub0),
                    article_id=str(r.get("article_id") or ""),
                )
                done_one(emit, stopped)
                return "ok"

            def fatal_rest(left):
                for v in left:
                    self.rec.api_result(v, "没发成", "没发:号的密钥坏了(没轮到)")
                    emit(v, "没发:号的密钥坏了")
                bump("skip", len(left))
                with slock:
                    stats["bad_acc"].append(nick)
            def run1(ki):
                return "stop" if stopped() else one(ki[0], ki[1], turn=False)
            # 滑动窗口流水线(2026-12-07 提速优化):
            # - per_acc == 1:一条一条发(原样);
            # - per_acc > 1:单号始终保持最多 per_acc 条在跑,任意 1 条跑完立刻补位(不再干等最慢那条也不全员歇 5 秒);
            #   同号发布接口调用按 pub_pace 错峰,upsem 只锁上传视频字节阶段(最多 8 路),单号也能吃满上行带宽。
            need = left_of.get(nick)
            okc, pos = 0, 0
            try:
                if per_acc == 1:
                    while pos < len(idx_vs) and (need is None or okc < need):
                        if stopped():
                            return
                        r1 = one(pos, idx_vs[pos])
                        pos += 1
                        if r1 in ("ok", "unsure"):
                            okc += 1
                        elif r1 == "fatal":
                            fatal_rest(idx_vs[pos:])
                            return
                        elif r1 in ("stop", "quota"):
                            return
                else:
                    from concurrent.futures import FIRST_COMPLETED, wait as _wait_futs
                    pending: set = set()
                    halted = False
                    has_fatal = False
                    with ThreadPoolExecutor(per_acc) as ex:
                        while True:
                            while (not halted and not stopped()
                                   and pos < len(idx_vs)
                                   and len(pending) < per_acc
                                   and (need is None or okc + len(pending) < need)):
                                item = (pos, idx_vs[pos])
                                pos += 1
                                pending.add(ex.submit(run1, item))
                            if not pending:
                                break
                            done_futs, pending = _wait_futs(pending, return_when=FIRST_COMPLETED)
                            for f in done_futs:
                                r1 = f.result()
                                if r1 in ("ok", "unsure"):
                                    okc += 1
                                elif r1 == "fatal":
                                    has_fatal = True
                                    halted = True
                                elif r1 in ("stop", "quota"):
                                    halted = True
                    if has_fatal:
                        fatal_rest(idx_vs[pos:])
                        return
            finally:
                with slock:
                    stats["acc_ok"][nick] = okc

        def fn(emit, stopped):
            with ThreadPoolExecutor(par) as ex:
                for n, f in [(n, ex.submit(acc_job, n, idx_vs, emit, stopped)) for n, idx_vs in by_acc_vs.items()]:
                    try:
                        f.result()
                    except Exception as e:
                        if auto:
                            issues.append(f"{n} 发布或同步异常({type(e).__name__})")
                        emit(-1, f"「{n}」发的时候出了没想到的错({type(e).__name__}),这个号后面的先没发;已经发的记着呢")
            not_run = plan_n - stats["ok"] - stats["unsure"]
            spilled, short = stats["spilled"], []
            if auto:
                try:
                    actual = self.rec.sent_on(publish_day)
                    for n in by_acc:
                        cap = cap_of[n]
                        if cap is not None and actual.get(n, 0) < cap:
                            short.append(f"{n} 还差 {cap - actual.get(n, 0)} 条")
                except Exception as e:
                    issues.append(f"无法核对最终额度({type(e).__name__})")
            if not stopped() and not auto:
                for n in list(by_acc) + full:
                    need = left_of.get(n)
                    if need is None:
                        continue
                    if n in full or stats["acc_ok"].get(n, 0) >= need:
                        spilled += self._spill(n, emit)            # 发够了:多的挪到明天
                    else:
                        short.append(f"{n} 还差 {need - stats['acc_ok'].get(n, 0)} 条")
            breakdown = f"（正常 {stats['ok'] - stats['fill']} · 补位 {stats['fill']}）" if auto else ""
            summary = (f"发完了:成功 {stats['ok']}{breakdown} · 没发成 {stats['fail']} · 结果不明 {stats['unsure']}" +
                       (" · " + "；".join(issues) if issues else "") +
                       (f" · 号的密钥坏了没发 {stats['skip']}({'、'.join(stats['bad_acc'])})" if stats["skip"] else "") +
                       (f" · 停下了没发 {not_run}" if stopped() and not_run > 0 else "") +
                       (f" · 发够了,多的 {spilled} 条挪到明天的文件夹({tmr})" if spilled else "") +
                       (f" · 没发够(素材不够 / 没发成):{'、'.join(short)}" if short else "") +
                       (f" · {len(stats['nocov'])} 条封面没传上(平台自己截的)" if stats["nocov"] else ""))
            self._reload_after = bool(spilled)
            self._spilled_nicks = set(by_acc) | set(full) if spilled else set()
            self._cov_after = list(stats["nocov"])
            bad = stats["fail"] or stats["unsure"] or stats["skip"] or (auto and (issues or short))
            lst = "".join(f"\n · {t[:26]}:{why}" for t, why in stats["fails"][:6]) + \
                ("\n · …" if len(stats["fails"]) > 6 else "")
            ncl = "".join(f"\n · {t[:34]}" for t in stats["nocov"][:8]) + ("\n · …(全部在下面日志里)" if len(stats["nocov"]) > 8 else "")
            self._popup = ("发完了", summary + (f"\n\n这几条要你看一下:{lst}\n\n列表已经切到「只看有问题的」。"
                                               "结果不明的去后台看一眼,再右键标「发了 / 没发」;网络问题的网好了再点「现在发布」,"
                                               "会接着发没发的(发过的不会重发)。" if bad else "") +
                           (f"\n\n这 {len(stats['nocov'])} 条发出去了,但封面没传上(创作罐头里的企鹅号没登录?),"
                            f"用的是平台自己截的一帧,要换去企鹅号后台改:{ncl}" if stats["nocov"] else ""),
                           bool(bad or stats["nocov"]))
            self._show_bad_after = bool(bad)
            return summary
        self._popup = None
        self._pub_begin(plan_n)
        started = self._start(fn, f"开始发布:{len(rows)} 条," + ("一条一条发" if par == 1 else f"{min(par, len(by_acc))} 个号一起发") +
                              (f",同一个号一次传 {per_acc} 条" if per_acc > 1 else "") + f",间隔 {gap:g} 秒",
                              kind="pub", accounts=set(by_acc))
        if not started:
            self._pub_end("未能启动发布")
        elif auto:
            return "started"

    # ---------------- 定时发布(到点自己点「发布」,发到完为止) ----------------
    def _sched_changed(self):
        its = self.sched.items() if hasattr(self, "sched") else []
        t = self.sched.label() if hasattr(self, "sched") else ""
        note = (self.st.get("sched_notice") or {}).get("api") or {}
        if note.get("msg") and not note.get("persistent") and str(note.get("at", ""))[:10] != bj_str()[:10]:
            self._clear_notice()  # 老版本的非持久提醒
            note = {}
        bad = "⚠ 定时有异常或没发成，点此查看" if note.get("msg") else ""
        step = "等待检查" if self._auto == "等检查" else "正在发布"
        active = f"⏰ {self._sched_date} {step}" if self._auto else ""
        self.lab_sched.setText(" · ".join(filter(None, (bad, active, t))))
        from gui.schedule import short_at
        lines = [f"• {short_at(p['at'])} → 发 {p['date']}" + ("（按账号补足）" if p.get("force_leftover") else "") for p in its]
        self.lab_sched.setToolTip("\n".join(filter(None, [note.get("msg"), *lines])))
        self.b_sched.setText("停下定时发布" if self._auto else (f"管理定时({len(its)}天)…" if its else "到点自动发…"))

    def _sched_note(self, msg: str):
        """保留假期中每次定时异常，直至用户查看确认。"""
        self.say(msg)
        s = dict(self.st.get("sched_notice") or {})
        old = (s.get("api") or {}).get("msg", "")
        at = bj_str()[:16]
        message = (old + "\n" if old else "") + f"[{at}] " + msg.lstrip("⚠⏰ ")
        s["api"] = {"at": at, "msg": message, "popped": False, "persistent": True}
        self.st["sched_notice"] = s
        self.st.save()
        self._sched_changed()

    def _pop_notice(self):
        s = dict(self.st.get("sched_notice") or {})
        note = dict(s.get("api") or {})
        if not self._notice0 or not note.get("msg") or note.get("popped") or self._auto or self.sched.pending():
            return
        note["popped"] = True
        s["api"] = note
        self.st["sched_notice"] = s
        self.st.save()
        QMessageBox.warning(self, "上次定时没发成", f"16 个号上次的定时({note.get('at', '')})没发成 / 没开始:\n\n{note['msg']}\n\n"
                                                 "去列表里看看还有哪些没发,要发就点「现在发布」或重新定时。")

    def _clear_notice(self):
        s = dict(self.st.get("sched_notice") or {})
        if s.pop("api", None):
            self.st["sched_notice"] = s
            self.st.save()

    def _ack_notice(self, _e=None):
        """点那行红字:说一遍为什么,点「知道了」就不再挂着。"""
        note = (self.st.get("sched_notice") or {}).get("api") or {}
        if not note.get("msg"):
            return
        QMessageBox.information(self, "定时发布记录", note["msg"])
        if (self.st.get("sched_notice") or {}).get("api") == note:
            self._clear_notice()
        self._sched_changed()

    def schedule_clicked(self):
        if self._auto:
            token = self._sched_token
            if (ask(self, "定时发布", "定时发布正在自己发。停下来吗?(手上这条做完就停,已经发的记着)", "停下", "接着发")
                    and token == self._sched_token):
                self._sched_user_stopped = True
                if self._auto == "发":
                    self.stop()
                else:
                    self._sched_end("定时发布停下了(还没开始发)")
            return
        from gui.schedule import ask_schedule
        dates = [self.c_date.itemData(i) for i in range(self.c_date.count()) if self.c_date.itemData(i)]
        if not dates and not self.sched.items():
            QMessageBox.information(self, "定时发布", "还没有能选的日期。")
            return
        ask_schedule(self, "定时发布 · 16 个号", dates, self.day(),
                         "按账号优先发正常视频。补位仍会跳过重复、未检查、疑似放错账号及需人工确认的视频。",
                         head="接口发是软件到点自己一条条发：到点前、发完前电脑不能关，软件保持开着（屏幕可熄，软件自动防休眠）。",
                         time_label="几点开始发(北京时间):", overview=self._sched_overview,
                         scheduler=self.sched, default_force=True)
        self._sched_changed()

    def _sched_overview(self, date: str, publish_day: str = "") -> str:
        """按实际发布日估算。素材不足的账号在排期时就列出来。"""
        per: dict[str, int] = {}
        for v in apisrc.videos(self.roots(), date, self.known(), self.picked(date)):
            if not self.rec.blocked(v.path):
                per[v.account] = per.get(v.account, 0) + 1
        day = publish_day or plan.today()
        sent = self.rec.sent_on(day)
        shortage = []
        for n in apiacc.nicks():
            need = plan.left_today(self.rec, self.st, n, day=day, sent=sent)
            if need and need > per.get(n, 0):
                shortage.append(f"{n} 缺 {need - per.get(n, 0)} 条")
        warning = ("⚠ 检查前就不足：" + "、".join(shortage) + "\n") if shortage else ""
        return (warning + f"未发素材 {sum(per.values())} 条（检查前估算）:" +
                "、".join(f"{n} {k} 条" for n, k in sorted(per.items(), key=lambda x: -x[1])))

    def _sched_fire(self, date: str):
        if self.busy() and not getattr(self, "_quiet", False):
            self._sched_note("⚠ 到点了,但这页还在发布 / 处理别的,定时发布没开始")
            return
        from gui.schedule import keep_awake
        fired_item = getattr(self.sched, "last_fired", None) or {}
        self._sched_force_leftover = bool(fired_item.get("force_leftover", False))
        self._sched_token = uuid.uuid4().hex
        self._sched_date = date
        self._sched_day = plan.today()
        self._sched_user_stopped = False
        self._auto = "等检查"
        keep_awake("定时-api-发", True)
        self._sched_changed()
        self.k_bad.setChecked(False)
        self.e_find.clear()
        self.tree.clearSelection()
        try:
            if self.c_date.findData(date) < 0:
                self.reload_dates()
            if self.c_date.findData(date) < 0:
                self._sched_end(f"⚠ 到点了,但没有「{date}」这天的素材,定时发布没开始", problem=True)
                return
            if self.day() == date:
                self.reload_dates()
            else:
                self.set_day(date)
            self._sched_wait = 0
            self._auto_poll()
        except Exception as e:
            self._sched_end(f"⚠ {date} 定时准备失败: {type(e).__name__}", problem=True)

    def _auto_poll(self, token=None):
        """只等待本次检查。补位在同一发布任务内完成，无第二个延时发布回调。"""
        if self._auto != "等检查" or (token is not None and token != self._sched_token):
            return
        if self.day() != self._sched_date or plan.today() != self._sched_day:
            self._sched_end("⚠ 素材日期已切换或已跨天，定时发布未开始", problem=True)
            return
        if self.busy():
            self._sched_wait += 1
            if self._sched_wait > 360:
                self._sched_end("⚠ 等检查超时，定时发布没开始", problem=True)
                return
            QTimer.singleShot(5000, lambda t=self._sched_token: self._auto_poll(t))
            return
        self.k_bad.setChecked(False)
        self.e_find.clear()
        self.tree.clearSelection()
        self._auto_box = None
        try:
            result = self.run_publish(auto=True, force_all=self._sched_force_leftover)
        except Exception as e:
            self._sched_end(f"⚠ {self._sched_date} 定时启动异常: {type(e).__name__}", problem=True)
            return
        if result == "started":
            self._auto = "发"
            self._sched_changed()
        elif result == "full":
            self._sched_end("⏰ 今天已发满，无需补发")
        else:
            why = self._auto_box.last if self._auto_box else ""
            self._sched_end(f"⚠ {self._sched_date} 定时未启动: " + (why or "没有能发的或任务已占用"), problem=True)

    def _sched_end(self, msg: str, problem: bool = False):
        from gui.schedule import keep_awake
        self._auto = ""
        self._sched_token = None
        keep_awake("定时-api-发", False)
        if problem and msg:
            self._sched_note(msg)                         # 红字常驻 + 下次打开弹一次(里面会写日志)
        elif msg:
            self.say(msg)
        self._sched_changed()

    def _open_file(self, p: str):
        try:
            os.startfile(p)
        except OSError as e:
            QMessageBox.warning(self, "看封面", f"打不开:{e.strerror or e}")

    def auto_cover_dialog(self, i: int):
        """没放封面的这条:看软件挑的那帧,不满意点「换一帧」(用户 2026-10-26:全自动挑,能看能换)。"""
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QVBoxLayout
        from qe import autocover
        v = self.videos[i]
        dlg = QDialog(self)
        dlg.setWindowTitle(f"封面 · {v.title[:30]}")
        lay = QVBoxLayout(dlg)
        tip = QLabel("这条没放封面:发的时候软件会把下面这张传上去(从视频里挑的不黑、不糊的一帧)。")
        tip.setWordWrap(True)
        lay.addWidget(tip)
        pic = QLabel("正在挑…")
        pic.setMinimumSize(270, 360)
        pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(pic, 1)
        row = QHBoxLayout()
        b_next = QPushButton("换一帧")
        b_ok = QPushButton("就用这张")
        b_ok.setObjectName("primary")
        row.addStretch(1)
        row.addWidget(b_next)
        row.addWidget(b_ok)
        lay.addLayout(row)

        def show(p: str):
            if not p:
                pic.setText("挑不出来(视频里都是黑屏 / 读不出来),发的时候让平台自己截")
                b_next.setEnabled(False)
                return
            pm = QPixmap(p)
            pic.setPixmap(pm.scaled(360, 480, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

        def nxt():
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                show(autocover.next_frame(v.path))
            finally:
                QApplication.restoreOverrideCursor()
        b_next.clicked.connect(nxt)
        b_ok.clicked.connect(dlg.accept)
        dlg.show()
        QApplication.processEvents()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            show(autocover.pick(v.path))
        finally:
            QApplication.restoreOverrideCursor()
        dlg.exec()

    def relogin_key(self, parent=None):
        """登录取钥匙:开一个这个号专用的浏览器,人扫码登录企鹅号,软件读出这个号的接口钥匙换上(不用再开旧软件)。"""
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from qe import omlogin
        parent = parent or self
        if self.busy():
            QMessageBox.information(parent, "登录取钥匙", "后台还在发布 / 处理,做完再弄。")
            return
        names = apiacc.nicks()
        # 教育号(用户 2026-10-26):取了钥匙只用来「去企鹅号核对」,单独存,发布那边看不到;视频照旧在创作罐头里发
        from qe import plan as P
        edu = [n for g in P.plan(self.st) if g.get("cat") in P.CZGT_CATS for n in (g.get("accounts") or {}) if n not in names]
        labels = names + [n + EDU_TAG for n in edu]
        if not labels:
            QMessageBox.information(parent, "登录取钥匙", "还没有号。先「从旧软件搬账号…」。")
            return
        pick, ok = QInputDialog.getItem(parent, "登录取钥匙", "哪个号的钥匙要取?\n"
                                        "16 个号:一般是发布报「号的密钥不对」的那个。\n"
                                        "教育号:取了钥匙,「去企鹅号核对」就能连教育号一起查(只查不发,视频照旧在罐头里发)。",
                                        labels, 0, False)
        if not ok:
            return
        query = pick.endswith(EDU_TAG)
        nick = pick[:-len(EDU_TAG)] if query else pick
        acc = (apiacc.qfind(nick) if query else apiacc.find(nick)) or {}
        fresh = False
        while True:
            try:
                proc, port = omlogin.launch(nick, fresh=True) if fresh else omlogin.launch(nick)
            except Exception as e:
                QMessageBox.warning(parent, "登录取钥匙", f"浏览器打不开:{e}")
                return
            res = {}

            class T(QThread):
                def run(self_):
                    res["r"] = omlogin.wait_keys(port, stopped=lambda: res.get("stop", False),
                                                 nick=nick, allow_guantou=not fresh)
            t = T(self)
            base_text = (f"在刚打开的浏览器里登录「{nick}」的企鹅号(扫码,遇到拖动验证也在那里过)。\n登录好了软件会自己读钥匙,不用点别的。\n"
                         + ("(已清掉这个号的旧登录状态,请直接扫码登录新号)" if fresh else
                            "(这个浏览器只给这个号用,登录一次以后再取就不用扫码了;创作罐头里如果已经登录了这个号,也会自动读到)"))
            omlogin.LAST["detail"] = "正在等浏览器打开…"
            dlg = QProgressDialog(base_text, "取消", 0, 0, parent)
            dlg.setWindowTitle("登录取钥匙")
            dlg.setMinimumDuration(0)
            dlg.setValue(0)
            dlg.setMinimumWidth(520)
            dlg.canceled.connect(lambda: res.__setitem__("stop", True))
            dlg.show()
            t.start()
            shown = ""
            while not t.wait(200):
                QApplication.processEvents()
                cur = omlogin.LAST.get("detail", "")
                if cur != shown:                           # 现在卡在哪写在窗口上,不再只是一条空转的进度条
                    shown = cur
                    dlg.setLabelText(base_text + (f"\n\n现在:{cur}" if cur else ""))
            dlg.close()
            omlogin.close_browser(proc)                    # 关掉这个专用浏览器(连子进程一起关,清旧登录时不会占锁)
            status, keys, shp = res.get("r", ("停下了", [], ""))
            if status in ("停下了", "超时"):
                self.say(f"登录取钥匙「{nick}」:{status},钥匙没动")
                return
            if status != "读到了":
                self.say(f"登录取钥匙「{nick}」:登录了,但没读到钥匙。回话样子:{shp[:300]}")
                QMessageBox.warning(parent, "登录取钥匙", "登录好了,但没读到这个号的接口钥匙(可能企鹅号后台还没开「接口发布」权限)。\n"
                                                       "现在的钥匙没动。把日志里那句发给做软件的人看看。")
                return
            k = omlogin.match(keys, nick, str(acc.get("source_id") or ""), str(acc.get("client_id") or ""))
            if k is None:                               # 审查 2026-10-26:没名字的几行一模一样,按文字找永远是第一个 → 加序号、按位置取
                labels = [f"{j + 1}. {x.get('name') or '没名字'}(号 ID {x.get('media_id') or '?'},钥匙尾号 {str(x.get('client_id') or '')[-4:]})"
                          for j, x in enumerate(keys)]
                pick, ok = QInputDialog.getItem(parent, "登录取钥匙", f"这个账号下有 {len(keys)} 个号,哪个是「{nick}」?", labels, 0, False)
                if not ok:
                    return
                k = keys[labels.index(pick)]
            # 硬拦(审查 2026-10-26):扫错了号 / 16 个号和教育号的钥匙串了 → 不换,钥匙不动。
            # 不拦的话:选 PUBG 扫成教育号,点「换上」以后 PUBG 的视频全用接口发进教育号;反过来核对全错
            edu_names = {n for g in P.plan(self.st) if g.get("cat") in P.CZGT_CATS for n in (g.get("accounts") or {})}
            edu_names |= {a["nick"] for a in apiacc.qload()}
            other = str(k.get("name") or "").strip()
            why = ""
            if not omlogin.name_ok(k, nick):
                why = f"扫码登录的是「{other}」,不是「{nick}」。"
            elif query and any(a.get("client_id") == k["client_id"] for a in apiacc.load()):
                why = "读到的是 16 个号里某个号的钥匙,不是教育号的。"
            elif not query and (any(a.get("client_id") == k["client_id"] for a in apiacc.qload()) or (other and other in edu_names)):
                why = "读到的是教育号的钥匙(教育号只在罐头里发,绝不能用接口发)。"
            if why:
                omlogin.clear_profile(nick)
                self.say(f"登录取钥匙「{nick}」:{why}钥匙没动")
                QMessageBox.warning(parent, "登录取钥匙", why + "\n\n钥匙没动。\n\n"
                                    f"在刚才打开的那个浏览器里退出登录,用「{nick}」的号重新扫码,再点一次「登录取钥匙…」。")
                return
            try:
                same = k["client_id"] == acc.get("client_id") and k["secret"] == apiacc.unseal(acc.get("secret") or "")
            except Exception:
                same = False
            if query:                                   # 教育号:只查不发,直接存(不进发布名单)
                if not same:
                    apiacc.set_qkey(nick, k["client_id"], k["secret"])
                self.say(f"登录取钥匙「{nick}」(教育号,只查不发):" + ("和原来的一样" if same else "存好了"))
                QMessageBox.information(parent, "登录取钥匙", f"「{nick}」的钥匙存好了(只查不发)。\n\n"
                                        "以后「去企鹅号核对」会连它一起查。视频照旧在创作罐头里发,软件不会用接口发它。")
                return
            if same:
                if ask(parent, "登录取钥匙",
                       f"「{nick}」的钥匙读到了,和现在用的一样。\n\n"
                       "(多半是专用浏览器里还登着原来的旧号。如果是换了新号、要重新扫码换钥匙,点下面「清空旧登录,重新扫码」)",
                       "清空旧登录,重新扫码", "不用换了"):
                    fresh = True
                    continue
                self.say(f"登录取钥匙「{nick}」:读到了,和现在的一样")
                return
            if not ask(parent, "登录取钥匙", f"读到「{k.get('name') or nick}」的新钥匙了,和现在用的不一样。\n\n换上吗?(换了以后这个号就用新钥匙发)",
                       "换上", "先不换"):
                return
            apiacc.set_key(nick, k["client_id"], k["secret"])
            self.say(f"登录取钥匙「{nick}」:换上新钥匙了")
            QMessageBox.information(parent, "登录取钥匙", f"「{nick}」换上新钥匙了。之前「密钥不对」没发成的,再点「现在发布」就行。")
            return

    def migrate(self):
        db = apiacc.OLD_DB if os.path.isfile(apiacc.OLD_DB) else ""
        if not db:
            db, _ = QFileDialog.getOpenFileName(self, "旧软件的数据库 qepm.db", "", "qepm.db (*.db)")
            if not db:
                return
        try:
            from qe import plan as P
            edu = {x for g in P.plan(self.st) if g.get("cat") in P.CZGT_CATS for x in (g.get("accounts") or {})}
            n = apiacc.migrate(db, skip=edu)                # 教育号只在罐头里发,不搬进接口发布名单
        except Exception as e:
            QMessageBox.warning(self, "搬账号", f"没搬成:{e}")
            return
        names = [f"{a['nick']}({apiacc.CATEGORIES.get(a['category'], a['category'])})" for a in apiacc.load()]
        self.say(f"搬了 {n} 个号:" + "、".join(names))
        self.reload_dates()

    def _on_lan_changed(self, kinds):
        """局域网主机或另一台电脑刚发了 / 改了记录或设置:本页空闲时把数字和已发标记刷一下。"""
        items = [kinds] if isinstance(kinds, str) else list(kinds or [])
        kinds = [k for k in items if k != "workers"]
        if not kinds:
            self._refresh_worker_badge()
            return
        if self.busy():
            return
        if "settings" in kinds or "apiacc" in kinds:
            self.load()
            return
        known = {"rec", "adjust", "wm", "ads", "crop", "outro", "sharp", "audio", "gamecheck", "titledate", "titleclean", "longcheck"}
        if not any(k in known for k in kinds):
            return
        from qe import plan
        from qe.lansync import LanError
        try:
            self.today_sent = self.rec.mirror_sent_on(plan.today()) if hasattr(self.rec, "mirror_sent_on") else self.rec.sent_on(plan.today())
            self.day_sent = self.today_sent if self._is_today() else (
                self.rec.mirror_sent_on(self._qday()) if hasattr(self.rec, "mirror_sent_on") else self.rec.sent_on(self._qday()))
        except LanError:
            return
        changed_rows = []
        for i, v in enumerate(self.videos):
            s = self.rec.status_of(v.path)
            if self.state.get(i, "") != (s or ""):
                if s:
                    self.state[i] = s
                else:
                    self.state.pop(i, None)
                changed_rows.append(i)
            elif any(k in kinds for k in ("wm", "ads", "crop", "outro", "sharp", "audio")):
                v.sharp = sharp.STORE.get(v.path)
                v.audio = audiocheck.STORE.get(v.path)
                self._attach_wm(v)
                changed_rows.append(i)
        if "gamecheck" in kinds or "titledate" in kinds or "titleclean" in kinds or "longcheck" in kinds:
            self._refresh_blocked()
            changed_rows = list(range(len(self.videos)))
        for i in changed_rows:
            if i in self.items:
                self._fill(i, group=False)
        if "rec" in kinds:
            self._load_sent_keys()
            self._refresh_dups()
        self._update_sum()
