"""「去企鹅号核对」窗口(每日汇总页的按钮;用户 2026-10-23:我自己点就行,查出来哪条没发上,拎回来重发)。

每个 16 个号的号查一遍(后台,只读):软件记的已发 / 企鹅号上有的 / 审核中 / 没发上 / 软件没记的。
「没发上」的打勾,点「拎回来重发」:视频挪回原来的文件夹、记录改成没发成,去「16 个号」点刷新、发布就行。
"""
from PySide6.QtCore import QDate, QThread, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QButtonGroup, QDateEdit, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
                               QListWidget, QListWidgetItem, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
                               QVBoxLayout)

from qe import apiacc, verify


def _row_bucket(m: dict) -> str:
    """把核对明细分成三类，避免「真正没发上」和「审核中/加工中」混成一锅粥：
    - sure    : 标记已发但后台确实没发上（默认打勾，优先展示）
    - pending : 企鹅号上还在审核中 / 加工中 / 定时发布（正常等待，默认不打勾）
    - other   : 其他需看一眼（被删 / 打回 / 已有同标题 / 已补发等，默认不打勾）
    """
    if m.get("sure", True):
        return "sure"
    why = str(m.get("why") or "")
    if any(k in why for k in ("审核中", "加工中", "处理中", "定时发布")):
        return "pending"
    return "other"


class VerifyWorker(QThread):
    one = Signal(dict)          # 一个号查完:verify.check_account 的结果,或者 {nick, error}
    step = Signal(str)

    def __init__(self, rec, day: str, accounts: list[dict], parent=None, days: list[str] | None = None):
        """days = 一段日子(批量查询,用户 2026-10-26);不给 = 只查 day 这一天。"""
        super().__init__(parent)
        self.rec, self.day, self.accounts = rec, day, accounts
        self.days = days if days and len(days) > 1 else None
        self.stop = False

    def _range_one(self, a: dict) -> dict:
        """一段日子:这个号后台只翻一遍,一天一天对,再合成一行(by_day 留着导出用)。"""
        from qe import omapi
        nick = a.get("nick") or ""
        try:
            cl = omapi.Client(a["client_id"], apiacc.unseal(a["secret"]))
            per = verify.check_range(cl, self.rec, nick, self.days, edu=bool(a.get("query_only")), stopped=lambda: self.stop)
        except Exception as e:
            return {"nick": nick, "days": self.days, "edu": bool(a.get("query_only")),
                    "error": omapi.redact(str(e))[:80] if hasattr(omapi, "redact") else str(e)[:80]}
        out = {"nick": nick, "by_day": per, "days": self.days, "edu": bool(a.get("query_only")),
               "live": 0, "ours": 0, "ok": 0, "review": 0, "missing": [], "extra": [],
               "lag": any(r.get("lag") for r in per.values())}
        for d, r in per.items():
            for k in ("live", "ours", "ok", "review"):
                out[k] += r.get("ok", r.get("live", 0)) if k == "live" else r.get(k, 0)
            out["missing"] += [dict(m, day=d) for m in r.get("missing") or []]
            out["extra"] += r.get("extra") or []
        return out

    def run(self):
        from qe import omapi
        if self.days:                                    # 一段日子:几个号一起翻(一个号要翻上百页)
            import concurrent.futures as cf
            self.step.emit(f"正在查 {len(self.accounts)} 个号 {self.days[0][5:]} ~ {self.days[-1][5:]}(一个号要翻几十上百页,稍等)…")
            n = 0
            with cf.ThreadPoolExecutor(4) as ex:
                futs = [ex.submit(self._range_one, a) for a in self.accounts]
                for f in cf.as_completed(futs):
                    if self.stop:
                        return
                    n += 1
                    self.one.emit(f.result())
                    self.step.emit(f"查完 {n} / {len(self.accounts)} 个号…")
            return
        for k, a in enumerate(self.accounts):
            if self.stop:
                return
            nick = a.get("nick") or ""
            self.step.emit(f"正在查「{nick}」({k + 1} / {len(self.accounts)})…")
            try:
                cl = omapi.Client(a["client_id"], apiacc.unseal(a["secret"]))
                if a.get("query_only"):                    # 教育号:只查不发,按标题对
                    self.one.emit(verify.check_edu(cl, self.rec, nick, self.day))
                else:
                    self.one.emit(verify.check_account(cl, self.rec, nick, self.day))
            except Exception as e:
                self.one.emit({"nick": nick, "error": omapi.redact(str(e))[:80] if hasattr(omapi, "redact") else str(e)[:80]})


class VerifyDialog(QDialog):
    def __init__(self, rec, day: str, parent=None, nicks: list[str] | None = None, st=None):
        """nicks = 只查这几个号(用户 2026-10-23「再加一个指定某某号核对」);不给 = 16 个号全查。st = 设置(算应发几条)。"""
        super().__init__(parent)
        self.rec, self.day, self.st, self.nicks = rec, day, st, nicks
        self.resize(860, 640)
        v = QVBoxLayout(self)
        # 查哪天(用户 2026-10-25:「增加一个可查指定日期的核查数据」)
        top = QHBoxLayout()
        top.addWidget(QLabel("查哪天:"))
        self.d = QDateEdit()
        self.d.setCalendarPopup(True)
        self.d.setDisplayFormat("M.d")
        y0, m0, d0 = (int(x) for x in day.split("-"))
        self.d.setDate(QDate(y0, m0, d0))
        top.addWidget(self.d)
        # 批量查询(用户 2026-10-26:「比如从 10 号查到 25 号,然后导出成表格看」):「到」选成别的日子就是查一段
        top.addWidget(QLabel("到"))
        self.d2 = QDateEdit()
        self.d2.setCalendarPopup(True)
        self.d2.setDisplayFormat("M.d")
        self.d2.setDate(QDate(y0, m0, d0))
        self.d2.setToolTip("只查一天:跟前面选同一天。查一段:选到哪天(最多 31 天),查完能导出成企业微信那张表的样子")
        top.addWidget(self.d2)
        b = QPushButton("查")
        b.clicked.connect(lambda: self.start(self.d.date().toString("yyyy-MM-dd"), self.d2.date().toString("yyyy-MM-dd")))
        top.addWidget(b)
        top.addStretch(1)
        v.addLayout(top)
        edu_n = len(apiacc.qload())
        self.lab = QLabel("只是去企鹅号读一下,不发、不删。" + (f"教育号 {edu_n} 个一起查(按标题对)。" if edu_n else
                          "教育号还没取钥匙,查不了(左下角「设置」→「登录取钥匙…」选教育号,扫一次码就行)。"))
        self.lab.setObjectName("muted")
        self.lab.setWordWrap(True)
        v.addWidget(self.lab)
        self.t = QTableWidget(0, 8)                       # 严格按指定日期「已发布」算实发与还差；加工中/审核中单列不计入实发
        self.t.setHorizontalHeaderLabels(["号", "应发", "实发(已发布)", "还差", "软件记的已发", "假发成功 / 未进已发布", "加工中 / 审核中", "软件没记的"])
        self.t.verticalHeader().setVisible(False)
        self.t.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.t.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        v.addWidget(self.t, 2)
        # 分类切换栏：默认只看「确实没发上」，把「审核中 / 加工中」彻底分开（用户 2026-12-08）
        fbar = QHBoxLayout()
        fbar.setSpacing(6)
        self._flt = "sure"
        self._flt_grp = QButtonGroup(self)
        self._flt_grp.setExclusive(True)
        self._flt_btns: dict[str, QPushButton] = {}
        for key, title, tip in (
            ("sure", "确实没发上 (0)", "软件标了已发，但企鹅号后台查无此条 / 发布失败（已自动打勾，点右下角直接拎回重发）"),
            ("pending", "审核中 / 加工中 (0)", "企鹅号后台已经收到了，正在审核或转码加工，正常等一会儿就行（卡很久才需要手动勾上拎回）"),
            ("other", "其他需看一眼 (0)", "后台已删除、被打回或已补发过的条目（默认不打勾）"),
            ("all", "全部 (0)", "把上面几类合在一起查看"),
        ):
            fb = QPushButton(title)
            fb.setCheckable(True)
            fb.setToolTip(tip)
            fb.clicked.connect(lambda _c=False, k=key: self._apply_filter(k))
            self._flt_grp.addButton(fb)
            self._flt_btns[key] = fb
            fbar.addWidget(fb)
        self._flt_btns["sure"].setChecked(True)
        self._flt_btns["other"].setVisible(False)
        fbar.addStretch(1)
        v.addLayout(fbar)
        self.lab_list_tip = QLabel("当前只显示「确实没发上」的条目（已自动打勾，直接点「拎回来重发」即可；想看审核/加工中的点上面标签切换）：")
        self.lab_list_tip.setObjectName("muted")
        self.lab_list_tip.setWordWrap(True)
        v.addWidget(self.lab_list_tip)
        self.miss = QListWidget()
        self.miss.itemChanged.connect(lambda _it: self._refresh_back_btn())
        v.addWidget(self.miss, 2)
        self.lab_extra = QLabel("")
        self.lab_extra.setObjectName("muted")
        self.lab_extra.setWordWrap(True)
        v.addWidget(self.lab_extra)
        h = QHBoxLayout()
        self.lab_done = QLabel("")
        h.addWidget(self.lab_done, 1)
        self.b_back = QPushButton("拎回来重发")
        self.b_back.setObjectName("primary")
        self.b_back.setEnabled(False)
        self.b_back.clicked.connect(self.pull_back)
        h.addWidget(self.b_back)
        self.b_xls = QPushButton("导出表格…")
        self.b_xls.setToolTip("导出成企业微信表那个样子:品类 / 账号名称 / 规定视频条数 / 每天实发(企鹅号上核实的;没查成的号标灰、用软件记录)。\n"
                              "查的是一段日子:每天一列,另外一页列出没发上的视频")
        self.b_xls.setEnabled(False)
        self.b_xls.clicked.connect(self.export)
        h.addWidget(self.b_xls)
        self.b_wecom = QPushButton("填进企业微信表")
        self.b_wecom.setToolTip("把本次企鹅号核对后的「已发布」实发条数直接填入两张企业微信表（表 1 企鹅号每日发文情况 + 表 2 彭超）")
        self.b_wecom.setEnabled(False)
        self.b_wecom.clicked.connect(self.fill_wecom)
        h.addWidget(self.b_wecom)
        b = QPushButton("关闭")
        b.clicked.connect(self.close)
        h.addWidget(b)
        v.addLayout(h)
        self.w = None
        self.start(day)

    def start(self, day: str, end: str = ""):
        """查这一天;end = 查到哪天(批量查询,含;最多 31 天)。换了日期重新查。"""
        from datetime import date, timedelta
        if self.w is not None:
            self.w.stop = True
            for sig in (self.w.one, self.w.step, self.w.finished):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            self.w.wait(5000)
        end = end or day
        if end < day:
            day, end = end, day
        d0, d1 = date.fromisoformat(day), date.fromisoformat(end)
        if (d1 - d0).days > 30:
            d1 = d0 + timedelta(days=30)
            end = d1.isoformat()
            self.d2.setDate(QDate(d1.year, d1.month, d1.day))
        self.days = [(d0 + timedelta(days=k)).isoformat() for k in range((d1 - d0).days + 1)]
        self.day = day
        self.by_day = {}
        span = f"{day} ~ {end}" if len(self.days) > 1 else day
        self.setWindowTitle(f"去企鹅号核对 · {span}" + (f" · {'、'.join(self.nicks)}" if self.nicks else ""))
        self.t.setRowCount(0)
        self.miss.clear()
        self._flt = "sure"
        self._flt_btns["sure"].setChecked(True)
        self._refresh_filter_counts()
        self.lab_extra.setText("")
        self.b_back.setEnabled(False)
        self.b_xls.setEnabled(False)
        self.b_wecom.setEnabled(False)
        self.rows, self.extra, self.results = [], [], {}
        accs = apiacc.check_accounts()                   # 16 个号 + 取了钥匙的教育号(只查不发)
        if self.nicks:
            accs = [a for a in accs if a.get("nick") in self.nicks]
        if not accs:
            self.lab_done.setText("这个号还没有钥匙(教育号:设置里「登录取钥匙…」选它,扫一次码)" if self.nicks else "还没有 16 个号的账号(去设置里搬账号)")
            self.w = None
            return
        self.w = VerifyWorker(self.rec, day, accs, self, days=self.days)
        self.w.step.connect(self.lab_done.setText)
        self.w.one.connect(self._one)
        self.w.finished.connect(self._end)
        self.w.start()

    def export(self):
        """导出成企业微信表那个样子(用户 2026-10-25 截图)。"""
        import os
        from qe import verify
        if self.st is None:
            return
        y, m, d = (int(x) for x in self.day.split("-"))
        many = len(getattr(self, "days", [])) > 1
        name = f"企鹅号发布数据_{m}月{d}日" + (f"-{int(self.days[-1][5:7])}月{int(self.days[-1][8:10])}日" if many else "")
        start = os.path.join(os.path.expanduser("~"), "Desktop", name + ".xlsx")
        p, _ = QFileDialog.getSaveFileName(self, "导出表格", start, "Excel 表格 (*.xlsx)")
        if not p:
            return
        try:
            if many:
                verify.export_range_xlsx(p, self.st, self.rec, self.days, self.by_day)
            else:
                verify.export_xlsx(p, self.st, self.rec, self.day, self.results)
        except OSError as e:
            QMessageBox.warning(self, "导出表格", f"存不了(文件是不是正开着?):{e.strerror or e}")
            return
        self.lab_done.setText(f"导出好了:{p}")

    def fill_wecom(self):
        if self.st is None:
            return
        from gui.wecom_sheet_dialog import run_fill_dialog
        res = run_fill_dialog(self, self.st, self.rec, self.day, verify_results=self.results)
        if res:
            self.lab_done.setText(res.get("summary") or "企业微信表已填好")

    def _one(self, r: dict):
        s = self.sender()
        if s is not None and s is not self.w:                 # 上一次查询(换了日期)排着队的结果:丢掉
            return
        self.results[r["nick"]] = r
        if r.get("by_day"):
            self.by_day[r["nick"]] = r["by_day"]
        k = self.t.rowCount()
        self.t.insertRow(k)
        q = qb = 0                                            # q = 这天要发(含补发 / 临时多发,算还差用);qb = 原本的规定(「应发」那栏写它,
        if self.st is not None:                               # 用户 2026-10-26:「80 是应发,实发肯定是 81」)
            from qe import plan
            q = sum(plan.quota_on(self.st, r["nick"], d) for d in (r.get("days") or [self.day]))
            qb = plan.quota_of(self.st, r["nick"]) * len(r.get("days") or [self.day])
        need = sum(1 for m in r.get("missing") or [] if m.get("sure", True))      # 要补的(打勾的)
        look = len(r.get("missing") or []) - need                                     # 看一眼的 / 已经补发过的
        short = over = 0
        if r.get("error"):
            vals = [r["nick"], str(qb or ""), "", "", "", f"查不了:{r['error']}", "", ""]
        else:
            live = r.get("ok", r.get("live", 0))
            if self.st is not None and r.get("by_day"):     # 一段日子:一天一天算少发 / 多发再加起来(审查:一天多 5 一天少 5 不能显示 ✓)
                from qe import plan
                for d, x in r["by_day"].items():
                    qd = plan.quota_on(self.st, r["nick"], d)
                    if qd:
                        x_pub = x.get("ok", x.get("live", 0))
                        short += max(0, qd - x_pub)
                        over += max(0, x_pub - qd)
            elif q:
                short, over = max(0, q - live), max(0, live - q)
            diff = ((str(short) if short else "") + (("、" if short else "") + f"多发 {over}" if over else "")) or ("✓" if q else "")
            if diff == "✓" and q > qb:
                diff = f"✓(含补发 {q - qb})"
            if self.st is not None:
                from qe import plan
                if plan.is_free(self.st, r["nick"]):       # 有多少发多少(电竞情报馆):不算还差 / 多发
                    diff, short, over = "有多少发多少", 0, 0
            vals = [r["nick"], str(qb) if q else "—", str(live), diff, str(r["ours"]),
                    (str(need) if need else "✓") + (f"(+{look} 看一眼)" if look else ""),
                    str(r["review"]) if r["review"] else "", str(len(r["extra"])) if r["extra"] else ""]
        for c, t in enumerate(vals):
            it = QTableWidgetItem(t)
            if c:
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.t.setItem(k, c, it)
        if need or look or short or r.get("error"):
            from gui.theme import cur
            from PySide6.QtGui import QBrush, QColor
            for c in range(8):
                self.t.item(k, c).setBackground(QBrush(QColor(cur()["rows"]["red" if need or r.get("error") else "yellow"])))
        from gui.theme import cur
        row_pal = cur()["rows"]
        # 按「确实没发上 → 其他需看一眼 → 审核/加工中」排序，同时打上分组标签和浅底色
        order_map = {"sure": 0, "other": 1, "pending": 2}
        badge_map = {"sure": "[没发上] ", "pending": "[审核/加工中] ", "other": "[看一眼] "}
        bg_map = {"sure": row_pal["red"], "other": row_pal["yellow"], "pending": ""}
        sorted_ms = sorted(r.get("missing") or [], key=lambda x: order_map.get(_row_bucket(x), 9))
        for m in sorted_ms:
            bkt = _row_bucket(m)
            when = f"{int(m['day'][5:7])}.{int(m['day'][8:10])} · " if m.get("day") else ""
            it = QListWidgetItem(f"{badge_map[bkt]}{m['account']} · {when}{m['title']} —— {m['why']}")
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if m.get("sure", True) else Qt.CheckState.Unchecked)
            it.setData(Qt.ItemDataRole.UserRole, len(self.rows))
            it.setData(Qt.ItemDataRole.UserRole + 2, bkt)
            if bg_map.get(bkt):
                it.setBackground(QBrush(QColor(bg_map[bkt])))
            self.rows.append(m)
            self.miss.addItem(it)
            it.setHidden(self._flt != "all" and bkt != self._flt)
        self._refresh_filter_counts()
        self.extra += [(r["nick"], e) for e in r.get("extra") or []]

    def _refresh_filter_counts(self):
        cnt = {"sure": 0, "pending": 0, "other": 0}
        for k in range(self.miss.count()):
            bkt = self.miss.item(k).data(Qt.ItemDataRole.UserRole + 2) or "other"
            cnt[bkt] = cnt.get(bkt, 0) + 1
        tot = sum(cnt.values())
        self._flt_btns["sure"].setText(f"确实没发上 ({cnt['sure']})")
        self._flt_btns["pending"].setText(f"审核中 / 加工中 ({cnt['pending']})")
        self._flt_btns["other"].setText(f"其他需看一眼 ({cnt['other']})")
        self._flt_btns["all"].setText(f"全部 ({tot})")
        self._flt_btns["other"].setVisible(cnt["other"] > 0 or self._flt == "other")
        self._refresh_back_btn()

    def _apply_filter(self, key: str):
        self._flt = key
        if key in self._flt_btns:
            self._flt_btns[key].setChecked(True)
        for k in range(self.miss.count()):
            it = self.miss.item(k)
            bkt = it.data(Qt.ItemDataRole.UserRole + 2) or "other"
            it.setHidden(key != "all" and bkt != key)
        tips = {
            "sure": "当前只显示「确实没发上」的条目（已自动打勾，直接点「拎回来重发」即可；想看审核/加工中的点上面标签切换）：",
            "pending": "这些视频企鹅号后台还在审核或转码加工，正常不用管（若卡很久没动，勾选后点「删后台并拎回重发」会先自动删掉后台那条再拎回今天重发）：",
            "other": "这些视频已被删除、被打回或已有同标题记录（默认不打勾，确需补发再手动勾上）：",
            "all": "全部条目一览（红底为确实没发上已打勾，其余为审核/加工中或需看一眼默认不打勾）：",
        }
        self.lab_list_tip.setText(tips.get(key, ""))

    def _refresh_back_btn(self):
        checked = 0
        pend_n = 0
        for k in range(self.miss.count()):
            it = self.miss.item(k)
            if it.checkState() == Qt.CheckState.Checked and not it.data(Qt.ItemDataRole.UserRole + 1):
                checked += 1
                row = self.rows[it.data(Qt.ItemDataRole.UserRole)]
                if row.get("pending"):
                    pend_n += 1
        if not checked:
            self.b_back.setText("拎回来重发")
        elif pend_n:
            self.b_back.setText(f"删后台并拎回重发 (已勾 {checked} 条，含 {pend_n} 条审核/加工中)")
        else:
            self.b_back.setText(f"拎回来重发 (已勾 {checked} 条)")
        self.b_back.setEnabled(checked > 0)

    def _end(self):
        s = self.sender()
        if s is not None and s is not self.w:                 # 上一次查询的「查完了」:不算
            return
        n = len(self.rows)
        sure = sum(1 for m in self.rows if _row_bucket(m) == "sure")
        pend = sum(1 for m in self.rows if _row_bucket(m) == "pending")
        other = n - sure - pend
        # 若确实没发上为 0，自动切到有内容的分组，避免列表默认空白让人疑惑
        if sure > 0:
            self._apply_filter("sure")
        elif pend > 0:
            self._apply_filter("pending")
        elif other > 0:
            self._apply_filter("other")
        else:
            self._apply_filter("all")
        self._refresh_filter_counts()
        lag = any(r.get("lag") for r in self.results.values())
        parts = []
        if sure:
            parts.append(f"确实没发上 {sure} 条(已打勾)")
        if pend:
            parts.append(f"审核/加工中 {pend} 条(正常等待)")
        if other:
            parts.append(f"其他需看一眼 {other} 条")
        self.lab_done.setText((("查完了：" + " · ".join(parts)) if parts else "查完了:软件记的已发,企鹅号「已发布」里都有 ✓")
                              + (" · 刚发 1~2 小时内接口列表有延迟(开着创作罐头登着号再点「查」看实时)" if lag else ""))
        self.b_xls.setEnabled(self.st is not None)
        self.b_wecom.setEnabled(self.st is not None and len(getattr(self, "days", [self.day])) == 1)
        if self.extra:
            self.lab_extra.setText(f"企鹅号上{'这段日子' if len(getattr(self, 'days', [])) > 1 else '这天'}还有 {len(self.extra)} 条软件没记的(手动发的 / 别的软件发的,不用管):" +
                                   ";".join(f"{n} · {e['title'][:20]}" for n, e in self.extra[:8]) + ("…" if len(self.extra) > 8 else ""))

    def pull_back(self):
        """打勾的:视频挪回原来的文件夹、记录改成没发成。
        2026-12-29:若勾选了「加工中 / 审核中」条目，先自动从企鹅号后台删除那条（删成功了才拎回本地重发，删失败绝不拎回以防重发）。"""
        from PySide6.QtWidgets import QApplication
        from qe import redo, remote_manage
        busy = redo.busy_reason(self)
        if busy:
            QMessageBox.information(self, "拎回来重发", busy)
            return

        picked = []
        for k in range(self.miss.count()):
            it = self.miss.item(k)
            if it.checkState() != Qt.CheckState.Checked or it.data(Qt.ItemDataRole.UserRole + 1):
                continue
            picked.append((it, self.rows[it.data(Qt.ItemDataRole.UserRole)]))
        if not picked:
            return

        pend_picked = [(it, r) for it, r in picked if r.get("pending")]
        if pend_picked:
            from gui.api_tab import ask
            sample = "\n".join(
                f"· [{r.get('account', '')}] 《{str(r.get('title') or '')[:28]}》（{r.get('flag') or '审核/加工中'}）"
                for _it, r in pend_picked[:6]
            )
            if len(pend_picked) > 6:
                sample += f"\n· … 等共 {len(pend_picked)} 条"
            other_n = len(picked) - len(pend_picked)
            msg = (
                f"{sample}\n\n"
                "每条都会先从企鹅号后台删除，删成功后才把本地视频连封面拎回今天文件夹重发；\n"
                "如果后台没删成，那条不会拎回（防止发重）。"
                + (f"\n\n另外勾选的 {other_n} 条「确实没发上」会直接拎回。" if other_n else "")
            )
            if not ask(
                self, "删后台并拎回重发", msg,
                f"删后台并拎回 ({len(picked)} 条)", "先不",
                head=f"会真从企鹅号后台删掉这 {len(pend_picked)} 条「加工中 / 审核中」的作品，删了找不回来",
                default_no=True, danger=True,
            ):
                return

        done, del_ok, bad, room, warn = 0, 0, [], 0, []
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            for it, row in picked:
                was_pending = bool(row.get("pending"))
                if was_pending:
                    self.lab_done.setText(f"正在删除企鹅号后台：{row.get('account', '')} · {str(row.get('title') or '')[:20]}…")
                    QApplication.processEvents()
                    ok_del, del_msg = remote_manage.delete_pending_row(self.st, row)
                    if not ok_del:
                        why = f"后台没删成({del_msg})，为防重发未拎回"
                        bad.append(f"{row['title'][:20]}:{why}")
                        it.setText(it.text() + f"  ✗ {why}")
                        continue
                    del_ok += 1

                if self.st is not None:
                    # 用「找视频重发」那套,连封面挪回今天的文件夹(用户 2026-10-26:16 个号原来挪回老的日期文件夹,今天的页面看不到):
                    # 教育号 = 素材盘今天的日期文件夹(结构照原样);16 个号 = 今天这个号发视频的文件夹(手选过就是手选的那个)
                    from qe.config import bj_now
                    n = bj_now()
                    out = {}
                    _new, why = redo.pull_back(self.st, self.rec, row, f"{n.month}.{n.day}", out)
                    room += out.get("room", 0)                # 补发不占今天的规定条数(额度在 pull_back 里加,同一条只加一次)
                    warn += out.get("warn") or []
                else:
                    why = verify.pull_back(self.rec, row)
                if why:
                    bad.append(f"{row['title'][:20]}:{why}")
                    prefix = "（后台已删，但本地未拎回）" if was_pending else ""
                    it.setText(it.text() + f"  ✗ {prefix}{why}")
                else:
                    done += 1
                    tag = "✓ 已删后台并拎回 · " if was_pending else "✓ 拎回来了 · "
                    it.setText(tag + it.text())
                    it.setData(Qt.ItemDataRole.UserRole + 1, True)
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        finally:
            QApplication.restoreOverrideCursor()

        self.lab_done.setText(
            f"拎回来 {done} 条"
            + (f"（其中 {del_ok} 条已同步删掉企鹅号后台）" if del_ok else "")
            + "(改成没发成;挪回今天的文件夹)→ 去那页刷新、再发"
            + (f";{len(bad)} 条失败" if bad else "")
            + (f";补发的 {room} 条今天另外加了额度,不占今天的规定条数" if room else "")
            + (";" + ";".join(warn[:3]) if warn else "")
        )
        self._refresh_back_btn()
        w = self.parent()
        while w is not None and not hasattr(w, "api_tab"):
            w = w.parent()
        if w is not None and done:
            try:
                w.api_tab.load()
                w._load_dates()
            except Exception:
                pass

    def _stop(self):
        if self.w is not None and self.w.isRunning():
            self.w.stop = True
            self.w.wait(3000)

    def closeEvent(self, e):
        self._stop()
        super().closeEvent(e)

    def reject(self):                                      # 按 Esc 关窗口也停下后台查询(审查 2026-10-26:原来接着翻几百页)
        self._stop()
        super().reject()
