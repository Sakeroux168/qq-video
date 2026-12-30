"""局域网看板「多成员访问码」管理弹窗（2026-12-29）：
给不同成员发独立 4 位访问口令，成员进去只能看到分配给自己的账号，
可使用开放的「转竖屏」「查/剪片尾」并点「通知组长」，绝不能越权看别人或直接发布。
"""
from __future__ import annotations

import random

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from qe import apiacc, leader_board as LB


def _all_selectable_accounts(st) -> list[tuple[str, str]]:
    """返回 [(账号名, 分类标签)]，教育号放最前方便试点勾选。"""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for nk in (st.account_names() if hasattr(st, "account_names") else []):
        if nk and nk not in seen:
            seen.add(nk)
            out.append((nk, "教育"))
    for a in (apiacc.load() or []):
        nk = str(a.get("nick") or "").strip()
        if nk and nk not in seen and a.get("enabled", True):
            seen.add(nk)
            out.append((nk, "接口号"))
    return out


class _MemberEditDialog(QDialog):
    def __init__(self, st, existing_pins: set[str], member: dict | None = None, parent=None):
        super().__init__(parent)
        self.st = st
        self.existing_pins = set(existing_pins)
        self.member_out: dict | None = None
        self.setWindowTitle("编辑成员访问码" if member else "新增成员访问码")
        self.resize(460, 520)

        v = QVBoxLayout(self)
        v.setSpacing(10)

        fm = QFormLayout()
        self.e_name = QLineEdit(str((member or {}).get("name") or ""))
        self.e_name.setPlaceholderText("例如：教育小王")
        fm.addRow("成员姓名:", self.e_name)

        w_pin = QWidget()
        hp = QHBoxLayout(w_pin)
        hp.setContentsMargins(0, 0, 0, 0)
        hp.setSpacing(6)
        init_pin = str((member or {}).get("pin") or "")
        if not init_pin:
            for _ in range(30):
                cand = str(random.randint(1000, 9999))
                if cand not in self.existing_pins:
                    init_pin = cand
                    break
        self.e_pin = QLineEdit(init_pin)
        self.e_pin.setMaxLength(12)
        self.e_pin.setPlaceholderText("4~6 位数字")
        b_rand = QPushButton("随机换码")
        b_rand.clicked.connect(self._rand_pin)
        hp.addWidget(self.e_pin, 1)
        hp.addWidget(b_rand)
        fm.addRow("专属口令:", w_pin)
        v.addLayout(fm)

        v.addWidget(QLabel("开放功能（默认勾选以下 4 项，可按需增减）："))
        tools = set((member or {}).get("tools") or ["vertical", "outro", "cover", "title"])
        self.k_vert = QCheckBox("一键转竖屏（自动调动主机与子端加速）")
        self.k_vert.setChecked("vertical" in tools)
        self.k_outro = QCheckBox("查片尾 + 自由剪辑起止区间（原片自动留底备份）")
        self.k_outro.setChecked("outro" in tools)
        self.k_cov = QCheckBox("看/调教育封面（仅显示 9:16 和 2.35:1，调完自动同步发布端）")
        self.k_cov.setChecked(("cover" in tools) or (member is None))
        self.k_title = QCheckBox("处理标题（一键整理标题 / 单条改名 / 批量换话题 / 撤销改名）")
        self.k_title.setChecked(("title" in tools) or (member is None) or (not (member or {}).get("tools_v2")))
        v.addWidget(self.k_vert)
        v.addWidget(self.k_outro)
        v.addWidget(self.k_cov)
        v.addWidget(self.k_title)

        v.addWidget(QLabel("允许查看和处理的账号（成员只看得到勾选的）："))
        self.lst_acc = QListWidget()
        cur_accs = set((member or {}).get("accounts") or [])
        for nk, tag in _all_selectable_accounts(st):
            it = QListWidgetItem(f"[{tag}] {nk}")
            it.setData(Qt.ItemDataRole.UserRole, nk)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            # 新增成员时默认帮勾选教育号，点一下就能微调
            checked = (nk in cur_accs) if member is not None else (tag == "教育")
            it.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
            self.lst_acc.addItem(it)
        v.addWidget(self.lst_acc, 1)

        hb = QHBoxLayout()
        hb.addStretch(1)
        b_no = QPushButton("取消")
        b_no.clicked.connect(self.reject)
        b_ok = QPushButton("保存成员")
        b_ok.setObjectName("primary")
        b_ok.clicked.connect(self._ok)
        hb.addWidget(b_no)
        hb.addWidget(b_ok)
        v.addLayout(hb)

    def _rand_pin(self):
        for _ in range(50):
            cand = str(random.randint(1000, 9999))
            if cand not in self.existing_pins:
                self.e_pin.setText(cand)
                return

    def _ok(self):
        name = self.e_name.text().strip()
        pin = self.e_pin.text().strip()
        if not name:
            QMessageBox.warning(self, "提示", "请填写成员姓名")
            return
        if len(pin) < 4:
            QMessageBox.warning(self, "提示", "专属口令至少需要 4 位数字/字符")
            return
        if pin in self.existing_pins:
            QMessageBox.warning(self, "口令冲突", "这个口令和组长或其他成员的口令重了，请换一个")
            return
        accs = []
        for i in range(self.lst_acc.count()):
            it = self.lst_acc.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                accs.append(str(it.data(Qt.ItemDataRole.UserRole)))
        if not accs:
            QMessageBox.warning(self, "提示", "请至少勾选 1 个负责的账号")
            return
        tools = []
        if self.k_vert.isChecked():
            tools.append("vertical")
        if self.k_outro.isChecked():
            tools.append("outro")
        if self.k_cov.isChecked():
            tools.append("cover")
        if self.k_title.isChecked():
            tools.append("title")
        self.member_out = {
            "name": name, "pin": pin, "accounts": accs,
            "tools": tools or ["vertical", "outro", "cover", "title"],
            "tools_v2": True, "enabled": True,
        }
        self.accept()


class BoardMembersDialog(QDialog):
    """管理看板成员访问码（独立口令、可见账号、开放工具与一键复制发给成员）。"""

    def __init__(self, st, board_url: str, parent=None):
        super().__init__(parent)
        self.st = st
        self.board_url = board_url
        self.members: list[dict] = [dict(m) for m in LB.list_members(st)]
        self.setWindowTitle("管理成员访问码（多成员分工）")
        self.resize(620, 420)

        v = QVBoxLayout(self)
        v.setSpacing(10)
        tip = QLabel(
            "所有人都打开同一个局域网网址，输入不同口令自动区分身份：\n"
            "· 成员只能看到自己勾选的账号，支持转竖屏、查/剪片尾，弄好后点「通知组长」在组长右下角弹窗提醒；\n"
            "· 成员看不到全组汇总，也不能直接发布。"
        )
        tip.setObjectName("muted")
        tip.setWordWrap(True)
        v.addWidget(tip)

        self.lst = QListWidget()
        self.lst.itemDoubleClicked.connect(lambda _it: self._edit())
        v.addWidget(self.lst, 1)

        hb = QHBoxLayout()
        b_add = QPushButton("+ 新增成员")
        b_add.setObjectName("primary")
        b_add.clicked.connect(self._add)
        b_ed = QPushButton("修改")
        b_ed.clicked.connect(self._edit)
        b_copy = QPushButton("复制网址和专属口令")
        b_copy.clicked.connect(self._copy)
        b_del = QPushButton("删除")
        b_del.setObjectName("danger")
        b_del.clicked.connect(self._del)
        b_close = QPushButton("完成")
        b_close.clicked.connect(self.accept)
        hb.addWidget(b_add)
        hb.addWidget(b_ed)
        hb.addWidget(b_copy)
        hb.addWidget(b_del)
        hb.addStretch(1)
        hb.addWidget(b_close)
        v.addLayout(hb)

        self._reload()

    def _reload(self):
        self.lst.clear()
        tool_cn = {"vertical": "转竖屏", "outro": "剪片尾/剪辑", "cover": "调封面(9:16/2.35:1)", "title": "处理标题"}
        for m in self.members:
            accs = "、".join(m.get("accounts") or [])
            tls = " + ".join(tool_cn.get(t, t) for t in (m.get("tools") or []))
            it = QListWidgetItem(f"{m['name']}  ｜  口令：{m['pin']}  ｜  功能：{tls}\n    负责账号：{accs}")
            self.lst.addItem(it)

    def _save(self):
        self.st["board_members"] = list(self.members)
        self.st.save()

    def _used_pins(self, skip_idx: int = -1) -> set[str]:
        used = {LB.ensure_pin(self.st)}
        for i, m in enumerate(self.members):
            if i != skip_idx:
                used.add(str(m.get("pin") or ""))
        return used

    def _add(self):
        dlg = _MemberEditDialog(self.st, self._used_pins(), None, self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.member_out:
            self.members.append(dlg.member_out)
            self._save()
            self._reload()

    def _edit(self):
        k = self.lst.currentRow()
        if not (0 <= k < len(self.members)):
            return
        dlg = _MemberEditDialog(self.st, self._used_pins(skip_idx=k), self.members[k], self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.member_out:
            self.members[k] = dlg.member_out
            self._save()
            self._reload()

    def _del(self):
        k = self.lst.currentRow()
        if not (0 <= k < len(self.members)):
            return
        m = self.members[k]
        if QMessageBox.question(
            self, "删除成员", f"删除「{m['name']}」的访问码（删除后对方口令立即失效）？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.members.pop(k)
        self._save()
        self._reload()

    def _copy(self):
        k = self.lst.currentRow()
        if not (0 <= k < len(self.members)):
            QMessageBox.information(self, "提示", "请先选中一个成员")
            return
        m = self.members[k]
        txt = f"视频预处理工作台（{m['name']}专用）：{self.board_url}\n专属访问口令：{m['pin']}"
        QApplication.clipboard().setText(txt)
        QMessageBox.information(self, "已复制", f"已复制到剪贴板，直接发给「{m['name']}」即可：\n\n{txt}")
