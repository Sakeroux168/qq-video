"""「找视频重发」窗口(用户 2026-10-25 / 2026-12-29 升级):输入标题里的几个字 → 列出发过的 → 选一条:
一键「删后台并挪回重发」（先删企鹅号后台原稿，确认删掉后再把本地视频与封面挪回今天 / 明天重发），
也支持「仅挪回本地」「仅删后台」「复制标题」。逻辑在 qe/redo.py 与 qe/remote_manage.py。"""
import os
import re
from datetime import timedelta

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QVBoxLayout)

from qe import eduweb, redo, remote_manage
from qe.config import bj_now


class FindDialog(QDialog):
    def __init__(self, rec, st, parent=None, after=None):
        """after = 挪回去以后叫一下(刷新教育号 / 16 个号页)。"""
        super().__init__(parent)
        self.rec, self.st, self.after = rec, st, after
        self.setWindowTitle("找视频重发")
        self.resize(860, 560)
        v = QVBoxLayout(self)
        tip = QLabel("输入标题里的几个字,找出发过的视频。点「删后台并挪回重发」会先自动删掉企鹅号后台原视频，确认删成功后"
                     "再把视频和封面挪回素材盘重发（如后台已手动删过，可点「仅挪回本地」）。")
        tip.setObjectName("muted")
        tip.setWordWrap(True)
        v.addWidget(tip)
        h = QHBoxLayout()
        self.e = QLineEdit()
        self.e.setPlaceholderText("标题里的几个字,比如:幼小衔接必备")
        self.e.returnPressed.connect(self.find)
        h.addWidget(self.e, 1)
        b = QPushButton("找")
        b.clicked.connect(self.find)
        h.addWidget(b)
        v.addLayout(h)
        self.lst = QListWidget()
        self.lst.setWordWrap(True)                          # 归档的位置很长:折行,别横着拖
        self.lst.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.lst.setSpacing(3)
        self.lst.currentRowChanged.connect(lambda _r: self._sel())
        v.addWidget(self.lst, 1)
        self.lab = QLabel("")
        self.lab.setWordWrap(True)
        v.addWidget(self.lab)
        a = QHBoxLayout()
        a.addWidget(QLabel("挪回哪天:"))
        self.c_day = QComboBox()
        n = bj_now()
        for k, name in ((0, "今天"), (1, "明天")):
            t = n + timedelta(days=k)
            self.c_day.addItem(f"{name}({t.month}.{t.day})", f"{t.month}.{t.day}")
        a.addWidget(self.c_day)
        a.addStretch(1)
        self.b_copy = QPushButton("复制标题(去后台搜)")
        self.b_copy.clicked.connect(self.copy)
        a.addWidget(self.b_copy)
        self.b_del = QPushButton("仅删后台…")
        self.b_del.setObjectName("danger")
        self.b_del.setToolTip("只在企鹅号后台删掉这条视频（删了找不回），不挪回本地重发")
        self.b_del.clicked.connect(self.delete)
        a.addWidget(self.b_del)
        self.b_back_only = QPushButton("仅挪回本地")
        self.b_back_only.setToolTip("如果你已经在企鹅号后台手动删过原视频，点这个只把本地视频和封面挪回来")
        self.b_back_only.clicked.connect(lambda: self.pull_back(delete_remote=False))
        a.addWidget(self.b_back_only)
        self.b_back = QPushButton("删后台并挪回重发")
        self.b_back.setObjectName("primary")
        self.b_back.clicked.connect(self.pull_back)
        a.addWidget(self.b_back)
        v.addLayout(a)
        self.rows = []
        self._sel()

    @staticmethod
    def _already_deleted_remote(r: dict | None) -> bool:
        if not r:
            return False
        note = str(r.get("note") or "")
        return ("在企鹅号上删掉了" in note) or ("已在企鹅号删除" in note)

    @staticmethod
    def _can_delete_remote(r: dict | None) -> bool:
        if not r or r.get("status") != "已发":
            return False
        if redo.is_api(r):
            return True
        if re.search(r"article_id=\w+", str(r.get("note") or "")):
            return True
        try:
            return bool(eduweb.is_logged_in(str(r.get("account") or "")))
        except Exception:
            return False

    def find(self):
        self.rows = redo.search(self.rec, self.e.text())
        self.lst.clear()
        for r in self.rows:
            where = redo.locate(self.st, r)
            st = {"已发": "已发", "摆好": "摆好没确认", "结果不明": "不确定发没发", "发布中": "不确定发没发", "没发成": "没发成"}.get(r["status"], r["status"])
            if self._already_deleted_remote(r):
                st = f"{st}(后台已删)"
            when = str(r.get("published_at") or r.get("prepared_at") or "")[5:16]
            it = QListWidgetItem(f"{r['title']}\n    {r['account']} · {r.get('date') or ''} 文件夹 · {st} {when}\n    "
                                 + ("现在在:" + os.path.dirname(where) if where else "视频文件找不到了"))
            it.setToolTip(where or "")
            if not where:
                it.setForeground(Qt.GlobalColor.gray)
            self.lst.addItem(it)
        self.lab.setText(f"找到 {len(self.rows)} 条" if self.rows else ("没找到,换几个字试试" if self.e.text().strip() else ""))
        if self.rows:
            self.lst.setCurrentRow(0)
        self._sel()

    def _cur(self):
        k = self.lst.currentRow()
        return self.rows[k] if 0 <= k < len(self.rows) else None

    def _md(self) -> str:
        """挪回哪天:按点的时候算(窗口开着跨过半夜,「今天」也跟着变;审查 2026-10-26)。"""
        t = bj_now() + timedelta(days=max(0, self.c_day.currentIndex()))
        return f"{t.month}.{t.day}"

    def _sel(self):
        r = self._cur()
        self.b_copy.setEnabled(bool(r))
        no = redo.why_not_movable(r) if r else ""
        movable = bool(r) and not no and bool(redo.locate(self.st, r))
        can_del = self._can_delete_remote(r)
        will_auto_del = can_del and not self._already_deleted_remote(r)

        self.b_back.setText("删后台并挪回重发" if will_auto_del else "挪回去重发")
        self.b_back.setEnabled(movable)
        self.b_back.setToolTip(
            no or (
                "先自动在企鹅号后台删掉原视频，确认删掉后再把本地视频和封面挪回重发"
                if will_auto_del else
                "视频和封面挪回那天的文件夹,记录改成没发,之后能再发(不会自己发)"
            )
        )
        self.b_back_only.setVisible(will_auto_del)
        self.b_back_only.setEnabled(movable and will_auto_del)
        if r and no:
            self.lab.setText(no)
        self.b_del.setEnabled(can_del)
        self.b_del.setVisible(not r or can_del or redo.is_api(r))

    def copy(self):
        r = self._cur()
        if r:
            QApplication.clipboard().setText(r["title"])
            self.lab.setText("标题复制好了:去企鹅号后台「内容管理」搜一下")

    def pull_back(self, delete_remote: bool | None = None):
        r = self._cur()
        if not r:
            return
        md = self._md()
        no = redo.why_not_movable(r) or redo.busy_reason(self)
        if no:
            QMessageBox.information(self, "挪回去重发", no)
            return
        dst = redo.target_dir(self.st, r, md)
        from gui.api_tab import ask
        auto_del = (self._can_delete_remote(r) and not self._already_deleted_remote(r)) if delete_remote is None else bool(delete_remote)

        if auto_del:
            m = re.search(r"article_id=(\w+)", str(r.get("note") or ""))
            when = str(r.get("published_at") or "")[5:16] or "?"
            aid_s = f" · 文章编号 {m.group(1)}" if m else ""
            if not ask(
                self,
                "删后台并挪回重发",
                f"「{r['title'][:40]}」（{r['account']}）\n发布时间 {when}{aid_s}\n\n"
                f"将按顺序执行：\n"
                f"1. 先在企鹅号后台删掉原来那条（删了找不回）；\n"
                f"2. 确认后台删成功后，把视频和封面挪回：\n{dst}\n\n"
                f"（如果后台删失败，本地文件不会动；如你已在后台手动删过，请点「仅挪回本地」）",
                "删后台并挪回",
                "先不",
                default_no=True,
                danger=True,
                slide=True,
            ):
                return
            self.lab.setText("正在企鹅号后台删除原视频…")
            QApplication.processEvents()
            ok, dmsg = remote_manage.delete_row_for_redo(self.st, r)
            if not ok:
                self.lab.setText(f"后台没删成：{dmsg}")
                QMessageBox.warning(
                    self,
                    "删后台没成功，已停止挪回",
                    f"企鹅号后台删稿失败，为防重复发布，本地视频暂未挪回：\n\n{dmsg}\n\n"
                    f"如果你确认后台已经删掉了，可以点旁边的「仅挪回本地」。",
                )
                return
            self.rec.note_once(r["id"], "(找视频重发:在企鹅号上删掉了)")
            del_prefix = f"✓ {dmsg}\n"
        else:
            if not ask(self, "挪回去重发", f"「{r['title'][:40]}」\n\n视频和封面挪到:\n{dst}\n\n记录改成没发,之后在"
                       + ("「16 个号」" if redo.is_api(r) else "「教育号」") + f"页选 {md} 就能再发(不会自己发)。\n"
                       + ("企鹅号上原来那条若还没删,记得去后台删一下。" if not self._already_deleted_remote(r) else "后台原视频已标记删除。"),
                       "挪回去", "先不"):
                return
            del_prefix = ""

        out = {}
        new, why = redo.pull_back(self.st, self.rec, r, md, out)    # 补发不占那天的规定条数:额度在里面加(用户 2026-10-26)
        if why:
            QMessageBox.warning(self, "挪回去重发", (f"{del_prefix}但本地挪回失败：" if del_prefix else "") + why)
            self.find()
            return
        self.lab.setText(f"{del_prefix}挪回去了:{new}" + (f"\n「{r['account']}」{md} 多加了 1 条(补发的这条不占那天的规定条数)" if out.get("room") else "")
                         + ("\n" + ";".join(out["warn"]) if out.get("warn") else ""))
        if self.after:
            try:
                self.after()
            except Exception:
                pass
        self.find()

    def delete(self):
        r = self._cur()
        if not r or not self._can_delete_remote(r):
            return
        from gui.api_tab import ask
        m = re.search(r"article_id=(\w+)", r.get("note") or "")
        when = str(r.get("published_at") or "")[5:16] or "?"
        # 审查 2026-10-26:同一个位置发过两次时容易删错 —— 写清楚是哪天发的、文章编号多少
        if not ask(self, "在企鹅号上删掉", f"「{r['title'][:40]}」({r['account']})\n发布时间 {when} · 文章编号 {m.group(1) if m else '?'}\n\n"
                   "在企鹅号上删掉这条，并同步清掉软件里的已发记录与看板异常提示？\n删了找不回来。（同一个视频发过好几次的，先去后台对一下是不是这一条）",
                   "删掉", "先不", default_no=True, danger=True, slide=True):
            return
        self.lab.setText("正在企鹅号后台删除原视频…")
        self.b_del.setEnabled(False)
        QApplication.processEvents()
        try:
            if redo.is_api(r):
                why = redo.delete_on_platform(r)
                if why:
                    self.lab.setText(f"后台没删成：{why}")
                    QMessageBox.warning(self, "在企鹅号上删掉", why)
                    return
            else:
                ok, dmsg = remote_manage.delete_row_for_redo(self.st, r)
                if not ok:
                    self.lab.setText(f"后台没删成：{dmsg}")
                    QMessageBox.warning(self, "在企鹅号上删掉", dmsg)
                    return
        finally:
            self.b_del.setEnabled(True)
        n_void = 0
        if hasattr(self.rec, "void_sent_by_id"):
            try:
                n_void = int(self.rec.void_sent_by_id(r["id"], "(找视频重发:已在企鹅号删除并释放额度)") or 0)
            except Exception:
                n_void = 0
        if not n_void:
            self.rec.note_once(r["id"], "(找视频重发:在企鹅号上删掉了)")
        try:
            from qe import leader_board
            leader_board.clear_deleted_anomaly(
                str(r.get("published_at") or "")[:10],
                aid=(m.group(1) if m else ""),
                nick=str(r.get("account") or ""),
                title=str(r.get("title") or ""),
            )
        except Exception:
            pass
        self.find()
        self.lab.setText("✓ 已在企鹅号删掉，软件已发记录、今日额度及组长端异常提示已同步清除。")
        if self.after:
            try:
                self.after()
            except Exception:
                pass
