"""内置 AI 助手界面(用户 2026-11-26):
同时提供左侧全屏页与右侧可收起抽屉，共用同一个 AssistantHub（同一份对话历史与后台线程），
切页或收起抽屉都不会丢对话。
"""
from __future__ import annotations

import html as _html
import os
import re as _re
import time

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout,
                               QInputDialog, QLabel, QLineEdit, QMenu, QPlainTextEdit, QProgressBar, QPushButton,
                               QScrollArea, QSizePolicy, QSplitter, QStackedWidget, QTextBrowser, QVBoxLayout, QWidget)

from gui import theme as TH
from qe import aplog, assistant as A, autopilot as AP, redo


class _TaskWorker(QThread):
    progress = Signal(str)
    finished_ok = Signal(dict)
    finished_err = Signal(str)

    def __init__(self, agent: A.AssistantAgent, mode: str, arg, parent=None):
        super().__init__(parent)
        self.agent = agent
        self.mode = mode
        self.arg = arg
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        try:
            cb = lambda msg: self.progress.emit(str(msg))
            st = lambda: self._stop
            if self.mode == "ask":
                res = self.agent.ask(self.arg, on_progress=cb, stopped=st)
            elif self.mode == "quick":
                res = self.agent.run_quick(self.arg, on_progress=cb, stopped=st)
            elif self.mode == "action":
                res = self.agent.execute_action(self.arg, on_progress=cb, stopped=st)
            else:
                res = {"reply": "不支持的模式", "actions": [], "mutated": False}
            self.finished_ok.emit(res)
        except Exception as e:
            self.finished_err.emit(str(e))


class _VideoLedgerRow(QFrame):
    """单条视频完整留痕行：支持双击打开所在文件夹、右键打开文件夹/复制标题/复制参数。"""

    def __init__(self, v: dict, t: dict, on_open_dir, on_copy_title, on_delete_remote=None, parent=None):
        super().__init__(parent)
        self._v = v
        self._on_open_dir = on_open_dir
        self._on_copy_title = on_copy_title
        self._on_delete_remote = on_delete_remote
        self.setObjectName("logVidRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        st = v.get("status") or ""
        if st in ("失败", "结果不明"):
            bg = t["rows"]["red"]
        elif st == "跳过":
            bg = t["rows"]["yellow"]
        else:
            bg = t["card"]
        self.setStyleSheet(
            f"QFrame#logVidRow {{ background:{bg}; border:1px solid {t['line2']}; border-radius:10px; }}"
            f"QFrame#logVidRow:hover {{ border-color:{t['acc']}; }}"
        )

        # 构造鼠标悬停完整技术提示
        tip_lines = [f"标题：{v.get('title', '')}"]
        if v.get("orig_title"):
            tip_lines.append(f"原标题：{v['orig_title']}")
        if v.get("orig_res") or v.get("new_res"):
            tip_lines.append(f"分辨率：{v.get('orig_res') or '?'} → {v.get('new_res') or v.get('orig_res') or '?'}")
        if v.get("orig_kbps") or v.get("new_kbps"):
            tip_lines.append(f"码率：{v.get('orig_kbps') or '?'} kbps → {v.get('new_kbps') or v.get('orig_kbps') or '?'} kbps")
        if v.get("cq"):
            tip_lines.append(f"转码档位：CQ {v['cq']}")
        if v.get("path"):
            tip_lines.append(f"位置：{v['path']}")
        tip_lines.append("（双击直接打开所在文件夹，右键可复制标题）")
        self.setToolTip("\n".join(tip_lines))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(4)

        # 第一行：压缩标签 + 标题（含改名前后）+ 来源 + 结果状态 + 时间
        r1 = QHBoxLayout()
        r1.setSpacing(7)

        ck = v.get("comp_kind") or "direct"
        clab = v.get("comp_label") or "原片直发(未压)"
        if ck == "compressed":
            cfg, cbg = t["ok"], t["ok_bg"]
        elif ck == "lossless_vert":
            cfg, cbg = t["acc"], t["acc_bg"]
        else:
            cfg, cbg = t["dim"], t["soft"]
        badge = QLabel(clab)
        badge.setStyleSheet(
            f"color:{cfg}; background:{cbg}; border-radius:6px; padding:2px 7px; font-size:11px; font-weight:bold;"
        )
        r1.addWidget(badge)

        title_txt = v.get("title") or ""
        if v.get("orig_title") and v["orig_title"] != title_txt:
            t_html = (
                f"<b>{_html.escape(title_txt)}</b> "
                f"<span style='color:{t['dim']}; font-size:11px;'>（原：{_html.escape(v['orig_title'][:26])}）</span>"
            )
        else:
            t_html = f"<b>{_html.escape(title_txt)}</b>"
        lab_t = QLabel(t_html)
        lab_t.setWordWrap(True)
        lab_t.setStyleSheet(f"color:{t['tx']}; font-size:12px; background:transparent;")
        r1.addWidget(lab_t, 1)

        src_s = v.get("source") or "全自动"
        lab_src = QLabel(src_s)
        lab_src.setStyleSheet(
            f"color:{t['tx2']}; background:{t['soft']}; border-radius:5px; padding:1px 6px; font-size:10px;"
        )
        r1.addWidget(lab_src)

        if st == "已发":
            s_fg, s_bg, s_txt = t["ok"], t["ok_bg"], f"✓ 已发 {v.get('last_ts') or ''}".strip()
        elif st == "跳过":
            s_fg, s_bg, s_txt = t["warn"], t["warn_bg"], "跳过"
        elif st in ("失败", "结果不明"):
            s_fg, s_bg, s_txt = t["bad"], t["bad_bg"], st
        else:
            s_fg, s_bg, s_txt = t["acc"], t["acc_bg"], st or "处理中"
        lab_st = QLabel(s_txt)
        lab_st.setStyleSheet(
            f"color:{s_fg}; background:{s_bg}; border-radius:6px; padding:2px 7px; font-size:11px; font-weight:bold;"
        )
        r1.addWidget(lab_st)
        lay.addLayout(r1)

        # 第二行：前后体积 + 执行节点 + 耗时 + 剪片尾 + 画质参数 / 失败跳过原因
        meta_parts: list[str] = []
        ob, nb = int(v.get("orig_bytes") or 0), int(v.get("new_bytes") or 0)
        if v.get("converted") and ob > 0 and nb > 0:
            meta_parts.append(f"体积 {aplog.fmt_mb(ob)} → {aplog.fmt_mb(nb)}")
        elif nb > 0:
            meta_parts.append(f"体积 {aplog.fmt_mb(nb)}")
        elif ob > 0:
            meta_parts.append(f"体积 {aplog.fmt_mb(ob)}")

        wk_parts = []
        if v.get("converted"):
            vw = v.get("vert_worker") or "本机"
            vs = float(v.get("vert_sec") or 0)
            wk_parts.append(f"{vw}转码{f' {vs:.1f}s' if vs > 0 else ''}")
        if v.get("status") == "已发":
            pw = v.get("pub_worker") or "本机"
            ps = float(v.get("pub_sec") or 0)
            wk_parts.append(f"{pw}上传{f' {ps:.1f}s' if ps > 0 else ''}")
        if wk_parts:
            meta_parts.append(" · ".join(wk_parts))

        if float(v.get("outro_cut_sec") or 0) > 0:
            meta_parts.append(f"剪片尾 -{v['outro_cut_sec']:.1f}s")
        if v.get("rename_note"):
            meta_parts.append(str(v["rename_note"]))

        # 画质参数明细（分辨率 / 码率 / CQ）
        tech_parts = []
        if v.get("orig_res"):
            tech_parts.append(f"{v['orig_res']}→{v['new_res']}" if (v.get("new_res") and v["new_res"] != v["orig_res"]) else v["orig_res"])
        if v.get("orig_kbps"):
            if v.get("new_kbps") and v.get("converted"):
                tech_parts.append(f"{v['orig_kbps']}k→{v['new_kbps']}k")
            else:
                tech_parts.append(f"{v['orig_kbps']}k")
        if v.get("cq"):
            tech_parts.append(f"CQ{v['cq']}")
        if tech_parts:
            meta_parts.append(" ".join(tech_parts))

        if v.get("reason"):
            meta_parts.append(f"原因：{v['reason']}")

        if meta_parts:
            lab_m = QLabel("  ·  ".join(meta_parts))
            lab_m.setWordWrap(True)
            m_col = t["bad"] if st in ("失败", "结果不明") else (t["warn"] if st == "跳过" else t["dim"])
            lab_m.setStyleSheet(f"color:{m_col}; font-size:11px; background:transparent;")
            lay.addWidget(lab_m)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._on_open_dir(self._v)
        super().mouseDoubleClickEvent(e)

    def contextMenuEvent(self, e):
        m = QMenu(self)
        a_dir = m.addAction("打开所在文件夹")
        a_dir.setEnabled(bool(self._v.get("path")))
        a_dir.triggered.connect(lambda: self._on_open_dir(self._v))
        a_cp = m.addAction("复制视频标题")
        a_cp.triggered.connect(lambda: self._on_copy_title(self._v.get("title") or ""))
        if self._v.get("orig_title"):
            a_cpo = m.addAction("复制原标题")
            a_cpo.triggered.connect(lambda: self._on_copy_title(self._v.get("orig_title") or ""))
        if self._v.get("status") == "已发" and self._on_delete_remote is not None:
            m.addSeparator()
            a_del = m.addAction("在企鹅号删掉这条…")
            a_del.triggered.connect(lambda: self._on_delete_remote(self._v))
        m.exec(e.globalPos())


class _AccountLedgerCard(QFrame):
    """按账号折叠的汇总卡片：默认收起显示一行总览，点击展开按需渲染该号每条视频明细。"""

    def __init__(self, group: dict, expanded: bool, t: dict, on_toggle, on_open_dir, on_copy_title, on_delete_remote=None, parent=None):
        super().__init__(parent)
        self._group = group
        self._expanded = expanded
        self._t = t
        self._on_toggle = on_toggle
        self._on_open_dir = on_open_dir
        self._on_copy_title = on_copy_title
        self._on_delete_remote = on_delete_remote
        self._built_body = False
        self.setObjectName("logAccCard")
        self.setStyleSheet(
            f"QFrame#logAccCard {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:12px; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 9, 12, 9)
        root.setSpacing(8)

        # 顶部可点击汇总条
        hdr = QFrame()
        hdr.setCursor(Qt.CursorShape.PointingHandCursor)
        hdr.setStyleSheet("background:transparent;")
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)

        self.lab_arrow = QLabel("▾" if expanded else "▸")
        self.lab_arrow.setFixedWidth(14)
        self.lab_arrow.setStyleSheet(f"color:{t['dim']}; font-size:13px; font-weight:bold;")
        hl.addWidget(self.lab_arrow)

        lab_acc = QLabel(f"<b>{_html.escape(group['account'])}</b>")
        lab_acc.setStyleSheet(f"color:{t['tx']}; font-size:13px;")
        hl.addWidget(lab_acc)

        def _pill(txt: str, fg: str, bg: str):
            p = QLabel(txt)
            p.setStyleSheet(f"color:{fg}; background:{bg}; border-radius:6px; padding:2px 7px; font-size:11px; font-weight:bold;")
            hl.addWidget(p)

        _pill(f"共 {group['total']} 条", t["tx2"], t["soft"])
        if group["published"]:
            _pill(f"已发 {group['published']}", t["ok"], t["ok_bg"])
        if group["compressed"]:
            _pill(f"大幅压缩 {group['compressed']}", t["ok"], t["ok_bg"])
        if group["lossless_vert"]:
            _pill(f"保真转竖屏 {group['lossless_vert']}", t["acc"], t["acc_bg"])
        if group["direct"]:
            _pill(f"原片直发 {group['direct']}", t["dim"], t["soft"])
        if group["saved_bytes"] > 0:
            _pill(f"省 {aplog.fmt_mb(group['saved_bytes'])}", t["ok"], t["ok_bg"])
        if group["problems"]:
            _pill(f"异常/跳过 {group['problems']}", t["bad"], t["bad_bg"])
        hl.addStretch(1)
        if group.get("last_ts"):
            lt = QLabel(group["last_ts"])
            lt.setStyleSheet(f"color:{t['dim']}; font-size:11px;")
            hl.addWidget(lt)

        hdr.mousePressEvent = self._clicked_header
        root.addWidget(hdr)

        self.body = QWidget()
        self.body.setStyleSheet("background:transparent;")
        self.body_lay = QVBoxLayout(self.body)
        self.body_lay.setContentsMargins(16, 2, 0, 2)
        self.body_lay.setSpacing(6)
        self.body.setVisible(expanded)
        root.addWidget(self.body)
        if expanded:
            self._ensure_body()

    def _ensure_body(self):
        if self._built_body:
            return
        self._built_body = True
        for v in self._group["videos"]:
            self.body_lay.addWidget(_VideoLedgerRow(v, self._t, self._on_open_dir, self._on_copy_title, self._on_delete_remote))

    def _clicked_header(self, _e):
        self._expanded = not self._expanded
        self.lab_arrow.setText("▾" if self._expanded else "▸")
        if self._expanded:
            self._ensure_body()
        self.body.setVisible(self._expanded)
        self._on_toggle(self._group["account"], self._expanded)


class AutopilotLogDialog(QDialog):
    """运行留痕驾驶舱窗口（2026-12-22 升级）：
    - 默认「按账号折叠账本」（全自动 + 16 个号手动统一入账），清晰标出「大幅压缩 / 保真转竖屏 / 原片直发(未压)」、前后体积、分工耗时、画质参数；
    - 顶部 4 枚总账 KPI 卡 + 压缩状态胶囊筛选 + 一键展开/收起 + 双击/右键打开文件夹或复制标题；
    - 右上可随时切回「原始时间线」并保留空巡检折叠与只看异常筛选。"""
    LEVEL_FILTERS = (
        ("all", "全部"),
        ("ok", "成功"),
        ("skip", "跳过"),
        ("err", "异常/警告"),
    )
    COMP_FILTERS = (
        ("all", "全部"),
        ("compressed", "大幅压缩"),
        ("lossless_vert", "保真转竖屏"),
        ("direct", "原片直发"),
        ("problem", "仅看异常/跳过"),
    )

    def __init__(self, day_iso: str = "", parent=None, *, st=None, rec=None, on_mutated=None):
        super().__init__(parent)
        self.setWindowTitle("运行留痕账本")
        self.resize(1060, 690)
        self._st = st
        self._rec = rec
        self._on_mutated = on_mutated
        self._view_mode = "accounts"   # accounts | timeline
        self._comp_filter = "all"
        self._lvl_filter = "all"
        self._expanded_accounts: set[str] = set()  # 默认全部收起
        self._visible_accounts: list[str] = []
        self._stat_tiles: dict[str, tuple[QFrame, QLabel, QLabel, str]] = {}
        self._stat_subs: dict[str, QLabel] = {}

        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 14)
        v.setSpacing(10)

        # 1. 顶栏：标题 + 日期切换 + 视图切换（按账号账本 / 原始时间线）+ 实时刷新 + 打开原文件
        head = QHBoxLayout()
        head.setSpacing(8)
        self.lab_head = QLabel("运行留痕账本")
        self.lab_head.setObjectName("pageTitle")
        head.addWidget(self.lab_head)

        self.c_day = QComboBox()
        self.c_day.setMinimumWidth(125)
        days = aplog.list_days(30)
        want_day = (day_iso or "").strip() or (days[0] if days else aplog.log_path().stem)
        if want_day and want_day not in days:
            days = [want_day] + days
        for d in days:
            self.c_day.addItem(d, d)
        idx = self.c_day.findData(want_day)
        if idx >= 0:
            self.c_day.setCurrentIndex(idx)
        self.c_day.currentIndexChanged.connect(lambda _i: self.reload(force=True))
        head.addWidget(self.c_day)

        self.b_mode_acc = QPushButton("按账号账本")
        self.b_mode_acc.setCheckable(True)
        self.b_mode_acc.setChecked(True)
        self.b_mode_acc.setObjectName("logLvlBtn")
        self.b_mode_acc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_mode_acc.clicked.connect(lambda: self._set_view_mode("accounts"))
        head.addWidget(self.b_mode_acc)

        self.b_mode_tl = QPushButton("原始时间线")
        self.b_mode_tl.setCheckable(True)
        self.b_mode_tl.setChecked(False)
        self.b_mode_tl.setObjectName("logLvlBtn")
        self.b_mode_tl.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_mode_tl.clicked.connect(lambda: self._set_view_mode("timeline"))
        head.addWidget(self.b_mode_tl)

        head.addStretch(1)

        self.k_live = QCheckBox("实时刷新")
        self.k_live.setChecked(True)
        self.k_live.toggled.connect(self._toggle_live)
        head.addWidget(self.k_live)

        b_ref = QPushButton("刷新")
        b_ref.setObjectName("pill")
        b_ref.setCursor(Qt.CursorShape.PointingHandCursor)
        b_ref.clicked.connect(lambda: self.reload(force=True))
        head.addWidget(b_ref)

        b_open = QPushButton("打开原文件")
        b_open.setObjectName("pill")
        b_open.setCursor(Qt.CursorShape.PointingHandCursor)
        b_open.clicked.connect(self._open_file)
        head.addWidget(b_open)
        v.addLayout(head)

        # 2. 顶部 4 枚总账 KPI 卡片（保留 published/processed/skipped/errors 键兼容）
        sr = QHBoxLayout()
        sr.setSpacing(10)
        for key, lbl, tone in (
            ("published", "已发布成功", "ok"),
            ("processed", "转竖屏 / 省体积", "acc"),
            ("workers", "本机 / 子端分工", "ok"),
            ("skipped", "异常 / 拦截跳过", "warn"),
        ):
            box = QFrame()
            box.setObjectName("logStatBox")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(13, 9, 13, 9)
            bl.setSpacing(3)
            top_r = QHBoxLayout()
            top_r.setSpacing(8)
            lv = QLabel("0")
            ll = QLabel(lbl)
            top_r.addWidget(lv)
            top_r.addWidget(ll)
            top_r.addStretch(1)
            bl.addLayout(top_r)
            lsub = QLabel("")
            lsub.setObjectName("muted")
            bl.addWidget(lsub)
            sr.addWidget(box, 1)
            self._stat_tiles[key] = (box, lv, ll, tone)
            self._stat_subs[key] = lsub
        v.addLayout(sr)

        # 3. 筛选栏卡片：按视图自动切换对应胶囊 + 公共搜索框
        self.filter_bar = QFrame()
        self.filter_bar.setObjectName("logFilterBar")
        fl = QHBoxLayout(self.filter_bar)
        fl.setContentsMargins(12, 8, 12, 8)
        fl.setSpacing(8)

        # 账本视图筛选胶囊
        self._comp_wrap = QWidget()
        self._comp_wrap.setStyleSheet("background:transparent;")
        cwl = QHBoxLayout(self._comp_wrap)
        cwl.setContentsMargins(0, 0, 0, 0)
        cwl.setSpacing(6)
        self._comp_btns: dict[str, QPushButton] = {}
        for k, lab in self.COMP_FILTERS:
            b = QPushButton(lab)
            b.setCheckable(True)
            b.setChecked(k == "all")
            b.setObjectName("logLvlBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, ck=k: self._set_comp_filter(ck))
            cwl.addWidget(b)
            self._comp_btns[k] = b
        self.b_exp_all = QPushButton("全部展开")
        self.b_exp_all.setObjectName("pill")
        self.b_exp_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_exp_all.clicked.connect(self._expand_all)
        cwl.addWidget(self.b_exp_all)
        self.b_col_all = QPushButton("全部收起")
        self.b_col_all.setObjectName("pill")
        self.b_col_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_col_all.clicked.connect(self._collapse_all)
        cwl.addWidget(self.b_col_all)
        fl.addWidget(self._comp_wrap)

        # 时间线视图筛选胶囊
        self._tl_wrap = QWidget()
        self._tl_wrap.setStyleSheet("background:transparent;")
        twl = QHBoxLayout(self._tl_wrap)
        twl.setContentsMargins(0, 0, 0, 0)
        twl.setSpacing(6)
        self._lvl_btns: dict[str, QPushButton] = {}
        for k, lab in self.LEVEL_FILTERS:
            b = QPushButton(lab)
            b.setCheckable(True)
            b.setChecked(k == "all")
            b.setObjectName("logLvlBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, lk=k: self._set_level_filter(lk))
            twl.addWidget(b)
            self._lvl_btns[k] = b
        self.k_err = QCheckBox("只看异常 / 失败 / 跳过")
        self.k_err.toggled.connect(self._on_k_err_toggled)
        twl.addWidget(self.k_err)
        self.k_fold = QCheckBox("折叠空巡检")
        self.k_fold.setChecked(True)
        self.k_fold.setToolTip("把连续多轮「无新落稳视频」的静默巡检合并成一行，重要记录一目了然")
        self.k_fold.toggled.connect(lambda _c: self.reload(force=True))
        twl.addWidget(self.k_fold)
        self._tl_wrap.setVisible(False)
        fl.addWidget(self._tl_wrap)

        fl.addStretch(1)

        self.ed_acc = QLineEdit()
        self.ed_acc.setObjectName("search")
        self.ed_acc.setPlaceholderText("按账号或标题关键词筛选…")
        self.ed_acc.setFixedWidth(220)
        self.ed_acc.textChanged.connect(lambda _t: self.reload(force=True))
        fl.addWidget(self.ed_acc)
        v.addWidget(self.filter_bar)

        # 4. 主内容切换区：Page 0 按账号折叠账本 / Page 1 原始时间线
        self.stack = QStackedWidget()

        self.acc_scroll = QScrollArea()
        self.acc_scroll.setWidgetResizable(True)
        self.acc_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.acc_box = QWidget()
        self.acc_lay = QVBoxLayout(self.acc_box)
        self.acc_lay.setContentsMargins(2, 2, 2, 6)
        self.acc_lay.setSpacing(8)
        self.acc_lay.addStretch(1)
        self.acc_scroll.setWidget(self.acc_box)
        self.stack.addWidget(self.acc_scroll)

        self.ed_log = QTextBrowser()
        self.ed_log.setObjectName("logTimeline")
        self.ed_log.setOpenLinks(False)
        self.ed_log.setLineWrapMode(QTextBrowser.LineWrapMode.WidgetWidth)
        self.stack.addWidget(self.ed_log)

        self.stack.setCurrentIndex(0)
        v.addWidget(self.stack, 1)

        # 5. 底栏
        bot = QHBoxLayout()
        self.lab_info = QLabel("")
        self.lab_info.setObjectName("muted")
        self.lab_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bot.addWidget(self.lab_info, 1)
        b_close = QPushButton("关闭")
        b_close.setObjectName("primary")
        b_close.setCursor(Qt.CursorShape.PointingHandCursor)
        b_close.clicked.connect(self.accept)
        bot.addWidget(b_close)
        v.addLayout(bot)

        self._last_sig = None
        self._apply_style()
        self._live_timer = QTimer(self)
        self._live_timer.setInterval(1500)
        self._live_timer.timeout.connect(lambda: self.reload(force=False))
        self._live_timer.start()
        self.reload(force=True)

    def _apply_style(self):
        t = TH.cur()
        tone_map = {
            "ok": (t["ok"], t["ok_bg"]),
            "acc": (t["acc"], t["acc_bg"]),
            "warn": (t["warn"], t["warn_bg"]),
            "bad": (t["bad"], t["bad_bg"]),
        }
        for k, (box, lv, ll, tone) in self._stat_tiles.items():
            fg, bg = tone_map[tone]
            box.setStyleSheet(f"QFrame#logStatBox {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:12px; }}")
            lv.setStyleSheet(f"color:{fg}; background:{bg}; border-radius:8px; padding:2px 9px; font-size:15px; font-weight:bold;")
            ll.setStyleSheet(f"color:{t['tx2']}; font-size:12px; font-weight:bold; background:transparent;")
            self._stat_subs[k].setStyleSheet(f"color:{t['dim']}; font-size:11px; background:transparent;")
        self.filter_bar.setStyleSheet(
            f"QFrame#logFilterBar {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:12px; }}"
        )
        pill_ss = (
            f"QPushButton#logLvlBtn {{ background:{t['soft']}; border:none; border-radius:13px; padding:4px 12px; font-size:12px; color:{t['tx2']}; }}"
            f"QPushButton#logLvlBtn:hover {{ background:{t['soft_h']}; }}"
            f"QPushButton#logLvlBtn:checked {{ background:{t['acc']}; color:#ffffff; font-weight:bold; }}"
        )
        for b in (*self._lvl_btns.values(), *self._comp_btns.values(), self.b_mode_acc, self.b_mode_tl):
            b.setStyleSheet(pill_ss)
        self.ed_log.setStyleSheet(
            f"QTextBrowser#logTimeline {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:14px; padding:6px; }}"
        )

    def _set_view_mode(self, mode: str):
        self._view_mode = mode
        is_acc = (mode == "accounts")
        self.b_mode_acc.setChecked(is_acc)
        self.b_mode_tl.setChecked(not is_acc)
        self._comp_wrap.setVisible(is_acc)
        self._tl_wrap.setVisible(not is_acc)
        self.stack.setCurrentIndex(0 if is_acc else 1)
        self.reload(force=True)

    def _set_comp_filter(self, ck: str):
        self._comp_filter = ck
        for k, b in self._comp_btns.items():
            b.setChecked(k == ck)
        self.reload(force=True)

    def _expand_all(self):
        self._expanded_accounts = set(self._visible_accounts)
        self.reload(force=True)

    def _collapse_all(self):
        self._expanded_accounts.clear()
        self.reload(force=True)

    def _on_acc_toggled(self, acc: str, is_open: bool):
        if is_open:
            self._expanded_accounts.add(acc)
        else:
            self._expanded_accounts.discard(acc)

    def _open_video_dir(self, v: dict):
        p = str(v.get("path") or "").strip()
        if not p:
            self.lab_info.setText("这条记录没有保存文件路径（历史旧日志）")
            return
        target = p if os.path.isdir(p) else os.path.dirname(p)
        if os.path.isfile(p):
            try:
                import subprocess as _sp
                _sp.Popen(["explorer", "/select,", os.path.normpath(p)])
                return
            except OSError:
                pass
        if target and os.path.isdir(target):
            try:
                os.startfile(target)
                return
            except OSError:
                pass
        self.lab_info.setText(f"文件夹已不存在：{target or p}")

    def _copy_title(self, text: str):
        if text:
            QApplication.clipboard().setText(text)
            self.lab_info.setText(f"已复制标题：{text[:40]}")

    def _delete_remote_video(self, v: dict):
        if self._st is None or self._rec is None:
            return
        from gui.remote_tab import confirm_and_delete_single
        def _done(_res):
            if self._on_mutated:
                try:
                    self._on_mutated()
                except Exception:
                    pass
            self.reload(force=True)
        confirm_and_delete_single(
            self,
            self._st,
            self._rec,
            {"account": v.get("account") or "", "title": v.get("title") or "", "time": v.get("last_ts") or "", "path": v.get("path") or ""},
            nick_fallback=v.get("account") or "",
            on_done=_done,
        )

    def _set_level_filter(self, lk: str):
        self._lvl_filter = lk
        for k, b in self._lvl_btns.items():
            b.setChecked(k == lk)
        if lk != "all" and self.k_err.isChecked():
            self.k_err.blockSignals(True)
            self.k_err.setChecked(False)
            self.k_err.blockSignals(False)
        self.reload(force=True)

    def _on_k_err_toggled(self, on: bool):
        if on:
            self._lvl_filter = "all"
            for k, b in self._lvl_btns.items():
                b.setChecked(k == "all")
        self.reload(force=True)

    def _toggle_live(self, on: bool):
        if on:
            self._live_timer.start()
        else:
            self._live_timer.stop()

    def closeEvent(self, e):
        if self._live_timer.isActive():
            self._live_timer.stop()
        super().closeEvent(e)

    def _clear_acc_lay(self):
        while self.acc_lay.count():
            it = self.acc_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _render_account_cards(self, ledger: dict, query: str):
        t = TH.cur()
        self._clear_acc_lay()
        q = query.casefold()
        cf = self._comp_filter
        shown_groups: list[dict] = []
        shown_vids = 0
        for g in ledger["groups"]:
            acc_match = bool(q and q in g["account"].casefold())
            vids = []
            for v in g["videos"]:
                if cf == "compressed" and v["comp_kind"] != "compressed":
                    continue
                if cf == "lossless_vert" and v["comp_kind"] != "lossless_vert":
                    continue
                if cf == "direct" and v["comp_kind"] != "direct":
                    continue
                if cf == "problem" and v["status"] not in ("跳过", "失败", "结果不明"):
                    continue
                if q and not acc_match:
                    hay = f"{v.get('title', '')} {v.get('orig_title', '')} {v.get('reason', '')} {v.get('vert_worker', '')}".casefold()
                    if q not in hay:
                        continue
                vids.append(v)
            if not vids:
                continue
            shown_vids += len(vids)
            fg = dict(g)
            fg["videos"] = vids
            fg["total"] = len(vids)
            fg["published"] = sum(1 for x in vids if x["status"] == "已发")
            fg["compressed"] = sum(1 for x in vids if x["comp_kind"] == "compressed")
            fg["lossless_vert"] = sum(1 for x in vids if x["comp_kind"] == "lossless_vert")
            fg["direct"] = sum(1 for x in vids if x["comp_kind"] == "direct")
            fg["problems"] = sum(1 for x in vids if x["status"] in ("跳过", "失败", "结果不明"))
            fg["saved_bytes"] = sum(x["saved_bytes"] for x in vids if x["saved_bytes"] > 0)
            shown_groups.append(fg)

        self._visible_accounts = [g["account"] for g in shown_groups]
        if not shown_groups:
            empty_msg = (
                "当前筛选条件下没有匹配的视频记录。"
                if (cf != "all" or q)
                else "这一天还没有全自动或手动发布/转竖屏留痕记录。"
            )
            lab = QLabel(empty_msg)
            lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lab.setStyleSheet(f"color:{t['dim']}; padding:48px 16px; font-size:13px;")
            self.acc_lay.addWidget(lab)
        else:
            for g in shown_groups:
                is_open = g["account"] in self._expanded_accounts
                del_cb = self._delete_remote_video if (self._st is not None and self._rec is not None) else None
                card = _AccountLedgerCard(
                    g, is_open, t, self._on_acc_toggled, self._open_video_dir, self._copy_title, del_cb
                )
                self.acc_lay.addWidget(card)
        self.acc_lay.addStretch(1)
        return len(shown_groups), shown_vids

    def _render_html(self, rows: list[dict]) -> str:
        t = TH.cur()
        if not rows:
            empty_msg = (
                "当前筛选条件下没有匹配记录。"
                if (self.k_err.isChecked() or self._lvl_filter != "all" or self.ed_acc.text().strip())
                else "这一天还没有全自动运行留痕记录。"
            )
            return (
                f"<div style='padding:40px 16px; text-align:center; color:{t['dim']}; font-size:13px;'>"
                f"{_html.escape(empty_msg)}</div>"
            )

        lvl_style = {
            "OK": (t["ok"], t["ok_bg"], "transparent"),
            "SKIP": (t["warn"], t["warn_bg"], t["rows"]["yellow"]),
            "WARN": (t["warn"], t["warn_bg"], t["rows"]["orange"]),
            "ERROR": (t["bad"], t["bad_bg"], t["rows"]["red"]),
            "FAIL": (t["bad"], t["bad_bg"], t["rows"]["red"]),
            "FOLD": (t["dim"], t["soft"], t["alt"]),
            "INFO": (t["acc"], t["acc_bg"], "transparent"),
        }
        trs = []
        for idx, r in enumerate(rows):
            lvl = r.get("level") or "INFO"
            fg, bg, row_bg = lvl_style.get(lvl, (t["tx2"], t["soft"], "transparent"))
            if row_bg == "transparent" and idx % 2 == 1:
                row_bg = t["alt"]
            ts = _html.escape(r.get("time") or "")
            stg = _html.escape(r.get("stage") or "日志")
            acc = _html.escape(r.get("account") or "系统")
            acc_col = t["tx"] if r.get("account") else t["dim"]
            msg_raw = r.get("message") or ""
            msg_esc = _html.escape(msg_raw)
            msg_esc = _re.sub(
                r"（(article_id=[^）]+)）",
                rf" <span style='color:{t['dim']}; font-size:11px;'>(\1)</span>",
                msg_esc,
            )
            msg_style = f"color:{t['dim']}; font-style:italic;" if lvl == "FOLD" else f"color:{t['tx']};"
            trs.append(
                f"<tr style='background:{row_bg};'>"
                f"<td style='padding:7px 8px; border-bottom:1px solid {t['line2']}; color:{t['dim']}; font-size:11px; white-space:nowrap;' width='82'>{ts}</td>"
                f"<td style='padding:7px 6px; border-bottom:1px solid {t['line2']}; white-space:nowrap;' width='78'>"
                f"<span style='background:{bg}; color:{fg}; padding:2px 7px; border-radius:6px; font-size:11px; font-weight:bold;'>{stg}</span></td>"
                f"<td style='padding:7px 8px; border-bottom:1px solid {t['line2']}; color:{acc_col}; font-size:12px; font-weight:bold; white-space:nowrap;' width='115'>{acc}</td>"
                f"<td style='padding:7px 8px; border-bottom:1px solid {t['line2']}; font-size:12px; line-height:1.45; {msg_style}'>{msg_esc}</td>"
                f"</tr>"
            )
        return (
            f"<html><body style='margin:0; padding:0; font-family:\"Microsoft YaHei UI\",\"Microsoft YaHei\"; background:{t['card']}; color:{t['tx']};'>"
            f"<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;'>"
            + "".join(trs)
            + "</table></body></html>"
        )

    def reload(self, force: bool = True):
        day = str(self.c_day.currentData() or "")
        err_on = self.k_err.isChecked()
        fold_on = self.k_fold.isChecked()
        acc_q = self.ed_acc.text().strip()

        ep = aplog.events_path(day)
        lp = aplog.log_path(day)
        ep_sig = (ep.stat().st_size, ep.stat().st_mtime) if ep.is_file() else (0, 0.0)
        lp_sig = (lp.stat().st_size, lp.stat().st_mtime) if lp.is_file() else (0, 0.0)
        sig = (day, self._view_mode, self._comp_filter, err_on, self._lvl_filter, fold_on, acc_q, ep_sig, lp_sig)
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig

        # 1) 加载结构化账本 + 原始日志（保持时间线始终就绪）
        ledger = aplog.load_video_ledger(day)
        all_res = aplog.read(day, errors_only=False, account="", limit=2000)
        full_sum = aplog.summarize_and_fold(all_res["lines"], fold_empty=False)
        st_d = full_sum["stats"]
        kpi = ledger["kpi"]

        pub_n = max(int(kpi["published"]), int(st_d.get("published", 0)))
        vert_tot = int(kpi["compressed"] + kpi["lossless_vert"])
        proc_n = vert_tot if vert_tot > 0 else int(st_d.get("processed", 0))
        skip_n = max(int(kpi["problems"]), int(st_d.get("skipped", 0)))

        self._stat_tiles["published"][1].setText(str(pub_n))
        self._stat_subs["published"].setText(
            f"全自动 {kpi['auto_count']} · 手动 {kpi['manual_count']}" if (kpi["auto_count"] or kpi["manual_count"]) else "今日暂无记录"
        )
        self._stat_tiles["processed"][1].setText(str(proc_n))
        saved_s = f"累计省 {aplog.fmt_mb(kpi['saved_bytes'])}" if kpi["saved_bytes"] > 0 else "暂无明显压缩体积"
        self._stat_subs["processed"].setText(f"{saved_s} · 大幅压 {kpi['compressed']} / 保真 {kpi['lossless_vert']}")

        loc_n, rem_n = int(kpi["local_vert"]), int(kpi["remote_vert"])
        self._stat_tiles["workers"][1].setText(f"{loc_n} / {rem_n}")
        rem_sorted = sorted(kpi["remote_names"].items(), key=lambda x: -x[1])
        rem_detail = "、".join(f"{n}{c}条" for n, c in rem_sorted[:3])
        self._stat_subs["workers"].setText(
            f"子端：{rem_detail}" if rem_detail else f"原片直发(未压) {kpi['direct']} 条"
        )

        self._stat_tiles["skipped"][1].setText(str(skip_n))
        self._stat_subs["skipped"].setText(f"拦截跳过 {st_d.get('skipped', 0)} · 警告/失败 {st_d.get('errors', 0)}")

        # 2) 刷新时间线文本（确保切页即显且兼容历史测试）
        res = aplog.read(day, errors_only=err_on, account=acc_q, limit=1500)
        self._cur_path = ledger["events_path"] if (self._view_mode == "accounts" and ep.is_file()) else res["path"]
        folded = aplog.summarize_and_fold(res["lines"], fold_empty=fold_on)
        rows = folded["rows"]
        if self._lvl_filter == "ok":
            rows = [r for r in rows if r["level"] == "OK"]
        elif self._lvl_filter == "skip":
            rows = [r for r in rows if r["level"] == "SKIP"]
        elif self._lvl_filter == "err":
            rows = [r for r in rows if r["level"] in ("ERROR", "FAIL", "WARN")]
        self.ed_log.setHtml(self._render_html(rows))
        if self._view_mode == "timeline":
            QTimer.singleShot(0, self._scroll_bottom)

        # 3) 刷新按账号折叠卡片
        n_acc, n_vid = self._render_account_cards(ledger, acc_q)
        self.acc_box.adjustSize()
        if self._view_mode == "accounts":
            self.lab_info.setText(
                f"共 {n_acc} 个账号 · {n_vid} 条视频（点账号标题展开明细，双击视频打开文件夹，右键可复制标题）"
            )
        else:
            fold_note = f"（已折叠 {folded['folded_count']} 条空巡检）" if folded["folded_count"] else ""
            self.lab_info.setText(
                f"共 {res['total_lines']} 行，当前显示 {len(rows)} 条{fold_note} · {res['path']}"
            )

    def _scroll_bottom(self):
        sb = self.ed_log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _open_file(self):
        import os
        p = getattr(self, "_cur_path", "")
        if p and os.path.isfile(p):
            try:
                os.startfile(p)
            except OSError:
                pass


_STAGE_MAP = {"①": 1, "②": 2, "③": 3, "④": 4, "⑤": 5, "⑥": 6}


class AssistantHub(QObject):
    """全屏页与右侧抽屉共用的对话中心与 16 号实时看板状态源。"""
    message_added = Signal(object)
    cleared = Signal()
    card_updated = Signal()
    watch_status_changed = Signal(object)
    live_changed = Signal(object)
    accounts_changed = Signal(object)
    _live_log_sig = Signal(str, str, str)
    _acc_event_sig = Signal(object)
    _task_event_sig = Signal(object)
    _ext_start_sig = Signal(str, int)
    _ext_done_sig = Signal(str, object, str)
    _edu_ready_sig = Signal(str, int)
    key_alert = Signal(str)
    status_changed = Signal(str)
    busy_changed = Signal(bool)
    data_changed = Signal()

    def __init__(self, st, rec, owner: QWidget | None = None, chat_fn=None, deps: dict | None = None):
        super().__init__(owner)
        self.st = st
        self.rec = rec
        self.owner = owner
        self.agent = A.AssistantAgent(st, rec, chat_fn=chat_fn, deps=deps)
        self.messages: list[dict] = []
        self._worker: _TaskWorker | None = None
        self._next_tick_at: float = 0.0
        self._live_active: bool = False
        self._ext_runs: int = 0
        self._live_stage: int = 0
        self._live_headline: str = ""
        self._live_lines: list[str] = []
        self._live_started_at: float = 0.0
        self._live_phase: dict = {"stage_idx": 1, "label": "准备中", "done": 0, "total": 0, "unit": "条"}
        self._live_last_emit: float = 0.0
        self._active_tasks: dict[str, dict] = {}
        self._last_done: dict | None = None
        self._hb_tick: int = 0
        self._acc_map: dict[str, dict] = {}
        self._acc_order: list[str] = []
        self._all_logs: list[str] = []
        self._acc_logs: dict[str, list[str]] = {}
        self._live_log_sig.connect(self._on_live_log)
        self._acc_event_sig.connect(self._on_acc_event)
        self._task_event_sig.connect(self._on_task_event)
        self._ext_start_sig.connect(self._on_ext_start)
        self._ext_done_sig.connect(self._on_ext_done)
        self._edu_ready_sig.connect(self._on_edu_ready)
        self._watch_timer = QTimer(self)
        self._watch_timer.setInterval(1000)
        self._watch_timer.timeout.connect(self._on_watch_second)
        self._hb_timer = QTimer(self)
        self._hb_timer.setInterval(1000)
        self._hb_timer.timeout.connect(self._on_hb_second)

    def _aplog_listener(self, line: str, stage: str, _level: str, acc: str, _msg: str):
        if self._live_active:
            self._live_log_sig.emit(line, stage, acc or "")

    def _acc_listener(self, ev: dict):
        self._acc_event_sig.emit(dict(ev))

    def _task_listener(self, ev: dict):
        if self._live_active:
            self._task_event_sig.emit(dict(ev))

    def _emit_live(self, force: bool = False):
        """高并发阶段（12 路检查 / 18 路转竖屏）事件极密，250ms 合并节流，防止主线程被 UI 信号打满卡顿。"""
        now = time.monotonic()
        if force or (now - self._live_last_emit) >= 0.25:
            self._live_last_emit = now
            self.live_changed.emit(self.live_info())

    def _on_hb_second(self):
        if not self._live_active:
            self._hb_timer.stop()
            return
        self._hb_tick += 1
        self.live_changed.emit(self.live_info())

    def _on_task_event(self, ev: dict):
        if not self._live_active or not isinstance(ev, dict):
            return
        now = time.monotonic()
        op = str(ev.get("op") or "")
        if op == "reset":
            self._active_tasks.clear()
            self._last_done = None
        elif op == "phase":
            s_idx = int(ev.get("stage_idx") or 0)
            if s_idx:
                self._live_stage = max(self._live_stage, s_idx)
            self._live_phase = {
                "stage_idx": s_idx or self._live_stage or 1,
                "label": str(ev.get("label") or "处理中"),
                "done": int(ev.get("done") or 0),
                "total": int(ev.get("total") or 0),
                "unit": str(ev.get("unit") or "条"),
            }
        elif op == "start":
            tid = str(ev.get("id") or "")
            if tid:
                self._active_tasks[tid] = {
                    "id": tid,
                    "stage": str(ev.get("stage") or "处理中"),
                    "tone": str(ev.get("tone") or "acc"),
                    "account": str(ev.get("account") or ""),
                    "title": str(ev.get("title") or ""),
                    "metric": str(ev.get("metric") or ""),
                    "pct": ev.get("pct"),
                    "started_at": now,
                    "stage_started_at": now,
                    "wait_max": int(ev.get("wait_max") or 0),
                }
        elif op == "update":
            tid = str(ev.get("id") or "")
            cur = self._active_tasks.get(tid)
            if cur is not None:
                old_stg = cur.get("stage")
                new_stg = str(ev.get("stage") or old_stg)
                if new_stg != old_stg:
                    cur["stage_started_at"] = now
                cur["stage"] = new_stg
                if ev.get("tone"):
                    cur["tone"] = str(ev["tone"])
                if "metric" in ev:
                    cur["metric"] = str(ev.get("metric") or "")
                if "pct" in ev:
                    cur["pct"] = ev.get("pct")
                if "wait_max" in ev:
                    cur["wait_max"] = int(ev.get("wait_max") or 0)
        elif op == "done":
            tid = str(ev.get("id") or "")
            self._active_tasks.pop(tid, None)
            self._last_done = {
                "account": str(ev.get("account") or ""),
                "title": str(ev.get("title") or ""),
                "summary": str(ev.get("summary") or "已完成"),
                "at": now,
            }
        force_e = (op == "reset") or (op == "done" and not self._active_tasks) or (op == "phase" and self._live_phase.get("done") == self._live_phase.get("total"))
        self._emit_live(force=force_e)

    def _stage_from_text(self, text: str) -> int:
        for ch, idx in _STAGE_MAP.items():
            if ch in (text or ""):
                return idx
        return 0

    def _on_live_log(self, line: str, stage: str, acc: str):
        if not self._live_active:
            return
        st_i = self._stage_from_text(stage)
        if st_i:
            self._live_stage = max(self._live_stage, st_i)
        self._live_lines.append(line)
        if len(self._live_lines) > 8:
            self._live_lines = self._live_lines[-8:]
        self._all_logs.append(line)
        if len(self._all_logs) > 120:
            self._all_logs = self._all_logs[-120:]
        if acc:
            al = self._acc_logs.setdefault(acc, [])
            al.append(line)
            if len(al) > 60:
                self._acc_logs[acc] = al[-60:]
        self._emit_live(force=False)

    def _on_acc_event(self, ev: dict):
        if not isinstance(ev, dict):
            return
        now = time.monotonic()
        if "__batch__" in ev:
            items = list(ev.get("__batch__") or [])
            incoming_nicks = {str(it.get("account") or "") for it in items if it.get("account")}
            # 局部单号/子集批次（如组长放行单号或卡住重发）只合并更新，绝不把其余已显示的账号卡片清空
            full_replace = (not self._acc_map) or (len(incoming_nicks) >= len(self._acc_map) and self._ext_runs == 0)
            if full_replace:
                self._acc_map = {}
                self._acc_order = []
            for it in items:
                nk = str(it.get("account") or "")
                if not nk:
                    continue
                prev = self._acc_map.get(nk) or {}
                d = dict(it)
                if d.get("status") == "running":
                    p_stg = str(prev.get("stage") or "").split("·")[0]
                    c_stg = str(d.get("stage") or "").split("·")[0]
                    if prev.get("status") == "running" and p_stg == c_stg and prev.get("stage_started_at"):
                        d["stage_started_at"] = prev["stage_started_at"]
                    else:
                        d.setdefault("stage_started_at", now)
                else:
                    d.pop("stage_started_at", None)
                if nk not in self._acc_map:
                    self._acc_order.append(nk)
                self._acc_map[nk] = d
        else:
            nk = str(ev.get("account") or "")
            if nk:
                prev = self._acc_map.get(nk) or {}
                d = dict(ev)
                if d.get("status") == "running":
                    # 只有从非 running 切进 running，或者切换了大阶段前缀时才重置该号秒表
                    p_stg = str(prev.get("stage") or "").split("·")[0]
                    c_stg = str(d.get("stage") or "").split("·")[0]
                    if prev.get("status") == "running" and p_stg == c_stg and prev.get("stage_started_at"):
                        d["stage_started_at"] = prev["stage_started_at"]
                    else:
                        d["stage_started_at"] = now
                else:
                    d.pop("stage_started_at", None)
                if nk not in self._acc_map:
                    self._acc_order.append(nk)
                self._acc_map[nk] = d
        self.accounts_changed.emit(self.account_cards_info())

    def _on_worker_progress(self, text: str):
        self.status_changed.emit(text)
        if self._live_active:
            st_i = self._stage_from_text(text)
            if st_i:
                self._live_stage = st_i
            self._live_headline = text
            self._emit_live(force=False)

    def concurrency_label(self) -> str:
        try:
            par = max(1, int(self.st.get("api_threads", 1) or 1))
        except (TypeError, ValueError):
            par = 1
        try:
            per = max(1, int(self.st.get("api_per_acc", 1) or 1))
        except (TypeError, ValueError):
            per = 1
        return f"{par} 号并发 · 每号 {per} 条" if par > 1 else (f"单号依次 · 每号 {per} 条" if per > 1 else "单号依次发布")

    def refresh_board(self):
        """刷新 16 号只读看板快照（运行中不覆盖正在跑的账号实时状态）。"""
        try:
            items = AP.snapshot_accounts(self.st, self.rec, watch=self.agent.watch, deps=self.agent.deps)
        except Exception:
            items = []
        if not self._live_active:
            self._acc_map = {}
            self._acc_order = []
            for it in items:
                nk = str(it.get("account") or "")
                if nk:
                    self._acc_map[nk] = dict(it)
                    self._acc_order.append(nk)
        else:
            for it in items:
                nk = str(it.get("account") or "")
                if nk and nk not in self._acc_map:
                    self._acc_map[nk] = dict(it)
                    self._acc_order.append(nk)
        self.accounts_changed.emit(self.account_cards_info())

    def account_cards_info(self) -> list[dict]:
        return [dict(self._acc_map[nk]) for nk in self._acc_order if nk in self._acc_map]

    def logs_for(self, account: str = "") -> list[str]:
        if account:
            return list(self._acc_logs.get(account) or [])
        return list(self._all_logs)

    def live_info(self) -> dict:
        now = time.monotonic()
        tasks_out = []
        for t_it in self._active_tasks.values():
            el = max(0, int(now - float(t_it.get("started_at") or now)))
            stg_el = max(0, int(now - float(t_it.get("stage_started_at") or t_it.get("started_at") or now)))
            wmax = int(t_it.get("wait_max") or 0)
            metric = str(t_it.get("metric") or "")
            pct = t_it.get("pct")
            if wmax > 0:
                metric = f"{stg_el}s / {wmax}s"
                pct = max(0, min(100, int(round(stg_el * 100 / wmax))))
            tasks_out.append({
                "id": t_it["id"],
                "stage": t_it["stage"],
                "tone": t_it["tone"],
                "account": t_it["account"],
                "title": t_it["title"],
                "metric": metric,
                "pct": pct,
                "elapsed_sec": el,
            })
        last_done_out = None
        if self._last_done is not None:
            ago = max(0, int(now - float(self._last_done.get("at") or now)))
            last_done_out = {
                "account": self._last_done.get("account") or "",
                "title": self._last_done.get("title") or "",
                "summary": self._last_done.get("summary") or "",
                "ago_sec": ago,
            }
        total_elapsed = max(0, int(now - self._live_started_at)) if (self._live_active and self._live_started_at > 0) else 0
        return {
            "active": self._live_active,
            "stage": self._live_stage,
            "headline": self._live_headline,
            "lines": list(self._live_lines),
            "all_logs": list(self._all_logs),
            "acc_logs": {k: list(v) for k, v in self._acc_logs.items()},
            "elapsed_sec": total_elapsed,
            "phase": dict(self._live_phase),
            "tasks": tasks_out,
            "last_done": last_done_out,
            "tick": self._hb_tick,
        }

    def is_busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def is_watching(self) -> bool:
        w = self.agent.watch
        return w is not None and w.active

    def watch_info(self) -> dict:
        w = self.agent.watch
        if w is None or not w.active:
            return {"active": False}
        rem = max(0, int(round(self._next_tick_at - time.time()))) if self._next_tick_at else 0
        snap = w.snapshot(self.st, self.rec)
        snap["next_in_sec"] = rem
        snap["busy"] = self.is_busy()
        return snap

    def _sync_watch_timer(self, reset_cd: bool = False):
        if self.is_watching():
            if reset_cd or self._next_tick_at <= 0:
                self._next_tick_at = time.time() + max(60, int(self.agent.watch.interval_min) * 60)
            if not self._watch_timer.isActive():
                self._watch_timer.start()
        else:
            self._next_tick_at = 0.0
            if self._watch_timer.isActive():
                self._watch_timer.stop()
        self.watch_status_changed.emit(self.watch_info())

    def _on_watch_second(self):
        if not self.is_watching():
            self._sync_watch_timer()
            return
        if not self.is_busy() and self._next_tick_at > 0 and time.time() >= self._next_tick_at:
            if self.owner is not None and redo.busy_reason(self.owner):
                # 你正好在「16 个号」页手动干活：顺延 1 分钟，绝不抢活
                self._next_tick_at = time.time() + 60
            else:
                self.watch_tick_now()
                return
        self.watch_status_changed.emit(self.watch_info())

    def watch_tick_now(self):
        if not self.is_watching() or self.is_busy():
            return
        if self.owner is not None and redo.busy_reason(self.owner):
            self._next_tick_at = time.time() + 60
            self.watch_status_changed.emit(self.watch_info())
            return
        self._start("action", {"kind": "watch_tick", "label": "全天值守巡检"}, "值守巡检中…")

    def open_log_dialog(self, day_iso: str = "", parent: QWidget | None = None):
        d = AutopilotLogDialog(
            day_iso=day_iso,
            parent=parent or self.owner,
            st=self.st,
            rec=self.rec,
            on_mutated=self.data_changed.emit,
        )
        d.exec()

    def stop_watch(self):
        w = self.agent.watch
        if w is not None and w.active:
            w.active = False
            aplog.write("值守结束", f"用户手动结束全天值守（累计巡检 {w.rounds} 轮，自动发布 {w.total_published} 条）", level="INFO", day_iso=w.day_iso)
            self._append("assistant", f"已结束今日全天值守（累计巡检 {w.rounds} 轮，自动发布 {w.total_published} 条）。")
        self._sync_watch_timer()

    def model_label(self) -> str:
        ai = self.agent.ai_config()
        if not ai.key:
            return "未配 AI Key（快捷查仍可用）"
        return f"{ai.who} · {ai.model}"

    def _append(self, role: str, text: str, actions: list[dict] | None = None, card: dict | None = None):
        m = {"role": role, "text": text, "actions": list(actions or []), "card": card}
        self.messages.append(m)
        self.message_added.emit(m)

    def _start(self, mode: str, arg, status: str):
        if self.is_busy():
            return
        is_ap = (
            mode == "action"
            and isinstance(arg, dict)
            and arg.get("kind") in ("run_autopilot", "watch_tick", "override_publish", "rename_publish", "manual_rename_publish", "resolve_game_batch")
        )
        if is_ap:
            self._live_active = True
            self._live_stage = 1
            self._live_headline = status
            self._live_lines = []
            self._live_started_at = time.monotonic()
            self._live_phase = {"stage_idx": 1, "label": "扫描素材", "done": 0, "total": 0, "unit": "条"}
            self._active_tasks.clear()
            self._last_done = None
            self._hb_tick = 0
            aplog.add_listener(self._aplog_listener)
            AP.add_account_listener(self._acc_listener)
            AP.add_task_listener(self._task_listener)
            self._hb_timer.start()
            self.live_changed.emit(self.live_info())
        w = _TaskWorker(self.agent, mode, arg, self)
        w.progress.connect(self._on_worker_progress)
        w.finished_ok.connect(self._on_ok)
        w.finished_err.connect(self._on_err)
        w.finished.connect(self._on_done)
        self._worker = w
        self.busy_changed.emit(True)
        self.status_changed.emit(status)
        w.start()

    def _on_ok(self, res: dict):
        if not res.get("quiet"):
            reply = str(res.get("reply") or "").strip()
            actions = list(res.get("actions") or [])
            card = res.get("card")
            if reply or actions or card:
                self._append("assistant", reply or "已完成。", actions, card=card)
        key_errs = list(res.get("key_errors") or [])
        if key_errs:
            detail = "；".join(f"{e.get('account')}（{e.get('error', '')[:40]}）" for e in key_errs)
            alert_msg = f"⚠ 账号密钥失效提醒：{detail}\n请到「设置 / 账号管理」重新搬账号或更新钥匙。"
            self._append("assistant", alert_msg)
            self.key_alert.emit(alert_msg)
        if res.get("mutated"):
            self.data_changed.emit()
        if res.get("watch_changed"):
            self._sync_watch_timer(reset_cd=True)
        if res.get("trigger_tick") and self.is_watching():
            QTimer.singleShot(80, self.watch_tick_now)

    def _on_err(self, err: str):
        self._append("assistant", f"出错了：{err}")

    def notify_edu_ready(self, nick: str, count: int):
        """组长在看板放行教育号时提示发布人员。"""
        self._edu_ready_sig.emit(str(nick or ""), int(count or 0))

    def _on_edu_ready(self, nick: str, count: int):
        self._append("assistant", f"📢 组长已检查并放行教育号「{nick}」（{count} 条），可前往「教育」页一键直发！")
        self.status_changed.emit(f"组长已放行教育号：{nick}（{count} 条）")
        self.data_changed.emit()

    def notify_external_start(self, nick: str, count: int):
        """组长端放行触发发布时从后台线程调用，实时把 AI 助手看板与流水点亮。"""
        self._ext_start_sig.emit(str(nick or ""), int(count or 0))

    def notify_external_done(self, nick: str, report: dict | None = None, err: str = ""):
        """组长端放行发布结束后从后台线程调用，输出战报并刷新全页数据。"""
        self._ext_done_sig.emit(str(nick or ""), report, str(err or ""))

    def _on_ext_start(self, nick: str, count: int):
        self._ext_runs += 1
        self._append("assistant", f"📢 组长在看板放行了「{nick}」（{count} 条），已自动开始发布，右侧可实时查看进度…")
        if not self._acc_map:
            self.refresh_board()
        if not self._live_active:
            self._live_active = True
            self._live_stage = 1
            self._live_headline = f"组长放行自动发布：{nick}（{count} 条）"
            self._live_lines = []
            self._live_started_at = time.monotonic()
            self._live_phase = {"stage_idx": 1, "label": "扫描素材", "done": 0, "total": count, "unit": "条"}
            self._active_tasks.clear()
            self._last_done = None
            self._hb_tick = 0
            aplog.add_listener(self._aplog_listener)
            AP.add_account_listener(self._acc_listener)
            AP.add_task_listener(self._task_listener)
            self._hb_timer.start()
            self.live_changed.emit(self.live_info())
        self.status_changed.emit(f"组长放行发布中：{nick}（{count} 条）")

    def _on_ext_done(self, nick: str, report, err: str):
        self._ext_runs = max(0, self._ext_runs - 1)
        if err:
            self._append("assistant", f"⚠ 组长放行的「{nick}」发布出错：{err[:120]}")
        elif isinstance(report, dict):
            pub_n = int(report.get("published_count") or 0)
            ret_n = int(report.get("retried_count") or 0)
            fail_n = int(report.get("failed_count") or 0)
            skip_n = int(report.get("skipped_count") or 0)
            auto_tip = "（已开启自动填表，8 秒后自动更新企业微信表）" if (pub_n + ret_n > 0 and self.st.get("wecom_sheet_auto")) else ""
            tail = (f"，拦下 {skip_n} 条" if skip_n else "") + (f"，失败 {fail_n} 条" if fail_n else "")
            self._append("assistant", f"✓ 组长放行的「{nick}」已完成：发布 {pub_n} 条{tail}{auto_tip}")
        self.data_changed.emit()
        worker_busy = bool(self._worker is not None and self._worker.isRunning())
        if self._ext_runs == 0 and not worker_busy and self._live_active:
            aplog.remove_listener(self._aplog_listener)
            AP.remove_account_listener(self._acc_listener)
            AP.remove_task_listener(self._task_listener)
            self._hb_timer.stop()
            self._active_tasks.clear()
            self._live_active = False
            self._live_stage = 0
            self._live_headline = ""
            self.live_changed.emit(self.live_info())
            self.status_changed.emit("")
            self.refresh_board()

    def _on_done(self):
        if self._live_active and self._ext_runs == 0:
            aplog.remove_listener(self._aplog_listener)
            AP.remove_account_listener(self._acc_listener)
            AP.remove_task_listener(self._task_listener)
            self._hb_timer.stop()
            self._active_tasks.clear()
            self._live_active = False
            self._live_stage = 0
            self._live_headline = ""
            self.live_changed.emit(self.live_info())
        if self._ext_runs == 0:
            self.status_changed.emit("")
        self.busy_changed.emit(False)
        if self.is_watching():
            self.watch_status_changed.emit(self.watch_info())
        if not self._acc_map:
            self.refresh_board()

    def send(self, text: str):
        t = (text or "").strip()
        if not t or self.is_busy():
            return
        self._append("user", t)
        self._start("ask", t, "正在请 AI 分析你的问题…")

    def quick(self, kind: str, label: str):
        if self.is_busy():
            return
        self._append("user", label)
        self._start("quick", kind, f"正在执行「{label}」…")

    def cancel_card(self, card: dict):
        if card.get("state") in ("started", "cancelled"):
            return
        card["state"] = "cancelled"
        self.card_updated.emit()

    def trigger_action(self, action: dict, card: dict | None = None):
        kind = str(action.get("kind") or "")
        if kind == "goto_page":
            page = str((action.get("payload") or {}).get("page") or "")
            if self.owner is not None and hasattr(self.owner, "goto") and page:
                self.owner.goto(page)
            return
        if kind == "open_aplog":
            day = str((action.get("payload") or {}).get("day") or "")
            self.open_log_dialog(day)
            return
        if self.is_busy():
            return
        if kind in ("pull_back", "clean_old_folders", "run_autopilot", "override_publish", "rename_publish", "manual_rename_publish", "trash_issues", "move_to_game", "resolve_game_batch") and self.owner is not None:
            busy = redo.busy_reason(self.owner)
            if busy:
                self._append("assistant", f"暂时不能启动：{busy}")
                return
        if card is not None:
            if card.get("state") in ("started", "cancelled"):
                return
            card["state"] = "started"
            self.card_updated.emit()
        lbl = str(action.get("label") or "执行操作")
        self._append("user", f"执行：{lbl}")
        self._start("action", action, f"正在{lbl}…")

    def stop(self):
        stopped_any = False
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            stopped_any = True
        try:
            from qe import leader_board as _lb
            if _lb.stop_release().get("stopped"):
                stopped_any = True
        except Exception:
            pass
        if stopped_any:
            self.status_changed.emit("正在停止，请稍等…")

    def clear(self):
        if self.is_busy():
            return
        self.messages.clear()
        self.agent.reset()
        self.cleared.emit()

    def shutdown(self):
        aplog.remove_listener(self._aplog_listener)
        AP.remove_account_listener(self._acc_listener)
        AP.remove_task_listener(self._task_listener)
        self._live_active = False
        if self._hb_timer.isActive():
            self._hb_timer.stop()
        if self._watch_timer.isActive():
            self._watch_timer.stop()
        if self.agent.watch is not None:
            self.agent.watch.active = False
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            self._worker.wait(5000)
        try:
            from qe import leader_board as _lb
            _lb.stop_release()
        except Exception:
            pass


def _make_metric_tile(value: str, label: str, tone: str = "normal", tip: str = "") -> tuple[QFrame, QLabel, QLabel, str]:
    box = QFrame()
    box.setObjectName("apMetric")
    if tip:
        box.setToolTip(tip)
    lay = QVBoxLayout(box)
    lay.setContentsMargins(10, 8, 10, 8)
    lay.setSpacing(2)
    v_lbl = QLabel(value)
    v_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    l_lbl = QLabel(label)
    l_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lay.addWidget(v_lbl)
    lay.addWidget(l_lbl)
    return box, v_lbl, l_lbl, tone


class _AutopilotConfirmCard(QFrame):
    """简洁一眼看清的「今日 16 个号全自动」确认卡片（不罗嗦、明细可折叠）。"""

    def __init__(self, card: dict, on_confirm, on_cancel, compact: bool, parent=None):
        super().__init__(parent)
        self.card = card
        self.plan = card.get("plan") or {}
        self.on_confirm = on_confirm
        self.on_cancel = on_cancel
        self.compact = compact
        self._busy = False
        self._tiles: list[tuple[QFrame, QLabel, QLabel, str]] = []
        self.setObjectName("apCard")

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(10)

        # 顶栏：标题 + 日期徽章 + 状态胶囊
        top = QHBoxLayout()
        top.setSpacing(6)
        self.lab_title = QLabel(f"🚀 今日 16 个号全自动")
        top.addWidget(self.lab_title)
        self.lab_date = QLabel(self.plan.get("md") or "")
        self.lab_date.setObjectName("apTag")
        top.addWidget(self.lab_date)
        top.addStretch(1)
        self.lab_state = QLabel("待确认")
        self.lab_state.setObjectName("apState")
        top.addWidget(self.lab_state)
        v.addLayout(top)

        # 3 个核心数字卡片（一眼抓重点）
        chk = self.plan.get("checks") or {}
        en_list = list(chk.get("enabled") or [])
        dis_list = list(chk.get("disabled") or [])
        chk_tip = (
            ("已开启：" + "、".join(en_list) if en_list else "已开启：无")
            + ("\n已关闭（不触发）：" + "、".join(dis_list) if dis_list else "")
        )
        mr = QHBoxLayout()
        mr.setSpacing(8)
        for val, lbl, tone, tip in (
            (f"{self.plan.get('ready_count', 0)} 个", "参与账号", "acc", ""),
            (f"{self.plan.get('total_estimated', 0)} 条", "预计发布", "ok", ""),
            (f"{len(en_list)} 项", "已开检查", "normal", chk_tip),
        ):
            tile = _make_metric_tile(val, lbl, tone, tip)
            self._tiles.append(tile)
            mr.addWidget(tile[0], 1)
        v.addLayout(mr)

        # 一行流程条 + 检查说明
        self.lab_flow = QLabel("转竖屏  →  整理标题  →  自动发布  →  清残留  →  查漏补发(≤1轮)  →  查黑封面")
        self.lab_flow.setWordWrap(True)
        v.addWidget(self.lab_flow)

        chk_txt = (
            "按设置检查：" + " · ".join(en_list) + "（命中跳过不发，最后汇总给你拍板）"
            if en_list else
            "按设置：6 项自动检查已关闭（仍保留防重发、条数闸、违禁词保护）"
        )
        self.lab_checks = QLabel(chk_txt)
        self.lab_checks.setWordWrap(True)
        v.addWidget(self.lab_checks)

        # 准备就绪账号摘要 + 可折叠明细
        ready = list(self.plan.get("ready_accounts") or [])
        self._detail_box = None
        self.b_detail = None
        if ready:
            preview = " · ".join(f"{x['account']}({x['estimated_run']})" for x in ready[:4])
            if len(ready) > 4:
                preview += f" 等 {len(ready)} 个号"
            srow = QHBoxLayout()
            srow.setSpacing(6)
            self.lab_ready = QLabel(preview)
            self.lab_ready.setWordWrap(True)
            srow.addWidget(self.lab_ready, 1)
            self.b_detail = QPushButton("明细 ▾")
            self.b_detail.setObjectName("link")
            self.b_detail.setCursor(Qt.CursorShape.PointingHandCursor)
            self.b_detail.clicked.connect(self._toggle_detail)
            srow.addWidget(self.b_detail, 0, Qt.AlignmentFlag.AlignTop)
            v.addLayout(srow)

            self._detail_box = QLabel(
                "\n".join(
                    f"· {x['account']}：{x['folder_name'] or '今日目录'}（待发 {x['pending_count']} 条，预计发 {x['estimated_run']} 条）"
                    for x in ready
                )
            )
            self._detail_box.setWordWrap(True)
            self._detail_box.hide()
            v.addWidget(self._detail_box)
        else:
            self.lab_ready = None

        # 等待中（如「正在处理」） / 无今日夹 / 已发满（简洁一行）
        waiting = list(self.plan.get("waiting_folders") or [])
        missing = list(self.plan.get("missing_accounts") or [])
        done = list(self.plan.get("done_accounts") or [])
        notes = []
        if waiting:
            show_w = "、".join(f"{x['account']}/{x['folder_name']}" for x in waiting[:3]) + (f" 等 {len(waiting)} 个" if len(waiting) > 3 else "")
            notes.append(f"等待中(先不动)：{show_w}")
        if missing:
            show_m = "、".join(missing[:5]) + (f" 等 {len(missing)} 个" if len(missing) > 5 else "")
            notes.append(f"暂无今日文件夹：{show_m}")
        if done:
            show_d = "、".join(x["account"] for x in done[:5]) + (f" 等 {len(done)} 个" if len(done) > 5 else "")
            notes.append(f"今日已发满(跳过)：{show_d}")
        self.lab_notes = QLabel("\n".join(notes)) if notes else None
        if self.lab_notes is not None:
            self.lab_notes.setWordWrap(True)
            v.addWidget(self.lab_notes)

        # 全天值守开关（清爽单行）
        self.k_watch = QCheckBox("开启全天值守（每 10 分钟巡检，发满或 22:30 自动收工）")
        self.k_watch.setChecked(True)
        self.k_watch.setToolTip("勾上：跑完现在到货的视频后，每 10 分钟安静巡检一次新素材（落稳 30 秒动手、自动读懂「正在处理 / (15)」备注）；\n取消勾选：只跑完此刻盘里已有的这一批就停。")
        self.k_watch.toggled.connect(lambda _c: self.sync_state())
        v.addWidget(self.k_watch)

        # 底部操作行
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.b_start = QPushButton("🚀 确认启动全自动")
        self.b_start.setObjectName("primary")
        self.b_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_start.clicked.connect(self._clicked_start)
        self.b_cancel = QPushButton("取消")
        self.b_cancel.setObjectName("link")
        self.b_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_cancel.clicked.connect(lambda: self.on_cancel(self.card))
        btn_row.addWidget(self.b_start, 1 if compact else 0)
        btn_row.addWidget(self.b_cancel, 0)
        if not compact:
            btn_row.addStretch(1)
        v.addLayout(btn_row)

        self.sync_state()
        self.retheme()

    def _toggle_detail(self):
        if self._detail_box is None or self.b_detail is None:
            return
        vis = not self._detail_box.isVisible()
        self._detail_box.setVisible(vis)
        self.b_detail.setText("收起 ▴" if vis else "明细 ▾")

    def _clicked_start(self):
        watch_on = self.k_watch.isChecked()
        act = {
            "label": f"今日全自动{'（全天值守）' if watch_on else ''}（{self.plan.get('md', '')}）",
            "kind": "run_autopilot",
            "payload": {
                "day": self.plan.get("day_iso") or "",
                "accounts": self.plan.get("accounts_filter") or [],
                "watch": watch_on,
                "interval_min": 10,
                "cutoff_hm": "22:30",
            },
        }
        self.on_confirm(act, self.card)

    def set_busy(self, busy: bool):
        self._busy = busy
        self.sync_state()

    def sync_state(self):
        st = self.card.get("state") or "pending"
        watch_on = self.k_watch.isChecked()
        can_start = bool(self.plan.get("can_start")) if watch_on else bool(self.plan.get("can_start_once", self.plan.get("can_start")))
        if st == "started":
            self.lab_state.setText("已启动")
            self.b_start.setText("已启动")
            self.b_start.setEnabled(False)
            self.k_watch.setEnabled(False)
            self.b_cancel.setVisible(False)
        elif st == "cancelled":
            self.lab_state.setText("已取消")
            self.b_start.setEnabled(False)
            self.k_watch.setEnabled(False)
            self.b_cancel.setVisible(False)
        else:
            self.lab_state.setText("待确认" if can_start else "无可发")
            self.b_start.setText("🚀 确认启动全天值守" if watch_on else "🚀 确认启动本次全自动")
            self.b_start.setEnabled(can_start and not self._busy)
            self.k_watch.setEnabled(not self._busy)
            self.b_cancel.setEnabled(not self._busy)
            self.b_cancel.setVisible(bool(self.plan.get("can_start")))
        self.retheme()

    def retheme(self):
        t = TH.cur()
        st = self.card.get("state") or "pending"
        self.setStyleSheet(
            f"QFrame#apCard {{ background:{t['card']}; border:1px solid {t['acc']}; border-radius:14px; }}"
        )
        self.lab_title.setStyleSheet(f"font-size:14px; font-weight:bold; color:{t['tx']}; background:transparent;")
        self.lab_date.setStyleSheet(
            f"background:{t['soft']}; color:{t['tx2']}; border-radius:8px; padding:2px 8px; font-size:12px; font-weight:bold;"
        )
        st_bg, st_fg = (
            (t["ok_bg"], t["ok"]) if st == "started" else
            (t["soft"], t["dim"]) if st == "cancelled" else
            (t["acc_bg"], t["acc"])
        )
        self.lab_state.setStyleSheet(
            f"background:{st_bg}; color:{st_fg}; border-radius:9px; padding:2px 9px; font-size:11px; font-weight:bold;"
        )
        tone_map = {"acc": t["acc"], "ok": t["ok"], "warn": t["warn"], "bad": t["bad"], "normal": t["tx"]}
        for box, v_lbl, l_lbl, tone in self._tiles:
            box.setStyleSheet(f"QFrame#apMetric {{ background:{t['soft']}; border-radius:10px; border:none; }}")
            v_lbl.setStyleSheet(f"font-size:17px; font-weight:bold; color:{tone_map.get(tone, t['tx'])}; background:transparent;")
            l_lbl.setStyleSheet(f"font-size:11px; color:{t['mu']}; background:transparent;")
        self.lab_flow.setStyleSheet(
            f"background:{t['acc_bg']}; color:{t['tx2']}; border-radius:8px; padding:6px 10px; font-size:12px;"
        )
        self.lab_checks.setStyleSheet(f"color:{t['mu']}; font-size:12px; background:transparent;")
        if self.lab_ready is not None:
            self.lab_ready.setStyleSheet(f"color:{t['tx2']}; font-size:12px; background:transparent;")
        if self._detail_box is not None:
            self._detail_box.setStyleSheet(
                f"background:{t['soft']}; color:{t['tx2']}; border-radius:8px; padding:8px 10px; font-size:12px;"
            )
        if self.lab_notes is not None:
            self.lab_notes.setStyleSheet(f"color:{t['dim']}; font-size:12px; background:transparent;")


class _AutopilotLiveCard(QFrame):
    """全自动运行时的实时动态进度卡片：6 步阶段高亮 + 当前动作 + 最新 6 条现场流水。"""
    STEPS = ("①扫描", "②检查", "③预处理", "④发布", "⑤查漏", "⑥封面")

    def __init__(self, on_stop, compact: bool, parent=None):
        super().__init__(parent)
        self.compact = compact
        self._stage = 0
        self.setObjectName("apLiveCard")

        v = QVBoxLayout(self)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.lab_head = QLabel("⚡ 正在执行全自动任务…")
        self.lab_head.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.lab_head, 1)
        self.b_stop = QPushButton("停止")
        self.b_stop.setObjectName("danger")
        self.b_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_stop.clicked.connect(on_stop)
        top.addWidget(self.b_stop, 0)
        v.addLayout(top)

        # 6 步进度胶囊条
        sr = QHBoxLayout()
        sr.setSpacing(4)
        self._step_labs: list[QLabel] = []
        for s in self.STEPS:
            lb = QLabel(s)
            lb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sr.addWidget(lb, 1)
            self._step_labs.append(lb)
        v.addLayout(sr)

        # 实时现场流水（最近 6 条，一目了然正在转哪条横屏/发哪条视频）
        self.lab_feed = QLabel("等待首条执行事件…")
        self.lab_feed.setWordWrap(True)
        self.lab_feed.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self.lab_feed)

        self.hide()
        self.retheme()

    def update_state(self, info: dict):
        active = bool((info or {}).get("active"))
        self.setVisible(active)
        if not active:
            return
        self._stage = int(info.get("stage") or 1)
        self.lab_head.setText("⚡ " + str(info.get("headline") or "正在执行全自动任务…"))
        lines = list(info.get("lines") or [])[-6:]
        self.lab_feed.setText("\n".join(lines) if lines else "正在启动，马上输出实时步骤…")
        self.retheme()

    def retheme(self):
        t = TH.cur()
        self.setStyleSheet(
            f"QFrame#apLiveCard {{ background:{t['card']}; border:1px solid {t['acc']}; border-radius:12px; }}"
        )
        self.lab_head.setStyleSheet(f"color:{t['tx']}; font-weight:bold; font-size:13px; background:transparent;")
        for idx, lb in enumerate(self._step_labs, 1):
            if idx == self._stage:
                lb.setStyleSheet(f"background:{t['acc']}; color:#ffffff; border-radius:7px; padding:3px 2px; font-size:11px; font-weight:bold;")
            elif idx < self._stage:
                lb.setStyleSheet(f"background:{t['ok_bg']}; color:{t['ok']}; border-radius:7px; padding:3px 2px; font-size:11px; font-weight:bold;")
            else:
                lb.setStyleSheet(f"background:{t['soft']}; color:{t['dim']}; border-radius:7px; padding:3px 2px; font-size:11px;")
        self.lab_feed.setStyleSheet(
            f"background:{t['soft']}; color:{t['tx2']}; border-radius:8px; padding:7px 9px; font-size:11px;"
        )


_STATUS_ORDER = {"running": 0, "peer": 1, "error": 2, "waiting": 3, "done": 4, "idle": 5}


class _AccountLiveCard(QFrame):
    """右栏「一个号一张卡片」：精炼 3 行卡（号名+状态胶囊 / 进度条+已发目标 / 当前动作+角标），点击可过滤下方日志。"""
    clicked = Signal(str)

    def __init__(self, info: dict, selected: bool = False, parent=None):
        super().__init__(parent)
        self.info = dict(info)
        self._selected = selected
        self.setObjectName("accLiveCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        v = QVBoxLayout(self)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(7)

        # 第 1 行：状态圆点 + 账号名 + 彩色状态胶囊
        r1 = QHBoxLayout()
        r1.setSpacing(6)
        self.lab_dot = QLabel("●")
        r1.addWidget(self.lab_dot, 0)
        self.lab_nick = QLabel("")
        self.lab_nick.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        r1.addWidget(self.lab_nick, 1)
        self.lab_stage = QLabel("")
        r1.addWidget(self.lab_stage, 0)
        v.addLayout(r1)

        # 第 2 行：细圆角进度条 + 数值比例
        r2 = QHBoxLayout()
        r2.setSpacing(8)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        r2.addWidget(self.bar, 1)
        self.lab_ratio = QLabel("")
        r2.addWidget(self.lab_ratio, 0)
        v.addLayout(r2)

        # 第 3 行：当前正在干啥的一句话 + 自动剪片尾 / 异常跳过角标
        r3 = QHBoxLayout()
        r3.setSpacing(5)
        self.lab_detail = QLabel("")
        self.lab_detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        r3.addWidget(self.lab_detail, 1)
        self.lab_outro = QLabel("")
        self.lab_outro.hide()
        r3.addWidget(self.lab_outro, 0)
        self.lab_issue = QLabel("")
        self.lab_issue.hide()
        r3.addWidget(self.lab_issue, 0)
        v.addLayout(r3)

        self.update_info(self.info, selected=selected)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(str(self.info.get("account") or ""))
        super().mousePressEvent(ev)

    def update_info(self, info: dict, selected: bool | None = None):
        self.info = dict(info)
        if selected is not None:
            self._selected = selected
        nick = str(info.get("account") or "")
        stage = str(info.get("stage") or "空闲")
        sent = int(info.get("sent") or 0)
        target = int(info.get("target") or 0)
        detail = str(info.get("detail") or "")
        outro_n = int(info.get("outro_cut") or 0)
        issue_n = int(info.get("skipped") or 0) + int(info.get("failed") or 0)

        self.lab_nick.setText(nick)
        self._refresh_stage_label()
        if target > 0:
            pct = max(0, min(100, int(round(sent * 100 / target))))
            self.bar.setValue(pct)
            self.lab_ratio.setText(f"{sent}/{target}")
        else:
            self.bar.setValue(100 if info.get("status") == "done" and sent > 0 else (35 if info.get("status") == "running" else 0))
            self.lab_ratio.setText(f"已发 {sent}" if sent else "不限额")
        self.lab_detail.setText(detail or "等待任务…")
        self.lab_detail.setToolTip(detail)

        if outro_n > 0:
            self.lab_outro.setText(f"✂ {outro_n}")
            self.lab_outro.setToolTip(f"本轮已自动剪片尾 {outro_n} 条")
            self.lab_outro.show()
        else:
            self.lab_outro.hide()

        if issue_n > 0:
            self.lab_issue.setText(f"⚠ {issue_n}")
            self.lab_issue.setToolTip(f"跳过/失败 {issue_n} 条")
            self.lab_issue.show()
        else:
            self.lab_issue.hide()

        self.retheme()

    def _refresh_stage_label(self):
        stage = str(self.info.get("stage") or "空闲")
        if self.info.get("status") == "running" and self.info.get("stage_started_at"):
            el = max(0, int(time.monotonic() - float(self.info["stage_started_at"])))
            mm, ss = el // 60, el % 60
            self.lab_stage.setText(f"{stage} · {mm:02d}:{ss:02d}")
        else:
            self.lab_stage.setText(stage)

    def tick_elapsed(self):
        """每秒刷新运行中账号胶囊里的耗时秒表，确认任务仍在持续推进。"""
        if self.info.get("status") == "running" and self.info.get("stage_started_at"):
            self._refresh_stage_label()

    def retheme(self):
        t = TH.cur()
        st = str(self.info.get("status") or "idle")
        is_dark = (t.get("bg", "").lower().startswith("#1") or t.get("bg", "").lower().startswith("#0"))
        peer_pair = ("#C084FC", "#2E1065") if is_dark else ("#7C3AED", "#F3E8FF")
        tone_map = {
            "running": (t["acc"], t["acc_bg"]),
            "peer": peer_pair,
            "done": (t["ok"], t["ok_bg"]),
            "waiting": (t["warn"], t["warn_bg"]),
            "error": (t["bad"], t["bad_bg"]),
            "idle": (t["dim"], t["soft"]),
        }
        fg, bg = tone_map.get(st, (t["dim"], t["soft"]))
        border = f"2px solid {t['acc']}" if self._selected else f"1px solid {t['line']}"
        card_bg = t["card"]
        self.setStyleSheet(
            f"QFrame#accLiveCard {{ background:{card_bg}; border:{border}; border-radius:13px; }}"
            f"QFrame#accLiveCard:hover {{ border-color:{t['acc']}; }}"
        )
        self.lab_dot.setStyleSheet(f"color:{fg}; font-size:10px; background:transparent;")
        self.lab_nick.setStyleSheet(f"color:{t['tx']}; font-size:13px; font-weight:bold; background:transparent;")
        self.lab_stage.setStyleSheet(
            f"background:{bg}; color:{fg}; border-radius:9px; padding:2px 8px; font-size:11px; font-weight:bold;"
        )
        self.bar.setStyleSheet(
            f"QProgressBar {{ background:{t['track']}; border:none; border-radius:3px; }}"
            f"QProgressBar::chunk {{ background:{fg}; border-radius:3px; }}"
        )
        self.lab_ratio.setStyleSheet(f"color:{t['tx2']}; font-size:12px; font-weight:bold; background:transparent;")
        self.lab_detail.setStyleSheet(f"color:{t['mu']}; font-size:12px; background:transparent;")
        self.lab_outro.setStyleSheet(
            f"background:{t['acc_bg']}; color:{t['acc']}; border-radius:7px; padding:1px 6px; font-size:11px; font-weight:bold;"
        )
        self.lab_issue.setStyleSheet(
            f"background:{t['warn_bg']}; color:{t['warn']}; border-radius:7px; padding:1px 6px; font-size:11px; font-weight:bold;"
        )


def _fmt_mmss(sec: int) -> str:
    s = max(0, int(sec or 0))
    return f"{s // 60:02d}:{s % 60:02d}"


class _BoardLiveBanner(QFrame):
    """右栏顶部「B + C 融合双栏实时心跳驾驶舱」（仅在全自动执行时展开，空闲完全隐藏）：
    顶部 6 步胶囊条；左栏为全局阶段进度与绿色呼吸心跳仪表盘；右栏展示正在并发处理的视频及其真实物理量度（MB/时长/秒数）。"""
    STEPS = ("①扫描", "②检查", "③预处理", "④发布", "⑤查漏", "⑥封面")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stage = 0
        self._tick = 0
        self._last_tasks: list[dict] = []
        self._task_slots: list[dict] = []
        self.setObjectName("apBoardLive")
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 6, 0, 2)
        v.setSpacing(8)

        # 顶部 6 步胶囊条
        sr = QHBoxLayout()
        sr.setSpacing(5)
        self._step_labs: list[QLabel] = []
        for s in self.STEPS:
            lb = QLabel(s)
            lb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sr.addWidget(lb, 1)
            self._step_labs.append(lb)
        v.addLayout(sr)

        # 双栏驾驶舱主体
        split = QHBoxLayout()
        split.setSpacing(10)

        # 左栏：全局阶段进度与心跳仪表盘
        self.left_pane = QFrame()
        self.left_pane.setObjectName("apHbLeft")
        ll = QVBoxLayout(self.left_pane)
        ll.setContentsMargins(11, 9, 11, 9)
        ll.setSpacing(6)

        lr1 = QHBoxLayout()
        lr1.setSpacing(6)
        self.lab_pulse = QLabel("● 正常运行中")
        lr1.addWidget(self.lab_pulse, 0)
        lr1.addStretch(1)
        self.lab_total_time = QLabel("本轮 00:00")
        lr1.addWidget(self.lab_total_time, 0)
        ll.addLayout(lr1)

        lr2 = QHBoxLayout()
        lr2.setSpacing(6)
        self.lab_head = QLabel("准备开始…")
        self.lab_head.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lr2.addWidget(self.lab_head, 1)
        self.lab_phase_num = QLabel("")
        lr2.addWidget(self.lab_phase_num, 0)
        ll.addLayout(lr2)

        self.phase_bar = QProgressBar()
        self.phase_bar.setRange(0, 100)
        self.phase_bar.setValue(0)
        self.phase_bar.setTextVisible(False)
        self.phase_bar.setFixedHeight(6)
        ll.addWidget(self.phase_bar)

        self.lab_feed = QLabel("正在启动，马上输出实时步骤…")
        self.lab_feed.setWordWrap(True)
        ll.addWidget(self.lab_feed)
        ll.addStretch(1)
        split.addWidget(self.left_pane, 4)

        # 右栏：并发活跃视频胶囊（默认展示前 3 条，点击「+ 另有 N 条并发处理中」可展开看全部）
        self._tasks_expanded = False
        self.right_pane = QFrame()
        self.right_pane.setObjectName("apHbRight")
        rl = QVBoxLayout(self.right_pane)
        rl.setContentsMargins(10, 8, 10, 8)
        rl.setSpacing(5)

        rh = QHBoxLayout()
        rh.setSpacing(6)
        self.lab_right_title = QLabel("正在处理的视频（每秒刷新）")
        rh.addWidget(self.lab_right_title, 1)
        self.lab_parallel = QLabel("待命中")
        rh.addWidget(self.lab_parallel, 0)
        rl.addLayout(rh)

        self._tasks_scroll = QScrollArea()
        self._tasks_scroll.setWidgetResizable(True)
        self._tasks_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._tasks_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._tasks_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._tasks_scroll.setStyleSheet("QScrollArea { background:transparent; border:none; }")
        self._tasks_box = QWidget()
        self._tasks_box.setStyleSheet("background:transparent;")
        self._tasks_lay = QVBoxLayout(self._tasks_box)
        self._tasks_lay.setContentsMargins(0, 0, 0, 0)
        self._tasks_lay.setSpacing(5)
        self._tasks_scroll.setWidget(self._tasks_box)
        rl.addWidget(self._tasks_scroll)

        self._ensure_task_slots(3)

        self.lab_idle_task = QLabel("正在衔接下一阶段任务…")
        rl.addWidget(self.lab_idle_task)
        self.lab_more_tasks = QPushButton("")
        self.lab_more_tasks.setFlat(True)
        self.lab_more_tasks.setCursor(Qt.CursorShape.PointingHandCursor)
        self.lab_more_tasks.setToolTip("点击展开或收起全部并发处理中的视频")
        self.lab_more_tasks.clicked.connect(self._toggle_tasks_expanded)
        self.lab_more_tasks.hide()
        rl.addWidget(self.lab_more_tasks)
        rl.addStretch(1)
        split.addWidget(self.right_pane, 7)

        v.addLayout(split)
        self.hide()
        self.retheme()

    def _ensure_task_slots(self, count: int):
        need = min(max(3, int(count)), 24)
        while len(self._task_slots) < need:
            pill = QFrame()
            pill.setObjectName("apHbPill")
            pv = QVBoxLayout(pill)
            pv.setContentsMargins(8, 5, 8, 5)
            pv.setSpacing(3)
            pr1 = QHBoxLayout()
            pr1.setSpacing(6)
            lb_stg = QLabel("")
            pr1.addWidget(lb_stg, 0)
            lb_ttl = QLabel("")
            lb_ttl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            pr1.addWidget(lb_ttl, 1)
            lb_met = QLabel("")
            pr1.addWidget(lb_met, 0)
            pv.addLayout(pr1)
            pb = QProgressBar()
            pb.setRange(0, 100)
            pb.setValue(0)
            pb.setTextVisible(False)
            pb.setFixedHeight(3)
            pv.addWidget(pb)
            pill.hide()
            self._tasks_lay.addWidget(pill)
            self._task_slots.append({
                "frame": pill, "stage": lb_stg, "title": lb_ttl, "metric": lb_met,
                "bar": pb, "tone": "acc",
            })

    def _toggle_tasks_expanded(self):
        self._tasks_expanded = not self._tasks_expanded
        self._render_task_slots()
        self.retheme()

    def _render_task_slots(self):
        tasks = self._last_tasks
        n_tasks = len(tasks)
        if n_tasks <= 3 and self._tasks_expanded:
            self._tasks_expanded = False
        show_n = min(n_tasks, 24) if self._tasks_expanded else min(n_tasks, 3)
        self._ensure_task_slots(show_n)
        self._tasks_scroll.setVisible(n_tasks > 0)
        if show_n > 0:
            # 折叠时紧凑贴合 1~3 条；展开时最多展示 ~6 条高度（240px），超出可平滑滚动不撑爆看板
            row_h = 36
            h_want = min(240, show_n * row_h + max(0, show_n - 1) * 5 + 4) if self._tasks_expanded else (show_n * row_h + max(0, show_n - 1) * 5 + 4)
            self._tasks_scroll.setFixedHeight(h_want)
        for idx, slot in enumerate(self._task_slots):
            if idx < show_n:
                tk = tasks[idx]
                el_s = _fmt_mmss(int(tk.get("elapsed_sec") or 0))
                met = str(tk.get("metric") or "").strip()
                acc_short = str(tk.get("account") or "")
                if len(acc_short) > 6:
                    acc_short = acc_short[:6]
                ttl_s = str(tk.get("title") or "")
                if len(ttl_s) > 18:
                    ttl_s = ttl_s[:18] + "…"
                slot["tone"] = str(tk.get("tone") or "acc")
                slot["stage"].setText(f"● {tk.get('stage') or '处理中'}")
                slot["title"].setText(f"[{acc_short}] 《{ttl_s}》" if acc_short else f"《{ttl_s}》")
                slot["metric"].setText(f"{el_s} · {met}" if met else el_s)
                pct = tk.get("pct")
                if pct is not None:
                    slot["bar"].setRange(0, 100)
                    slot["bar"].setValue(max(0, min(100, int(pct))))
                    slot["bar"].show()
                else:
                    slot["bar"].hide()
                slot["frame"].show()
            else:
                slot["frame"].hide()

        if n_tasks > 3:
            if self._tasks_expanded:
                tail = f"（仅展示前 24 条）" if n_tasks > 24 else ""
                self.lab_more_tasks.setText(f"▴ 收起，只看前 3 条（当前已展开全部 {n_tasks} 条{tail}）")
            else:
                self.lab_more_tasks.setText(f"+ 另有 {n_tasks - 3} 条视频并发处理中（点击展开全部 {n_tasks} 条）▾")
            self.lab_more_tasks.show()
        else:
            self.lab_more_tasks.hide()

    def update_state(self, info: dict):
        active = bool((info or {}).get("active"))
        self.setVisible(active)
        if not active:
            self._stage = 0
            self._last_tasks = []
            return
        self._stage = int(info.get("stage") or 1)
        self._tick = int(info.get("tick") or 0)

        # 左栏：呼吸灯 + 总耗时 + 阶段物理数量进度 + 最近完成
        dot = "●" if (self._tick % 2 == 0) else "○"
        self.lab_pulse.setText(f"{dot} 正常运行中")
        self.lab_total_time.setText(f"本轮 {_fmt_mmss(int(info.get('elapsed_sec') or 0))}")

        ph = dict(info.get("phase") or {})
        ph_lbl = str(ph.get("label") or "").strip()
        ph_done = int(ph.get("done") or 0)
        ph_tot = int(ph.get("total") or 0)
        ph_unit = str(ph.get("unit") or "条")
        if ph_tot > 0:
            self.lab_head.setText(ph_lbl or "执行中")
            self.lab_phase_num.setText(f"{ph_done} / {ph_tot} {ph_unit}")
            self.phase_bar.setRange(0, ph_tot)
            self.phase_bar.setValue(min(ph_done, ph_tot))
        else:
            hl = str(info.get("headline") or ph_lbl or "正在执行全自动任务…")
            self.lab_head.setText(hl[:26])
            self.lab_phase_num.setText("")
            self.phase_bar.setRange(0, 100)
            self.phase_bar.setValue((self._tick * 15) % 100 or 15)

        ld = info.get("last_done")
        lines = list(info.get("lines") or [])
        if isinstance(ld, dict) and ld.get("title"):
            ago = int(ld.get("ago_sec") or 0)
            ago_s = "刚刚" if ago <= 1 else f"{ago} 秒前"
            acc_s = f"[{ld['account']}] " if ld.get("account") else ""
            self.lab_feed.setText(f"最近完成（{ago_s}）：{acc_s}《{str(ld['title'])[:18]}》")
        else:
            self.lab_feed.setText(lines[-1] if lines else "正在启动，马上输出实时步骤…")

        # 右栏：并发活跃视频胶囊（显示真实 MB / 时长 / 秒数物理量度，支持点击展开全部）
        tasks = list(info.get("tasks") or [])
        self._last_tasks = tasks
        n_tasks = len(tasks)
        self.lab_parallel.setText(f"{n_tasks} 条并行" if n_tasks > 1 else ("1 条进行中" if n_tasks == 1 else "切换中"))
        self.lab_idle_task.setVisible(n_tasks == 0)
        self._render_task_slots()
        sig = (id(TH.cur()), self._stage, len(self._task_slots), tuple(s["tone"] for s in self._task_slots))
        if getattr(self, "_retheme_sig", None) != sig:
            self._retheme_sig = sig
            self.retheme()

    def retheme(self):
        t = TH.cur()
        self.setStyleSheet("QFrame#apBoardLive { background:transparent; border:none; }")
        for idx, lb in enumerate(self._step_labs, 1):
            if idx == self._stage:
                lb.setStyleSheet(f"background:{t['acc']}; color:#ffffff; border:none; border-radius:7px; padding:4px 2px; font-size:11px; font-weight:bold;")
            elif idx < self._stage:
                lb.setStyleSheet(f"background:{t['ok_bg']}; color:{t['ok']}; border:none; border-radius:7px; padding:4px 2px; font-size:11px; font-weight:bold;")
            else:
                lb.setStyleSheet(f"background:{t['soft']}; color:{t['dim']}; border:none; border-radius:7px; padding:4px 2px; font-size:11px;")

        self.left_pane.setStyleSheet(f"QFrame#apHbLeft {{ background:{t['soft']}; border:none; border-radius:10px; }}")
        self.right_pane.setStyleSheet(f"QFrame#apHbRight {{ background:{t['soft']}; border:none; border-radius:10px; }}")
        self.lab_pulse.setStyleSheet(
            f"background:{t['ok_bg']}; color:{t['ok']}; border:none; border-radius:6px; padding:1px 7px; font-size:11px; font-weight:bold;"
        )
        self.lab_total_time.setStyleSheet(f"color:{t['mu']}; font-size:11px; font-weight:bold; border:none; background:transparent;")
        self.lab_head.setStyleSheet(f"color:{t['tx']}; font-size:14px; font-weight:bold; border:none; background:transparent;")
        self.lab_phase_num.setStyleSheet(f"color:{t['acc']}; font-size:13px; font-weight:bold; border:none; background:transparent;")
        self.phase_bar.setStyleSheet(
            f"QProgressBar {{ background:{t['card']}; border:none; border-radius:3px; }}"
            f"QProgressBar::chunk {{ background:{t['acc']}; border-radius:3px; }}"
        )
        self.lab_feed.setStyleSheet(f"color:{t['mu']}; font-size:11px; border:none; background:transparent;")
        self.lab_right_title.setStyleSheet(f"color:{t['mu']}; font-size:11px; font-weight:bold; border:none; background:transparent;")
        self.lab_parallel.setStyleSheet(
            f"background:{t['acc_bg']}; color:{t['acc']}; border:none; border-radius:6px; padding:1px 7px; font-size:10px; font-weight:bold;"
        )
        self.lab_idle_task.setStyleSheet(f"color:{t['dim']}; font-size:11px; padding:6px 2px; border:none; background:transparent;")
        self.lab_more_tasks.setStyleSheet(
            f"QPushButton {{ text-align:left; color:{t['acc']}; font-size:11px; font-weight:bold;"
            f" border:none; background:transparent; padding:2px 4px; border-radius:5px; }}"
            f"QPushButton:hover {{ background:{t['acc_bg']}; }}"
        )

        tones = {
            "acc": (t["acc"], t["acc_bg"]),
            "ok": (t["ok"], t["ok_bg"]),
            "warn": (t["warn"], t["warn_bg"]),
            "bad": (t["bad"], t["bad_bg"]),
        }
        for slot in self._task_slots:
            fg, bg = tones.get(slot["tone"], (t["acc"], t["acc_bg"]))
            slot["frame"].setStyleSheet(
                f"QFrame#apHbPill {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:8px; }}"
            )
            slot["stage"].setStyleSheet(
                f"background:{bg}; color:{fg}; border:none; border-radius:5px; padding:1px 6px; font-size:10px; font-weight:bold;"
            )
            slot["title"].setStyleSheet(f"color:{t['tx']}; font-size:11px; font-weight:bold; border:none; background:transparent;")
            slot["metric"].setStyleSheet(f"color:{fg}; font-size:11px; font-weight:bold; border:none; background:transparent;")
            slot["bar"].setStyleSheet(
                f"QProgressBar {{ background:{t['soft']}; border:none; border-radius:1px; }}"
                f"QProgressBar::chunk {{ background:{fg}; border-radius:1px; }}"
            )


class _AutopilotBoardPanel(QFrame):
    """全屏 AI 助手页右栏（60%）：顶部控制条 + 状态筛选胶囊 + 2 列 16 号实时卡片墙 + 可收起现场流水。"""
    FILTERS = (
        ("all", "全部"),
        ("running", "运行中"),
        ("waiting", "等待"),
        ("done", "已完成"),
        ("error", "异常"),
    )

    def __init__(self, hub: AssistantHub, parent=None):
        super().__init__(parent)
        self.hub = hub
        self._filter = "all"
        self._selected_account = ""
        self._cards: dict[str, _AccountLiveCard] = {}
        self._items: list[dict] = []
        self._log_open = True
        self.setObjectName("apBoard")

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(10)

        # 1. 顶部控制卡片
        self.top_card = QFrame()
        self.top_card.setObjectName("apBoardTop")
        tl = QVBoxLayout(self.top_card)
        tl.setContentsMargins(16, 12, 16, 12)
        tl.setSpacing(8)

        tr1 = QHBoxLayout()
        tr1.setSpacing(8)
        self.lab_board_title = QLabel("16 号全自动看板")
        tr1.addWidget(self.lab_board_title)
        self.lab_conc = QLabel("")
        tr1.addWidget(self.lab_conc)
        tr1.addStretch(1)
        self.b_refresh = QPushButton("刷新")
        self.b_refresh.setObjectName("pill")
        self.b_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_refresh.clicked.connect(self.hub.refresh_board)
        tr1.addWidget(self.b_refresh)
        self.b_start_ap = QPushButton("🚀 今日全自动")
        self.b_start_ap.setObjectName("primary")
        self.b_start_ap.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_start_ap.clicked.connect(lambda: self.hub.quick("autopilot", "🚀 今日全自动"))
        tr1.addWidget(self.b_start_ap)
        self.b_stop_ap = QPushButton("停止")
        self.b_stop_ap.setObjectName("danger")
        self.b_stop_ap.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_stop_ap.clicked.connect(self.hub.stop)
        self.b_stop_ap.hide()
        tr1.addWidget(self.b_stop_ap)
        tl.addLayout(tr1)

        # 全天值守状态条（值守时展示在控制卡内，不占额外大块）
        self.watch_strip = QFrame()
        self.watch_strip.setObjectName("apWatchStrip")
        wl = QHBoxLayout(self.watch_strip)
        wl.setContentsMargins(10, 5, 10, 5)
        wl.setSpacing(8)
        self.lab_watch = QLabel("")
        self.lab_watch.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        wl.addWidget(self.lab_watch, 1)
        self.b_watch_now = QPushButton("立即巡检")
        self.b_watch_now.setObjectName("link")
        self.b_watch_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_watch_now.clicked.connect(self.hub.watch_tick_now)
        wl.addWidget(self.b_watch_now)
        self.b_watch_stop = QPushButton("结束值守")
        self.b_watch_stop.setObjectName("link")
        self.b_watch_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_watch_stop.clicked.connect(self.hub.stop_watch)
        wl.addWidget(self.b_watch_stop)
        self.watch_strip.hide()
        tl.addWidget(self.watch_strip)

        # 实时 6 步进度条（运行中展开）
        self.live_banner = _BoardLiveBanner(self.top_card)
        tl.addWidget(self.live_banner)
        v.addWidget(self.top_card)

        # 2. 状态筛选胶囊条
        fr = QHBoxLayout()
        fr.setSpacing(6)
        self._filter_btns: dict[str, QPushButton] = {}
        for fk, flab in self.FILTERS:
            b = QPushButton(flab)
            b.setCheckable(True)
            b.setChecked(fk == "all")
            b.setObjectName("apFilterBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=fk: self.set_filter(k))
            fr.addWidget(b)
            self._filter_btns[fk] = b
        fr.addStretch(1)
        self.lab_hint = QLabel("点击任意卡片，下方只看该号日志")
        fr.addWidget(self.lab_hint)
        v.addLayout(fr)

        # 3. 2 列账号实时卡片墙
        self.grid_scroll = QScrollArea()
        self.grid_scroll.setWidgetResizable(True)
        self.grid_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._grid_host = QWidget()
        self._grid_wrap = QVBoxLayout(self._grid_host)
        self._grid_wrap.setContentsMargins(2, 2, 6, 4)
        self._grid_wrap.setSpacing(8)
        self._grid = QGridLayout()
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(10)
        self._grid.setVerticalSpacing(10)
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(1, 1)
        self._grid_wrap.addLayout(self._grid)
        self.lab_empty = QLabel("当前筛选条件下暂无账号卡片。")
        self.lab_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lab_empty.hide()
        self._grid_wrap.addWidget(self.lab_empty)
        self._grid_wrap.addStretch(1)
        self.grid_scroll.setWidget(self._grid_host)
        v.addWidget(self.grid_scroll, 1)

        # 4. 底部可收起实时现场流水卡片
        self.log_card = QFrame()
        self.log_card.setObjectName("apLogCard")
        ll = QVBoxLayout(self.log_card)
        ll.setContentsMargins(14, 10, 14, 10)
        ll.setSpacing(6)
        lh = QHBoxLayout()
        lh.setSpacing(8)
        self.lab_log_title = QLabel("实时现场流水")
        lh.addWidget(self.lab_log_title)
        self.b_acc_filter = QPushButton("")
        self.b_acc_filter.setObjectName("link")
        self.b_acc_filter.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_acc_filter.clicked.connect(lambda: self.select_account(""))
        self.b_acc_filter.hide()
        lh.addWidget(self.b_acc_filter)
        lh.addStretch(1)
        self.b_full_log = QPushButton("完整留痕")
        self.b_full_log.setObjectName("link")
        self.b_full_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_full_log.clicked.connect(lambda: self.hub.open_log_dialog("", self))
        lh.addWidget(self.b_full_log)
        self.b_toggle_log = QPushButton("收起 ▾")
        self.b_toggle_log.setObjectName("link")
        self.b_toggle_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_toggle_log.clicked.connect(self._toggle_log)
        lh.addWidget(self.b_toggle_log)
        ll.addLayout(lh)

        self.ed_log = QPlainTextEdit()
        self.ed_log.setReadOnly(True)
        self.ed_log.setFixedHeight(132)
        self.ed_log.setPlaceholderText("启动全自动后，这里实时滚动各号转竖屏、剪片尾与发布流水…")
        ll.addWidget(self.ed_log)
        v.addWidget(self.log_card)

        self.retheme()

    def set_filter(self, key: str):
        self._filter = key
        for fk, b in self._filter_btns.items():
            b.setChecked(fk == key)
        self._render_cards()

    def select_account(self, nick: str):
        self._selected_account = "" if (nick and nick == self._selected_account) else nick
        if self._selected_account:
            self.b_acc_filter.setText(f"只看：{self._selected_account} ×")
            self.b_acc_filter.show()
        else:
            self.b_acc_filter.hide()
        for nk, c in self._cards.items():
            c.update_info(c.info, selected=(nk == self._selected_account))
        self.refresh_logs()

    def _toggle_log(self):
        self._log_open = not self._log_open
        self.ed_log.setVisible(self._log_open)
        self.b_toggle_log.setText("收起 ▾" if self._log_open else "展开 ▴")

    def update_accounts(self, items: list[dict]):
        self._items = [dict(x) for x in (items or [])]
        # 更新各筛选胶囊计数
        counts = {"all": len(self._items), "running": 0, "waiting": 0, "done": 0, "error": 0}
        for it in self._items:
            st = str(it.get("status") or "idle")
            if st in counts:
                counts[st] += 1
            elif st == "peer":
                counts["running"] += 1
            elif st == "idle":
                counts["waiting"] += 1
        for fk, flab in self.FILTERS:
            n = counts.get(fk, 0)
            self._filter_btns[fk].setText(f"{flab} {n}" if n else flab)
        self._render_cards()

    def _render_cards(self):
        while self._grid.count():
            it = self._grid.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()

        filtered = []
        for idx, it in enumerate(self._items):
            st = str(it.get("status") or "idle")
            if self._filter == "all":
                ok = True
            elif self._filter == "waiting":
                ok = st in ("waiting", "idle")
            elif self._filter == "running":
                ok = st in ("running", "peer")
            else:
                ok = (st == self._filter)
            if ok:
                filtered.append((_STATUS_ORDER.get(st, 9), idx, it))
        filtered.sort(key=lambda x: (x[0], x[1]))

        keep = set()
        for pos, (_ord, _idx, it) in enumerate(filtered):
            nk = str(it.get("account") or "")
            keep.add(nk)
            card = self._cards.get(nk)
            if card is None:
                card = _AccountLiveCard(it, selected=(nk == self._selected_account), parent=self._grid_host)
                card.clicked.connect(self.select_account)
                self._cards[nk] = card
            else:
                card.update_info(it, selected=(nk == self._selected_account))
            card.show()
            self._grid.addWidget(card, pos // 2, pos % 2)

        for nk in list(self._cards):
            if nk not in keep and nk not in {str(x.get("account") or "") for x in self._items}:
                w = self._cards.pop(nk)
                w.deleteLater()

        self.lab_empty.setVisible(len(filtered) == 0)

    def update_live(self, info: dict):
        active = bool((info or {}).get("active"))
        self.live_banner.update_state(info)
        self.b_stop_ap.setVisible(active)
        self.b_start_ap.setVisible(not active)
        self.b_refresh.setEnabled(not active)
        if active:
            for c in self._cards.values():
                c.tick_elapsed()
        self.refresh_logs()

    def update_watch(self, info: dict):
        active = bool((info or {}).get("active"))
        self.watch_strip.setVisible(active)
        if not active:
            return
        rem = int(info.get("next_in_sec") or 0)
        mm, ss = rem // 60, rem % 60
        sent, quota = int(info.get("api_sent") or 0), int(info.get("api_quota") or 0)
        busy = bool(info.get("busy"))
        q_str = f" · 今日 {sent}/{quota}" if quota else (f" · 今日已发 {sent}" if sent else "")
        self.lab_watch.setText(f"🟢 值守巡检中…{q_str}" if busy else f"🟢 值守中 · 下次巡检 {mm:02d}:{ss:02d}{q_str}")
        self.b_watch_now.setEnabled(not busy)
        self.b_watch_stop.setEnabled(not busy)

    def set_busy(self, busy: bool):
        self.b_start_ap.setEnabled(not busy)
        self.b_refresh.setEnabled(not busy)

    def refresh_logs(self):
        lines = self.hub.logs_for(self._selected_account)
        if lines:
            self.ed_log.setPlainText("\n".join(lines[-40:]))
            sb = self.ed_log.verticalScrollBar()
            sb.setValue(sb.maximum())
        else:
            if self._selected_account:
                self.ed_log.setPlainText(f"「{self._selected_account}」本轮暂无新流水。")
            else:
                self.ed_log.clear()

    def retheme(self):
        t = TH.cur()
        from qe import sharedsync
        scope_txt = sharedsync.scope_summary(self.hub.st)
        self.lab_conc.setText(f"{self.hub.concurrency_label()} · {scope_txt}")
        self.setStyleSheet("QFrame#apBoard { background:transparent; border:none; }")
        self.top_card.setStyleSheet(
            f"QFrame#apBoardTop {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:16px; }}"
        )
        self.lab_board_title.setStyleSheet(f"color:{t['tx']}; font-size:15px; font-weight:bold; background:transparent;")
        self.lab_conc.setStyleSheet(
            f"background:{t['acc_bg']}; color:{t['acc']}; border-radius:9px; padding:2px 9px; font-size:11px; font-weight:bold;"
        )
        self.watch_strip.setStyleSheet(
            f"QFrame#apWatchStrip {{ background:{t['ok_bg']}; border:1px solid {t['ok']}; border-radius:10px; }}"
        )
        self.lab_watch.setStyleSheet(f"color:{t['ok']}; font-weight:bold; font-size:12px; background:transparent;")
        for b in self._filter_btns.values():
            b.setStyleSheet(
                f"QPushButton#apFilterBtn {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:14px; padding:4px 12px; font-size:12px; color:{t['tx2']}; }}"
                f"QPushButton#apFilterBtn:hover {{ background:{t['soft']}; }}"
                f"QPushButton#apFilterBtn:checked {{ background:{t['acc']}; border-color:{t['acc']}; color:#ffffff; font-weight:bold; }}"
            )
        self.lab_hint.setStyleSheet(f"color:{t['dim']}; font-size:12px; background:transparent;")
        self.lab_empty.setStyleSheet(f"color:{t['dim']}; font-size:13px; padding:24px; background:transparent;")
        self.log_card.setStyleSheet(
            f"QFrame#apLogCard {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:14px; }}"
        )
        self.lab_log_title.setStyleSheet(f"color:{t['tx']}; font-size:13px; font-weight:bold; background:transparent;")
        self.ed_log.setStyleSheet(
            f"QPlainTextEdit {{ background:{t['soft']}; color:{t['tx2']}; border:none; border-radius:9px; padding:8px; font-size:11px; }}"
        )
        self.live_banner.retheme()
        for c in self._cards.values():
            c.retheme()


class _AutopilotReportCard(QFrame):
    """全自动跑完后的最终战报卡片：4 个核心数字 + 自动剪片尾抽检卡片组 + 可折叠待拍板异常清单。"""

    def __init__(self, card: dict, compact: bool, on_action=None, parent=None):
        super().__init__(parent)
        self.rep = card.get("report") or {}
        self.compact = compact
        self.on_action = on_action
        self._tiles: list[tuple[QFrame, QLabel, QLabel, str]] = []
        self._outro_cards: list[tuple[QFrame, QLabel, QLabel]] = []
        self._outro_btns: list[QPushButton] = []
        self._issue_cards: list[tuple[QFrame, QLabel, QLabel]] = []
        self._release_btns: list[QPushButton] = []
        self._released_btns: set[int] = set()
        self.setObjectName("apReport")

        v = QVBoxLayout(self)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(10)

        pub_n = int(self.rep.get("published_count") or 0)
        ret_n = int(self.rep.get("retried_count") or 0)
        batch_blocks = list(self.rep.get("batch_game_blocks") or [])
        blk_vids_n = sum(int(b.get("total_count") or 0) for b in batch_blocks)
        skip_n = int(self.rep.get("skipped_count") or 0) + int(self.rep.get("failed_count") or 0) + blk_vids_n
        blk_n = len(self.rep.get("black_covers") or [])
        rename_errs = list(self.rep.get("rename_errors") or [])

        top = QHBoxLayout()
        top.setSpacing(6)
        stopped = bool(self.rep.get("stopped"))
        has_only_issues = (not stopped) and pub_n == 0 and ret_n == 0 and (skip_n > 0 or bool(rename_errs))
        head_icon = "⏹ 全自动已停止" if stopped else ("⚠ 全自动战报（待处理）" if has_only_issues else "✅ 全自动战报")
        self.lab_title = QLabel(f"{head_icon} · {self.rep.get('md') or ''}")
        top.addWidget(self.lab_title)
        top.addStretch(1)
        cleaned = int(self.rep.get("cleaned_dirs_count") or 0)
        self.lab_clean = QLabel(f"已清残留夹 {cleaned} 个") if cleaned else None
        if self.lab_clean is not None:
            top.addWidget(self.lab_clean)
        v.addLayout(top)

        metrics = [
            (str(pub_n), "已发布", "ok"),
            (str(ret_n), "自动补发", "acc"),
            (str(skip_n), "拦下/失败", "warn" if skip_n else "normal"),
            (str(blk_n), "问题封面", "bad" if blk_n else "ok"),
        ]
        if compact:
            mg = QGridLayout()
            mg.setSpacing(6)
            for idx, (val, lbl, tone) in enumerate(metrics):
                tile = _make_metric_tile(val, lbl, tone)
                self._tiles.append(tile)
                mg.addWidget(tile[0], idx // 2, idx % 2)
            v.addLayout(mg)
        else:
            mr = QHBoxLayout()
            mr.setSpacing(8)
            for val, lbl, tone in metrics:
                tile = _make_metric_tile(val, lbl, tone)
                self._tiles.append(tile)
                mr.addWidget(tile[0], 1)
            v.addLayout(mr)

        prep_parts = []
        if self.rep.get("converted_count"):
            prep_parts.append(f"转竖屏 {self.rep['converted_count']} 条")
        if self.rep.get("outro_cut_count"):
            prep_parts.append(f"剪片尾 {self.rep['outro_cut_count']} 条")
        if self.rep.get("auto_dup_renamed_count"):
            prep_parts.append(f"同名自动改名 {self.rep['auto_dup_renamed_count']} 条")
        if self.rep.get("renamed_count"):
            prep_parts.append(f"整理标题 {self.rep['renamed_count']} 条")
        if self.rep.get("exported_covers_count"):
            prep_parts.append(f"截清晰封面 {self.rep['exported_covers_count']} 张")
        self.lab_prep = QLabel("顺手处理：" + " · ".join(prep_parts)) if prep_parts else None
        if self.lab_prep is not None:
            self.lab_prep.setWordWrap(True)
            v.addWidget(self.lab_prep)

        # 自动剪过头像片尾的抽检卡片组（方便用户事后抽查，有问题一键定位后台删掉重发）
        outro_items = list(self.rep.get("outro_cut_items") or [])
        self.outro_group = None
        self.lab_outro_head = None
        if outro_items:
            og = QFrame()
            og.setObjectName("apOutroGroup")
            ol = QVBoxLayout(og)
            ol.setContentsMargins(10, 8, 10, 8)
            ol.setSpacing(6)
            self.lab_outro_head = QLabel(f"✂ 自动剪过片尾（{len(outro_items)} 条，建议抽检；有问题可去罐头删掉重发）")
            self.lab_outro_head.setWordWrap(True)
            ol.addWidget(self.lab_outro_head)
            for item in outro_items:
                ic = QFrame()
                ic.setObjectName("apOutroItem")
                il = QHBoxLayout(ic)
                il.setContentsMargins(8, 6, 8, 6)
                il.setSpacing(6)
                tv = QVBoxLayout()
                tv.setSpacing(2)
                lt = QLabel(f"[{item.get('account', '')}] 《{str(item.get('title') or '')[:26]}》")
                lt.setWordWrap(True)
                ls = QLabel(f"剪掉末尾 {float(item.get('cut_sec') or 0):.1f} 秒 · {item.get('reason') or '头像片尾卡片'}")
                ls.setWordWrap(True)
                tv.addWidget(lt)
                tv.addWidget(ls)
                il.addLayout(tv, 1)
                shot_p = str(item.get("shot") or "")
                if shot_p:
                    bs = QPushButton("看截帧")
                    bs.setObjectName("link")
                    bs.setCursor(Qt.CursorShape.PointingHandCursor)
                    bs.clicked.connect(lambda _c=False, sp=shot_p: self._open_shot(sp))
                    il.addWidget(bs, 0)
                if self.on_action is not None:
                    bc = QPushButton("去罐头定位")
                    bc.setObjectName("pill")
                    bc.setCursor(Qt.CursorShape.PointingHandCursor)
                    act = {
                        "label": f"去罐头定位：{item.get('account', '')}",
                        "kind": "open_czgt",
                        "payload": {
                            "account": item.get("account") or "",
                            "title": item.get("title") or "",
                            "day": item.get("day_iso") or self.rep.get("day_iso") or "",
                        },
                    }
                    bc.clicked.connect(lambda _c=False, a=act: self.on_action(a))
                    il.addWidget(bc, 0)
                    self._outro_btns.append(bc)
                self._outro_cards.append((ic, lt, ls))
                ol.addWidget(ic)
            self.outro_group = og
            v.addWidget(og)

        # 独立专卡：疑似放错文件夹（关键词整批拦截）
        self.game_group = None
        self.lab_game_head = None
        self._game_cards: list[dict] = []
        if batch_blocks:
            gg = QFrame()
            gg.setObjectName("apGameGroup")
            gl = QVBoxLayout(gg)
            gl.setContentsMargins(10, 10, 10, 10)
            gl.setSpacing(8)
            self.lab_game_head = QLabel(f"🎮 疑似放错文件夹（整批拦截 · {len(batch_blocks)} 个号）")
            self.lab_game_head.setWordWrap(True)
            gl.addWidget(self.lab_game_head)

            for blk in batch_blocks:
                acc_g = str(blk.get("account") or "")
                folder_p = str(blk.get("folder") or "")
                folder_nm = str(blk.get("folder_name") or (os.path.basename(folder_p) if folder_p else ""))
                total_c = int(blk.get("total_count") or 0)
                hits_g = list(blk.get("hits") or [])
                clean_g = list(blk.get("clean_items") or [])

                gc = QFrame()
                gc.setObjectName("apGameItem")
                gcl = QVBoxLayout(gc)
                gcl.setContentsMargins(10, 9, 10, 9)
                gcl.setSpacing(6)

                r1 = QHBoxLayout()
                r1.setSpacing(6)
                lb_tag = QLabel("整批拦下")
                r1.addWidget(lb_tag, 0)
                lb_acc = QLabel(f"{acc_g} · {folder_nm}（共 {total_c} 条）" if folder_nm else f"{acc_g}（共 {total_c} 条）")
                lb_acc.setWordWrap(True)
                r1.addWidget(lb_acc, 1)
                lb_cnt = QLabel(f"{len(hits_g)} / {total_c} 条疑似")
                r1.addWidget(lb_cnt, 0)
                gcl.addLayout(r1)

                lb_tip = QLabel(f"程序检测到下面这 {len(hits_g)} 条标题含别的游戏名（达到整批拦截线，先停住让你拍板）：")
                lb_tip.setWordWrap(True)
                gcl.addWidget(lb_tip)

                hits_box = QFrame()
                hits_box.setObjectName("apGameHits")
                hl = QVBoxLayout(hits_box)
                hl.setContentsMargins(8, 6, 8, 6)
                hl.setSpacing(4)
                hit_labels: list[tuple[QLabel, QLabel, QPushButton | None]] = []
                for h in hits_g[:6]:
                    hr = QHBoxLayout()
                    hr.setSpacing(6)
                    ht = QLabel(f"• 《{str(h.get('title') or '')[:30]}》")
                    ht.setWordWrap(True)
                    hr.addWidget(ht, 1)
                    hg = QLabel(f"含《{h.get('alien_game') or '别的游戏'}》")
                    hr.addWidget(hg, 0)
                    hp = str(h.get("path") or "")
                    hb = None
                    if hp:
                        hb = QPushButton("看原片")
                        hb.setFixedHeight(22)
                        hb.setCursor(Qt.CursorShape.PointingHandCursor)
                        hb.clicked.connect(lambda _c=False, p=hp: self._open_shot(p))
                        hr.addWidget(hb, 0)
                    hl.addLayout(hr)
                    hit_labels.append((ht, hg, hb))
                if len(hits_g) > 6:
                    hm = QLabel(f"… 另有 {len(hits_g) - 6} 条命中标题")
                    hl.addWidget(hm)
                    hit_labels.append((hm, None, None))
                gcl.addWidget(hits_box)

                gbar = QWidget()
                gbar.setStyleSheet("background:transparent; border:none;")
                gr3 = QHBoxLayout(gbar)
                gr3.setContentsMargins(0, 1, 0, 0)
                gr3.setSpacing(6)
                g_btns: list[tuple[QPushButton, str]] = []
                card_ref: dict = {}

                if self.on_action is not None:
                    b_all = QPushButton(f"✓ 没放错，整批放行发布 ({total_c} 条)")
                    b_all.setFixedHeight(27)
                    b_all.setCursor(Qt.CursorShape.PointingHandCursor)
                    act_ga = {
                        "label": f"整批放行发布：{acc_g}（{total_c} 条）",
                        "kind": "resolve_game_batch",
                        "payload": {"block": blk, "mode": "release_all", "day": self.rep.get("day_iso") or ""},
                    }
                    b_all.clicked.connect(
                        lambda _c=False, a=act_ga, btn=b_all, cref=card_ref:
                            self._clicked_game_batch(btn, a, cref, f"✓ 已发起整批放行发布（{total_c} 条）")
                    )
                    gr3.addWidget(b_all, 0)
                    g_btns.append((b_all, "solid_ok"))
                    self._release_btns.append(b_all)

                    if clean_g:
                        b_cln = QPushButton(f"只发其余 {len(clean_g)} 条")
                        b_cln.setFixedHeight(27)
                        b_cln.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_gc = {
                            "label": f"跳过疑似条，仅发 {acc_g} 其余 {len(clean_g)} 条",
                            "kind": "resolve_game_batch",
                            "payload": {"block": blk, "mode": "clean_only", "day": self.rep.get("day_iso") or ""},
                        }
                        b_cln.clicked.connect(
                            lambda _c=False, a=act_gc, btn=b_cln, cref=card_ref:
                                self._clicked_game_batch(btn, a, cref, f"✓ 已发起仅发布其余 {len(clean_g)} 条干净视频")
                        )
                        gr3.addWidget(b_cln, 0)
                        g_btns.append((b_cln, "soft_acc"))
                        self._release_btns.append(b_cln)

                gr3.addStretch(1)
                if folder_p:
                    b_dir = QPushButton("打开文件夹")
                    b_dir.setFixedHeight(27)
                    b_dir.setCursor(Qt.CursorShape.PointingHandCursor)
                    b_dir.clicked.connect(lambda _c=False, fp=folder_p: self._open_dir(fp))
                    gr3.addWidget(b_dir, 0)
                    g_btns.append((b_dir, "link"))

                gcl.addWidget(gbar)
                card_ref.update({
                    "frame": gc, "tag": lb_tag, "title": lb_acc, "cnt": lb_cnt,
                    "tip": lb_tip, "hits_box": hits_box, "hit_labels": hit_labels,
                    "bar": gbar, "btns": g_btns, "done": False,
                })
                self._game_cards.append(card_ref)
                gl.addWidget(gc)

            self.game_group = gg
            v.addWidget(gg)

        # 待拍板 / 失败清单（按原因分类提供对症操作按钮 + 顶部快捷批量栏 + 原地处理反馈）
        issue_items: list[dict] = []
        for x in self.rep.get("skipped_items") or []:
            it_d = {
                "account": x.get("account") or "",
                "title": x.get("title") or "",
                "path": x.get("path") or "",
                "reasons": list(x.get("reasons") or []),
                "desc": "、".join(x.get("reasons") or []) or "发前检查未通过",
                "alien_game": x.get("alien_game") or "",
                "target_account": x.get("target_account") or "",
            }
            it_d["_cls"] = AP.classify_issue_item(it_d)
            issue_items.append(it_d)
        for x in self.rep.get("failed_items") or []:
            it_d = {
                "account": x.get("account") or "",
                "title": x.get("title") or "",
                "path": x.get("path") or "",
                "error": x.get("error") or "",
                "reasons": [f"发布失败：{x.get('error', '')}"],
                "desc": f"发布失败：{x.get('error', '')}",
            }
            it_d["_cls"] = AP.classify_issue_item(it_d)
            issue_items.append(it_d)
        self.issue_group = None
        self.lab_issue_head = None
        self.lab_issue_stat = None
        self._batch_bar = None
        self._batch_cap = None
        self.b_release_all = None
        self.b_rename_all = None
        self.b_trash_dups = None
        self._more_box = None
        self.b_more = None
        self.lab_issues = None
        self._issue_rows: list[dict] = []
        self._batch_btns: list[tuple[QPushButton, str]] = []
        if issue_items:
            ig = QFrame()
            ig.setObjectName("apIssueGroup")
            il_root = QVBoxLayout(ig)
            il_root.setContentsMargins(10, 10, 10, 10)
            il_root.setSpacing(8)

            dup_items = [it for it in issue_items if it["_cls"]["kind"] in ("dup", "dup_batch") and it.get("path")]
            retry_items = [it for it in issue_items if it["_cls"]["kind"] == "retry" and it.get("path")]
            override_only = [it for it in issue_items if it["_cls"]["kind"] == "override" and it.get("path")]
            corrupt_items = [it for it in issue_items if it["_cls"]["kind"] == "corrupt"]
            overridables = [it for it in issue_items if AP.is_overridable_item(it)]

            stat_parts = []
            if dup_items:
                stat_parts.append(f"重名 {len(dup_items)}")
            if retry_items:
                stat_parts.append(f"失败 {len(retry_items)}")
            if override_only:
                stat_parts.append(f"待核 {len(override_only)}")
            if corrupt_items:
                stat_parts.append(f"损坏 {len(corrupt_items)}")

            ih = QHBoxLayout()
            ih.setSpacing(6)
            self.lab_issue_head = QLabel(f"⚠ 待拍板 / 失败清单（{len(issue_items)} 条）")
            ih.addWidget(self.lab_issue_head, 0)
            ih.addStretch(1)
            if stat_parts:
                self.lab_issue_stat = QLabel(" · ".join(stat_parts))
                ih.addWidget(self.lab_issue_stat, 0)
            il_root.addLayout(ih)

            # 顶部快捷批量栏（仅当存在可批量处理组时展示）
            def _clean_payload(lst: list[dict]) -> list[dict]:
                return [{k: v for k, v in x.items() if k != "_cls"} for x in lst]

            has_batch = (self.on_action is not None) and (len(dup_items) >= 2 or len(overridables) >= 2)
            if has_batch:
                bb = QFrame()
                bb.setObjectName("apBatchBar")
                bl = QHBoxLayout(bb)
                bl.setContentsMargins(9, 6, 9, 6)
                bl.setSpacing(6)
                self._batch_cap = QLabel("批量处理")
                bl.addWidget(self._batch_cap, 0)
                if len(dup_items) >= 2:
                    brn = QPushButton(f"✦ 同名全改名补发 ({len(dup_items)})")
                    brn.setFixedHeight(26)
                    brn.setCursor(Qt.CursorShape.PointingHandCursor)
                    act_rn = {
                        "label": f"同名全改名补发 ({len(dup_items)} 条)",
                        "kind": "rename_publish",
                        "payload": {"items": _clean_payload(dup_items), "day": self.rep.get("day_iso") or ""},
                    }
                    brn.clicked.connect(
                        lambda _c=False, a=act_rn, btn=brn, ps=[x["path"] for x in dup_items]:
                            self._clicked_issue_action(btn, a, ps, "已发起 AI 改名并发布", mark_group="dup")
                    )
                    bl.addWidget(brn, 0)
                    self.b_rename_all = brn
                    self._batch_btns.append((brn, "primary"))
                    self._release_btns.append(brn)

                    btd = QPushButton(f"同名全移重复删除 ({len(dup_items)})")
                    btd.setFixedHeight(26)
                    btd.setCursor(Qt.CursorShape.PointingHandCursor)
                    act_td = {
                        "label": f"同名全移重复删除 ({len(dup_items)} 条)",
                        "kind": "trash_issues",
                        "payload": {"items": _clean_payload(dup_items), "day": self.rep.get("day_iso") or ""},
                    }
                    btd.clicked.connect(
                        lambda _c=False, a=act_td, btn=btd, ps=[x["path"] for x in dup_items]:
                            self._clicked_issue_action(btn, a, ps, "✓ 已移入旁边的「重复删除」文件夹", mark_group="dup")
                    )
                    bl.addWidget(btd, 0)
                    self.b_trash_dups = btd
                    self._batch_btns.append((btd, "soft_bad"))
                    self._release_btns.append(btd)

                if len(overridables) >= 2:
                    ba_txt = (
                        f"全部重试补发 ({len(overridables)})"
                        if (retry_items and not override_only)
                        else f"全部放行补发 ({len(overridables)})"
                    )
                    ba = QPushButton(ba_txt)
                    ba.setFixedHeight(26)
                    ba.setCursor(Qt.CursorShape.PointingHandCursor)
                    act_all = {
                        "label": f"放行补发全部 {len(overridables)} 条",
                        "kind": "override_publish",
                        "payload": {"items": _clean_payload(overridables), "day": self.rep.get("day_iso") or ""},
                    }
                    ba.clicked.connect(
                        lambda _c=False, a=act_all, btn=ba, ps=[x["path"] for x in overridables]:
                            self._clicked_issue_action(btn, a, ps, "已发起放行/重试补发", mark_group="overridable")
                    )
                    bl.addWidget(ba, 0)
                    self.b_release_all = ba
                    self._batch_btns.append((ba, "primary" if not dup_items else "soft_ok"))
                    self._release_btns.append(ba)

                bl.addStretch(1)
                self._batch_bar = bb
                il_root.addWidget(bb)

            def _make_issue_row(it: dict) -> QFrame:
                cls = it["_cls"]
                kind_c = cls["kind"]
                clean_it = {k: v for k, v in it.items() if k != "_cls"}
                vp = str(it.get("path") or "")

                ic = QFrame()
                ic.setObjectName("apIssueItem")
                cl = QVBoxLayout(ic)
                cl.setContentsMargins(10, 8, 10, 8)
                cl.setSpacing(5)

                # 第 1 行：彩色类型胶囊 + 账号标题
                r1 = QHBoxLayout()
                r1.setSpacing(6)
                lb_badge = QLabel(cls["badge"])
                r1.addWidget(lb_badge, 0)
                lt = QLabel(f"[{it['account']}] 《{it['title'][:32]}》")
                lt.setWordWrap(True)
                r1.addWidget(lt, 1)
                cl.addLayout(r1)

                # 第 2 行：原因说明
                ls = QLabel(it["desc"])
                ls.setWordWrap(True)
                cl.addWidget(ls)

                # 第 3 行：对症操作按钮栏
                action_bar = QWidget()
                action_bar.setStyleSheet("background:transparent; border:none;")
                r3 = QHBoxLayout(action_bar)
                r3.setContentsMargins(0, 1, 0, 0)
                r3.setSpacing(6)
                row_btns: list[tuple[QPushButton, str]] = []

                if self.on_action is not None and vp:
                    if kind_c in ("dup", "dup_batch"):
                        b1 = QPushButton("✦ AI 改名并发布")
                        b1.setFixedHeight(26)
                        b1.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_rn1 = {
                            "label": f"AI 改名并发布：{it['account']}《{it['title'][:14]}》",
                            "kind": "rename_publish",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b1.clicked.connect(
                            lambda _c=False, a=act_rn1, btn=b1, p=vp:
                                self._clicked_issue_action(btn, a, [p], "已发起 AI 改名并发布")
                        )
                        r3.addWidget(b1, 0)
                        row_btns.append((b1, "soft_acc"))
                        self._release_btns.append(b1)

                        b_man = QPushButton("✎ 手动改名")
                        b_man.setFixedHeight(26)
                        b_man.setCursor(Qt.CursorShape.PointingHandCursor)
                        b_man.clicked.connect(
                            lambda _c=False, item=clean_it, btn=b_man, p=vp:
                                self._open_manual_rename(item, btn, p)
                        )
                        r3.addWidget(b_man, 0)
                        row_btns.append((b_man, "soft_ok"))
                        self._release_btns.append(b_man)

                        b2 = QPushButton("移到重复删除")
                        b2.setFixedHeight(26)
                        b2.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_tr1 = {
                            "label": f"移到重复删除：{it['account']}《{it['title'][:14]}》",
                            "kind": "trash_issues",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b2.clicked.connect(
                            lambda _c=False, a=act_tr1, btn=b2, p=vp:
                                self._clicked_issue_action(btn, a, [p], "✓ 已移入旁边的「重复删除」文件夹")
                        )
                        r3.addWidget(b2, 0)
                        row_btns.append((b2, "soft_bad"))
                        self._release_btns.append(b2)

                        b_cmp = QPushButton("对比原片")
                        b_cmp.setFixedHeight(26)
                        b_cmp.setCursor(Qt.CursorShape.PointingHandCursor)
                        b_cmp.clicked.connect(
                            lambda _c=False, item=it, btn=b_cmp, a_rel=act_rn1, a_tr=act_tr1, p=vp:
                                self._open_dup_compare(item, btn, a_rel, a_tr, p, release_label="不是同一个，AI 改名并发布", done_note="已对比确认不是重复，已发起 AI 改名并发布")
                        )
                        r3.addWidget(b_cmp, 0)
                        row_btns.append((b_cmp, "neutral"))
                        self._release_btns.append(b_cmp)

                    elif kind_c == "retry":
                        b1 = QPushButton(cls.get("action_label") or "↻ 重试补发")
                        b1.setFixedHeight(26)
                        b1.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_rt = {
                            "label": f"重试补发：{it['account']}《{it['title'][:14]}》",
                            "kind": "override_publish",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b1.clicked.connect(
                            lambda _c=False, a=act_rt, btn=b1, p=vp:
                                self._clicked_issue_action(btn, a, [p], "已发起重试补发")
                        )
                        r3.addWidget(b1, 0)
                        row_btns.append((b1, "soft_acc"))
                        self._release_btns.append(b1)

                        b2 = QPushButton("移走不发")
                        b2.setFixedHeight(26)
                        b2.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_tr = {
                            "label": f"移到重复删除：{it['account']}《{it['title'][:14]}》",
                            "kind": "trash_issues",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b2.clicked.connect(
                            lambda _c=False, a=act_tr, btn=b2, p=vp:
                                self._clicked_issue_action(btn, a, [p], "✓ 已移入旁边的「重复删除」文件夹")
                        )
                        r3.addWidget(b2, 0)
                        row_btns.append((b2, "neutral"))
                        self._release_btns.append(b2)

                    elif kind_c == "override":
                        is_game_alien = bool(it.get("alien_game")) or ("串游戏" in cls.get("badge", ""))
                        b1_txt = "✓ 没放错，放行补发" if is_game_alien else "✓ 没问题，放行补发"
                        b1 = QPushButton(b1_txt)
                        b1.setFixedHeight(26)
                        b1.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_ov = {
                            "label": f"放行补发：{it['account']}《{it['title'][:14]}》",
                            "kind": "override_publish",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b1.clicked.connect(
                            lambda _c=False, a=act_ov, btn=b1, p=vp:
                                self._clicked_issue_action(btn, a, [p], "已发起放行补发")
                        )
                        r3.addWidget(b1, 0)
                        row_btns.append((b1, "soft_ok"))
                        self._release_btns.append(b1)

                        tgt_acc = str(it.get("target_account") or "").strip()
                        alien_g = str(it.get("alien_game") or "").strip()
                        if tgt_acc and alien_g:
                            bm = QPushButton(f"挪到《{alien_g}》今日夹")
                            bm.setFixedHeight(26)
                            bm.setCursor(Qt.CursorShape.PointingHandCursor)
                            act_mv = {
                                "label": f"挪到 {tgt_acc} 今日夹：《{it['title'][:14]}》",
                                "kind": "move_to_game",
                                "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                            }
                            bm.clicked.connect(
                                lambda _c=False, a=act_mv, btn=bm, p=vp, ta=tgt_acc:
                                    self._clicked_issue_action(btn, a, [p], f"✓ 已挪到「{ta}」今日文件夹")
                            )
                            r3.addWidget(bm, 0)
                            row_btns.append((bm, "soft_acc"))
                            self._release_btns.append(bm)

                        b2 = QPushButton("移走不发")
                        b2.setFixedHeight(26)
                        b2.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_tr = {
                            "label": f"移到重复删除：{it['account']}《{it['title'][:14]}》",
                            "kind": "trash_issues",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b2.clicked.connect(
                            lambda _c=False, a=act_tr, btn=b2, p=vp:
                                self._clicked_issue_action(btn, a, [p], "✓ 已移入旁边的「重复删除」文件夹")
                        )
                        r3.addWidget(b2, 0)
                        row_btns.append((b2, "neutral"))
                        self._release_btns.append(b2)

                    elif kind_c == "dup_file":
                        rel_it = dict(clean_it, allow_dup_file=True)
                        act_rel = {
                            "label": f"放行重复文件并发布：{it['account']}《{it['title'][:14]}》",
                            "kind": "override_publish",
                            "payload": {"items": [rel_it], "day": self.rep.get("day_iso") or ""},
                        }
                        act_tr = {
                            "label": f"移到重复删除：{it['account']}《{it['title'][:14]}》",
                            "kind": "trash_issues",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b_cmp = QPushButton("对比原片")
                        b_cmp.setFixedHeight(26)
                        b_cmp.setCursor(Qt.CursorShape.PointingHandCursor)
                        b_cmp.clicked.connect(
                            lambda _c=False, item=it, btn=b_cmp, a_rel=act_rel, a_tr=act_tr, p=vp:
                                self._open_dup_compare(item, btn, a_rel, a_tr, p)
                        )
                        r3.addWidget(b_cmp, 0)
                        row_btns.append((b_cmp, "soft_acc"))
                        self._release_btns.append(b_cmp)

                        b_ok = QPushButton("✓ 放行并直接发")
                        b_ok.setFixedHeight(26)
                        b_ok.setCursor(Qt.CursorShape.PointingHandCursor)
                        b_ok.clicked.connect(
                            lambda _c=False, a=act_rel, btn=b_ok, p=vp:
                                self._clicked_issue_action(btn, a, [p], "已放行并直接发起发布")
                        )
                        r3.addWidget(b_ok, 0)
                        row_btns.append((b_ok, "soft_ok"))
                        self._release_btns.append(b_ok)

                        b_tr = QPushButton("移到重复删除")
                        b_tr.setFixedHeight(26)
                        b_tr.setCursor(Qt.CursorShape.PointingHandCursor)
                        b_tr.clicked.connect(
                            lambda _c=False, a=act_tr, btn=b_tr, p=vp:
                                self._clicked_issue_action(btn, a, [p], "✓ 已移入旁边的「重复删除」文件夹")
                        )
                        r3.addWidget(b_tr, 0)
                        row_btns.append((b_tr, "neutral"))
                        self._release_btns.append(b_tr)

                    elif kind_c == "corrupt":
                        b1 = QPushButton("移到重复删除")
                        b1.setFixedHeight(26)
                        b1.setCursor(Qt.CursorShape.PointingHandCursor)
                        act_tr = {
                            "label": f"清理损坏片：{it['account']}《{it['title'][:14]}》",
                            "kind": "trash_issues",
                            "payload": {"items": [clean_it], "day": self.rep.get("day_iso") or ""},
                        }
                        b1.clicked.connect(
                            lambda _c=False, a=act_tr, btn=b1, p=vp:
                                self._clicked_issue_action(btn, a, [p], "✓ 已移入旁边的「重复删除」文件夹")
                        )
                        r3.addWidget(b1, 0)
                        row_btns.append((b1, "soft_bad"))
                        self._release_btns.append(b1)

                r3.addStretch(1)
                if vp:
                    if kind_c == "corrupt":
                        bv = QPushButton("打开文件夹")
                        bv.setFixedHeight(26)
                        bv.setCursor(Qt.CursorShape.PointingHandCursor)
                        bv.clicked.connect(lambda _c=False, p=vp: self._open_dir(p))
                        r3.addWidget(bv, 0)
                        row_btns.append((bv, "link"))
                    elif kind_c != "dup_file":
                        bv = QPushButton("看原片")
                        bv.setFixedHeight(26)
                        bv.setCursor(Qt.CursorShape.PointingHandCursor)
                        bv.clicked.connect(lambda _c=False, p=vp: self._open_shot(p))
                        r3.addWidget(bv, 0)
                        row_btns.append((bv, "link"))

                cl.addWidget(action_bar)
                self._issue_cards.append((ic, lt, ls))
                self._issue_rows.append({
                    "frame": ic,
                    "badge": lb_badge,
                    "title": lt,
                    "desc": ls,
                    "bar": action_bar,
                    "btns": row_btns,
                    "tone": cls["tone"],
                    "kind": kind_c,
                    "path": vp,
                    "done": False,
                })
                return ic

            for it in issue_items[:4]:
                il_root.addWidget(_make_issue_row(it))
            if len(issue_items) > 4:
                self._more_count = len(issue_items) - 4
                self.b_more = QPushButton(f"展开其余 {self._more_count} 条 ▾")
                self.b_more.setObjectName("link")
                self.b_more.setCursor(Qt.CursorShape.PointingHandCursor)
                self.b_more.clicked.connect(self._toggle_more)
                il_root.addWidget(self.b_more, 0, Qt.AlignmentFlag.AlignLeft)
                mb = QWidget()
                ml = QVBoxLayout(mb)
                ml.setContentsMargins(0, 0, 0, 0)
                ml.setSpacing(6)
                for it in issue_items[4:]:
                    ml.addWidget(_make_issue_row(it))
                mb.hide()
                self._more_box = mb
                il_root.addWidget(mb)
            self.issue_group = ig
            v.addWidget(ig)

        extra_notes = []
        if rename_errs and not issue_items:
            sum_txt = str(self.rep.get("summary") or "").strip()
            if sum_txt:
                extra_notes.append(f"⚠ {sum_txt}")
        for cn in self.rep.get("count_notes") or []:
            extra_notes.append(f"数量提示：{cn}")
        unc = self.rep.get("uncertain_missing") or []
        if unc:
            extra_notes.append(f"后台暂未同步 / 待复核 {len(unc)} 条（未自动补发，稍后可点「去后台查漏发」复核）")
        miss = self.rep.get("missing_accounts") or []
        if miss:
            extra_notes.append("无今日文件夹(跳过)：" + "、".join(miss[:5]) + (f" 等 {len(miss)} 个" if len(miss) > 5 else ""))
        self.lab_extra = QLabel("\n".join(extra_notes)) if extra_notes else None
        if self.lab_extra is not None:
            self.lab_extra.setWordWrap(True)
            v.addWidget(self.lab_extra)

        self.retheme()

    def _toggle_more(self):
        if self._more_box is None or self.b_more is None:
            return
        vis = not self._more_box.isVisible()
        self._more_box.setVisible(vis)
        n = getattr(self, "_more_count", 0)
        self.b_more.setText("收起 ▴" if vis else f"展开其余 {n} 条 ▾")

    def _clicked_issue_action(self, btn: QPushButton, act: dict, paths: list[str], done_note: str, mark_group: str = ""):
        path_set = {p for p in (paths or []) if p}
        self._released_btns.add(id(btn))
        btn.setEnabled(False)
        if mark_group == "dup":
            for b in (self.b_rename_all, self.b_trash_dups):
                if b is not None:
                    self._released_btns.add(id(b))
                    b.setEnabled(False)
            btn.setText("已发起")
        elif mark_group == "overridable":
            if self.b_release_all is not None:
                self._released_btns.add(id(self.b_release_all))
                self.b_release_all.setEnabled(False)
            btn.setText("已发起放行补发")
        else:
            btn.setText("已发起")

        # 将涉及的小卡片原地更新为「已处理」浅灰态，视觉反馈立即可见
        for r in self._issue_rows:
            if r["path"] in path_set:
                r["done"] = True
                r["badge"].setText("已处理")
                r["desc"].setText(done_note)
                r["bar"].hide()
                for rb, _st in r["btns"]:
                    self._released_btns.add(id(rb))
                    rb.setEnabled(False)
        self.retheme()
        if self.on_action is not None:
            self.on_action(act)

    def _clicked_game_batch(self, btn: QPushButton, act: dict, card_ref: dict, done_note: str):
        self._released_btns.add(id(btn))
        btn.setEnabled(False)
        card_ref["done"] = True
        card_ref["tag"].setText("已处理")
        card_ref["tip"].setText(done_note)
        card_ref["bar"].hide()
        for rb, _st in card_ref.get("btns") or []:
            self._released_btns.add(id(rb))
            rb.setEnabled(False)
        self.retheme()
        if self.on_action is not None:
            self.on_action(act)

    def _open_manual_rename(self, item: dict, btn: QPushButton, vp: str):
        acc = str(item.get("account") or "")
        old_title = str(item.get("title") or "")
        new_t, ok = QInputDialog.getText(
            self,
            f"手动改名并发布 · {acc}",
            "输入新的视频标题（建议保留结尾 #话题），点确定后立即改名并自动发布：",
            QLineEdit.EchoMode.Normal,
            old_title,
        )
        if not ok:
            return
        new_t = str(new_t or "").strip()
        if not new_t or new_t == old_title:
            return
        act = {
            "label": f"手动改名并发布：{acc}《{new_t[:14]}》",
            "kind": "manual_rename_publish",
            "payload": {"item": item, "new_title": new_t, "day": self.rep.get("day_iso") or ""},
        }
        self._clicked_issue_action(btn, act, [vp], f"已发起手动改名为《{new_t[:18]}》并发布")

    def _open_dup_compare(
        self, it: dict, btn: QPushButton, act_rel: dict, act_tr: dict, vp: str,
        *, release_label: str = "不是重复，放行并直接发", done_note: str = "已对比确认不是重复，放行并直接发起发布",
    ):
        from gui.dup_compare_dlg import DupCompareDialog, RESULT_RELEASE, RESULT_TRASH, resolve_ref_info
        win = self.window()
        st = getattr(win, "st", None)
        rec = getattr(win, "rec", None)
        acc = str(it.get("account") or "")
        title = str(it.get("title") or "")
        ref_info = resolve_ref_info(st, rec, acc, vp, it.get("dup_ref"))
        dlg = DupCompareDialog(
            account=acc,
            cur_title=title,
            cur_path=vp,
            ref_info=ref_info,
            release_label=release_label,
            show_trash=True,
            parent=self,
        )
        dlg.exec()
        if dlg.action_result == RESULT_RELEASE:
            self._clicked_issue_action(btn, act_rel, [vp], done_note)
        elif dlg.action_result == RESULT_TRASH:
            self._clicked_issue_action(btn, act_tr, [vp], "✓ 已移入旁边的「重复删除」文件夹")

    def _open_shot(self, path: str):
        import os
        if path and os.path.isfile(path):
            try:
                os.startfile(path)
            except OSError:
                pass

    def _open_dir(self, path: str):
        import os
        import subprocess
        if not path:
            return
        try:
            if os.path.isdir(path):
                os.startfile(os.path.normpath(path))
            elif os.path.isfile(path):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            elif os.path.isdir(os.path.dirname(path)):
                os.startfile(os.path.dirname(path))
        except OSError:
            pass

    def set_busy(self, busy: bool):
        for b in self._outro_btns:
            b.setEnabled(not busy)
        for b in self._release_btns:
            b.setEnabled((not busy) and (id(b) not in self._released_btns))

    def sync_state(self):
        pass

    def retheme(self):
        t = TH.cur()
        self.setStyleSheet(
            f"QFrame#apReport {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:14px; }}"
        )
        self.lab_title.setStyleSheet(f"font-size:14px; font-weight:bold; color:{t['tx']}; border:none; background:transparent;")
        if self.lab_clean is not None:
            self.lab_clean.setStyleSheet(
                f"background:{t['ok_bg']}; color:{t['ok']}; border-radius:9px; padding:2px 9px; font-size:11px; font-weight:bold;"
            )
        tone_map = {"acc": t["acc"], "ok": t["ok"], "warn": t["warn"], "bad": t["bad"], "normal": t["tx"]}
        for box, v_lbl, l_lbl, tone in self._tiles:
            box.setStyleSheet(f"QFrame#apMetric {{ background:{t['soft']}; border-radius:10px; border:none; }}")
            v_lbl.setStyleSheet(f"font-size:17px; font-weight:bold; color:{tone_map.get(tone, t['tx'])}; border:none; background:transparent;")
            l_lbl.setStyleSheet(f"font-size:11px; color:{t['mu']}; border:none; background:transparent;")
        if self.lab_prep is not None:
            self.lab_prep.setStyleSheet(f"color:{t['mu']}; font-size:12px; border:none; background:transparent;")
        if self.outro_group is not None:
            self.outro_group.setStyleSheet(
                f"QFrame#apOutroGroup {{ background:{t['acc_bg']}; border:1px solid {t['line']}; border-radius:10px; }}"
            )
            self.lab_outro_head.setStyleSheet(f"color:{t['acc']}; font-weight:bold; font-size:12px; border:none; background:transparent;")
            for ic, lt, ls in self._outro_cards:
                ic.setStyleSheet(f"QFrame#apOutroItem {{ background:{t['card']}; border:1px solid {t['line2']}; border-radius:8px; }}")
                lt.setStyleSheet(f"color:{t['tx']}; font-size:12px; font-weight:bold; border:none; background:transparent;")
                ls.setStyleSheet(f"color:{t['mu']}; font-size:11px; border:none; background:transparent;")
        btn_styles = {
            "primary": (
                f"QPushButton {{ background:{t['acc']}; color:#ffffff; border:none; border-radius:7px; "
                f"padding:0 10px; font-size:11px; font-weight:bold; }}"
                f"QPushButton:hover {{ background:{t['acc_h']}; }}"
                f"QPushButton:disabled {{ background:{t['soft']}; color:{t['dim']}; }}"
            ),
            "solid_ok": (
                f"QPushButton {{ background:{t['ok']}; color:#ffffff; border:none; border-radius:7px; "
                f"padding:0 10px; font-size:11px; font-weight:bold; }}"
                f"QPushButton:disabled {{ background:{t['soft']}; color:{t['dim']}; }}"
            ),
            "soft_acc": (
                f"QPushButton {{ background:{t['acc_bg']}; color:{t['acc']}; border:1px solid {t['acc']}; "
                f"border-radius:7px; padding:0 9px; font-size:11px; font-weight:bold; }}"
                f"QPushButton:hover {{ background:{t['acc']}; color:#ffffff; }}"
                f"QPushButton:disabled {{ background:{t['soft']}; color:{t['dim']}; border-color:{t['line']}; }}"
            ),
            "soft_ok": (
                f"QPushButton {{ background:{t['ok_bg']}; color:{t['ok']}; border:1px solid {t['ok']}; "
                f"border-radius:7px; padding:0 9px; font-size:11px; font-weight:bold; }}"
                f"QPushButton:hover {{ background:{t['ok']}; color:#ffffff; }}"
                f"QPushButton:disabled {{ background:{t['soft']}; color:{t['dim']}; border-color:{t['line']}; }}"
            ),
            "soft_bad": (
                f"QPushButton {{ background:{t['card']}; color:{t['bad']}; border:1px solid {t['line']}; "
                f"border-radius:7px; padding:0 9px; font-size:11px; }}"
                f"QPushButton:hover {{ background:{t['bad_bg']}; border-color:{t['bad']}; }}"
                f"QPushButton:disabled {{ background:{t['soft']}; color:{t['dim']}; border-color:{t['line']}; }}"
            ),
            "neutral": (
                f"QPushButton {{ background:{t['card']}; color:{t['tx2']}; border:1px solid {t['line']}; "
                f"border-radius:7px; padding:0 9px; font-size:11px; }}"
                f"QPushButton:hover {{ background:{t['soft']}; }}"
                f"QPushButton:disabled {{ background:{t['soft']}; color:{t['dim']}; border-color:{t['line']}; }}"
            ),
            "link": (
                f"QPushButton {{ background:transparent; color:{t['acc']}; border:none; "
                f"padding:0 6px; font-size:11px; font-weight:bold; }}"
                f"QPushButton:hover {{ text-decoration:underline; }}"
            ),
        }
        if self.game_group is not None:
            self.game_group.setStyleSheet(
                f"QFrame#apGameGroup {{ background:{t['bad_bg']}; border:1px solid {t['bad']}; border-radius:12px; }}"
            )
            self.lab_game_head.setStyleSheet(f"color:{t['bad']}; font-weight:bold; font-size:13px; border:none; background:transparent;")
            for g in self._game_cards:
                done_g = bool(g.get("done"))
                bg_g = t["soft"] if done_g else t["card"]
                g["frame"].setStyleSheet(
                    f"QFrame#apGameItem {{ background:{bg_g}; border:1px solid {t['line']}; border-radius:10px; }}"
                )
                tg_bg, tg_fg = (t["ok_bg"], t["ok"]) if done_g else (t["bad_bg"], t["bad"])
                g["tag"].setStyleSheet(
                    f"background:{tg_bg}; color:{tg_fg}; border:none; border-radius:5px; padding:1px 6px; font-size:11px; font-weight:bold;"
                )
                g["title"].setStyleSheet(
                    f"color:{t['dim'] if done_g else t['tx']}; font-size:12px; font-weight:bold; border:none; background:transparent;"
                )
                g["cnt"].setStyleSheet(
                    f"color:{t['ok'] if done_g else t['bad']}; font-size:11px; font-weight:bold; border:none; background:transparent;"
                )
                g["tip"].setStyleSheet(f"color:{t['mu']}; font-size:11px; border:none; background:transparent;")
                g["hits_box"].setStyleSheet(
                    f"QFrame#apGameHits {{ background:{t['soft']}; border:none; border-radius:8px; }}"
                )
                for ht, hg, hb in g["hit_labels"]:
                    ht.setStyleSheet(f"color:{t['dim'] if done_g else t['tx']}; font-size:11px; border:none; background:transparent;")
                    if hg is not None:
                        hg.setStyleSheet(
                            f"background:{t['warn_bg']}; color:{t['warn']}; border:none; border-radius:4px; padding:1px 5px; font-size:10px; font-weight:bold;"
                        )
                    if hb is not None:
                        hb.setStyleSheet(btn_styles["link"])
                for gb, st_key in g["btns"]:
                    gb.setStyleSheet(btn_styles.get(st_key, btn_styles["neutral"]))
        if self.issue_group is not None:
            self.issue_group.setStyleSheet(
                f"QFrame#apIssueGroup {{ background:{t['warn_bg']}; border:1px solid {t['warn']}; border-radius:12px; }}"
            )
            self.lab_issue_head.setStyleSheet(f"color:{t['warn']}; font-weight:bold; font-size:13px; border:none; background:transparent;")
            if self.lab_issue_stat is not None:
                self.lab_issue_stat.setStyleSheet(f"color:{t['tx2']}; font-size:11px; border:none; background:transparent;")
            if self._batch_bar is not None:
                self._batch_bar.setStyleSheet(
                    f"QFrame#apBatchBar {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:9px; }}"
                )
            if self._batch_cap is not None:
                self._batch_cap.setStyleSheet(f"color:{t['mu']}; font-size:11px; font-weight:bold; border:none; background:transparent;")
            for b, st_key in self._batch_btns:
                b.setStyleSheet(btn_styles.get(st_key, btn_styles["neutral"]))

            badge_tones = {
                "warn": (t["warn_bg"], t["warn"]),
                "bad": (t["bad_bg"], t["bad"]),
                "acc": (t["acc_bg"], t["acc"]),
                "ok": (t["ok_bg"], t["ok"]),
            }
            for r in self._issue_rows:
                done = bool(r.get("done"))
                bg_c = t["soft"] if done else t["card"]
                r["frame"].setStyleSheet(
                    f"QFrame#apIssueItem {{ background:{bg_c}; border:1px solid {t['line']}; border-radius:10px; }}"
                )
                b_bg, b_fg = (t["ok_bg"], t["ok"]) if done else badge_tones.get(r["tone"], (t["soft"], t["tx2"]))
                r["badge"].setStyleSheet(
                    f"background:{b_bg}; color:{b_fg}; border:none; border-radius:5px; "
                    f"padding:1px 6px; font-size:11px; font-weight:bold;"
                )
                r["title"].setStyleSheet(
                    f"color:{t['dim'] if done else t['tx']}; font-size:12px; font-weight:bold; border:none; background:transparent;"
                )
                r["desc"].setStyleSheet(f"color:{t['mu']}; font-size:11px; border:none; background:transparent;")
                for rb, st_key in r["btns"]:
                    rb.setStyleSheet(btn_styles.get(st_key, btn_styles["neutral"]))
        if self.lab_extra is not None:
            self.lab_extra.setStyleSheet(f"color:{t['dim']}; font-size:12px; border:none; background:transparent;")


class _Bubble(QFrame):
    def __init__(self, msg: dict, on_action, on_cancel_card, compact: bool, parent=None):
        super().__init__(parent)
        self.msg = msg
        self.on_action = on_action
        self.on_cancel_card = on_cancel_card
        self.compact = compact
        self.action_buttons: list[QPushButton] = []
        self.card_widget = None
        role = msg.get("role") or "assistant"
        self.role = role

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        self.card = QFrame()
        self.card.setObjectName("aiBubbleUser" if role == "user" else "aiBubbleBot")
        cv = QVBoxLayout(self.card)
        cv.setContentsMargins(12, 9, 12, 9)
        cv.setSpacing(8)

        card_data = msg.get("card")
        self._is_rich_card = bool(card_data and card_data.get("kind") in ("autopilot_confirm", "autopilot_report"))
        if self._is_rich_card:
            cv.setContentsMargins(0, 0, 0, 0)
            cv.setSpacing(6)
        self.lbl = QLabel(msg.get("text") or "")
        self.lbl.setWordWrap(True)
        self.lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        # 确认卡片与战报卡片自带清晰标题和数字，避免多余啰嗦文字占空间
        if self._is_rich_card:
            self.lbl.hide()
        else:
            cv.addWidget(self.lbl)

        if card_data:
            ck = card_data.get("kind")
            if ck == "autopilot_confirm":
                self.card_widget = _AutopilotConfirmCard(card_data, self.on_action, self.on_cancel_card, compact, self.card)
                cv.addWidget(self.card_widget)
            elif ck == "autopilot_report":
                self.card_widget = _AutopilotReportCard(card_data, compact, on_action=self.on_action, parent=self.card)
                cv.addWidget(self.card_widget)

        actions = list(msg.get("actions") or [])
        if actions:
            af = QWidget()
            af_v = QVBoxLayout(af)
            af_v.setContentsMargins(0, 2, 0, 0)
            af_v.setSpacing(6)
            cur_row: QHBoxLayout | None = None
            cur_chars = 0
            cur_cnt = 0
            max_row_chars = 16 if compact else 22
            for act in actions:
                full_lbl = str(act.get("label") or "执行").strip()
                disp_lbl = full_lbl if len(full_lbl) <= 22 else (full_lbl[:21] + "…")
                b = QPushButton(disp_lbl)
                if disp_lbl != full_lbl:
                    b.setToolTip(full_lbl)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                if act.get("tone") == "primary":
                    b.setObjectName("primary")
                else:
                    b.setObjectName("pill")
                b.clicked.connect(lambda _c=False, a=act: self.on_action(a))
                self.action_buttons.append(b)
                need_new = (
                    compact
                    or cur_row is None
                    or cur_cnt >= 2
                    or (cur_cnt > 0 and cur_chars + len(disp_lbl) > max_row_chars)
                )
                if need_new:
                    if cur_row is not None:
                        cur_row.addStretch(1)
                    cur_row = QHBoxLayout()
                    cur_row.setContentsMargins(0, 0, 0, 0)
                    cur_row.setSpacing(6)
                    af_v.addLayout(cur_row)
                    cur_chars = 0
                    cur_cnt = 0
                cur_row.addWidget(b, 0)
                cur_chars += len(disp_lbl)
                cur_cnt += 1
            if cur_row is not None:
                cur_row.addStretch(1)
            cv.addWidget(af)

        if role == "user":
            row.addStretch(1)
            row.addWidget(self.card, 0)
        else:
            row.addWidget(self.card, 1 if (compact or self._is_rich_card) else 0)
            if not compact and not self._is_rich_card:
                row.addStretch(1)
        if not compact:
            self.card.setMaximumWidth(780)
        outer.addLayout(row)
        self.retheme()

    def set_busy(self, busy: bool):
        for b in self.action_buttons:
            b.setEnabled(not busy)
        if self.card_widget is not None:
            self.card_widget.set_busy(busy)

    def sync_card(self):
        if self.card_widget is not None:
            self.card_widget.sync_state()

    def retheme(self):
        t = TH.cur()
        if self.role == "user":
            self.card.setStyleSheet(
                f"QFrame#aiBubbleUser {{ background:{t['acc_bg']}; border:1px solid {t['line']}; border-radius:12px; }}"
            )
            self.lbl.setStyleSheet(f"color:{t['tx']}; background:transparent; font-size:13px;")
        elif getattr(self, "_is_rich_card", False):
            self.card.setStyleSheet("QFrame#aiBubbleBot { background:transparent; border:none; }")
            self.lbl.setStyleSheet(f"color:{t['tx']}; background:transparent; font-size:13px;")
        else:
            self.card.setStyleSheet(
                f"QFrame#aiBubbleBot {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:12px; }}"
            )
            self.lbl.setStyleSheet(f"color:{t['tx']}; background:transparent; font-size:13px;")
        if self.card_widget is not None:
            self.card_widget.retheme()


class AssistantView(QWidget):
    """AI 助手视图：compact=False 为全屏左右双栏工作台（左对话 + 右 16 号实时看板）；compact=True 为右侧紧凑抽屉。"""

    def __init__(self, hub: AssistantHub, compact: bool = False, on_close=None, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.compact = compact
        self.on_close = on_close
        self._bubbles: list[_Bubble] = []
        self._quick_btns: list[QPushButton] = []
        self.board: _AutopilotBoardPanel | None = None
        self.setObjectName("aiDrawer" if compact else "page")
        self._build()
        self._connect_hub()
        self._rebuild_messages()
        self.retheme()
        if not self.compact:
            self.hub.refresh_board()

    def _build_chat_column(self, parent_lay: QVBoxLayout):
        # 顶栏
        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("AI 助手")
        title.setObjectName("secTitle" if self.compact else "pageTitle")
        head.addWidget(title)
        self.lab_model_dot = QLabel("●")
        head.addWidget(self.lab_model_dot)
        self.lab_model = QLabel("")
        self.lab_model.setObjectName("muted")
        self.lab_model.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        head.addWidget(self.lab_model, 1)
        self.b_log = QPushButton("留痕日志")
        self.b_log.setObjectName("link")
        self.b_log.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_log.setToolTip("查看今天和近 30 天全自动运行的完整留痕记录（每一步时间、成功/跳过/出错原因）")
        self.b_log.clicked.connect(lambda: self.hub.open_log_dialog("", self))
        head.addWidget(self.b_log)
        self.b_clear = QPushButton("清空")
        self.b_clear.setObjectName("link")
        self.b_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_clear.clicked.connect(self.hub.clear)
        head.addWidget(self.b_clear)
        if self.on_close is not None:
            self.b_close = QPushButton("收起")
            self.b_close.setObjectName("link")
            self.b_close.setCursor(Qt.CursorShape.PointingHandCursor)
            self.b_close.clicked.connect(self.on_close)
            head.addWidget(self.b_close)
        parent_lay.addLayout(head)

        # 快捷提问按钮区（2 列或 3 列网格，干净整齐绝不溢出）
        quick_box = QWidget()
        ql = QGridLayout(quick_box)
        ql.setContentsMargins(0, 0, 0, 0)
        ql.setSpacing(6)
        cols = 2 if self.compact else 3
        prompts = [p for p in A.QUICK_PROMPTS if (self.compact or p[0] != "autopilot")]
        total_q = len(prompts)
        for idx, (kind, label, _prompt) in enumerate(prompts):
            b = QPushButton(label)
            b.setObjectName("pill")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=kind, l=label: self.hub.quick(k, l))
            rem = total_q % cols
            span = (cols - rem + 1) if (rem and idx == total_q - 1 and self.compact) else 1
            ql.addWidget(b, idx // cols, idx % cols, 1, span)
            self._quick_btns.append(b)
        parent_lay.addWidget(quick_box)

        # 仅在紧凑抽屉里放独立值守条和紧凑动态卡（全屏页由右栏看板统一承载）
        self.watch_bar = QFrame()
        self.watch_bar.setObjectName("apWatchBar")
        wl = QHBoxLayout(self.watch_bar)
        wl.setContentsMargins(10, 6, 10, 6)
        wl.setSpacing(8)
        self.lab_watch = QLabel("")
        self.lab_watch.setWordWrap(False)
        self.lab_watch.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        wl.addWidget(self.lab_watch, 1)
        self.b_watch_now = QPushButton("立即巡检")
        self.b_watch_now.setObjectName("link")
        self.b_watch_now.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_watch_now.clicked.connect(self.hub.watch_tick_now)
        wl.addWidget(self.b_watch_now)
        self.b_watch_stop = QPushButton("结束值守")
        self.b_watch_stop.setObjectName("link")
        self.b_watch_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_watch_stop.clicked.connect(self.hub.stop_watch)
        wl.addWidget(self.b_watch_stop)
        self.watch_bar.hide()
        if self.compact:
            parent_lay.addWidget(self.watch_bar)
            self.live_card = _AutopilotLiveCard(self.hub.stop, True, self)
            parent_lay.addWidget(self.live_card)

        # 对话消息滚动区
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._msg_host = QWidget()
        self._msg_lay = QVBoxLayout(self._msg_host)
        self._msg_lay.setContentsMargins(2, 4, 6, 4)
        self._msg_lay.setSpacing(10)
        self.welcome = QLabel(
            "直接点上方快捷按钮，或用大白话吩咐我：\n"
            "· 点右侧「🚀 今日全自动」或说「把今天能发的都发了」\n"
            "· 值守中途随时指挥：「跳过 PUBG」「5 分钟巡检一次」\n"
            "· 查后台漏发 / 黑封面 / 过期残留文件夹"
        )
        self.welcome.setWordWrap(True)
        self.welcome.setObjectName("hint")
        self._msg_lay.addWidget(self.welcome)
        self._msg_lay.addStretch(1)
        self.scroll.setWidget(self._msg_host)
        self.scroll.viewport().installEventFilter(self)
        parent_lay.addWidget(self.scroll, 1)

        # 进度条 / 停止按钮（仅非全自动的普通查询显示，彻底避免和右栏全自动停止按钮重复）
        self.status_bar = QWidget()
        sh = QHBoxLayout(self.status_bar)
        sh.setContentsMargins(2, 0, 2, 0)
        sh.setSpacing(8)
        self.lab_status = QLabel("")
        self.lab_status.setObjectName("muted")
        self.lab_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sh.addWidget(self.lab_status, 1)
        self.b_stop = QPushButton("停止")
        self.b_stop.setObjectName("danger")
        self.b_stop.clicked.connect(self.hub.stop)
        sh.addWidget(self.b_stop)
        self.status_bar.hide()
        parent_lay.addWidget(self.status_bar)

        # 输入区
        inp_row = QHBoxLayout()
        inp_row.setSpacing(8)
        self.ed_input = QPlainTextEdit()
        self.ed_input.setPlaceholderText("问点什么，例如：今天有没有漏发或黑封面？（Enter 发送，Shift+Enter 换行）")
        self.ed_input.setFixedHeight(62 if self.compact else 68)
        self.ed_input.installEventFilter(self)
        inp_row.addWidget(self.ed_input, 1)
        self.b_send = QPushButton("发送")
        self.b_send.setObjectName("primary")
        self.b_send.setCursor(Qt.CursorShape.PointingHandCursor)
        self.b_send.clicked.connect(self._send_clicked)
        inp_row.addWidget(self.b_send, 0, Qt.AlignmentFlag.AlignBottom)
        parent_lay.addLayout(inp_row)

    def _build(self):
        if self.compact:
            v = QVBoxLayout(self)
            v.setContentsMargins(12, 14, 12, 12)
            v.setSpacing(10)
            self._chat_card = None
            self._build_chat_column(v)
            return

        # 全屏左右双栏工作台：左 40% 对话区卡片 + 右 60% 16 号实时看板
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 16)
        outer.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        self._chat_card = QFrame()
        self._chat_card.setObjectName("aiChatCard")
        cl = QVBoxLayout(self._chat_card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(10)
        self._build_chat_column(cl)
        splitter.addWidget(self._chat_card)

        self.board = _AutopilotBoardPanel(self.hub, self)
        self.live_card = self.board.live_banner
        splitter.addWidget(self.board)

        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)
        splitter.setSizes([440, 680])
        outer.addWidget(splitter, 1)

    def _connect_hub(self):
        self.hub.message_added.connect(self._add_bubble)
        self.hub.cleared.connect(self._rebuild_messages)
        self.hub.card_updated.connect(self._sync_cards)
        self.hub.watch_status_changed.connect(self._on_watch_status)
        self.hub.live_changed.connect(self._on_live_changed)
        self.hub.accounts_changed.connect(self._on_accounts_changed)
        self.hub.status_changed.connect(self._on_status)
        self.hub.busy_changed.connect(self._on_busy)

    def _on_live_changed(self, info: dict):
        if self.board is not None:
            self.board.update_live(info)
            if bool((info or {}).get("active")):
                self.status_bar.hide()
        else:
            self.live_card.update_state(info)

    def _on_accounts_changed(self, items: list[dict]):
        if self.board is not None:
            self.board.update_accounts(items)

    def _on_watch_status(self, info: dict):
        if self.board is not None:
            self.board.update_watch(info)
            return
        active = bool((info or {}).get("active"))
        self.watch_bar.setVisible(active)
        if not active:
            return
        rem = int(info.get("next_in_sec") or 0)
        mm, ss = rem // 60, rem % 60
        sent, quota = int(info.get("api_sent") or 0), int(info.get("api_quota") or 0)
        busy = bool(info.get("busy"))
        q_str = f" · 今日 {sent}/{quota}" if quota else (f" · 今日已发 {sent}" if sent else "")
        if busy:
            self.lab_watch.setText(f"🟢 值守巡检中…{q_str}")
        else:
            self.lab_watch.setText(f"🟢 值守中 · 下次巡检 {mm:02d}:{ss:02d}{q_str}")
        self.b_watch_now.setEnabled(not busy)
        self.b_watch_stop.setEnabled(not busy)

    def _sync_cards(self):
        for b in self._bubbles:
            b.sync_card()

    def eventFilter(self, obj, ev):
        sc = getattr(self, "scroll", None)
        if sc is not None and obj is sc.viewport() and ev.type() == QEvent.Type.Resize:
            vw = sc.viewport().width()
            if vw > 60:
                self._msg_host.setMaximumWidth(vw)
                sc.horizontalScrollBar().setValue(0)
        ed = getattr(self, "ed_input", None)
        if ed is not None and obj is ed and ev.type() == QEvent.Type.KeyPress:
            if ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (ev.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                self._send_clicked()
                return True
        return super().eventFilter(obj, ev)

    def _send_clicked(self):
        txt = self.ed_input.toPlainText().strip()
        if not txt or self.hub.is_busy():
            return
        self.ed_input.clear()
        self.hub.send(txt)

    def _rebuild_messages(self):
        for b in self._bubbles:
            self._msg_lay.removeWidget(b)
            b.deleteLater()
        self._bubbles.clear()
        for m in self.hub.messages:
            self._insert_bubble(m)
        self.welcome.setVisible(len(self._bubbles) == 0)

    def _insert_bubble(self, msg: dict):
        b = _Bubble(msg, self.hub.trigger_action, self.hub.cancel_card, self.compact, self._msg_host)
        b.set_busy(self.hub.is_busy())
        # 插在尾部 stretch 之前
        self._msg_lay.insertWidget(self._msg_lay.count() - 1, b)
        self._bubbles.append(b)
        self.welcome.setVisible(False)
        QTimer.singleShot(0, self._scroll_bottom)

    def _add_bubble(self, msg: dict):
        self._insert_bubble(msg)

    def _scroll_bottom(self):
        sb = self.scroll.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_status(self, txt: str):
        self.lab_status.setText(txt)
        hide_dup = (self.board is not None and self.hub._live_active)
        self.status_bar.setVisible((not hide_dup) and (bool(txt) or self.hub.is_busy()))

    def _on_busy(self, busy: bool):
        self.b_send.setEnabled(not busy)
        self.b_clear.setEnabled(not busy)
        for b in self._quick_btns:
            b.setEnabled(not busy)
        for bub in self._bubbles:
            bub.set_busy(busy)
        if self.board is not None:
            self.board.set_busy(busy)
        hide_dup = (self.board is not None and self.hub._live_active)
        self.status_bar.setVisible((not hide_dup) and (busy or bool(self.lab_status.text())))

    def retheme(self):
        t = TH.cur()
        has_key = bool(self.hub.agent.ai_config().key)
        self.lab_model_dot.setStyleSheet(
            f"color:{t['ok'] if has_key else t['dim']}; font-size:10px; background:transparent;"
        )
        self.lab_model.setText(self.hub.model_label())
        if self.compact:
            self.setStyleSheet(f"QWidget#aiDrawer {{ background:{t['bg']}; border-left:1px solid {t['line']}; }}")
        elif self._chat_card is not None:
            self._chat_card.setStyleSheet(
                f"QFrame#aiChatCard {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:16px; }}"
            )
            self._msg_host.setStyleSheet(f"background:{t['card']};")
            self.scroll.setStyleSheet(f"QScrollArea {{ background:{t['card']}; border:none; }}")
        self.welcome.setStyleSheet(
            f"background:{t['soft']}; color:{t['mu']}; border:1px solid {t['line2']}; border-radius:12px; padding:12px; font-size:13px;"
        )
        self.watch_bar.setStyleSheet(
            f"QFrame#apWatchBar {{ background:{t['ok_bg']}; border:1px solid {t['ok']}; border-radius:10px; }}"
        )
        self.lab_watch.setStyleSheet(f"color:{t['ok']}; font-weight:bold; font-size:12px; background:transparent;")
        self._on_watch_status(self.hub.watch_info())
        self._on_live_changed(self.hub.live_info())
        if self.board is not None:
            self.board.update_accounts(self.hub.account_cards_info())
            self.board.retheme()
        else:
            self.live_card.retheme()
        for b in self._bubbles:
            b.retheme()
