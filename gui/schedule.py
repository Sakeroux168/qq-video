"""定时发布(用户 2026-10-17:「明天周末不上班,电脑不关机,到点自动发」)。

教育号、16 个号两页各一个「定时发布…」:选 哪天的素材 + 什么时候开始(北京时间),到点自己发到完为止。
定好的存在设置里(schedules.edu / schedules.api),软件重开还在;到点时软件没开着 → 不补发,打开时说一声、清掉。
定着 / 正在自动发的时候叫电脑别睡(SetThreadExecutionState,只在软件开着时管用,不改系统设置)。
"""
import ctypes
import datetime as dt

from PySide6.QtCore import QObject, Qt, QTime, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
                               QHBoxLayout, QLabel, QPushButton, QTimeEdit, QVBoxLayout)

from qe.config import bj_now

_AWAKE: set[str] = set()
_ES_CONTINUOUS, _ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


def keep_awake(reason: str, on: bool) -> None:
    """reason 在就不让电脑睡(屏幕可以黑);都没了恢复。只能在主线程调(这个设置跟着线程走)。"""
    (_AWAKE.add if on else _AWAKE.discard)(reason)
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if _AWAKE else 0))
    except Exception:                                  # 不是 Windows(测试机)
        pass


def awake_reasons() -> set[str]:
    return set(_AWAKE)


def now_str() -> str:
    return bj_now().strftime("%Y-%m-%d %H:%M")


def left_text(at: str) -> str:
    """离 at 还有多久:「13 小时 5 分」/「5 分钟」/「马上」。"""
    try:
        t = dt.datetime.strptime(at, "%Y-%m-%d %H:%M")
    except ValueError:
        return ""
    mins = int((t - dt.datetime.strptime(now_str(), "%Y-%m-%d %H:%M")).total_seconds() // 60)
    if mins <= 0:
        return "马上"
    h, m = divmod(mins, 60)
    return (f"{h} 小时 {m} 分" if m else f"{h} 小时") if h else f"{m} 分钟"


def short_at(at: str) -> str:
    """「2026-10-18 09:00」→「明天 09:00」/「10-18 09:00」。"""
    today = bj_now().date()
    try:
        d = dt.datetime.strptime(at, "%Y-%m-%d %H:%M")
    except ValueError:
        return at
    word = {0: "今天", 1: "明天", 2: "后天"}.get((d.date() - today).days)
    return f"{word or d.strftime('%m-%d')} {d.strftime('%H:%M')}"


class Scheduler(QObject):
    """一页一个。fire(date) = 到点了,开始发 date 那天的。changed() = 定了 / 取消了 / 到点了(界面刷新提示)。"""

    def __init__(self, st, key: str, say, fire, changed=lambda: None, parent=None, problem=None, ready=None):
        super().__init__(parent)
        self.st, self.key, self.say, self.fire, self.changed = st, key, say, fire, changed
        self.problem = problem or say                  # 没发成 / 没开始:要人一定看到的(16 个号页:红字常驻 + 下次打开弹框)
        self.ready = ready
        self.last_fired: dict | None = None
        self.timer = QTimer(self)
        self.timer.setInterval(15000)
        self.timer.timeout.connect(self.tick)
        its = self.items()
        if its:
            now = now_str()
            missed = [x for x in its if x["at"] <= now]
            keep = [x for x in its if x["at"] > now]
            if missed:
                self._save_items(keep)
                for p in missed:
                    self.problem(f"⚠ 定时发布({p['date']},{p['at']})到点的时候软件没开着,没发;定时已经取消,要发就重新定")
            if keep:
                self._arm()

    @staticmethod
    def _norm_item(x) -> dict | None:
        if isinstance(x, dict) and x.get("at") and x.get("date"):
            it = {"at": str(x["at"]), "date": str(x["date"])}
            if x.get("force_leftover"):
                it["force_leftover"] = True
            return it
        return None

    def items(self) -> list[dict]:
        raw = (self.st.get("schedules") or {}).get(self.key)
        out: list[dict] = []
        if isinstance(raw, list):
            for x in raw:
                it = self._norm_item(x)
                if it:
                    out.append(it)
        else:
            it = self._norm_item(raw)
            if it:
                out.append(it)
        out.sort(key=lambda x: x["at"])
        return out

    def _save_items(self, its: list[dict]):
        its = sorted([x for x in (self._norm_item(i) for i in its) if x], key=lambda x: x["at"])
        s = dict(self.st.get("schedules") or {})
        if not its:
            s.pop(self.key, None)
        elif len(its) == 1:
            s[self.key] = its[0]                        # 兼容旧单条字典格式
        else:
            s[self.key] = its
        self.st["schedules"] = s
        self.st.save()

    def pending(self) -> dict | None:
        its = self.items()
        return dict(its[0]) if its else None

    def _drop(self):
        self._save_items([])

    def _arm(self):
        self.timer.start()
        keep_awake(f"定时-{self.key}", True)

    def set(self, at: str, date: str, force_leftover: bool = False):
        it = {"at": at, "date": date}
        if force_leftover:
            it["force_leftover"] = True
        self._save_items([it])
        self._arm()
        extra = "（按账号补足额度）" if force_leftover else ""
        self.say(f"⏰ 定好了:{short_at(at)}(北京时间)开始发 {date} 的{extra},发到完为止。电脑别关机,软件和创作罐头开着(罐头最小化没关系)")
        self.changed()

    def add(self, at: str, date: str, force_leftover: bool = False):
        """加入多天定时队列（同一素材日期自动更新，按时间先后依次执行）。"""
        its = [x for x in self.items() if x["date"] != date]
        it = {"at": at, "date": date}
        if force_leftover:
            it["force_leftover"] = True
        its.append(it)
        self._save_items(its)
        self._arm()
        extra = "（按账号补足额度）" if force_leftover else ""
        self.say(f"⏰ 已加入定时队列({len(its)} 天):{short_at(at)}(北京时间)发 {date} 的{extra}。电脑别关机,软件保持开着")
        self.changed()

    def remove_item(self, item: dict):
        # 窗口打开期间可能正好到点，不能沿用打开时的行号。
        items = self.items()
        if item in items:
            self.remove(items.index(item))

    def remove(self, idx: int):
        its = self.items()
        if 0 <= idx < len(its):
            gone = its.pop(idx)
            self._save_items(its)
            if not its:
                self.timer.stop()
                keep_awake(f"定时-{self.key}", False)
            self.say(f"已删掉定时:{short_at(gone['at'])} 发 {gone['date']}")
            self.changed()

    def cancel(self, quiet: bool = False):
        if not self.items():
            return
        self._drop()
        self.timer.stop()
        keep_awake(f"定时-{self.key}", False)
        if not quiet:
            self.say("定时取消了")
        self.changed()

    def tick(self):
        its = self.items()
        if not its:
            self.timer.stop()
            keep_awake(f"定时-{self.key}", False)
            return
        p = its[0]
        if p["at"] > now_str():
            self.changed()                              # 刷新「还有多久」
            return
        if self.ready is not None:
            if p["at"][:10] != now_str()[:10]:
                self.remove_item(p)
                self.problem(f"⚠ {p['date']} 的定时已跨天({p['at']})，未执行，请重新安排")
                return
            if not self.ready():
                self.changed()
                return
        rest = its[1:]
        self._save_items(rest)
        if not rest:
            self.timer.stop()
            keep_awake(f"定时-{self.key}", False)
        self.last_fired = dict(p)
        extra = "（按账号补足额度）" if p.get("force_leftover") else ""
        self.say(f"⏰ 到点了({p['at']}),开始发 {p['date']} 的{extra}" + (f"（队列里还有 {len(rest)} 天待发）" if rest else ""))
        self.changed()
        self.fire(p["date"])

    def label(self) -> str:
        its = self.items()
        if not its:
            return ""
        p = its[0]
        if len(its) == 1:
            ex = " · 按账号补足额度" if p.get("force_leftover") else ""
            return f"⏰ {short_at(p['at'])} 开始发 {p['date']} 的(还有 {left_text(p['at'])}{ex})"
        return f"⏰ 已排 {len(its)} 天 · 下一班 {short_at(p['at'])} 发 {p['date']}(还有 {left_text(p['at'])})"


def ask_schedule(parent, title: str, dates: list[str], cur: str, note: str = "", tip: str = "",
                 head: str = "", time_label: str = "几点发出去(北京时间):", overview=None,
                 scheduler: Scheduler | None = None, default_force: bool = False) -> tuple[str, str] | None:
    """弹框选:哪天的素材、哪天几点发(北京时间)。
    - scheduler=None（教育号等单次定时）:返回 (「YYYY-MM-DD HH:MM」, 素材日期);不定了返回 None。
    - scheduler!=None（16+ 个号多天定时队列）:支持一次连续排多天（如 1.1 + 1.2）并勾选「正常发完后按账号补足额度」，
      改动实时写入 scheduler，关闭时返回 None。"""
    from PySide6.QtWidgets import QApplication, QMessageBox
    if scheduler is not None:
        _ask_schedule_queue(parent, title, dates, cur, scheduler, note=note, tip=tip,
                            head=head, time_label=time_label, overview=overview, default_force=default_force)
        return None
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(460)
    f = QFormLayout(dlg)
    if head:
        h = QLabel(head)
        h.setWordWrap(True)
        h.setObjectName("warnText")
        f.addRow(h)
    lab_sum = QLabel("")
    lab_sum.setWordWrap(True)
    lab_sum.setObjectName("hint")
    f.addRow(lab_sum)
    c_date = QComboBox()
    c_date.addItems(dates)
    if cur in dates:
        c_date.setCurrentText(cur)
    f.addRow("发哪天的素材:", c_date)
    c_day = QComboBox()
    today = bj_now().date()
    for k, word in ((0, "今天"), (1, "明天"), (2, "后天"), (3, "大后天")):
        d = today + dt.timedelta(days=k)
        c_day.addItem(f"{word}({d.month}月{d.day}日)", d.isoformat())
    c_day.setCurrentIndex(1)
    f.addRow("哪天发:", c_day)
    e_time = QTimeEdit(QTime(9, 0))
    e_time.setDisplayFormat("HH:mm")
    f.addRow(time_label, e_time)
    cache: dict[str, str] = {}

    def show_sum(*_a):
        """总览:换了素材日期 / 时间就跟着变(数视频要翻文件夹,一个日期只数一次)。"""
        date = c_date.currentText()
        at = f"{c_day.currentData()} {e_time.time().toString('HH:mm')}"
        if overview and date and date not in cache:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                cache[date] = overview(date) or ""
            except Exception as e:                     # 网络盘断了之类:总览不写,照样能定
                cache[date] = f"(数不出来:{type(e).__name__})"
            finally:
                QApplication.restoreOverrideCursor()
        what = cache.get(date, "")
        lab_sum.setText(f"{date or '?'} 的素材 → {short_at(at)}(北京时间)发出去" + (f"\n{what}" if what else ""))
    c_date.currentIndexChanged.connect(show_sum)
    c_day.currentIndexChanged.connect(show_sum)
    e_time.timeChanged.connect(show_sum)
    show_sum()
    tip_w = QLabel((tip or "到点后软件自己发,发到完为止。\n电脑别关机、别睡眠(软件会叫它别睡);软件和创作罐头都要开着,罐头最小化没关系。") +
                   (f"\n\n{note}" if note else ""))
    tip_w.setWordWrap(True)
    tip_w.setObjectName("muted")
    f.addRow(tip_w)
    bb = QDialogButtonBox()
    bb.addButton("定好了", QDialogButtonBox.ButtonRole.AcceptRole)
    bb.addButton("不定了", QDialogButtonBox.ButtonRole.RejectRole)
    bb.accepted.connect(dlg.accept)
    bb.rejected.connect(dlg.reject)
    f.addRow(bb)
    while dlg.exec() == QDialog.DialogCode.Accepted:
        at = f"{c_day.currentData()} {e_time.time().toString('HH:mm')}"
        if not c_date.currentText():
            continue
        if at <= now_str():
            QMessageBox.information(parent, title, f"{short_at(at)} 已经过了,选个以后的时间。")
            continue
        return at, c_date.currentText()
    return None


def _ask_schedule_queue(parent, title: str, dates: list[str], cur: str, scheduler: Scheduler, *,
                        note: str = "", tip: str = "", head: str = "",
                        time_label: str = "几点开始发(北京时间):", overview=None, default_force: bool = True):
    """多天定时队列管理弹窗（支持连续排 1.1、1.2、1.3 等多天，每条可单独删除，支持「发完按账号补足额度」）。"""
    from PySide6.QtWidgets import QApplication, QMessageBox
    from qe.folders import day_of
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(520)
    root = QVBoxLayout(dlg)
    root.setSpacing(10)

    if head:
        h = QLabel(head)
        h.setWordWrap(True)
        h.setObjectName("warnText")
        root.addWidget(h)

    # 1. 已排好的定时列表
    sec_q = QLabel("已排好的定时计划（到点按顺序自动发）：")
    sec_q.setStyleSheet("font-weight:700;")
    root.addWidget(sec_q)

    list_box = QFrame()
    list_box.setObjectName("card")
    list_lay = QVBoxLayout(list_box)
    list_lay.setContentsMargins(10, 8, 10, 8)
    list_lay.setSpacing(6)
    root.addWidget(list_box)

    # 2. 添加新的一天
    sec_add = QLabel("添加定时（可连加多天，如明天 1.1 + 后天 1.2）：")
    sec_add.setStyleSheet("font-weight:700; margin-top:4px;")
    root.addWidget(sec_add)

    form_box = QFrame()
    form_box.setObjectName("card")
    f = QFormLayout(form_box)
    f.setContentsMargins(12, 10, 12, 10)
    f.setSpacing(8)
    root.addWidget(form_box)

    c_date = QComboBox()
    c_date.addItems(dates)
    f.addRow("发哪天的素材:", c_date)

    c_day = QComboBox()
    today = bj_now().date()
    day_md_map: dict[str, int] = {}
    for k, word in ((0, "今天"), (1, "明天"), (2, "后天"), (3, "大后天")):
        d = today + dt.timedelta(days=k)
        c_day.addItem(f"{word}({d.month}月{d.day}日)", d.isoformat())
        day_md_map[f"{d.month}.{d.day}"] = k
    c_day.setCurrentIndex(1)
    f.addRow("哪天发:", c_day)

    e_time = QTimeEdit(QTime(9, 0))
    e_time.setDisplayFormat("HH:mm")
    f.addRow(time_label, e_time)

    ck_force = QCheckBox("按账号补足每日额度（正常视频优先，允许横屏、比例、标题格式、日期和话题问题）")
    ck_force.setChecked(bool(default_force))
    f.addRow(ck_force)

    lab_sum = QLabel("")
    lab_sum.setWordWrap(True)
    lab_sum.setObjectName("hint")
    f.addRow(lab_sum)

    add_row = QHBoxLayout()
    add_row.addStretch(1)
    b_add = QPushButton("+ 加入定时计划")
    b_add.setObjectName("primary")
    b_add.setMinimumHeight(34)
    add_row.addWidget(b_add)
    f.addRow(add_row)

    cache: dict[tuple[str, str], str] = {}

    def sync_day_from_date(*_a):
        md = day_of(c_date.currentText())
        if md in day_md_map:
            c_day.setCurrentIndex(day_md_map[md])

    def show_sum(*_a):
        date = c_date.currentText()
        at = f"{c_day.currentData()} {e_time.time().toString('HH:mm')}"
        key = (date, c_day.currentData())
        if overview and date and key not in cache:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            try:
                cache[key] = overview(*key) or ""
            except Exception as e:
                cache[key] = f"(数不出来:{type(e).__name__})"
            finally:
                QApplication.restoreOverrideCursor()
        what = cache.get(key, "")
        lab_sum.setText(f"{date or '?'} 的素材 → {short_at(at)}(北京时间)开始发" + (f"\n{what}" if what else ""))

    def pick_next_unscheduled():
        taken = {x["date"] for x in scheduler.items()}
        # 优先挑明天 -> 后天 -> 大后天 中还没排过的
        for off in (1, 2, 3, 0):
            d = today + dt.timedelta(days=off)
            md = f"{d.month}.{d.day}"
            for cand in dates:
                if day_of(cand) == md and cand not in taken:
                    c_date.setCurrentText(cand)
                    sync_day_from_date()
                    show_sum()
                    return
        if cur in dates and cur not in taken:
            c_date.setCurrentText(cur)
        sync_day_from_date()
        show_sum()

    def refresh_list():
        while list_lay.count():
            it = list_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
            elif it.layout() is not None:
                sub = it.layout()
                while sub.count():
                    sw = sub.takeAt(0).widget()
                    if sw is not None:
                        sw.deleteLater()
        its = scheduler.items()
        b_clear.setEnabled(bool(its))
        if not its:
            empty = QLabel("目前还没有排定时计划。下面选好日期和时间，点「+ 加入定时计划」即可连排多天。")
            empty.setWordWrap(True)
            empty.setObjectName("muted")
            list_lay.addWidget(empty)
            return
        for p in its:
            row = QHBoxLayout()
            row.setSpacing(8)
            ex = " · 按账号补足额度" if p.get("force_leftover") else ""
            lb = QLabel(f"⏰  {short_at(p['at'])}  →  发 {p['date']} 素材  （还有 {left_text(p['at'])}{ex}）")
            lb.setWordWrap(True)
            row.addWidget(lb, 1)
            b_del = QPushButton("删掉")
            b_del.setObjectName("ghost")
            b_del.setFixedHeight(26)
            b_del.clicked.connect(lambda _=False, item=p: (scheduler.remove_item(item), refresh_list(), pick_next_unscheduled()))
            row.addWidget(b_del)
            list_lay.addLayout(row)

    def do_add():
        date = c_date.currentText()
        if not date:
            return
        at = f"{c_day.currentData()} {e_time.time().toString('HH:mm')}"
        if at <= now_str():
            QMessageBox.information(dlg, title, f"{short_at(at)} 已经过了，选个以后的时间。")
            return
        scheduler.add(at, date, force_leftover=ck_force.isChecked())
        refresh_list()
        pick_next_unscheduled()

    b_add.clicked.connect(do_add)
    c_date.currentIndexChanged.connect(sync_day_from_date)
    c_date.currentIndexChanged.connect(show_sum)
    c_day.currentIndexChanged.connect(show_sum)
    e_time.timeChanged.connect(show_sum)

    tip_w = QLabel((tip or "到点后软件按队列顺序自动发，发完所有天。\n电脑别关机、别睡眠（软件会自动防休眠），软件保持开着即可。") +
                   (f"\n{note}" if note else ""))
    tip_w.setWordWrap(True)
    tip_w.setObjectName("muted")
    root.addWidget(tip_w)

    bot = QHBoxLayout()
    b_clear = QPushButton("清空全部定时")
    b_clear.setObjectName("ghost")
    b_clear.clicked.connect(lambda: (scheduler.cancel(), refresh_list(), pick_next_unscheduled()))
    bot.addWidget(b_clear)
    bot.addStretch(1)
    b_done = QPushButton("完成")
    b_done.setMinimumWidth(88)
    b_done.clicked.connect(dlg.accept)
    bot.addWidget(b_done)
    root.addLayout(bot)

    refresh_list()
    pick_next_unscheduled()
    b_add.setEnabled(bool(dates))
    # 定时器也可能在模态窗口内触发，保留当前编辑的日期和时间。
    scheduler.timer.timeout.connect(refresh_list)
    try:
        dlg.exec()
    finally:
        scheduler.timer.timeout.disconnect(refresh_list)
