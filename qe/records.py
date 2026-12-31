"""发布记录:每条视频哪天的、哪个号、哪个员工、标题、什么时候摆好、什么时候发的(北京时间)。

「发的时间」= 用户在罐头里点完「全部发布」、回软件点「这批发好了」的时间(发布是人点的,软件只能这么记)。
"""
import hashlib
import os
import sqlite3
import threading
import time

from .config import bj_str, data_dir


def pkey(path: str) -> str:
    """路径的统一写法(大小写、斜杠、..):设置里素材文件夹换个写法(X:/ x:\\),发过的也认得出来(审查第 7 条)。"""
    return os.path.normcase(os.path.normpath(str(path or "")))


MIN_FP_BYTES = 4096          # 真视频都远大于 4KB；避开单元测试里的 1 字节假文件 b"x"
_FP_SLICE = 65536            # 抽头 / 中 / 尾各 64KB（共 192KB，1~3 毫秒算出，不卡共享盘）
_FP_LOCK = threading.Lock()
_FP_CACHE: dict[tuple[str, int, int], str] = {}


def file_fp(path: str) -> str:
    """计算视频内容快速指纹 'size:blake2b_128'（头+中+尾各 64KB）。文件不存在或小于 4KB 返回 ''。"""
    if not path:
        return ""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    sz = int(st.st_size)
    if sz < MIN_FP_BYTES:
        return ""
    ck = (pkey(path), sz, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))
    with _FP_LOCK:
        hit = _FP_CACHE.get(ck)
        if hit is not None:
            return hit
    h = hashlib.blake2b(digest_size=16)
    try:
        with open(path, "rb") as f:
            if sz <= _FP_SLICE * 3:
                h.update(f.read())
            else:
                h.update(f.read(_FP_SLICE))
                f.seek((sz - _FP_SLICE) // 2)
                h.update(f.read(_FP_SLICE))
                f.seek(sz - _FP_SLICE)
                h.update(f.read(_FP_SLICE))
    except OSError:
        return ""
    fp = f"{sz}:{h.hexdigest()}"
    with _FP_LOCK:
        if len(_FP_CACHE) > 20000:
            _FP_CACHE.clear()
        _FP_CACHE[ck] = fp
    return fp


def find_content_dups(entries, sent_fps_by_acc: dict[str, dict[str, dict]] | None = None,
                      detail: dict | None = None) -> dict:
    """按视频文件内容指纹查重（保留真正的集数 (2)/(3)，精准揪出字节一模一样的重复副本）：
    entries: [(key, account, path, title), ...] 按保留优先级排好序（排前面的保留，后面重复的标出）。
    sent_fps_by_acc: {account: {fp: {'title': ..., 'path': ..., 'date': ..., 'published_at': ...}}}。
    detail: 可选出参 dict，填 {key: {'kind': 'history'|'batch', 'title': ..., 'path': ..., 'date': ..., 'published_at': ...}}。
    性能保护：先按文件大小预筛，只有大小撞上历史已发或本批 >=2 条同大小时才抽 192KB 算指纹，独一无二的视频 0 磁盘读！
    返回 {key: ('history'|'batch', matched_title)}。"""
    sent_fps_by_acc = sent_fps_by_acc or {}
    sent_sizes: dict[str, set[int]] = {}
    for acc, mp in sent_fps_by_acc.items():
        s_set: set[int] = set()
        for fp in mp:
            p0 = str(fp or "").partition(":")[0]
            if p0.isdigit():
                s_set.add(int(p0))
        if s_set:
            sent_sizes[acc] = s_set

    # 第一遍：仅 stat 文件大小（几乎 0 开销）
    meta: list[tuple] = []
    size_cnt: dict[tuple[str, int], int] = {}
    for key, acc, path, title in entries:
        sz = 0
        try:
            sz = int(os.path.getsize(path)) if path else 0
        except OSError:
            sz = 0
        meta.append((key, acc, path, title, sz))
        if sz >= MIN_FP_BYTES:
            k_sz = (acc, sz)
            size_cnt[k_sz] = size_cnt.get(k_sz, 0) + 1

    # 第二遍：只对「大小撞上历史或同批 >=2 条」的算 192KB 指纹；同大小时优先保留不带 (2)/副本 后缀的原片
    import re as _re
    _copy_suf = _re.compile(r"(?:\s*[（(]\s*\d+\s*[)）]|\s*[-—_]\s*副本(?:\s*\(\d+\))?)\s*$")
    meta_ordered = sorted(
        enumerate(meta),
        key=lambda p: (bool(_copy_suf.search(str(p[1][3] or ""))), p[0]),
    )
    out: dict = {}
    seen_batch: dict[tuple[str, str], tuple[str, str]] = {}
    for _orig_idx, (key, acc, path, title, sz) in meta_ordered:
        if sz < MIN_FP_BYTES:
            continue
        if size_cnt.get((acc, sz), 0) < 2 and sz not in sent_sizes.get(acc, ()):
            continue
        fp = file_fp(path)
        if not fp:
            continue
        hist = (sent_fps_by_acc.get(acc) or {}).get(fp)
        if hist and pkey(hist.get("path") or "") != pkey(path):
            out[key] = ("history", str(hist.get("title") or ""))
            if detail is not None:
                detail[key] = {
                    "kind": "history",
                    "match_by": "content",
                    "title": str(hist.get("title") or ""),
                    "path": str(hist.get("path") or ""),
                    "moved_pkey": str(hist.get("moved_pkey") or ""),
                    "date": str(hist.get("date") or ""),
                    "published_at": str(hist.get("published_at") or ""),
                    "note": str(hist.get("note") or ""),
                    "account": str(acc or ""),
                }
            continue
        bk = (acc, fp)
        if bk in seen_batch:
            b_path, b_title = seen_batch[bk]
            out[key] = ("batch", b_title)
            if detail is not None:
                detail[key] = {
                    "kind": "batch",
                    "match_by": "content",
                    "title": b_title,
                    "path": b_path,
                    "moved_pkey": "",
                    "date": "",
                    "published_at": "",
                    "note": "",
                    "account": str(acc or ""),
                }
            continue
        seen_batch[bk] = (str(path or ""), str(title or ""))
    return out

_LOCK = threading.RLock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT, account TEXT, employee TEXT, title TEXT, path TEXT,
  cover_kind TEXT DEFAULT '', batch TEXT DEFAULT '',
  status TEXT DEFAULT '',          -- 摆好 / 已发 / 没摆成
  prepared_at TEXT DEFAULT '', published_at TEXT DEFAULT '', note TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS i_posts_path ON posts(path);
CREATE INDEX IF NOT EXISTS i_posts_date ON posts(date, account);
"""


class Records:
    def __init__(self, path=None):
        self.path = str(path or (data_dir() / "发布记录.sqlite"))
        self._shared_hook = None
        self.conn = self._open()
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("nk", 1, pkey, deterministic=True)
        with _LOCK:
            self.conn.executescript(_SCHEMA)
            cols = [r[1] for r in self.conn.execute("PRAGMA table_info(posts)")]
            if "pkey" not in cols:
                self.conn.execute("ALTER TABLE posts ADD COLUMN pkey TEXT")
            if "moved_pkey" not in cols:                  # 发完挪走以后的新位置(手选文件夹选到归档里也认得出发过)
                self.conn.execute("ALTER TABLE posts ADD COLUMN moved_pkey TEXT")
            if "sync_rev" not in cols:
                self.conn.execute("ALTER TABLE posts ADD COLUMN sync_rev INTEGER DEFAULT 0")
            if "file_fp" not in cols:
                self.conn.execute("ALTER TABLE posts ADD COLUMN file_fp TEXT DEFAULT ''")
            self.conn.execute("CREATE INDEX IF NOT EXISTS i_posts_moved ON posts(moved_pkey)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS i_posts_pkey ON posts(pkey)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS i_posts_syncrev ON posts(sync_rev)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS i_posts_status_pub ON posts(status, published_at)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS i_posts_acc_status ON posts(account, status)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS i_posts_acc_fp ON posts(account, file_fp)")
            self._startup_id = self.conn.execute("SELECT COALESCE(MAX(id),0) FROM posts").fetchone()[0]
            self._rev = int(self.conn.execute("SELECT COALESCE(MAX(sync_rev), 0) FROM posts").fetchone()[0] or 0)
            self.conn.commit()
            self._fill()

    def _open(self):
        """打开记录库;库坏了(不是 sqlite 文件)就把坏的改名留着,建个新的(审查:原来直接开不起来、也没提示)。"""
        self.broken = ""
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        try:
            conn.execute("PRAGMA schema_version").fetchone()
            return conn
        except sqlite3.DatabaseError:
            conn.close()
            from .config import bj_now
            bad = f"{self.path}.坏了-{bj_now().strftime('%Y%m%d-%H%M%S')}"
            os.replace(self.path, bad)
            self.broken = bad
            return sqlite3.connect(self.path, check_same_thread=False, timeout=30)

    def _next_rev(self) -> int:
        self._rev += 1
        return self._rev

    def current_rev(self) -> int:
        with _LOCK:
            return self._rev

    def count_all(self) -> int:
        with _LOCK:
            return int(self.conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] or 0)

    def _fill(self):
        """新记录(不管是哪个版本的软件写的)补上 pkey。有索引,没有要补的时候很快。"""
        with _LOCK:
            if self.conn.execute("SELECT 1 FROM posts WHERE pkey IS NULL LIMIT 1").fetchone() is None:
                return
            self.conn.execute("UPDATE posts SET pkey=nk(path) WHERE pkey IS NULL")
            self.conn.commit()

    def prepared(self, v, batch: str, note: str = "") -> int:
        fp = file_fp(v.path)
        with _LOCK:
            cur = self.conn.execute(
                "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,note,pkey,sync_rev,file_fp) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (v.date, v.account, v.employee, v.title, v.path, v.cover_kind, batch, "摆好", bj_str(), note, pkey(v.path), self._next_rev(), fp))
            self.conn.commit()
            return int(cur.lastrowid)

    def failed(self, v, batch: str, why: str) -> None:
        with _LOCK:
            self.conn.execute(
                "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,note,pkey,sync_rev) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (v.date, v.account, v.employee, v.title, v.path, v.cover_kind, batch, "没摆成", bj_str(), why, pkey(v.path), self._next_rev()))
            self.conn.commit()

    def set_shared_hook(self, fn) -> None:
        """挂接共享盘同步钩子：本机每次发布 / 挪归档 / 改回没发时自动写入公共账本。"""
        self._shared_hook = fn

    def _emit_shared(self, op: str, payload: dict) -> None:
        fn = getattr(self, "_shared_hook", None)
        if fn is None:
            return
        try:
            fn(op, payload)
        except Exception:
            pass

    def _row_by_id(self, rid: int) -> dict | None:
        with _LOCK:
            r = self.conn.execute("SELECT * FROM posts WHERE id=?", (int(rid),)).fetchone()
            return dict(r) if r else None

    def row_by_id(self, rid: int) -> dict | None:
        return self._row_by_id(rid)

    def distinct_dates(self) -> list[str]:
        """返回记录库里所有有记录的日期（轻量 DISTINCT 查询，避免全表扫 3 万行）。"""
        with _LOCK:
            return [
                str(r[0]) for r in self.conn.execute(
                    "SELECT DISTINCT date FROM posts WHERE status IN ('已发','摆好','结果不明','发布中','没发成') AND COALESCE(date,'') != ''"
                )
            ]

    def sent_rows_on(self, day: str) -> list[dict]:
        """按发布日期前缀查某天的已发记录（走 status+published_at 复合索引）。"""
        with _LOCK:
            return [
                dict(r) for r in self.conn.execute(
                    "SELECT * FROM posts WHERE status='已发' AND published_at LIKE ? ORDER BY id",
                    (f"{day}%",),
                )
            ]

    def sent_titles_by_account(self, accounts: list[str] | set[str] | None = None) -> dict[str, set[str]]:
        """只查指定账号（或全部账号）历史已发的规范化标题集合，极省内存。"""
        from .folders import norm_name
        accs = [str(a).strip() for a in (accounts or []) if str(a or "").strip()]
        out: dict[str, set[str]] = {}
        with _LOCK:
            if accs:
                ph = ",".join("?" * len(accs))
                cur = self.conn.execute(
                    f"SELECT account, title FROM posts WHERE status='已发' AND account IN ({ph})",
                    accs,
                )
            else:
                cur = self.conn.execute("SELECT account, title FROM posts WHERE status='已发'")
            for acc, title in cur:
                nt = norm_name(title or "")
                if nt:
                    out.setdefault(str(acc or ""), set()).add(nt)
        return out

    def sent_title_meta(self, accounts: list[str] | set[str] | None = None) -> list[tuple[str, str, str, str]]:
        """轻量查询已发视频的 (account, title, date, path)，供查重提示用。"""
        accs = [str(a).strip() for a in (accounts or []) if str(a or "").strip()]
        with _LOCK:
            if accs:
                ph = ",".join("?" * len(accs))
                cur = self.conn.execute(
                    f"SELECT account, title, date, path FROM posts WHERE status='已发' AND account IN ({ph})",
                    accs,
                )
            else:
                cur = self.conn.execute("SELECT account, title, date, path FROM posts WHERE status='已发'")
            return [(str(a or ""), str(t or ""), str(d or ""), str(p or "")) for a, t, d, p in cur]

    def sent_fps_by_account(self, accounts: list[str] | set[str] | None = None) -> dict[str, dict[str, dict]]:
        """轻量查询指定账号（或全部账号）历史已发视频的内容指纹映射：{account: {file_fp: {title, date, path}}}。"""
        accs = [str(a).strip() for a in (accounts or []) if str(a or "").strip()]
        out: dict[str, dict[str, dict]] = {}
        with _LOCK:
            if accs:
                ph = ",".join("?" * len(accs))
                cur = self.conn.execute(
                    f"SELECT account, file_fp, title, date, path, moved_pkey, published_at, note FROM posts WHERE status='已发' AND COALESCE(file_fp,'')!='' AND account IN ({ph})",
                    accs,
                )
            else:
                cur = self.conn.execute(
                    "SELECT account, file_fp, title, date, path, moved_pkey, published_at, note FROM posts WHERE status='已发' AND COALESCE(file_fp,'')!=''"
                )
            for acc, fp, title, date_s, path_s, moved_pk, pub_at, note_s in cur:
                if acc and fp:
                    out.setdefault(str(acc), {}).setdefault(str(fp), {
                        "title": str(title or ""), "date": str(date_s or ""),
                        "path": str(path_s or ""), "moved_pkey": str(moved_pk or ""),
                        "published_at": str(pub_at or ""), "note": str(note_s or ""),
                    })
        return out

    def mark_batch_published(self, batch: str, at: str = "") -> int:
        """at = 罐头里定时发布定的时间(北京时间「YYYY-MM-DD HH:MM」):发布时间记成那个点(每日汇总算到那天),备注写上定时。"""
        with _LOCK:
            ids = [int(r[0]) for r in self.conn.execute("SELECT id FROM posts WHERE batch=? AND status='摆好'", (batch,))]
            cur = self.conn.execute("UPDATE posts SET status='已发', published_at=?, note=note || ?, sync_rev=? WHERE batch=? AND status='摆好'",
                                    (f"{at}:00" if at else bj_str(), f"(罐头定时发布 {at})" if at else "", self._next_rev(), batch))
            self.conn.commit()
            rows = [dict(r) for r in self.conn.execute(
                f"SELECT * FROM posts WHERE id IN ({','.join('?' * len(ids))})", ids)] if ids else []
        for row in rows:
            self._emit_shared("sent", row)
        return cur.rowcount

    def manual_published(self, v, note: str = "人手动发的", at: str = "") -> None:
        """人在罐头里自己发了(软件没摆成 / 没摆):记成已发,发布时间 = 现在(补记);
        at = 去企鹅号查到的发布时间(「2026-11-09 14:32:10」,每日汇总算到那天)。"""
        fp = file_fp(v.path)
        with _LOCK:
            cur = self.conn.execute(
                "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,published_at,note,pkey,sync_rev,file_fp) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (v.date, v.account, v.employee, v.title, v.path, v.cover_kind, "手动", "已发", "", at or bj_str(), note, pkey(v.path), self._next_rev(), fp))
            self.conn.commit()
            rid = int(cur.lastrowid)
        row = self._row_by_id(rid)
        if row:
            self._emit_shared("sent", row)

    # ---------------- 接口发的 16 个号(员工一栏记「接口」,和教育的放一起数) ----------------
    def api_result(self, v, status: str, note: str = "") -> None:
        """status:已发 / 没发成。v.path 记原来的位置(发完挪走了也能查到是哪条)。"""
        fp = file_fp(v.path)
        with _LOCK:
            cur = self.conn.execute(
                "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,published_at,note,pkey,sync_rev,file_fp) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (v.date, v.account, "接口", v.title, v.path, "", "接口", status, "",
                 bj_str() if status == "已发" else "", note, pkey(v.path), self._next_rev(), fp))
            self.conn.commit()
            rid = int(cur.lastrowid)
        if status == "已发":
            row = self._row_by_id(rid)
            if row:
                self._emit_shared("sent", row)

    def api_begin(self, v, note: str = "") -> int:
        """真正调发布接口之前先记一笔「发布中」:程序这时候被关 / 崩了,下次也不会自动再发(要人去后台看)。返回记录 id。"""
        fp = file_fp(v.path)
        with _LOCK:
            cur = self.conn.execute(
                "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,published_at,note,pkey,sync_rev,file_fp) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (v.date, v.account, "接口", v.title, v.path, "", "接口", "发布中", bj_str(), "", note, pkey(v.path), self._next_rev(), fp))
            self.conn.commit()
            return int(cur.lastrowid)

    def try_begin(self, v, note: str = "", day: str = "", cap: int | None = None) -> int | None:
        """原子地「查一下 + 记发布中」:这个文件已经发过 / 正在发 / 结果不明(比如两个号手选了同一个文件夹)就返回 None,不发;
        给了 day+cap 且今天已达/在发上限返回 -1(防两台电脑同时压线超每日规定条数)。"""
        with _LOCK:
            if self.status_of(v.path) in ("已发", "结果不明"):
                return None
            if cap is not None and day:
                if day != bj_str()[:10]:  # 跨午夜不能沿用旧计划的临时额度
                    return -1
                used = int(self.conn.execute(
                    "SELECT COUNT(DISTINCT pkey) FROM posts WHERE account=? "
                    "AND status IN ('已发','发布中','结果不明') "
                    "AND (published_at LIKE ? OR (status IN ('发布中','结果不明') AND prepared_at LIKE ?))",
                    (v.account, f"{day}%", f"{day}%")).fetchone()[0] or 0)
                if used >= cap:
                    return -1
            return self.api_begin(v, note)

    def mark_moved(self, rid: int, new_path: str) -> None:
        """发完挪走了:记下新位置(之后在归档里再看到它也认得出发过)。"""
        nk = pkey(new_path)
        with _LOCK:
            self.conn.execute("UPDATE posts SET moved_pkey=?, sync_rev=? WHERE id=?", (nk, self._next_rev(), rid))
            self.conn.commit()
        row = self._row_by_id(rid)
        if row:
            self._emit_shared("moved", {"row": row, "moved_pkey": nk})

    def relink(self, rid: int, new_path: str) -> bool:
        """发过的那条被人挪了 / 文件夹改了名:记下现在的位置,之后按路径也认得出发过。
        已经记过挪走位置、而且那里文件还在的不动(不把归档的位置盖掉)。返回改没改。
        审查 22:原来的文件还在 = 不是挪了,是员工又放了一份同名的 → 不改(不然那份没发的被当成已发,「挪走」时一起挪走)。"""
        with _LOCK:
            r = self.conn.execute("SELECT path, moved_pkey FROM posts WHERE id=?", (rid,)).fetchone()
            if r is None or (r["moved_pkey"] and r["moved_pkey"] != pkey(r["path"]) and os.path.exists(r["moved_pkey"])):
                return False
            if pkey(r["path"]) != pkey(new_path) and os.path.exists(r["path"]):
                return False
            self.conn.execute("UPDATE posts SET moved_pkey=?, sync_rev=? WHERE id=?", (pkey(new_path), self._next_rev(), rid))
            self.conn.commit()
            return True

    def api_finish(self, rid: int, status: str, note: str = "") -> None:
        """「发布中」那笔改成结果:已发 / 没发成 / 结果不明。"""
        with _LOCK:
            self.conn.execute("UPDATE posts SET status=?, published_at=?, note=?, sync_rev=? WHERE id=?",
                              (status, bj_str() if status == "已发" else "", note, self._next_rev(), rid))
            self.conn.commit()
        if status == "已发":
            row = self._row_by_id(rid)
            if row:
                self._emit_shared("sent", row)

    def unsure_paths(self) -> list[dict]:
        """「发布中」(程序中途被关)/「结果不明」的接口记录,要人去后台确认。"""
        with _LOCK:
            from .unsure import AUTO_RETRY_TAG
            rows = [dict(r) for r in self.conn.execute(
                "SELECT * FROM posts WHERE employee='接口' AND status IN ('发布中','结果不明') ORDER BY id")]
            for r in rows:
                # 使用已有索引和历史记录里的重试标签，无需迁移旧表。
                field = "file_fp" if r.get("file_fp") else "pkey"
                history = self.conn.execute(
                    f"SELECT note FROM posts WHERE account=? AND {field}=? AND date=? AND id<=?",
                    (r["account"], r[field], r["date"], r["id"]))
                r["retry_count"] = sum((x[0] or "").count(AUTO_RETRY_TAG) for x in history)
            return rows

    def resolve_snapshot(self, rid, status, rev, found, pub_time="", aid="", vid=""):
        """仅提交仍与核查快照一致的记录。运行中的提交交给原任务收尾。"""
        from .unsure import AUTO_RETRY_TAG
        with _LOCK:
            if status not in ("结果不明", "发布中") or (status == "发布中" and rid > self._startup_id):
                return False
            prefix = f"article_id={aid} vid={vid};" if found and aid else ""
            tag = "(软件去企鹅号查到发出去了)" if found else AUTO_RETRY_TAG
            cur = self.conn.execute(
                "UPDATE posts SET status=?,published_at=?,note=?||COALESCE(note,'')||?,sync_rev=? "
                "WHERE id=? AND status=? AND COALESCE(sync_rev,0)=?",
                ("已发" if found else "没发成", (pub_time or bj_str()) if found else "",
                 prefix, tag, self._next_rev(), rid, status, rev))
            self.conn.commit()
            if not cur.rowcount:
                return False
            row = self._row_by_id(rid) if found else None
        if row:
            self._emit_shared("sent", row)
        return True

    def resolve_unsure(self, path: str, sent: bool, note_tag: str = "(人去后台确认过)") -> int:
        """人或 AI 助手去后台看过了:发了 → 已发;没发 → 没发成(能再发)。"""
        tag = str(note_tag or "(人去后台确认过)")
        with _LOCK:
            self._fill()
            cur = self.conn.execute(
                "UPDATE posts SET status=?, published_at=CASE WHEN ?='已发' THEN COALESCE(NULLIF(published_at, ''), NULLIF(prepared_at, ''), ?) "
                "ELSE published_at END, "
                "note=note || ?, sync_rev=? WHERE pkey=? AND status IN ('发布中','结果不明')",
                ("已发" if sent else "没发成", "已发" if sent else "", bj_str(), tag, self._next_rev(), pkey(path)))
            self.conn.commit()
            return cur.rowcount

    def resolve_found(self, rid: int, pub_time: str, aid: str, vid: str) -> None:
        """「结果不明 / 发布中」的,软件去企鹅号查到了:记成已发,发布时间、文章编号用企鹅号上的(核对按编号认)。"""
        with _LOCK:
            self.conn.execute("UPDATE posts SET status='已发', published_at=?, note=? || note || '(软件去企鹅号查到发出去了)', sync_rev=? "
                              "WHERE id=? AND status IN ('结果不明','发布中')",
                              (pub_time or bj_str(), f"article_id={aid} vid={vid};" if aid else "", self._next_rev(), rid))
            self.conn.commit()
        row = self._row_by_id(rid)
        if row and row.get("status") == "已发":
            self._emit_shared("sent", row)

    def note_once(self, rid: int, text: str) -> None:
        """备注里加一句(已经有了就不再加)。"""
        with _LOCK:
            self.conn.execute("UPDATE posts SET note=note || ?, sync_rev=? WHERE id=? AND instr(note, ?) = 0",
                              (text, self._next_rev(), rid, text))
            self.conn.commit()

    def repath(self, rid: int, new_path: str) -> None:
        """视频被挪回素材盘重发了(找视频重发 / 拎回来):记录的位置改成现在那里,原来的位置写进备注。"""
        with _LOCK:
            r = self.conn.execute("SELECT path FROM posts WHERE id=?", (rid,)).fetchone()
            if r is None or pkey(r["path"]) == pkey(new_path):
                return
            self.conn.execute("UPDATE posts SET path=?, pkey=?, moved_pkey=NULL, note=note || ?, sync_rev=? WHERE id=?",
                              (new_path, pkey(new_path), f"(原来在 {r['path']})", self._next_rev(), rid))
            self.conn.commit()

    def mark_sent(self, rid: int) -> None:
        """数据记录页:人去后台看了,这条「没发成」的其实发出去了 → 记成已发。
        原来记着发布时间的(发出去过、被拎回来 / 改回没发的)保留原来的;没有的才记成现在(补记)。
        用户 2026-10-26:原来一律改成现在,10.24 发的标成已发就变成了今天发的,核对今天说它没发上。"""
        with _LOCK:
            self.conn.execute("UPDATE posts SET status='已发', published_at=COALESCE(NULLIF(published_at, ''), NULLIF(prepared_at, ''), ?), "
                              "note=note || '(人去后台看过,标成已发)', sync_rev=? WHERE id=?", (bj_str(), self._next_rev(), rid))
            self.conn.commit()
        row = self._row_by_id(rid)
        if row:
            self._emit_shared("sent", row)

    def failed_in_batch(self, batch: str) -> list[dict]:
        """这批里没摆成、后来也没记已发的(人可能在罐头里手动补好一起发了)。"""
        with _LOCK:
            rows = [dict(r) for r in self.conn.execute("SELECT * FROM posts WHERE batch=? AND status='没摆成'", (batch,))]
        return [r for r in rows if self.status_of(r["path"]) != "已发"]

    def mark_failed_published(self, batch: str) -> int:
        with _LOCK:
            self._fill()
            cur = self.conn.execute("UPDATE posts SET status='已发', published_at=?, note=note || '(人手动补好一起发的)', sync_rev=? "
                                    "WHERE batch=? AND status='没摆成' AND pkey NOT IN (SELECT pkey FROM posts WHERE status='已发')",
                                    (bj_str(), self._next_rev(), batch))
            self.conn.commit()
            return cur.rowcount

    def ready_in_batch(self, batch: str) -> int:
        """这批里摆好了、还没确认发没发的条数(摆到一半停了 / 出错了也要人确认)。"""
        with _LOCK:
            return int(self.conn.execute("SELECT COUNT(*) FROM posts WHERE batch=? AND status='摆好'", (batch,)).fetchone()[0])

    def staged_rows_in_batch(self, batch: str) -> list[dict]:
        """这批里当前处于「摆好」状态的完整记录列表（供「去后台核对这批」用）。"""
        with _LOCK:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM posts WHERE batch=? AND status='摆好' ORDER BY id", (batch,))]

    def reconcile_staged(self, batch: str, mark_items: list[dict], drop_paths: list[str]) -> tuple[int, int]:
        """按企鹅号后台核对结果一次性结算卡住的「摆好」批次：
        - mark_items: [{'path': str, 'at': 'YYYY-MM-DD HH:MM:SS', 'note': str}] -> 改成已发（用企鹅号上的发布/定时时间）并同步共享账本；
        - drop_paths: [path] -> 改成作废（解开摆好锁，回到待发状态，下次可继续摆）。
        返回 (标成已发条数, 解开待发条数)。"""
        marked_ids: list[int] = []
        dropped = 0
        with _LOCK:
            self._fill()
            for it in (mark_items or []):
                pk = pkey(it.get("path") or "")
                if not pk:
                    continue
                pub_at = str(it.get("at") or "").strip() or bj_str()
                extra_n = str(it.get("note") or "(去企鹅号核对已发)").strip()
                rows_hit = [
                    int(r[0]) for r in self.conn.execute(
                        "SELECT id FROM posts WHERE batch=? AND status='摆好' AND pkey=?", (batch, pk))
                ]
                if rows_hit:
                    ph = ",".join("?" * len(rows_hit))
                    self.conn.execute(
                        f"UPDATE posts SET status='已发', published_at=?, "
                        f"note=CASE WHEN COALESCE(note,'')='' THEN ? ELSE note || ';' || ? END, sync_rev=? "
                        f"WHERE id IN ({ph})",
                        (pub_at, extra_n, extra_n, self._next_rev(), *rows_hit),
                    )
                    marked_ids.extend(rows_hit)
            for p in (drop_paths or []):
                pk = pkey(p)
                if not pk:
                    continue
                cur = self.conn.execute(
                    "UPDATE posts SET status='作废', note=note || '(核对企鹅号未发上,解开待发)', sync_rev=? "
                    "WHERE batch=? AND status='摆好' AND pkey=?",
                    (self._next_rev(), batch, pk),
                )
                dropped += int(cur.rowcount or 0)
            if marked_ids or dropped:
                self.conn.commit()
        for rid in marked_ids:
            row = self._row_by_id(rid)
            if row and row.get("status") == "已发":
                self._emit_shared("sent", row)
        return len(marked_ids), dropped

    def drop_batch(self, batch: str) -> int:
        """这批没发(人在罐头里删了 / 不要了):摆好的记录作废,下次还能再摆。"""
        with _LOCK:
            cur = self.conn.execute("UPDATE posts SET status='作废', sync_rev=? WHERE batch=? AND status='摆好'",
                                    (self._next_rev(), batch))
            self.conn.commit()
            return cur.rowcount

    def unstage_path(self, path: str, note: str = "(核对企鹅号未发上,解开待发)") -> int:
        """把单条「摆好」记录解开作废，回到待发状态（不碰已发记录）。"""
        pk = pkey(path)
        if not pk:
            return 0
        with _LOCK:
            self._fill()
            cur = self.conn.execute(
                "UPDATE posts SET status='作废', note=COALESCE(note,'') || ?, sync_rev=? "
                "WHERE status='摆好' AND pkey=?",
                (note, self._next_rev(), pk),
            )
            self.conn.commit()
            return int(cur.rowcount or 0)

    def status_of(self, path: str) -> str:
        """这条视频现在的状态:已发 > 结果不明(接口发了一半 / 没收到回话,不能自动再发) > 摆好 > ''
        (没摆过 / 没摆成 / 没发成 / 作废都算没发)。"""
        with _LOCK:
            self._fill()
            k = pkey(path)
            rows = [r["status"] for r in self.conn.execute("SELECT status FROM posts WHERE pkey=? OR moved_pkey=?", (k, k))]
        if "已发" in rows:
            return "已发"
        if "发布中" in rows or "结果不明" in rows:
            return "结果不明"
        if "摆好" in rows:
            return "摆好"
        return ""

    def blocked(self, path: str) -> bool:
        """接口发布不能再发这条:已发,或者结果不明。"""
        return self.status_of(path) in ("已发", "结果不明")

    def rows(self, date: str = "", account: str = "", employee: str = "") -> list[dict]:
        q, a = "SELECT * FROM posts WHERE status IN ('已发','摆好','结果不明','发布中','没发成')", []
        for k, val in (("date", date), ("account", account), ("employee", employee)):
            if val:
                q += f" AND {k}=?"
                a.append(val)
        with _LOCK:
            return [dict(r) for r in self.conn.execute(q + " ORDER BY id", a)]

    def sent_on(self, day: str) -> dict[str, int]:
        """这天(发布时间的北京日期 2026-10-16)每个号发了几条:按「哪天发出去的」算,同一个视频只算一次。"""
        self._fill()
        with _LOCK:
            rows = self.conn.execute(
                "SELECT account, COUNT(DISTINCT pkey) AS n FROM posts WHERE status='已发' AND published_at LIKE ? GROUP BY account",
                (f"{day}%",)).fetchall()
        return {r["account"]: int(r["n"]) for r in rows}

    def sent_in_dir(self, account: str, dir_path: str) -> int:
        """某账号从指定目录（含其 竖屏/ 子目录）里已经发出去几条，用于数量标注夹发了一半/补发剩余条数时不误卡等待。"""
        if not account or not dir_path:
            return 0
        pref = pkey(dir_path).rstrip("\\/") + os.sep
        with _LOCK:
            r = self.conn.execute(
                "SELECT COUNT(DISTINCT pkey) AS n FROM posts WHERE account=? AND status='已发' "
                "AND substr(pkey, 1, ?) = ?",
                (account, len(pref), pref),
            ).fetchone()
        return int(r["n"] or 0) if r else 0

    def published_on(self, day: str) -> list[dict]:
        """这天(北京日期 2026-10-18)发出去的 / 没发成的,按时间排(「今天」页画「今天发了这几批」用)。"""
        with _LOCK:
            return [dict(r) for r in self.conn.execute(
                "SELECT account, employee, status, published_at FROM posts WHERE published_at LIKE ? "
                "AND status IN ('已发','没发成') ORDER BY published_at", (f"{day}%",))]

    def sent_row(self, path: str) -> dict | None:
        """这条视频(原位置或者发完挪去的位置)的「已发」记录;没有给 None。"""
        self._fill()
        k = pkey(path)
        with _LOCK:
            r = self.conn.execute("SELECT * FROM posts WHERE status='已发' AND (pkey=? OR moved_pkey=?) ORDER BY id DESC LIMIT 1",
                                  (k, k)).fetchone()
        return dict(r) if r else None

    def mark_unsent(self, rid: int, note: str = "") -> None:
        """去企鹅号核对:记成已发、平台上其实没有的 → 改成「没发成」(能再发),挪走的位置清掉(视频挪回原处了)。"""
        before = self._row_by_id(rid)
        with _LOCK:
            self.conn.execute("UPDATE posts SET status='没发成', moved_pkey=NULL, note=note || ?, sync_rev=? WHERE id=?",
                              (note, self._next_rev(), rid))
            self.conn.commit()
        if before:
            self._emit_shared("unsent", {"row": before, "status": "没发成", "note": note})

    def void_sent_by_id(self, rid: int, note: str = "(后台已删重发,仅作废记录不挪文件)") -> int:
        """把一条「已发」记录标成「作废」且不挪回归档文件：空出今日额度、解除发过同名、核对不再报丢失。"""
        before = self._row_by_id(rid)
        with _LOCK:
            cur = self.conn.execute(
                "UPDATE posts SET status='作废', "
                "note=CASE WHEN COALESCE(note,'')='' THEN ? ELSE note || ';' || ? END, sync_rev=? "
                "WHERE id=? AND status='已发'",
                (note, note, self._next_rev(), rid),
            )
            self.conn.commit()
            n = int(cur.rowcount or 0)
        if n and before:
            self._emit_shared("unsent", {"row": before, "status": "作废", "note": note})
        return n

    def undo_sent(self, path: str, note: str = "(人改回没发:按错了,其实没发)") -> int:
        """罐头页右键「不算已发」(用户 2026-11-09:按错了标成已发,其实没发):这条的「已发」记录作废,
        之后算还没发、能再摆,每天的已发数跟着少。记录不删(备注写着改过),不挪文件。返回改了几笔。"""
        with _LOCK:
            self._fill()
            k = pkey(path)
            hit_rows = [dict(r) for r in self.conn.execute("SELECT * FROM posts WHERE status='已发' AND (pkey=? OR moved_pkey=?)", (k, k))]
            cur = self.conn.execute("UPDATE posts SET status='作废', note=note || ?, sync_rev=? WHERE status='已发' AND (pkey=? OR moved_pkey=?)",
                                    (note, self._next_rev(), k, k))
            self.conn.commit()
        for row in hit_rows:
            self._emit_shared("unsent", {"row": row, "status": "作废", "note": note})
        return cur.rowcount

    def problems_on(self, day: str) -> dict:
        """「今天出问题」那张卡(老板试用 2026-10-21):这天没发成的(后来发成了的不算)、
        还不确定发没发的、摆好了还没确认的(后两样不管哪天的,没处理就一直算)。day = 2026-10-21。"""
        self._fill()
        with _LOCK:
            fail = self.conn.execute(
                "SELECT COUNT(DISTINCT pkey) FROM posts WHERE status='没发成' AND (published_at LIKE ? OR prepared_at LIKE ?) "
                "AND pkey NOT IN (SELECT pkey FROM posts WHERE status='已发')", (f"{day}%", f"{day}%")).fetchone()[0]
            unsure = self.conn.execute("SELECT COUNT(DISTINCT pkey) FROM posts WHERE status IN ('结果不明','发布中')").fetchone()[0]
            ready = self.conn.execute("SELECT COUNT(DISTINCT pkey) FROM posts WHERE status='摆好'").fetchone()[0]
        return {"fail": int(fail or 0), "unsure": int(unsure or 0), "ready": int(ready or 0)}

    def summary(self, date: str = "") -> list[dict]:
        """按 日期 / 号 / 员工 数:已发几条、摆好还没发几条、没发成几条(后来发成了的不算)、结果不明几条。"""
        self._fill()
        q = ("SELECT date, account, employee, COUNT(DISTINCT CASE WHEN status='已发' THEN pkey END) AS sent, "
             "COUNT(DISTINCT CASE WHEN status='摆好' THEN pkey END) AS ready, "
             "COUNT(DISTINCT CASE WHEN status='没发成' AND pkey NOT IN (SELECT pkey FROM posts WHERE status='已发') THEN pkey END) AS failed, "
             "COUNT(DISTINCT CASE WHEN status IN ('结果不明','发布中') THEN pkey END) AS unsure, "
             "MIN(CASE WHEN status='已发' THEN published_at END) AS first_at, MAX(CASE WHEN status='已发' THEN published_at END) AS last_at "
             "FROM posts WHERE status IN ('已发','摆好','没发成','结果不明','发布中')" + (" AND date=?" if date else "") +
             " GROUP BY date, account, employee ORDER BY date, account, employee")
        with _LOCK:
            return [dict(r) for r in self.conn.execute(q, (date,) if date else ())]

    def open_batches(self) -> list[dict]:
        """摆好了还没确认发了的批次。"""
        with _LOCK:
            return [dict(r) for r in self.conn.execute(
                "SELECT batch, account, COUNT(*) AS n, MIN(prepared_at) AS at FROM posts WHERE status='摆好' GROUP BY batch ORDER BY at")]

    def find_for_cover(self, nick: str, title: str, aid: str = "") -> list[dict]:
        """按 article_id 或 账号 + 标题 找发布记录(查出黑 / 模糊封面后回本地找原视频截封面)。"""
        rows, seen = [], set()

        def add(rs):
            for r in rs:
                if r["id"] not in seen:
                    seen.add(r["id"])
                    rows.append(dict(r))

        with _LOCK:
            if aid:
                add(self.conn.execute("SELECT * FROM posts WHERE note LIKE ? ORDER BY id DESC LIMIT 5",
                                      (f"%{aid}%",)).fetchall())
            if nick and title:
                add(self.conn.execute("SELECT * FROM posts WHERE account=? AND title=? ORDER BY id DESC LIMIT 5",
                                      (nick, title)).fetchall())
            if title:
                add(self.conn.execute("SELECT * FROM posts WHERE title=? ORDER BY id DESC LIMIT 5",
                                      (title,)).fetchall())
            if nick and len(title or "") >= 8:
                add(self.conn.execute("SELECT * FROM posts WHERE account=? AND title LIKE ? ORDER BY id DESC LIMIT 5",
                                      (nick, f"{title[:24]}%")).fetchall())
        return rows

    def export_xlsx(self, path: str, date: str = "") -> None:
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "明细"
        hdr = ["日期", "号", "员工", "标题", "封面", "状态", "摆好 / 开始发", "发布时间", "备注", "视频文件"]
        ws.append(hdr)
        for r in self.rows(date):
            ws.append([r["date"], r["account"], r["employee"], r["title"], r["cover_kind"], r["status"],
                       r["prepared_at"], r["published_at"], r["note"], r["path"]])
        ws2 = wb.create_sheet("按员工汇总")
        ws2.append(["日期", "号", "员工", "已发", "摆好等发布", "没发成", "结果不明", "第一条发布", "最后一条发布"])
        for s in self.summary(date):
            ws2.append([s["date"], s["account"], s["employee"], s["sent"], s["ready"], s["failed"], s["unsure"],
                        s["first_at"] or "", s["last_at"] or ""])
        for w, widths in ((ws, [8, 14, 12, 50, 6, 8, 20, 20, 40, 60]), (ws2, [8, 14, 12, 8, 10, 8, 8, 20, 20])):
            for i, x in enumerate(widths):
                w.column_dimensions[chr(65 + i)].width = x
        wb.save(path)

    def search_title(self, kw: str, limit: int = 400) -> list[dict]:
        self._fill()
        with _LOCK:
            return [dict(r) for r in self.conn.execute(
                "SELECT * FROM posts WHERE title LIKE ? AND status IN ('已发','摆好','结果不明','发布中','没发成') ORDER BY id DESC LIMIT ?",
                (f"%{kw}%", int(limit)))]

    def status_by_id(self, rid: int) -> str:
        with _LOCK:
            r = self.conn.execute("SELECT status FROM posts WHERE id=?", (int(rid),)).fetchone()
            return str(r[0] or "") if r else ""

    def movable_ids_for_keys(self, keys: list[str]) -> list[int]:
        ks = [k for k in keys if k]
        if not ks:
            return []
        ph = ",".join("?" * len(ks))
        with _LOCK:
            return [int(r[0]) for r in self.conn.execute(
                f"SELECT id FROM posts WHERE status IN ('已发','没发成') AND (pkey IN ({ph}) OR moved_pkey IN ({ph}))",
                (*ks, *ks))]

    def delta_since(self, since: int, force_full: bool = False) -> dict:
        self._fill()
        with _LOCK:
            cur = self._rev
            if force_full or since < 0 or since > cur:
                rows = [dict(r) for r in self.conn.execute("SELECT * FROM posts ORDER BY id")]
                return {"mode": "full", "db_rev": cur, "rows": rows}
            if since == cur:
                return {"mode": "noop", "db_rev": cur}
            rows = [dict(r) for r in self.conn.execute("SELECT * FROM posts WHERE sync_rev > ? ORDER BY id", (int(since),))]
            return {"mode": "delta", "db_rev": cur, "rows": rows}

    def merge_rows(self, rows: list[dict]) -> tuple[int, int]:
        """把从机本地旧库里还没同步过来的记录合并进主机库(按路径/状态/时间去重)。返回 (并入数, 跳过数)。"""
        if not rows:
            return 0, 0
        self._fill()
        merged = skipped = 0
        with _LOCK:
            sent_keys = {r[0] for r in self.conn.execute("SELECT pkey FROM posts WHERE status='已发' AND pkey IS NOT NULL") if r[0]}
            sent_keys.update(r[0] for r in self.conn.execute("SELECT moved_pkey FROM posts WHERE status='已发' AND moved_pkey IS NOT NULL") if r[0])
            seen = {
                (r[0] or "", r[1] or "", str(r[2] or "")[:10], r[3] or "")
                for r in self.conn.execute("SELECT pkey, status, published_at, title FROM posts")
            }
            for r in rows:
                p = str(r.get("path") or "")
                k = str(r.get("pkey") or pkey(p))
                st_ = str(r.get("status") or "")
                pub = str(r.get("published_at") or "")
                ttl = str(r.get("title") or "")
                mk = (k, st_, pub[:10], ttl)
                if (st_ == "已发" and k in sent_keys) or mk in seen:
                    skipped += 1
                    continue
                self.conn.execute(
                    "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,published_at,note,pkey,moved_pkey,sync_rev,file_fp) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (r.get("date") or "", r.get("account") or "", r.get("employee") or "", ttl, p,
                     r.get("cover_kind") or "", r.get("batch") or "", st_,
                     r.get("prepared_at") or "", pub, r.get("note") or "", k, r.get("moved_pkey"), self._next_rev(), r.get("file_fp") or ""))
                seen.add(mk)
                if st_ == "已发":
                    sent_keys.add(k)
                    if r.get("moved_pkey"):
                        sent_keys.add(str(r["moved_pkey"]))
                merged += 1
            if merged:
                self.conn.commit()
        return merged, skipped

    def apply_shared_events(self, events: list[dict]) -> dict:
        """把共享盘公共账本里其他电脑的事件增量应用到本机 SQLite（按 article_id / pkey / (账号+日期+标题) 强去重）。"""
        import re
        from .folders import norm_name
        if not events:
            return {"merged": 0, "unsent": 0, "moved": 0}
        self._fill()
        merged = unsent = moved = 0
        aid_re = re.compile(r"article_id=([\w-]+)")
        with _LOCK:
            sent_pkeys: set[str] = set()
            sent_aids: set[tuple[str, str]] = set()
            sent_titles: set[tuple[str, str, str]] = set()
            for r in self.conn.execute("SELECT account, title, pkey, moved_pkey, published_at, note FROM posts WHERE status='已发'"):
                if r["pkey"]:
                    sent_pkeys.add(str(r["pkey"]))
                if r["moved_pkey"]:
                    sent_pkeys.add(str(r["moved_pkey"]))
                m = aid_re.search(str(r["note"] or ""))
                if m:
                    sent_aids.add((r["account"], m.group(1)))
                nt = norm_name(str(r["title"] or ""))
                d10 = str(r["published_at"] or "")[:10]
                if nt and d10:
                    sent_titles.add((str(r["account"] or ""), d10, nt))

            for ev in events:
                op = str(ev.get("op") or "")
                host = str(ev.get("host") or "另一台电脑").strip()
                acc = str(ev.get("account") or "").strip()
                ttl = str(ev.get("title") or "").strip()
                path = str(ev.get("path") or "").strip()
                pk = str(ev.get("pkey") or (pkey(path) if path else "")).strip()
                mpk = str(ev.get("moved_pkey") or "").strip()
                aid = str(ev.get("aid") or "").strip()
                if op == "sent":
                    pub = str(ev.get("published_at") or "").strip() or bj_str()
                    d10 = pub[:10]
                    nt = norm_name(ttl)
                    if not pk:
                        pk = f"shared:{acc}:{d10}:{aid or nt or ttl}".lower()
                    dup = (
                        (aid and (acc, aid) in sent_aids)
                        or (pk in sent_pkeys)
                        or (mpk and mpk in sent_pkeys)
                        or (bool(nt and d10) and (acc, d10, nt) in sent_titles)
                    )
                    if dup:
                        if mpk and pk in sent_pkeys:
                            self.conn.execute(
                                "UPDATE posts SET moved_pkey=?, sync_rev=? WHERE status='已发' AND pkey=? AND (moved_pkey IS NULL OR moved_pkey='')",
                                (mpk, self._next_rev(), pk),
                            )
                        continue
                    note = str(ev.get("note") or "")
                    if aid and not aid_re.search(note):
                        note = f"article_id={aid};{note}"
                    tag = f"[同步自 {host}]"
                    if tag not in note:
                        note = f"{note};{tag}" if note else tag
                    self.conn.execute(
                        "INSERT INTO posts(date,account,employee,title,path,cover_kind,batch,status,prepared_at,published_at,note,pkey,moved_pkey,sync_rev,file_fp) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            str(ev.get("date") or ""), acc, str(ev.get("employee") or "接口"), ttl, path or pk,
                            str(ev.get("cover_kind") or ""), str(ev.get("batch") or "同步"), "已发",
                            str(ev.get("prepared_at") or ""), pub, note, pk, mpk or None, self._next_rev(), ev.get("file_fp") or "",
                        ),
                    )
                    sent_pkeys.add(pk)
                    if mpk:
                        sent_pkeys.add(mpk)
                    if aid:
                        sent_aids.add((acc, aid))
                    if nt and d10:
                        sent_titles.add((acc, d10, nt))
                    merged += 1
                elif op == "moved":
                    if pk and mpk:
                        cur = self.conn.execute(
                            "UPDATE posts SET moved_pkey=?, sync_rev=? WHERE status='已发' AND pkey=? AND COALESCE(moved_pkey,'') != ?",
                            (mpk, self._next_rev(), pk, mpk),
                        )
                        if cur.rowcount:
                            sent_pkeys.add(mpk)
                            moved += cur.rowcount
                elif op == "unsent":
                    new_st = str(ev.get("new_status") or "没发成")
                    if new_st not in ("没发成", "作废"):
                        new_st = "没发成"
                    extra_note = str(ev.get("note") or "") or f"(同步自 {host}:改回没发)"
                    if not acc or not (aid or pk):
                        continue
                    # 不以 SQL LIKE 匹配编号前缀；无编号的旧事件才按路径查。
                    if aid:
                        candidates = self.conn.execute(
                            "SELECT * FROM posts WHERE status='已发' AND account=? AND instr(note,?)>0",
                            (acc, "article_id=" + aid))
                        matches = [r for r in candidates if aid in aid_re.findall(r["note"] or "")]
                    else:
                        matches = self.conn.execute(
                            "SELECT * FROM posts WHERE status='已发' AND account=? AND (pkey=? OR moved_pkey=?)",
                            (acc, pk, pk)).fetchall()
                    if len(matches) != 1:
                        continue
                    row = matches[0]
                    self.conn.execute(
                        "UPDATE posts SET status=?, moved_pkey=NULL, note=COALESCE(note,'')||?, sync_rev=? WHERE id=?",
                        (new_st, extra_note, self._next_rev(), row["id"]))
                    unsent += 1
                    for key in (row["pkey"], row["moved_pkey"]):
                        if key:
                            sent_pkeys.discard(key)
                    for old_aid in aid_re.findall(row["note"] or ""):
                        sent_aids.discard((acc, old_aid))
                    sent_titles.discard((acc, str(row["published_at"] or "")[:10], norm_name(row["title"] or "")))
            if merged or unsent or moved:
                self.conn.commit()
        return {"merged": merged, "unsent": unsent, "moved": moved}

    def sync_now(self, strict: bool = False) -> None:
        return None

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


_POST_COLS = ("id", "date", "account", "employee", "title", "path", "cover_kind", "batch",
              "status", "prepared_at", "published_at", "note", "pkey", "moved_pkey", "sync_rev", "file_fp")


class RemoteRecords:
    """从机用的发布记录代理:所有写操作 / 发布查重 / 统计直连主机,同时维护一份增量镜像库给高频列表刷新 0 毫秒读取。"""

    export_xlsx = Records.export_xlsx

    def __init__(self, client, mirror_path=None):
        self.client = client
        self.path = str(mirror_path or (data_dir() / "发布记录_主机镜像.sqlite"))
        self.broken = ""
        self._mlock = threading.RLock()
        self._mirror = Records(self.path)
        self._mirror.conn.execute("CREATE TABLE IF NOT EXISTS _sync_meta(k TEXT PRIMARY KEY, v TEXT)")
        # 老镜像缺少指纹，保留原行并请求一次全量同步。
        if not self._mirror.conn.execute("SELECT 1 FROM _sync_meta WHERE k='fp_v1'").fetchone():
            self._mirror.conn.execute("DELETE FROM _sync_meta WHERE k='inited'")
        self._mirror.conn.commit()
        self._last_sync = 0.0

    def mirror_ready(self) -> bool:
        with _LOCK, self._mlock:
            r = self._mirror.conn.execute("SELECT v FROM _sync_meta WHERE k='inited'").fetchone()
            return bool(r and r[0] == "1")

    def mirror_rev(self) -> int:
        with _LOCK, self._mlock:
            r0 = self._mirror.conn.execute("SELECT v FROM _sync_meta WHERE k='inited'").fetchone()
            if not (r0 and r0[0] == "1"):
                return -1
            r = self._mirror.conn.execute("SELECT v FROM _sync_meta WHERE k='rev'").fetchone()
            return int(r[0]) if r and str(r[0]).isdigit() else 0

    def set_mirror_rev(self, rev: int) -> None:
        with _LOCK, self._mlock:
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k, v) VALUES('inited', '1')")
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k, v) VALUES('rev', ?)", (str(int(rev)),))
            self._mirror.conn.commit()
            self._last_sync = time.monotonic()

    def mirror_rows(self) -> list[dict]:
        return self._mirror.rows()

    @staticmethod
    def _row_tuple(r: dict) -> tuple:
        return tuple(r.get(c) for c in _POST_COLS)

    def apply_mirror_full(self, rows: list[dict], db_rev: int) -> None:
        ph = ",".join("?" * len(_POST_COLS))
        cols = ",".join(_POST_COLS)
        with _LOCK, self._mlock:
            self._mirror.conn.execute("DELETE FROM posts")
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k,v) VALUES('fp_v1','1')")
            if rows:
                self._mirror.conn.executemany(f"INSERT OR REPLACE INTO posts({cols}) VALUES({ph})",
                                              [self._row_tuple(r) for r in rows])
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k, v) VALUES('inited', '1')")
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k, v) VALUES('rev', ?)", (str(int(db_rev)),))
            self._mirror.conn.commit()
            self._last_sync = time.monotonic()

    def apply_mirror_delta(self, rows: list[dict], db_rev: int) -> None:
        if not rows:
            self.set_mirror_rev(db_rev)
            return
        ph = ",".join("?" * len(_POST_COLS))
        cols = ",".join(_POST_COLS)
        with _LOCK, self._mlock:
            self._mirror.conn.executemany(f"INSERT OR REPLACE INTO posts({cols}) VALUES({ph})",
                                          [self._row_tuple(r) for r in rows])
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k, v) VALUES('inited', '1')")
            self._mirror.conn.execute("INSERT OR REPLACE INTO _sync_meta(k, v) VALUES('rev', ?)", (str(int(db_rev)),))
            self._mirror.conn.commit()
            self._last_sync = time.monotonic()

    def sync_now(self, strict: bool = False) -> None:
        self.client.sync_poll(strict=strict)

    def _call(self, method: str, *args, **kwargs):
        since = self.mirror_rev()
        res = self.client.rec_call(method, list(args), kwargs, since=since)
        delta = res.get("delta") or {}
        if delta.get("mode") == "delta" and self.mirror_ready():
            self.apply_mirror_delta(delta.get("rows") or [], int(delta.get("db_rev") or since))
        elif delta.get("mode") == "full":
            self.apply_mirror_full(delta.get("rows") or [], int(delta.get("db_rev") or 0))
        return res.get("result")

    def status_of(self, path: str) -> str:
        if self.mirror_ready():
            return self._mirror.status_of(path)
        return self._call("status_of", path)

    def sent_row(self, path: str) -> dict | None:
        if self.mirror_ready():
            return self._mirror.sent_row(path)
        return self._call("sent_row", path)

    def blocked(self, path: str) -> bool:
        if self.mirror_ready() and (time.monotonic() - self._last_sync <= 0.5):
            return self._mirror.blocked(path)
        return bool(self._call("blocked", path))

    def mirror_sent_on(self, day: str) -> dict[str, int]:
        return self._mirror.sent_on(day)

    def distinct_dates(self) -> list[str]:
        if self.mirror_ready():
            return self._mirror.distinct_dates()
        return list({str(r.get("date") or "") for r in self.rows() if r.get("date")})

    def sent_rows_on(self, day: str) -> list[dict]:
        if self.mirror_ready():
            return self._mirror.sent_rows_on(day)
        return [r for r in self.rows() if r.get("status") == "已发" and str(r.get("published_at") or "").startswith(day)]

    def sent_titles_by_account(self, accounts=None) -> dict[str, set[str]]:
        if self.mirror_ready():
            return self._mirror.sent_titles_by_account(accounts)
        from .folders import norm_name
        want = {str(a).strip() for a in (accounts or []) if str(a or "").strip()}
        out: dict[str, set[str]] = {}
        for r in self.rows():
            if r.get("status") != "已发":
                continue
            acc = str(r.get("account") or "")
            if want and acc not in want:
                continue
            nt = norm_name(r.get("title") or "")
            if nt:
                out.setdefault(acc, set()).add(nt)
        return out

    def sent_fps_by_account(self, accounts=None):
        if not self.mirror_ready():
            self.sync_now(strict=True)
        return self._mirror.sent_fps_by_account(accounts)

    def sent_in_dir(self, account, dir_path):
        if not self.mirror_ready():
            self.sync_now(strict=True)
        return self._mirror.sent_in_dir(account, dir_path)

    def sent_title_meta(self, accounts=None) -> list[tuple[str, str, str, str]]:
        if self.mirror_ready():
            return self._mirror.sent_title_meta(accounts)
        want = {str(a).strip() for a in (accounts or []) if str(a or "").strip()}
        out = []
        for r in self.rows():
            if r.get("status") != "已发":
                continue
            acc = str(r.get("account") or "")
            if want and acc not in want:
                continue
            out.append((acc, str(r.get("title") or ""), str(r.get("date") or ""), str(r.get("path") or "")))
        return out

    def row_by_id(self, rid: int) -> dict | None:
        if self.mirror_ready():
            return self._mirror.row_by_id(rid)
        for r in self.rows():
            if int(r.get("id") or 0) == int(rid):
                return r
        return None

    def set_shared_hook(self, fn) -> None:
        return None

    def apply_shared_events(self, events: list[dict]) -> dict:
        return {"merged": 0, "unsent": 0, "moved": 0}

    def close(self) -> None:
        self._mirror.close()


for _m in (
    "prepared", "failed", "mark_batch_published", "manual_published",
    "api_result", "api_begin", "try_begin", "mark_moved", "relink",
    "api_finish", "resolve_unsure", "resolve_found", "resolve_snapshot", "void_sent_by_id", "unstage_path", "note_once", "repath",
    "mark_sent", "mark_failed_published", "drop_batch", "mark_unsent", "undo_sent",
    "unsure_paths", "failed_in_batch", "ready_in_batch", "staged_rows_in_batch", "reconcile_staged",
    "rows", "sent_on", "published_on", "problems_on", "summary",
    "open_batches", "find_for_cover", "search_title", "status_by_id", "movable_ids_for_keys",
):
    setattr(RemoteRecords, _m, lambda self, *a, __m=_m, **kw: self._call(__m, *a, **kw))
