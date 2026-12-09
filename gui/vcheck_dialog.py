"""罐头页右键「去企鹅号查选中的 N 条」(用户 2026-11-09:「再来一个功能去企鹅号查 选中的视频有没有发上去」)。

用这个号「只查」的钥匙(或者 16 个号的钥匙)读企鹅号后台列表,按标题对,一条一行说结果。只读,不发、不删。
对不上的能改(默认不勾,人自己勾):
- 软件记已发、企鹅号上没有 / 打回 / 删了 →「改回还没发」(Records.undo_sent,和右键「不算已发」一样)
- 软件记没发、企鹅号上其实有 →「标成已发」(发布时间用企鹅号上的)
"""
from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout)

from qe import apiacc, verify

NO_KEY = "这个号还没取钥匙,查不了(左下角「设置」→「登录取钥匙…」选这个号,扫一次码)"


class VCheckWorker(QThread):
    one = Signal(str, list)        # 号, [结果](verify.check_videos 的;查不了的每条 kind="err")
    step = Signal(str)

    def __init__(self, groups: dict, today: str, parent=None):
        super().__init__(parent)
        self.groups, self.today = groups, today
        self.stop = False

    def run(self):
        from qe import omapi
        keys = {a.get("nick"): a for a in apiacc.check_accounts()}
        for k, (nick, items) in enumerate(self.groups.items()):
            if self.stop:
                return
            self.step.emit(f"正在通过创作罐头实时查「{nick}」({k + 1} / {len(self.groups)}，含已发布 / 审核中 / 加工中 / 定时 / 草稿)…")
            a = keys.get(nick)
            try:
                cl = omapi.Client(a["client_id"], apiacc.unseal(a["secret"])) if a else None
                res = verify.check_videos(cl, items, self.today, stopped=lambda: self.stop, nick=nick, open_if_needed=True)
            except Exception as e:
                why = omapi.redact(str(e))[:80] if hasattr(omapi, "redact") else str(e)[:80]
                res = [dict(it, kind="err", text=f"查不了:{why}", fix="") for it in items]
            if not self.stop:
                self.one.emit(nick, res)


class VCheckDialog(QDialog):
    def __init__(self, rec, vids: list, items: list[dict], today: str, parent=None, batch_id: str = ""):
        """vids[i] 对应 items[i](items 里 i 是下标)。
        batch_id 非空时进入「核对这批摆好」一键结算模式：发上的自动勾「标成已发」，没发上的自动勾「解开待发」。
        changed: 改过记录,关了以后罐头页要刷新；reconciled: 批结算按钮已执行。"""
        super().__init__(parent)
        self.rec, self.vids, self.changed = rec, vids, False
        self.batch_id = str(batch_id or "")
        self.reconciled = False
        nicks_s = "、".join(dict.fromkeys(v.account for v in vids))
        if self.batch_id:
            self.setWindowTitle(f"去后台核对这批 · {nicks_s} · 共 {len(vids)} 条")
        else:
            self.setWindowTitle(f"查罐头状态 · {nicks_s} · 共 {len(vids)} 条")
        self.resize(1020, 560)
        v = QVBoxLayout(self)
        self.head = QLabel(
            f"正在通过创作罐头实时查 {len(vids)} 条（含已发布 / 审核中 / 加工中 / 定时 / 草稿）…"
        )
        self.head.setObjectName("heroBig")
        self.head.setStyleSheet("font-size:18px;")
        self.head.setWordWrap(True)
        v.addWidget(self.head)
        sub = QLabel(
            "只读企鹅号后台（含已发布 / 定时发布 / 审核中 / 加工中 / 草稿 / 发布页待发布），不发、不删。查完核对无误后，点右下角一键更新本批状态。"
            if self.batch_id else
            "通过创作罐头实时读企鹅号后台（已发布 / 审核中 / 加工中 / 定时发布 / 草稿 / 发布页待发布），只读不发不删；对不上的可勾选后点右下角同步状态。"
        )
        sub.setObjectName("muted")
        sub.setWordWrap(True)
        v.addWidget(sub)
        self.t = QTableWidget(len(vids), 4)
        self.t.setHorizontalHeaderLabels(["处理动作" if self.batch_id else "改", "标题", "软件里", "企鹅号上"])
        self.t.verticalHeader().setVisible(False)
        self.t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        hh = self.t.horizontalHeader()
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.t.setColumnWidth(0, 150)
        self.t.setColumnWidth(2, 92 if self.batch_id else 80)
        self.t.setWordWrap(True)
        self.t.setTextElideMode(Qt.TextElideMode.ElideNone)   # 长标题折行显示全,不在末尾变「…」
        hh.sectionResized.connect(lambda *_: self._fit())   # 窗口宽度定了 / 拉宽以后,折行的标题不被截掉
        self.rows = {}                                   # 下标 -> 结果
        for k, it in enumerate(items):
            self.rows[it["i"]] = dict(it, kind="", text="查中…", fix="")
            self._row(k)
        v.addWidget(self.t, 1)
        h = QHBoxLayout()
        self.lab = QLabel("")
        self.lab.setWordWrap(True)
        h.addWidget(self.lab, 1)
        self.b_reconcile = QPushButton("按核对结果一键更新")
        self.b_reconcile.setObjectName("primary")
        self.b_reconcile.setToolTip("企鹅号已发/已定时的标成「已发」（保留企鹅号发布时间），确实没发上的解开「摆好等发布」回到待发")
        self.b_reconcile.clicked.connect(self.apply_reconcile)
        self.b_reconcile.setEnabled(False)
        self.b_reconcile.setVisible(bool(self.batch_id))
        h.addWidget(self.b_reconcile)
        self.b_unsend = QPushButton("改回还没发")
        self.b_unsend.setToolTip("勾上的「软件记已发、企鹅号上没有」的:软件里改回还没发(之后还会摆),不动文件")
        self.b_unsend.clicked.connect(lambda: self.apply("unsend"))
        self.b_unstage = QPushButton("解开待发")
        self.b_unstage.setToolTip("勾上的「软件记摆好等发布、企鹅号上没有」的:解开回到待发,之后还能重摆")
        self.b_unstage.clicked.connect(lambda: self.apply("unstage"))
        self.b_mark = QPushButton("标成已发")
        self.b_mark.setToolTip("勾上的「软件记没发/摆好、企鹅号上其实已有（含已发布/审核中/加工中/定时）」的:记成已发,时间用企鹅号上的")
        self.b_mark.clicked.connect(lambda: self.apply("mark"))
        for b in (self.b_unsend, self.b_unstage, self.b_mark):
            b.setEnabled(False)
            b.setVisible(not bool(self.batch_id))
            h.addWidget(b)
        b = QPushButton("关闭")
        b.clicked.connect(self.close)
        h.addWidget(b)
        v.addLayout(h)
        self.t.itemChanged.connect(self._buttons)
        groups = {}
        for it in items:
            groups.setdefault(it["account"], []).append(it)
        self.w = VCheckWorker(groups, today, self)
        self.w.step.connect(self.lab.setText)
        self.w.one.connect(self._one)
        self.w.finished.connect(self._end)
        self.w.start()

    def _order(self) -> list[int]:
        return list(self.rows)

    def _row(self, k: int):
        from gui.theme import cur
        from PySide6.QtGui import QBrush, QColor
        i = self._order()[k]
        r = self.rows[i]
        self.t.blockSignals(True)
        fix = r.get("fix") or ""
        c0 = QTableWidgetItem({"unsend": "改回还没发", "mark": "标成已发", "unstage": "解开待发"}.get(fix, ""))
        if fix and not r.get("done"):
            c0.setFlags(c0.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            auto_chk = bool(self.batch_id and fix in ("mark", "unstage"))
            c0.setCheckState(Qt.CheckState.Checked if auto_chk else Qt.CheckState.Unchecked)
        elif r.get("done"):
            c0.setText("✓ " + r["done"])
        c0.setData(Qt.ItemDataRole.UserRole, i)
        soft = "已发" if r.get("sent_day") else ("摆好等发布" if r.get("staged") else "还没发")
        if r.get("done"):
            soft = {"unsend": "还没发", "mark": "已发", "unstage": "待发"}.get(fix, soft)
        cells = [c0, QTableWidgetItem(r["title"]), QTableWidgetItem(soft), QTableWidgetItem(r["text"])]
        cells[3].setToolTip(r["text"])
        cells[1].setToolTip(f"{r['account']} · {r['title']}")
        color = {"on": "", "wait": "", "creating": "yellow", "bad": "red", "none": "yellow", "err": "yellow"}.get(r.get("kind") or "", "")
        if fix and not r.get("done"):
            color = "red" if fix == "unsend" else ("yellow" if fix in ("mark", "unstage") else color)
        for c, it in enumerate(cells):
            if color:
                it.setBackground(QBrush(QColor(cur()["rows"][color])))
            self.t.setItem(k, c, it)
        self.t.blockSignals(False)
        self._fit()

    def _fit(self):
        """按内容定行高,再多留一点(主题给格子加了内边距,Qt 算行高时没算进去,三行的标题会被截掉)。"""
        self.t.resizeRowsToContents()
        for k in range(self.t.rowCount()):
            self.t.setRowHeight(k, self.t.rowHeight(k) + 22)

    def showEvent(self, e):
        super().showEvent(e)
        self._fit()

    def _one(self, nick: str, res: list):
        if self.sender() is not self.w:
            return
        for r in res:
            self.rows[r["i"]] = r
            self._row(self._order().index(r["i"]))

    def _end(self):
        rs = list(self.rows.values())
        pub_n = sum(1 for r in rs if r.get("kind") == "on")
        wait_n = sum(1 for r in rs if r.get("kind") == "wait")
        on = pub_n + wait_n
        creating_n = sum(1 for r in rs if r.get("kind") == "creating")
        none_n = sum(1 for r in rs if r.get("kind") == "none")
        bad_n = sum(1 for r in rs if r.get("kind") == "bad")
        un = sum(1 for r in rs if r.get("fix") == "unsend")
        mk = sum(1 for r in rs if r.get("fix") == "mark")
        us = sum(1 for r in rs if r.get("fix") == "unstage")
        err = sum(1 for r in rs if r.get("kind") == "err")
        if self.batch_id:
            parts = []
            if mk:
                sub_p = []
                if pub_n:
                    sub_p.append(f"已发布 {pub_n}")
                if wait_n:
                    sub_p.append(f"审核/加工/定时 {wait_n}")
                parts.append(f"{mk} 条已在企鹅号（{' · '.join(sub_p)}，将标成已发）" if sub_p else f"{mk} 条企鹅号已发/已定时（将标成已发）")
            if creating_n:
                parts.append(f"{creating_n} 条还在发布页摆着没点发布")
            if us:
                parts.append(f"{us} 条企鹅号未发上（将解开待发）")
            if err:
                parts.append(f"{err} 条查不了（保持原样）")
            self.head.setText("核对完了：" + ("，".join(parts) if parts else f"{on} 条企鹅号上有 ✓"))
            self.lab.setText("已按核对结果自动勾选，确认无误后点右下角「按核对结果一键更新」即可。" if (mk or us) else "")
            self._buttons()
            return
        detail = []
        if on:
            sub_p = []
            if pub_n:
                sub_p.append(f"已发布 {pub_n}")
            if wait_n:
                sub_p.append(f"审核/加工/定时 {wait_n}")
            detail.append(f"{on} 条已在企鹅号（{' · '.join(sub_p)}）" if sub_p else f"{on} 条已在企鹅号")
        if creating_n:
            detail.append(f"{creating_n} 条在发布页摆着未点发布")
        if un:
            detail.append(f"{un} 条软件记已发、后台没有/打回")
        if bad_n and bad_n > un:
            detail.append(f"{bad_n - un} 条在草稿/未通过/失败")
        if none_n and none_n > max(0, un - bad_n):
            rem_none = none_n - max(0, un - bad_n)
            if rem_none > 0:
                detail.append(f"{rem_none} 条后台没有")
        if err:
            detail.append(f"{err} 条查不了")
        if not (un or mk or us or err):
            self.head.setText("查完了：" + ("，".join(detail) if detail else "全部对上了") + " ✓")
        else:
            self.head.setText("查完了：" + "，".join(detail))
        self.lab.setText("对不上的要同步软件状态，勾上左侧复选框再点右下角按钮即可。" if (un or mk or us) else "")
        self._buttons()

    def _checked(self, fix: str) -> list[int]:
        out = []
        for k in range(self.t.rowCount()):
            it = self.t.item(k, 0)
            if it is None or it.checkState() != Qt.CheckState.Checked:
                continue
            i = it.data(Qt.ItemDataRole.UserRole)
            r = self.rows.get(i) or {}
            if r.get("fix") == fix and not r.get("done"):
                out.append(i)
        return out

    def _buttons(self, *_):
        if self.w.isRunning():
            return
        if self.batch_id:
            n_mk = len(self._checked("mark"))
            n_us = len(self._checked("unstage"))
            parts = []
            if n_mk:
                parts.append(f"{n_mk} 条标已发")
            if n_us:
                parts.append(f"{n_us} 条解开待发")
            self.b_reconcile.setText(f"按核对结果一键更新（{'、'.join(parts)}）" if parts else "按核对结果一键更新")
            self.b_reconcile.setEnabled(bool(n_mk or n_us))
            return
        for fix, b, name in (("unsend", self.b_unsend, "改回还没发"), ("unstage", self.b_unstage, "解开待发"), ("mark", self.b_mark, "标成已发")):
            n = len(self._checked(fix))
            b.setText(f"{name}(勾上的 {n} 条)" if n else name)
            b.setEnabled(bool(n))
        # 只在有需要解开的「摆好等发布」条时显示「解开待发」，平时界面清爽
        has_us = any(r.get("fix") == "unstage" and not r.get("done") for r in self.rows.values())
        self.b_unstage.setVisible(has_us)

    def apply_reconcile(self):
        """批核对一键更新：发上/定时的改已发（用企鹅号发布时间），没发上的解开摆好回到待发。"""
        import gui.api_tab as A
        mk_ids = self._checked("mark")
        us_ids = self._checked("unstage")
        if not (mk_ids or us_ids):
            return
        lines = []
        if mk_ids:
            lines.append(f"• {len(mk_ids)} 条企鹅号已发/已定时 → 改为「已发」（时间用企鹅号上的）")
        if us_ids:
            lines.append(f"• {len(us_ids)} 条企鹅号未发上 → 解开「摆好等发布」，放回待发")
        if not A.ask(self, "按核对结果一键更新", "\n".join(lines) + "\n\n只更新软件记录，不碰视频文件也不碰企鹅号。确认执行吗？",
                     "确认更新", "先不", default_no=False):
            return
        mark_items = []
        for i in mk_ids:
            v = self.vids[i]
            r = self.rows[i]
            found = r.get("found") or {}
            aid = str(found.get("aid") or "")
            flg = verify._wait_label(found.get("flag") or "") if found.get("flag") not in verify.PUBLISHED_FLAGS else "已发布"
            at_s = str(r.get("at") or "")
            note = f"(核对企鹅号{flg}{(' ' + at_s[:16]) if at_s else ''}{(';article_id=' + aid) if aid else ''})"
            mark_items.append({"path": v.path, "at": at_s, "note": note})
        drop_paths = [self.vids[i].path for i in us_ids]
        m_cnt, d_cnt = self.rec.reconcile_staged(self.batch_id, mark_items, drop_paths)
        # 若有选中的未摆好条目，兜底记成已发
        for i in mk_ids:
            v = self.vids[i]
            r = self.rows[i]
            if self.rec.status_of(v.path) != "已发":
                self.rec.manual_published(v, "去企鹅号查到发出去了,一键标成已发", at=r.get("at") or "")
                m_cnt += 1
            r["done"] = "已发"
            self._row(self._order().index(i))
        for i in us_ids:
            r = self.rows[i]
            r["done"] = "已解开待发"
            self._row(self._order().index(i))
        self.changed = True
        self.reconciled = True
        self.lab.setText(f"已更新：{m_cnt} 条标成已发，{d_cnt} 条解开回到待发 ✓")
        self._buttons()

    def apply(self, fix: str):
        import gui.api_tab as A
        ids = self._checked(fix)
        if not ids:
            return
        what = {"unsend": "改回还没发", "unstage": "解开待发", "mark": "标成已发"}[fix]
        why = (
            "软件里改回还没发:之后还会摆它们,每天的已发数跟着减。不动文件、不碰企鹅号。" if fix == "unsend" else
            "解开「摆好等发布」回到待发状态:之后可以重新摆。不动文件、不碰企鹅号。" if fix == "unstage" else
            "记成已发,发布时间用企鹅号上的:之后不会再摆它们。"
        )
        if not A.ask(self, what, f"这 {len(ids)} 条{what}?\n\n" + "\n".join(f"· {self.rows[i]['title'][:30]}" for i in ids[:8]) +
                     ("\n…" if len(ids) > 8 else "") + "\n\n" + why, what, "先不", default_no=True):
            return
        for i in ids:
            v = self.vids[i]
            r = self.rows[i]
            if fix == "unsend":
                self.rec.undo_sent(v.path, "(去企鹅号查了没有,人改回没发)")
            elif fix == "unstage":
                if hasattr(self.rec, "unstage_path"):
                    self.rec.unstage_path(v.path)
            else:
                if self.rec.status_of(v.path) == "摆好" and hasattr(self.rec, "unstage_path"):
                    self.rec.unstage_path(v.path, "(去企鹅号查到已有,转标成已发)")
                if self.rec.status_of(v.path) != "已发":
                    self.rec.manual_published(v, "去企鹅号查到发出去了,人标成已发", at=r.get("at") or "")
            r["done"] = what
            self._row(self._order().index(i))
        self.changed = True
        self.lab.setText(f"{what}:{len(ids)} 条")
        self._buttons()

    def _stop(self):
        if self.w.isRunning():
            self.w.stop = True
            self.w.wait(3000)

    def closeEvent(self, e):
        self._stop()
        super().closeEvent(e)

    def reject(self):
        self._stop()
        super().reject()
