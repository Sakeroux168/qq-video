"""后台管理 / 安全删稿驾驶舱页面（支持 16+ 接口号与教育号）。

驾驶舱风设计要点：
- 顶部一句大白话结论 + 一个主按钮「一键查今天卡加工 / 审核中」
- 账号 / 日期 / 状态胶囊 / 标题搜索一键筛选
- 封面缩略图异步缓存加载，不卡主线程
- 三层防误删保护：
  1) 列表与确认弹窗都展示封面图 + 状态胶囊 + 标题 + 账号 + 发布时间
  2) 删前核对清单默认聚焦「先不删」
  3) 批量删 > 5 条时必须手敲条数才解锁红色删除按钮
- 删后同步两勾选：
  - ☑ 顺手释放软件已发记录 / 今日额度（默认勾选）
  - ☐ 顺手把归档视频挪回今日文件夹重发（默认不勾）
"""
from __future__ import annotations

import html as _html
import os
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QDate, QObject, QSize, Qt, QThread, Signal
from PySide6.QtGui import QBrush, QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from qe import remote_manage as RM
from qe.config import bj_now
from gui import theme


# 全局缩略图内存缓存（最多留 300 张，避免反复下载封面）
_THUMB_CACHE: dict[str, QPixmap] = {}
_THUMB_LOCK = threading.Lock()
_THUMB_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qe-thumb")
_THUMB_W, _THUMB_H = 76, 48


def _placeholder_pixmap(text: str = "无封面") -> QPixmap:
    t = theme.cur()
    pm = QPixmap(_THUMB_W, _THUMB_H)
    pm.fill(QColor(t["soft"]))
    p = QPainter(pm)
    p.setPen(QColor(t["dim"]))
    f = p.font()
    f.setPixelSize(11)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, text)
    p.end()
    return pm


def _scaled_thumb(data: bytes) -> QPixmap | None:
    img = QImage.fromData(data)
    if img.isNull():
        return None
    pm = QPixmap.fromImage(img).scaled(
        _THUMB_W, _THUMB_H,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    if pm.width() > _THUMB_W or pm.height() > _THUMB_H:
        x = max(0, (pm.width() - _THUMB_W) // 2)
        y = max(0, (pm.height() - _THUMB_H) // 2)
        pm = pm.copy(x, y, _THUMB_W, _THUMB_H)
    return pm


def _cached_thumb(url: str) -> QPixmap | None:
    if not url:
        return None
    with _THUMB_LOCK:
        return _THUMB_CACHE.get(url)


def _store_thumb(url: str, pm: QPixmap) -> None:
    with _THUMB_LOCK:
        if len(_THUMB_CACHE) > 300:
            for k in list(_THUMB_CACHE.keys())[:80]:
                _THUMB_CACHE.pop(k, None)
        _THUMB_CACHE[url] = pm


def _status_colors(group: str, t: dict) -> tuple[str, str]:
    """返回 (前景色, 背景色)，颜色严格表达意思。"""
    if group == "processing":
        return t["warn"], t["warn_bg"]
    if group == "auditing":
        return t["acc"], t["acc_bg"]
    if group == "schedule":
        return t["orange"], t["warn_bg"]
    if group == "published":
        return t["ok"], t["ok_bg"]
    return t["bad"], t["bad_bg"]


class _ThumbEmitter(QObject):
    loaded = Signal(str, bytes)


class _FetchWorker(QThread):
    prog = Signal(int, int, str, int)
    done = Signal(dict)

    def __init__(self, st, rec, nicks: list[str], start_day: str, end_day: str,
                 pending_only: bool, open_web: bool, deps: dict | None = None):
        super().__init__()
        self.st = st
        self.rec = rec
        self.nicks = list(nicks)
        self.start_day = start_day
        self.end_day = end_day
        self.pending_only = pending_only
        self.open_web = open_web
        self.deps = deps
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        res = RM.fetch_batch(
            self.st,
            self.rec,
            self.nicks,
            self.start_day,
            self.end_day,
            pending_only=self.pending_only,
            open_web=self.open_web,
            stopped=self._stop.is_set,
            on_progress=lambda d, tot, n, c: self.prog.emit(d, tot, n, c),
            deps=self.deps,
        )
        res["stopped"] = self._stop.is_set()
        self.done.emit(res)


class _DeleteWorker(QThread):
    prog = Signal(int, int, dict)
    done = Signal(dict)

    def __init__(self, st, rec, items: list[dict], void_local: bool, pull_back: bool,
                 md: str, deps: dict | None = None):
        super().__init__()
        self.st = st
        self.rec = rec
        self.items = list(items)
        self.void_local = void_local
        self.pull_back = pull_back
        self.md = md
        self.deps = deps
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        res = RM.delete_remote_items(
            self.st,
            self.rec,
            self.items,
            void_local=self.void_local,
            pull_back=self.pull_back,
            md=self.md,
            stopped=self._stop.is_set,
            on_progress=lambda i, tot, r: self.prog.emit(i, tot, r),
            deps=self.deps,
        )
        res["stopped"] = self._stop.is_set()
        self.done.emit(res)


class DeleteConfirmDialog(QDialog):
    """三层防误删确认弹窗：
    1) 逐条核对清单（封面图 + 账号 + 状态胶囊 + 标题 + 发布时间 + 删除通道）
    2) 默认聚焦「先不删」
    3) 批量删 > 5 条时必须手敲条数才解锁红色按钮
    """
    BATCH_GUARD_THRESHOLD = 5

    def __init__(self, items: list[dict], parent=None):
        super().__init__(parent)
        self.items = list(items)
        self.count = len(self.items)
        t = theme.cur()

        self.setWindowTitle(f"确认在企鹅号删掉这 {self.count} 条视频？")
        self.setMinimumSize(680, 480 if self.count > 1 else 360)
        self.resize(740, min(680, 320 + self.count * 64))

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        # 顶部警告标题
        lab_h = QLabel(f"确认要在企鹅号永久删掉这 {self.count} 条视频吗？")
        lab_h.setStyleSheet(f"font-size:17px; font-weight:bold; color:{t['danger']};")
        root.addWidget(lab_h)

        lab_sub = QLabel(
            "删除后企鹅号后台无法撤回。请先核对下面每一条的封面、账号、标题和状态，"
            "确认无误再动手（只有企鹅号删成功后，才会动软件里的本地记录）。"
        )
        lab_sub.setWordWrap(True)
        lab_sub.setStyleSheet(f"color:{t['mu']}; font-size:12px;")
        root.addWidget(lab_sub)

        # 逐条核对清单
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(
            f"QScrollArea {{ background:{t['bg']}; border:1px solid {t['line']}; border-radius:12px; }}"
        )
        inner = QWidget()
        il = QVBoxLayout(inner)
        il.setContentsMargins(10, 10, 10, 10)
        il.setSpacing(8)

        can_pull_cnt = 0
        local_cnt = 0
        for it in self.items:
            if it.get("local_row") is not None:
                local_cnt += 1
            if it.get("can_pull_back"):
                can_pull_cnt += 1

            card = QFrame()
            card.setObjectName("rmDelCard")
            card.setStyleSheet(
                f"QFrame#rmDelCard {{ background:{t['card']}; border:1px solid {t['line2']}; border-radius:10px; }}"
            )
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 8, 10, 8)
            cl.setSpacing(10)

            # 封面缩略图
            thumb = QLabel()
            thumb.setFixedSize(_THUMB_W, _THUMB_H)
            thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            thumb.setStyleSheet(f"border-radius:6px; background:{t['soft']};")
            pm = _cached_thumb(it.get("img") or "")
            thumb.setPixmap(pm if pm is not None else _placeholder_pixmap("视频"))
            cl.addWidget(thumb)

            # 文字信息
            info = QVBoxLayout()
            info.setSpacing(3)
            r1 = QHBoxLayout()
            r1.setSpacing(6)
            fg, bg = _status_colors(it.get("status_group") or "other", t)
            pill = QLabel(it.get("status_label") or it.get("flag") or "未知")
            pill.setStyleSheet(
                f"color:{fg}; background:{bg}; border-radius:6px; padding:1px 7px; font-size:11px; font-weight:bold;"
            )
            r1.addWidget(pill)

            acc_lab = QLabel(f"[{it.get('nick') or ''}]")
            acc_lab.setStyleSheet(f"color:{t['acc']}; font-size:12px; font-weight:bold;")
            r1.addWidget(acc_lab)

            via_txt = "接口直删" if it.get("delete_via") == "api" else "罐头网页删"
            via_lab = QLabel(via_txt)
            via_lab.setStyleSheet(f"color:{t['dim']}; font-size:11px;")
            r1.addWidget(via_lab)
            r1.addStretch(1)
            info.addLayout(r1)

            title_lab = QLabel(_html.escape(it.get("title") or "(无标题)"))
            title_lab.setWordWrap(True)
            title_lab.setStyleSheet(f"color:{t['tx']}; font-size:13px; font-weight:bold;")
            info.addWidget(title_lab)

            meta_bits = []
            if it.get("time"):
                meta_bits.append(f"发布时间：{it['time']}")
            if it.get("aid"):
                meta_bits.append(f"编号：{it['aid']}")
            if it.get("local_row") is not None:
                meta_bits.append("已关联软件记录" + (" · 本地原片在" if it.get("can_pull_back") else ""))
            else:
                meta_bits.append("仅企鹅号后台有（软件无记录）")
            meta_lab = QLabel("  ·  ".join(meta_bits))
            meta_lab.setStyleSheet(f"color:{t['dim']}; font-size:11px;")
            info.addWidget(meta_lab)

            cl.addLayout(info, 1)
            il.addWidget(card)

        il.addStretch(1)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # 删后本地同步选项
        opt_box = QFrame()
        opt_box.setObjectName("rmOptBox")
        opt_box.setStyleSheet(
            f"QFrame#rmOptBox {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:10px; }}"
        )
        ol = QVBoxLayout(opt_box)
        ol.setContentsMargins(12, 10, 12, 10)
        ol.setSpacing(6)

        self.chk_void = QCheckBox(
            f"顺手释放软件已发记录 / 今日额度（推荐，其中 {local_cnt} 条已关联软件记录；不动归档视频文件）"
        )
        self.chk_void.setChecked(True)
        ol.addWidget(self.chk_void)

        self.chk_pull = QCheckBox(
            f"顺手把归档视频挪回今日文件夹重发（其中 {can_pull_cnt} 条找到本地归档原片，默认不勾）"
        )
        self.chk_pull.setChecked(False)
        self.chk_pull.setEnabled(can_pull_cnt > 0)
        ol.addWidget(self.chk_pull)
        root.addWidget(opt_box)

        # 超过 5 条的二次手敲确认闸
        self.edit_guard: QLineEdit | None = None
        if self.count > self.BATCH_GUARD_THRESHOLD:
            guard = QFrame()
            guard.setObjectName("rmGuardBox")
            guard.setStyleSheet(
                f"QFrame#rmGuardBox {{ background:{t['bad_bg']}; border:1px solid {t['danger']}; border-radius:10px; }}"
            )
            gl = QHBoxLayout(guard)
            gl.setContentsMargins(12, 9, 12, 9)
            gl.setSpacing(10)
            lab_g = QLabel(f"一次要删超过 {self.BATCH_GUARD_THRESHOLD} 条，为防误删，请输入「{self.count}」解锁删除按钮：")
            lab_g.setStyleSheet(f"color:{t['bad']}; font-weight:bold; font-size:12px;")
            gl.addWidget(lab_g)
            self.edit_guard = QLineEdit()
            self.edit_guard.setPlaceholderText(f"输入 {self.count}")
            self.edit_guard.setFixedWidth(100)
            self.edit_guard.textChanged.connect(self._sync_guard)
            gl.addWidget(self.edit_guard)
            gl.addStretch(1)
            root.addWidget(guard)

        # 底部按钮：默认聚焦「先不删」
        btns = QHBoxLayout()
        btns.setSpacing(10)
        btns.addStretch(1)

        self.btn_cancel = QPushButton("先不删")
        self.btn_cancel.setMinimumHeight(36)
        self.btn_cancel.setMinimumWidth(110)
        self.btn_cancel.setDefault(True)
        self.btn_cancel.setAutoDefault(True)
        self.btn_cancel.clicked.connect(self.reject)
        btns.addWidget(self.btn_cancel)

        self.btn_ok = QPushButton(f"确认在企鹅号删掉 {self.count} 条")
        self.btn_ok.setObjectName("danger")
        self.btn_ok.setMinimumHeight(36)
        self.btn_ok.setMinimumWidth(180)
        self.btn_ok.setDefault(False)
        self.btn_ok.setAutoDefault(False)
        self.btn_ok.clicked.connect(self.accept)
        btns.addWidget(self.btn_ok)

        root.addLayout(btns)
        self._sync_guard()
        self.btn_cancel.setFocus()

    def _sync_guard(self):
        if self.edit_guard is not None:
            self.btn_ok.setEnabled(self.edit_guard.text().strip() == str(self.count))
        else:
            self.btn_ok.setEnabled(self.count > 0)

    def void_local(self) -> bool:
        return self.chk_void.isChecked()

    def pull_back(self) -> bool:
        return self.chk_pull.isEnabled() and self.chk_pull.isChecked()


def confirm_and_delete_single(
    parent,
    st,
    rec,
    item_or_row: dict,
    *,
    nick_fallback: str = "",
    on_done=None,
    deps: dict | None = None,
) -> bool:
    """给「留痕账本」「16 个号」右键菜单复用的单条安全删稿流程。"""
    if "delete_via" in item_or_row and "status_group" in item_or_row:
        item = dict(item_or_row)
    else:
        item = RM.item_from_local_row(st, rec, item_or_row, nick_fallback=nick_fallback)

    if not item.get("aid"):
        QMessageBox.information(
            parent,
            "这条暂时无法直接删",
            "软件里没有记下这条视频的企鹅号文章编号（article_id）。\n"
            "请切到左侧「后台管理」页，按账号和日期查出来再删。",
        )
        return False

    dlg = DeleteConfirmDialog([item], parent=parent)
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return False

    now = bj_now()
    md = f"{now.month}.{now.day}"
    res = RM.delete_remote_items(
        st,
        rec,
        [item],
        void_local=dlg.void_local(),
        pull_back=dlg.pull_back(),
        md=md,
        deps=deps,
    )
    row_res = (res.get("results") or [{}])[0]
    if res.get("ok"):
        extra = row_res.get("local_action") or ""
        warn = row_res.get("local_warn") or ""
        txt = f"{row_res.get('msg') or '已在企鹅号删除'}"
        if extra:
            txt += f"\n本地同步：{extra}"
        if warn:
            txt += f"\n提示：{warn}"
        QMessageBox.information(parent, "删稿完成", txt)
        if on_done:
            on_done(res)
        return True
    QMessageBox.warning(parent, "删稿没成功", row_res.get("msg") or "企鹅号删稿失败，本地记录未作任何改动。")
    return False


class RemoteManageTab(QWidget):
    """左侧栏「后台管理」驾驶舱页面。"""
    COL_CHK = 0
    COL_THUMB = 1
    COL_STATUS = 2
    COL_TITLE = 3
    COL_ACC = 4
    COL_TIME = 5
    COL_LOCAL = 6

    def __init__(self, st, rec, parent=None, on_mutated=None):
        super().__init__(parent)
        self.setObjectName("page")
        self.st = st
        self.rec = rec
        self.on_mutated = on_mutated

        self._all_items: list[dict] = []
        self._view_items: list[dict] = []
        self._checked_keys: set[str] = set()
        self._status_filter: str = "all"
        self._last_mode: str = ""  # "pending" | "query"
        self._fetch_wk: _FetchWorker | None = None
        self._del_wk: _DeleteWorker | None = None
        self._thumb_emitter = _ThumbEmitter(self)
        self._thumb_emitter.loaded.connect(self._on_thumb_loaded)
        self._thumb_inflight: set[str] = set()
        self._row_by_img: dict[str, list[int]] = {}
        self._rebuilding_table = False

        self._build_ui()
        self.reload_accounts()

    def _item_key(self, it: dict) -> str:
        return f"{it.get('nick')}|{it.get('aid')}|{it.get('vid')}|{it.get('title')}|{it.get('time')}"

    def _build_ui(self):
        t = theme.cur()
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # 1) 驾驶舱大字区 Hero
        hero = QFrame()
        hero.setObjectName("hero")
        hero.setProperty("open", "true")
        hl = QHBoxLayout(hero)
        hl.setContentsMargins(18, 14, 18, 14)
        hl.setSpacing(14)

        h_left = QVBoxLayout()
        h_left.setSpacing(4)
        self.lab_hero = QLabel("企鹅号后台管理：卡加工、卡审核、发错的视频都能直接查直接删")
        self.lab_hero.setObjectName("heroBig")
        self.lab_hero.setStyleSheet(f"font-size:17px; font-weight:bold; color:{t['tx']};")
        h_left.addWidget(self.lab_hero)

        self.lab_sub = QLabel("支持全部 16+ 接口号（不开罐头也能查/删）和教育号（连接创作罐头实时查/删）。")
        self.lab_sub.setObjectName("heroSub")
        self.lab_sub.setWordWrap(True)
        h_left.addWidget(self.lab_sub)
        hl.addLayout(h_left, 1)

        self.btn_pending = QPushButton("一键查今天卡加工 / 审核中")
        self.btn_pending.setObjectName("primary")
        self.btn_pending.setMinimumHeight(38)
        self.btn_pending.setMinimumWidth(200)
        self.btn_pending.clicked.connect(self.scan_today_pending)
        hl.addWidget(self.btn_pending)

        self.btn_query = QPushButton("按条件查询")
        self.btn_query.setMinimumHeight(38)
        self.btn_query.setMinimumWidth(104)
        self.btn_query.clicked.connect(self.query_by_filter)
        hl.addWidget(self.btn_query)

        self.btn_stop = QPushButton("停止")
        self.btn_stop.setMinimumHeight(38)
        self.btn_stop.setVisible(False)
        self.btn_stop.clicked.connect(self.stop_work)
        hl.addWidget(self.btn_stop)

        root.addWidget(hero)

        # 2) 筛选栏卡片
        fcard = QFrame()
        fcard.setObjectName("rmFilterCard")
        fcard.setStyleSheet(
            f"QFrame#rmFilterCard {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:12px; }}"
        )
        fl = QVBoxLayout(fcard)
        fl.setContentsMargins(14, 10, 14, 10)
        fl.setSpacing(9)

        # 第一排：账号 + 时间 + 标题搜索 + 自动开罐头
        r1 = QHBoxLayout()
        r1.setSpacing(10)

        r1.addWidget(QLabel("账号"))
        self.cmb_acc = QComboBox()
        self.cmb_acc.setMinimumWidth(190)
        r1.addWidget(self.cmb_acc)

        r1.addWidget(QLabel("日期"))
        self.cmb_date = QComboBox()
        self.cmb_date.addItem("今天", "today")
        self.cmb_date.addItem("近 3 天", "3d")
        self.cmb_date.addItem("近 7 天", "7d")
        self.cmb_date.addItem("近 14 天", "14d")
        self.cmb_date.addItem("自定义日期", "custom")
        self.cmb_date.currentIndexChanged.connect(self._on_date_preset_changed)
        r1.addWidget(self.cmb_date)

        today_q = QDate.fromString(bj_now().strftime("%Y-%m-%d"), "yyyy-MM-dd")
        self.dt_start = QDateEdit(today_q)
        self.dt_start.setDisplayFormat("yyyy-MM-dd")
        self.dt_start.setCalendarPopup(True)
        self.dt_start.setVisible(False)
        r1.addWidget(self.dt_start)

        self.lab_to = QLabel("到")
        self.lab_to.setVisible(False)
        r1.addWidget(self.lab_to)

        self.dt_end = QDateEdit(today_q)
        self.dt_end.setDisplayFormat("yyyy-MM-dd")
        self.dt_end.setCalendarPopup(True)
        self.dt_end.setVisible(False)
        r1.addWidget(self.dt_end)

        self.edit_kw = QLineEdit()
        self.edit_kw.setPlaceholderText("按标题关键字实时筛选…")
        self.edit_kw.setClearButtonEnabled(True)
        self.edit_kw.textChanged.connect(self._apply_filters)
        r1.addWidget(self.edit_kw, 1)

        self.chk_open_web = QCheckBox("未开时自动在罐头打开教育号")
        self.chk_open_web.setChecked(False)
        self.chk_open_web.setToolTip("勾选后，查教育号时若创作罐头里还没点开该账号，会自动顺手点开（仅查询，绝不点发布）")
        r1.addWidget(self.chk_open_web)

        fl.addLayout(r1)

        # 第二排：状态胶囊筛选 + 批量操作条
        r2 = QHBoxLayout()
        r2.setSpacing(6)
        self._pill_btns: dict[str, QPushButton] = {}
        for key, label in RM.STATUS_GROUPS:
            b = QPushButton(f"{label} 0")
            b.setCheckable(True)
            b.setChecked(key == "all")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _chk=False, k=key: self._set_status_filter(k))
            self._pill_btns[key] = b
            r2.addWidget(b)
        self._style_pills()

        r2.addStretch(1)

        self.btn_sel_all = QPushButton("全选当前列表")
        self.btn_sel_all.clicked.connect(self._select_all_visible)
        r2.addWidget(self.btn_sel_all)

        self.btn_sel_none = QPushButton("取消勾选")
        self.btn_sel_none.clicked.connect(self._clear_selection)
        r2.addWidget(self.btn_sel_none)

        self.btn_delete = QPushButton("在企鹅号删掉选中的 0 条…")
        self.btn_delete.setObjectName("danger")
        self.btn_delete.setMinimumHeight(32)
        self.btn_delete.setEnabled(False)
        self.btn_delete.clicked.connect(self.delete_selected)
        r2.addWidget(self.btn_delete)

        fl.addLayout(r2)
        root.addWidget(fcard)

        # 3) 进度与提示条（平时隐藏）
        self.prog_wrap = QFrame()
        self.prog_wrap.setObjectName("rmProgWrap")
        self.prog_wrap.setVisible(False)
        self.prog_wrap.setStyleSheet(
            f"QFrame#rmProgWrap {{ background:{t['soft']}; border-radius:8px; }}"
        )
        pl = QHBoxLayout(self.prog_wrap)
        pl.setContentsMargins(12, 6, 12, 6)
        pl.setSpacing(10)
        self.pbar = QProgressBar()
        self.pbar.setFixedWidth(180)
        self.pbar.setFixedHeight(14)
        self.pbar.setTextVisible(False)
        pl.addWidget(self.pbar)
        self.lab_prog = QLabel("")
        self.lab_prog.setStyleSheet(f"color:{t['tx2']}; font-size:12px;")
        pl.addWidget(self.lab_prog, 1)
        root.addWidget(self.prog_wrap)

        # 4) 提醒条（教育号没开罐头 / 个别号报错时展示）
        self.lab_notice = QLabel("")
        self.lab_notice.setWordWrap(True)
        self.lab_notice.setVisible(False)
        self.lab_notice.setStyleSheet(
            f"background:{t['warn_bg']}; color:{t['warn']}; border-radius:8px; padding:7px 12px; font-size:12px;"
        )
        root.addWidget(self.lab_notice)

        # 5) 作品表格
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["选", "封面", "状态", "标题 / 编号", "账号", "发布时间", "本地关联"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(60)
        self.table.setIconSize(QSize(_THUMB_W, _THUMB_H))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.table.itemChanged.connect(self._on_item_changed)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(self.COL_CHK, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(self.COL_THUMB, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(self.COL_TITLE, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(self.COL_ACC, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(self.COL_TIME, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(self.COL_LOCAL, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(self.COL_CHK, 38)
        self.table.setColumnWidth(self.COL_THUMB, 90)
        self.table.setColumnWidth(self.COL_STATUS, 96)
        self.table.setColumnWidth(self.COL_ACC, 130)
        self.table.setColumnWidth(self.COL_TIME, 148)
        self.table.setColumnWidth(self.COL_LOCAL, 132)

        root.addWidget(self.table, 1)

    def _style_pills(self):
        t = theme.cur()
        for k, b in self._pill_btns.items():
            on = (k == self._status_filter)
            if on:
                b.setStyleSheet(
                    f"QPushButton {{ background:{t['acc_bg']}; color:{t['acc']}; border:1px solid {t['acc']};"
                    f" border-radius:12px; padding:4px 11px; font-size:12px; font-weight:bold; }}"
                )
            else:
                b.setStyleSheet(
                    f"QPushButton {{ background:{t['soft']}; color:{t['tx2']}; border:1px solid transparent;"
                    f" border-radius:12px; padding:4px 11px; font-size:12px; }}"
                    f"QPushButton:hover {{ background:{t['soft_h']}; color:{t['tx']}; }}"
                )

    def reload_accounts(self):
        cur = self.cmb_acc.currentData()
        self.cmb_acc.blockSignals(True)
        self.cmb_acc.clear()
        accs = RM.all_accounts(self.st, self.rec)
        api_n = sum(1 for a in accs if a["kind"] == "api")
        edu_n = sum(1 for a in accs if a["kind"] == "edu")
        self.cmb_acc.addItem(f"全部账号 ({len(accs)})", ("all", ""))
        self.cmb_acc.addItem(f"全部接口号 ({api_n})", ("api", ""))
        self.cmb_acc.addItem(f"全部教育号 ({edu_n})", ("edu", ""))
        for a in accs:
            tag = "接口" if a["has_api"] else "罐头"
            self.cmb_acc.addItem(f"{a['nick']}（{tag}）", ("one", a["nick"]))
        if cur is not None:
            idx = self.cmb_acc.findData(cur)
            if idx >= 0:
                self.cmb_acc.setCurrentIndex(idx)
        self.cmb_acc.blockSignals(False)

    def _selected_nicks(self) -> list[str]:
        accs = RM.all_accounts(self.st, self.rec)
        data = self.cmb_acc.currentData() or ("all", "")
        mode, val = data
        if mode == "one" and val:
            return [val]
        if mode == "api":
            return [a["nick"] for a in accs if a["has_api"]]
        if mode == "edu":
            return [a["nick"] for a in accs if not a["has_api"]]
        return [a["nick"] for a in accs]

    def _selected_dates(self) -> tuple[str, str]:
        preset = self.cmb_date.currentData() or "today"
        if preset == "custom":
            s = self.dt_start.date().toString("yyyy-MM-dd")
            e = self.dt_end.date().toString("yyyy-MM-dd")
            return (s, e) if s <= e else (e, s)
        return RM.date_preset_range(preset)

    def _on_date_preset_changed(self):
        custom = (self.cmb_date.currentData() == "custom")
        self.dt_start.setVisible(custom)
        self.lab_to.setVisible(custom)
        self.dt_end.setVisible(custom)

    def busy(self) -> bool:
        return (self._fetch_wk is not None and self._fetch_wk.isRunning()) or (
            self._del_wk is not None and self._del_wk.isRunning()
        )

    def _set_busy(self, on: bool, msg: str = ""):
        self.btn_pending.setEnabled(not on)
        self.btn_query.setEnabled(not on)
        self.cmb_acc.setEnabled(not on)
        self.cmb_date.setEnabled(not on)
        self.btn_stop.setVisible(on)
        self.prog_wrap.setVisible(on)
        if on:
            self.pbar.setRange(0, 0)
            self.lab_prog.setText(msg or "正在查询…")
            self.btn_delete.setEnabled(False)
        else:
            self._sync_delete_btn()

    def stop_work(self):
        if self._fetch_wk and self._fetch_wk.isRunning():
            self._fetch_wk.stop()
            self.lab_prog.setText("正在停止查询…")
        if self._del_wk and self._del_wk.isRunning():
            self._del_wk.stop()
            self.lab_prog.setText("正在停止删稿（当前这一条跑完即停）…")

    def scan_today_pending(self):
        """主按钮：一键查全部账号今天卡在加工中 / 审核中的视频。"""
        if self.busy():
            return
        self.reload_accounts()
        # 自动切到「全部账号 + 今天」
        self.cmb_acc.setCurrentIndex(0)
        self.cmb_date.setCurrentIndex(0)
        nicks = [a["nick"] for a in RM.all_accounts(self.st, self.rec)]
        s, e = RM.date_preset_range("today")
        self._start_fetch(nicks, s, e, pending_only=True, mode="pending")

    def query_by_filter(self):
        """按当前下拉账号与日期查询企鹅号作品列表。"""
        if self.busy():
            return
        nicks = self._selected_nicks()
        if not nicks:
            self.lab_hero.setText("还没有配置可查询的账号")
            return
        s, e = self._selected_dates()
        self._start_fetch(nicks, s, e, pending_only=False, mode="query")

    def _start_fetch(self, nicks: list[str], start_day: str, end_day: str, *, pending_only: bool, mode: str, deps=None):
        self._last_mode = mode
        self._checked_keys.clear()
        self.lab_notice.setVisible(False)
        tag = "今天卡加工 / 审核中" if pending_only else f"{start_day} ~ {end_day}"
        self._set_busy(True, f"正在查 {len(nicks)} 个账号（{tag}）…")

        wk = _FetchWorker(
            self.st,
            self.rec,
            nicks,
            start_day,
            end_day,
            pending_only=pending_only,
            open_web=self.chk_open_web.isChecked(),
            deps=deps,
        )
        self._fetch_wk = wk
        wk.prog.connect(self._on_fetch_prog)
        wk.done.connect(self._on_fetch_done)
        wk.start()

    def _on_fetch_prog(self, done: int, total: int, nick: str, count: int):
        self.pbar.setRange(0, max(1, total))
        self.pbar.setValue(done)
        self.lab_prog.setText(f"已查 {done}/{total} 个号 · 刚查完「{nick}」（{count} 条）")

    def _on_fetch_done(self, res: dict):
        self._fetch_wk = None
        self._set_busy(False)
        self.load_items(res.get("items") or [], errors=res.get("errors") or [], notes=res.get("notes") or [],
                        stopped=bool(res.get("stopped")))

    def load_items(self, items: list[dict], *, errors: list[str] = (), notes: list[str] = (), stopped: bool = False):
        """载入查询结果并刷新状态胶囊、大字结论和表格（也方便测试直接注入数据）。"""
        self._all_items = list(items)
        self._checked_keys.clear()
        self._status_filter = "all"

        counts = {k: 0 for k, _ in RM.STATUS_GROUPS}
        counts["all"] = len(self._all_items)
        for it in self._all_items:
            g = it.get("status_group") or "other"
            counts[g] = counts.get(g, 0) + 1
        for k, label in RM.STATUS_GROUPS:
            self._pill_btns[k].setText(f"{label} {counts.get(k, 0)}")
            self._pill_btns[k].setChecked(k == "all")
        self._style_pills()

        stuck = counts.get("processing", 0) + counts.get("auditing", 0)
        if stopped:
            self.lab_hero.setText(f"已中途停止：目前拉到 {len(self._all_items)} 条视频")
        elif self._last_mode == "pending":
            if stuck == 0:
                self.lab_hero.setText("今天全账号都很顺，没有卡在加工中 / 审核中的视频")
            else:
                self.lab_hero.setText(
                    f"查到 {stuck} 条还在加工中 / 审核中（加工中 {counts.get('processing', 0)} · 审核中 {counts.get('auditing', 0)}）"
                )
        else:
            if not self._all_items:
                self.lab_hero.setText("这个范围下没有查到企鹅号作品")
            elif stuck > 0:
                self.lab_hero.setText(
                    f"共查到 {len(self._all_items)} 条作品，其中 {stuck} 条在加工中 / 审核中"
                )
            else:
                self.lab_hero.setText(f"共查到 {len(self._all_items)} 条作品，目前没有卡加工 / 审核中")

        msgs = list(errors) + list(notes)
        if msgs:
            preview = "；".join(msgs[:3])
            if len(msgs) > 3:
                preview += f"（共 {len(msgs)} 条提示）"
            self.lab_notice.setText(preview)
            self.lab_notice.setVisible(True)
        else:
            self.lab_notice.setVisible(False)

        self._apply_filters()

    def _set_status_filter(self, key: str):
        self._status_filter = key
        for k, b in self._pill_btns.items():
            b.setChecked(k == key)
        self._style_pills()
        self._apply_filters()

    def _apply_filters(self):
        kw = (self.edit_kw.text() or "").strip().casefold()
        out = []
        for it in self._all_items:
            if self._status_filter != "all" and (it.get("status_group") or "other") != self._status_filter:
                continue
            if kw:
                hay = f"{it.get('title', '')} {it.get('nick', '')} {it.get('aid', '')}".casefold()
                if kw not in hay:
                    continue
            out.append(it)
        self._view_items = out
        self._render_table()

    def _render_table(self):
        t = theme.cur()
        self._rebuilding_table = True
        self._row_by_img.clear()
        self.table.setRowCount(0)
        self.table.setRowCount(len(self._view_items))

        placeholder = _placeholder_pixmap("加载中")
        no_cover = _placeholder_pixmap("无封面")

        for row, it in enumerate(self._view_items):
            key = self._item_key(it)
            deletable = bool(it.get("deletable", True))

            # Col 0: Checkbox
            c_chk = QTableWidgetItem("")
            c_chk.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if deletable:
                c_chk.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
                c_chk.setCheckState(Qt.CheckState.Checked if key in self._checked_keys else Qt.CheckState.Unchecked)
            else:
                c_chk.setFlags(Qt.ItemFlag.ItemIsSelectable)
                c_chk.setToolTip("这条还在发布页待发布，请到创作罐头发布页清空")
            self.table.setItem(row, self.COL_CHK, c_chk)

            # Col 1: Cover thumbnail
            img_url = it.get("img") or ""
            c_img = QTableWidgetItem()
            c_img.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            if img_url:
                pm = _cached_thumb(img_url)
                c_img.setIcon(QIcon(pm if pm is not None else placeholder))
                if pm is None:
                    self._row_by_img.setdefault(img_url, []).append(row)
                    self._schedule_thumb(img_url)
            else:
                c_img.setIcon(QIcon(no_cover))
            self.table.setItem(row, self.COL_THUMB, c_img)

            # Col 2: Status pill label widget
            fg, bg = _status_colors(it.get("status_group") or "other", t)
            pill_wrap = QWidget()
            pill_wrap.setStyleSheet("background:transparent;")
            pw = QHBoxLayout(pill_wrap)
            pw.setContentsMargins(6, 0, 6, 0)
            pw.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill = QLabel(it.get("status_label") or it.get("flag") or "未知")
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill.setFixedHeight(26)
            pill.setStyleSheet(
                f"color:{fg}; background:{bg}; border-radius:8px; padding:0 10px; font-size:12px; font-weight:bold;"
            )
            pw.addWidget(pill)
            self.table.setCellWidget(row, self.COL_STATUS, pill_wrap)
            c_st = QTableWidgetItem("")
            c_st.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            self.table.setItem(row, self.COL_STATUS, c_st)

            # Col 3: Title + aid + channel
            via_str = "接口直删" if it.get("delete_via") == "api" else ("罐头网页删" if it.get("delete_via") == "web" else "发布页")
            sub_str = f"编号 {it.get('aid') or '-'} · {via_str}"
            c_title = QTableWidgetItem(f"{it.get('title') or '(无标题)'}\n{sub_str}")
            c_title.setToolTip(f"{it.get('title') or ''}\n{sub_str}")
            self.table.setItem(row, self.COL_TITLE, c_title)

            # Col 4: Account
            c_acc = QTableWidgetItem(it.get("nick") or "")
            c_acc.setForeground(QBrush(QColor(t["tx"])))
            self.table.setItem(row, self.COL_ACC, c_acc)

            # Col 5: Publish time
            c_time = QTableWidgetItem(it.get("time") or "-")
            c_time.setForeground(QBrush(QColor(t["mu"])))
            self.table.setItem(row, self.COL_TIME, c_time)

            # Col 6: Local linkage
            if it.get("can_pull_back"):
                loc_txt, loc_col = "已关联·可挪回重发", t["ok"]
            elif it.get("local_row") is not None:
                loc_txt, loc_col = f"已关联({it.get('local_status') or '有记录'})", t["acc"]
            else:
                loc_txt, loc_col = "仅后台有", t["dim"]
            c_loc = QTableWidgetItem(loc_txt)
            c_loc.setForeground(QBrush(QColor(loc_col)))
            self.table.setItem(row, self.COL_LOCAL, c_loc)

        self._rebuilding_table = False
        self._sync_delete_btn()

    def _schedule_thumb(self, url: str):
        if not url or url in self._thumb_inflight:
            return
        self._thumb_inflight.add(url)

        def _fetch():
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=6) as r:
                    data = r.read(1024 * 1024)
                if data:
                    self._thumb_emitter.loaded.emit(url, data)
            except Exception:
                pass

        try:
            _THUMB_POOL.submit(_fetch)
        except Exception:
            pass

    def _on_thumb_loaded(self, url: str, data: bytes):
        self._thumb_inflight.discard(url)
        pm = _scaled_thumb(data)
        if pm is None:
            return
        _store_thumb(url, pm)
        rows = self._row_by_img.get(url) or []
        ic = QIcon(pm)
        for row in rows:
            if 0 <= row < self.table.rowCount():
                cell = self.table.item(row, self.COL_THUMB)
                if cell is not None:
                    cell.setIcon(ic)

    def _on_item_changed(self, item: QTableWidgetItem):
        if self._rebuilding_table or item.column() != self.COL_CHK:
            return
        row = item.row()
        if not (0 <= row < len(self._view_items)):
            return
        k = self._item_key(self._view_items[row])
        if item.checkState() == Qt.CheckState.Checked:
            self._checked_keys.add(k)
        else:
            self._checked_keys.discard(k)
        self._sync_delete_btn()

    def selected_items(self) -> list[dict]:
        return [it for it in self._view_items if self._item_key(it) in self._checked_keys and it.get("deletable", True)]

    def _sync_delete_btn(self):
        n = len(self.selected_items())
        self.btn_delete.setText(f"在企鹅号删掉选中的 {n} 条…")
        self.btn_delete.setEnabled(n > 0 and not self.busy())

    def _select_all_visible(self):
        self._rebuilding_table = True
        for row, it in enumerate(self._view_items):
            if not it.get("deletable", True):
                continue
            self._checked_keys.add(self._item_key(it))
            cell = self.table.item(row, self.COL_CHK)
            if cell is not None:
                cell.setCheckState(Qt.CheckState.Checked)
        self._rebuilding_table = False
        self._sync_delete_btn()

    def _clear_selection(self):
        self._rebuilding_table = True
        self._checked_keys.clear()
        for row in range(self.table.rowCount()):
            cell = self.table.item(row, self.COL_CHK)
            if cell is not None and (cell.flags() & Qt.ItemFlag.ItemIsUserCheckable):
                cell.setCheckState(Qt.CheckState.Unchecked)
        self._rebuilding_table = False
        self._sync_delete_btn()

    def _on_context_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if not (0 <= row < len(self._view_items)):
            return
        it = self._view_items[row]
        m = QMenu(self)
        a_del = m.addAction("在企鹅号删掉这一条…")
        a_del.setEnabled(bool(it.get("deletable", True)) and not self.busy())
        a_del.triggered.connect(lambda: self._delete_items([it]))
        m.addSeparator()
        m.addAction("复制标题", lambda: QApplication.clipboard().setText(it.get("title") or ""))
        if it.get("aid"):
            m.addAction("复制文章编号", lambda: QApplication.clipboard().setText(it.get("aid") or ""))
        if it.get("local_path") and os.path.exists(it["local_path"]):
            m.addAction("打开本地原片文件夹", lambda: self._reveal_local(it["local_path"]))
        if it.get("url"):
            m.addAction("在浏览器打开作品链接", lambda: self._open_url(it["url"]))
        m.exec(self.table.viewport().mapToGlobal(pos))

    def _reveal_local(self, p: str):
        import subprocess
        try:
            if os.path.isfile(p):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
            elif os.path.isdir(p):
                os.startfile(p)
        except Exception:
            pass

    def _open_url(self, u: str):
        import webbrowser
        try:
            webbrowser.open(u)
        except Exception:
            pass

    def delete_selected(self):
        items = self.selected_items()
        if not items or self.busy():
            return
        self._delete_items(items)

    def _delete_items(self, items: list[dict], *, deps=None):
        dlg = DeleteConfirmDialog(items, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        now = bj_now()
        md = f"{now.month}.{now.day}"
        self._set_busy(True, f"正在企鹅号删稿 0/{len(items)}…")
        wk = _DeleteWorker(
            self.st,
            self.rec,
            items,
            void_local=dlg.void_local(),
            pull_back=dlg.pull_back(),
            md=md,
            deps=deps,
        )
        self._del_wk = wk
        wk.prog.connect(self._on_del_prog)
        wk.done.connect(self._on_del_done)
        wk.start()

    def _on_del_prog(self, idx_i: int, total: int, row_res: dict):
        self.pbar.setRange(0, max(1, total))
        self.pbar.setValue(idx_i)
        mark = "成功" if row_res.get("ok") else "失败"
        self.lab_prog.setText(f"删稿进度 {idx_i}/{total} · [{row_res.get('nick')}] {mark}：{row_res.get('title', '')[:20]}")

    def _on_del_done(self, res: dict):
        self._del_wk = None
        self._set_busy(False)
        ok_aids = {(r["nick"], r["aid"], r["title"]) for r in (res.get("results") or []) if r.get("ok")}
        if ok_aids:
            self._all_items = [
                it for it in self._all_items
                if (it.get("nick"), it.get("aid"), it.get("title")) not in ok_aids
            ]
            self.load_items(self._all_items)
            if self.on_mutated:
                try:
                    self.on_mutated()
                except Exception:
                    pass

        ok_n, fail_n = int(res.get("ok") or 0), int(res.get("fail") or 0)
        warns = [r["local_warn"] for r in (res.get("results") or []) if r.get("local_warn")]
        fails = [f"[{r['nick']}] {r['title'][:22]}：{r['msg']}" for r in (res.get("results") or []) if not r.get("ok")]

        lines = [f"删稿结束：成功 {ok_n} 条，失败 {fail_n} 条。"]
        if fails:
            lines.append("\n失败明细（本地记录未改动）：")
            lines.extend(f"• {x}" for x in fails[:8])
        if warns:
            lines.append("\n本地同步提示：")
            lines.extend(f"• {x}" for x in warns[:6])
        if fail_n:
            QMessageBox.warning(self, "删稿结果", "\n".join(lines))
        else:
            QMessageBox.information(self, "删稿完成", "\n".join(lines))
