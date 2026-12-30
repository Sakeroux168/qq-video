"""企业微信表格（doc.weixin.qq.com）独立登录、设置、进度与结果截图弹窗（2026-12-29）。"""
from __future__ import annotations

import os

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from qe import wecom_sheet as WS


class _LoginWorker(QThread):
    prog = Signal(str)
    done = Signal(bool, str)

    def __init__(self, st, parent=None):
        super().__init__(parent)
        self.st = st
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        try:
            ok, msg = WS.open_login(
                self.st,
                on_progress=lambda m: self.prog.emit(m),
                stopped=lambda: self._stop,
            )
            self.done.emit(bool(ok), str(msg or ""))
        except Exception as e:
            self.done.emit(False, f"打开登录窗口失败：{str(e)[:120]}")


class _FillWorker(QThread):
    prog = Signal(str)
    done = Signal(object, str)

    def __init__(self, st, rec, day_iso: str, verify_results: dict | None = None, headless: bool | None = None, parent=None):
        super().__init__(parent)
        self.st = st
        self.rec = rec
        self.day_iso = day_iso
        self.verify_results = verify_results
        self.headless = headless

    def run(self):
        try:
            res = WS.fill_both(
                self.st,
                self.rec,
                self.day_iso,
                verify_results=self.verify_results,
                headless=self.headless,
                on_progress=lambda m: self.prog.emit(m),
            )
            self.done.emit(res, "")
        except Exception as e:
            self.done.emit(None, str(e))


class WecomSheetConfigDialog(QDialog):
    """企业微信双表自动填表设置与扫码登录弹窗。"""

    def __init__(self, st, parent=None):
        super().__init__(parent)
        self.st = st
        self._login_w: _LoginWorker | None = None
        self.setWindowTitle("企业微信自动填表设置")
        self.resize(680, 420)
        v = QVBoxLayout(self)
        v.setSpacing(12)

        intro = QLabel(
            "独立专属浏览器扫码登录企业微信一次即可记住登录态。填表时严格锁死只动指定标签页"
            "（表 1「企鹅号每日发文情况」、表 2「彭超」），绝不碰其他同事的页面。"
        )
        intro.setObjectName("muted")
        intro.setWordWrap(True)
        v.addWidget(intro)

        # 登录状态行
        hl = QHBoxLayout()
        self.lab_st = QLabel(WS.status_text())
        self.lab_st.setWordWrap(True)
        hl.addWidget(self.lab_st, 1)
        self.b_login = QPushButton("扫码登录企业微信表…")
        self.b_login.setObjectName("primary")
        self.b_login.clicked.connect(self._do_login)
        hl.addWidget(self.b_login)
        v.addLayout(hl)

        fm = QFormLayout()
        fm.setSpacing(8)
        self.e_u1 = QLineEdit(str(st.get("wecom_sheet1_url") or WS.DEFAULT_SHEET1_URL))
        self.e_t1 = QLineEdit(str(st.get("wecom_sheet1_tab") or WS.DEFAULT_SHEET1_TAB))
        self.e_u2 = QLineEdit(str(st.get("wecom_sheet2_url") or WS.DEFAULT_SHEET2_URL))
        self.e_t2 = QLineEdit(str(st.get("wecom_sheet2_tab") or WS.DEFAULT_SHEET2_TAB))
        fm.addRow("表 1 链接（每日发文情况）:", self.e_u1)
        fm.addRow("表 1 锁死标签页名:", self.e_t1)
        fm.addRow("表 2 链接（运营三组汇总）:", self.e_u2)
        fm.addRow("表 2 锁死标签页名:", self.e_t2)
        v.addLayout(fm)

        self.k_auto = QCheckBox("发完自动填进两张企业微信表（后台静默更新，不用动手）")
        self.k_auto.setChecked(bool(st.get("wecom_sheet_auto", False)))
        v.addWidget(self.k_auto)

        self.k_headless = QCheckBox("填表时后台静默运行（不弹浏览器窗口；取消勾选则弹到前台看着它填）")
        self.k_headless.setChecked(bool(st.get("wecom_sheet_headless", True)))
        v.addWidget(self.k_headless)

        v.addStretch(1)
        hb = QHBoxLayout()
        hb.addStretch(1)
        b_cancel = QPushButton("取消")
        b_cancel.clicked.connect(self.reject)
        hb.addWidget(b_cancel)
        b_save = QPushButton("保存设置")
        b_save.setObjectName("primary")
        b_save.clicked.connect(self._save)
        hb.addWidget(b_save)
        v.addLayout(hb)

    def _do_login(self):
        self._apply_fields_to_st(save=False)
        self.b_login.setEnabled(False)
        self.lab_st.setText("正在拉起专属浏览器，请用企业微信扫码登录…")
        w = _LoginWorker(self.st, self)
        w.prog.connect(self.lab_st.setText)
        w.done.connect(self._login_done)
        self._login_w = w
        w.start()

    def _login_done(self, ok: bool, msg: str):
        self.b_login.setEnabled(True)
        self.lab_st.setText(("✓ " if ok else "⚠ ") + msg)
        if ok:
            QMessageBox.information(self, "企业微信表格登录", msg)
        else:
            QMessageBox.warning(self, "企业微信表格登录", msg)

    def _apply_fields_to_st(self, save: bool = True):
        self.st["wecom_sheet1_url"] = self.e_u1.text().strip()
        self.st["wecom_sheet1_tab"] = self.e_t1.text().strip() or WS.DEFAULT_SHEET1_TAB
        self.st["wecom_sheet2_url"] = self.e_u2.text().strip()
        self.st["wecom_sheet2_tab"] = self.e_t2.text().strip() or WS.DEFAULT_SHEET2_TAB
        self.st["wecom_sheet_auto"] = bool(self.k_auto.isChecked())
        self.st["wecom_sheet_headless"] = bool(self.k_headless.isChecked())
        if save:
            self.st.save()

    def _save(self):
        self._apply_fields_to_st(save=True)
        self.accept()

    def closeEvent(self, ev):
        if self._login_w is not None and self._login_w.isRunning():
            self._login_w.stop()
            self._login_w.wait(2000)
        super().closeEvent(ev)


class _FillProgressDialog(QDialog):
    """后台执行一键填表，填完展示两张表的摘要和局部截图供一眼确认。"""

    def __init__(self, st, rec, day_iso: str, verify_results: dict | None = None, parent=None):
        super().__init__(parent)
        self.st, self.rec, self.day_iso = st, rec, day_iso
        self.verify_results = verify_results
        self.result_data: dict | None = None
        self.setWindowTitle(f"自动填企业微信表 · {day_iso}")
        self.resize(780, 520)
        v = QVBoxLayout(self)
        v.setSpacing(10)

        self.lab = QLabel("正在连接企业微信表格，准备自动填入…")
        self.lab.setWordWrap(True)
        v.addWidget(self.lab)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.box = QWidget()
        self.box_lay = QVBoxLayout(self.box)
        self.box_lay.setSpacing(10)
        self.scroll.setWidget(self.box)
        self.scroll.hide()
        v.addWidget(self.scroll, 1)

        hb = QHBoxLayout()
        hb.addStretch(1)
        self.b_open = QPushButton("打开截图文件夹")
        self.b_open.hide()
        self.b_open.clicked.connect(lambda: os.startfile(WS._shot_dir()) if os.name == "nt" else None)
        hb.addWidget(self.b_open)
        self.b_close = QPushButton("关闭")
        self.b_close.setEnabled(False)
        self.b_close.clicked.connect(self.accept)
        hb.addWidget(self.b_close)
        v.addLayout(hb)

        self.w = _FillWorker(st, rec, day_iso, verify_results=verify_results, parent=self)
        self.w.prog.connect(self.lab.setText)
        self.w.done.connect(self._finished)
        self.w.start()

    def _finished(self, res, err: str):
        self.b_close.setEnabled(True)
        if err or not res:
            self.lab.setText(f"⚠ 填表没成功：{err or '未知错误'}")
            return
        self.result_data = res
        self.lab.setText(res.get("summary") or "✓ 填表完成")
        shots = [p for p in (res.get("screenshots") or []) if p and os.path.isfile(p)]
        if shots:
            self.scroll.show()
            self.b_open.show()
            for idx, sp in enumerate(shots, 1):
                cap = QLabel(f"表 {idx} 填完实拍截图（{os.path.basename(sp)}）：")
                cap.setObjectName("muted")
                self.box_lay.addWidget(cap)
                img = QLabel()
                pm = QPixmap(sp)
                if not pm.isNull():
                    img.setPixmap(pm.scaledToWidth(710, Qt.TransformationMode.SmoothTransformation))
                img.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self.box_lay.addWidget(img)
            self.box_lay.addStretch(1)


def run_fill_dialog(parent, st, rec, day_iso: str, verify_results: dict | None = None) -> dict | None:
    """入口：未登录时引导扫码登录一次，已登录则执行一键填两张表并展示结果截图。"""
    if not WS.is_logged_in():
        r = QMessageBox.question(
            parent,
            "首次登录企业微信表格",
            "还没登录过企业微信表格。\n\n现在打开专属浏览器扫一次企业微信二维码吗？\n（扫一次就会加密记住登录态，以后就能一键/发完自动填表）",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if r != QMessageBox.StandardButton.Yes:
            return None
        dlg_cfg = WecomSheetConfigDialog(st, parent)
        dlg_cfg.exec()
        if not WS.is_logged_in():
            return None
    dlg = _FillProgressDialog(st, rec, day_iso, verify_results=verify_results, parent=parent)
    dlg.exec()
    return dlg.result_data
