"""多台电脑共用共享盘（如 X:\\2企鹅号视频）防撞车 + 汇总数据自动同步 + 本机分工（用户 2026-12-03）：

三层防撞车，开箱即生效（不挑局域网网段/端口，也不影响原有局域网主从同步）：
  1. 账号「施工牌」（原子占坑锁 + 10 秒心跳续命 + 90 秒断电自动过期）：
     - 任意电脑准备对某账号做扫描预处理（转竖屏 / 改标题 / 剪片尾）或发布前，先在共享盘 `.qe_sync/locks/<账号>.lock.json`
       用 O_CREAT|O_EXCL 原子贴牌；
     - 另一台电脑看到别机施工牌直接跳过，绝不抢同一个账号或同一个视频文件，自动去接手其他空闲账号；
     - 手动点发布若撞上别机施工牌，也会明确拦住并提示哪台电脑正在跑。
  2. 共享盘「已发公共账本」（每台电脑各自追加写自己的 `<日期>__<电脑ID>.jsonl`，零写冲突）：
     - 任意电脑发完 / 改回没发 / 归档挪走，立即追加一行事件到本机账本文件；
     - 另一台电脑定时/刷新/发前自动增量读取所有他机账本并去重合并进本地 `发布记录.sqlite`；
     - 每日汇总、数据记录、全自动看板、规定条数配额闸天然合在一起看，绝不重复算、绝不漏算。
  3. 本机分工模式（自动抢单 + 固定划片两种都支持）：
     - 默认 `auto`：自动抢单分工（谁空谁接空闲号，施工牌兜底绝不撞车）；
     - 可切 `custom`：勾选本机固定负责哪些分类/账号，另一台负责其余，且依然有施工牌与公共账本双兜底。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

from .config import bj_now, bj_str, data_dir

DEFAULT_LOCK_TTL = 90.0
HEARTBEAT_SEC = 10.0

_STATE_LOCK = threading.RLock()
_MACHINE_ID_CACHE: dict[str, str] = {}
# 增量读账本的文件偏移缓存：{(sync_root_str, rec_path_str, filename): byte_offset}
_LEDGER_OFFSETS: dict[tuple[str, str, str], int] = {}
# 已补录过当天账本的标记：{(sync_root_str, rec_path_str, day_iso): max_row_id}
_BACKFILL_DONE: dict[tuple[str, str, str], int] = {}
# 当前进程活跃锁注册，用于退出时兜底释放
_HELD_LOCKS: dict[str, tuple[Path, str]] = {}
_LOCK_DEPTH: dict[str, int] = {}
_LOCK_IO = threading.RLock()


def _serialize_lock(fn):
    from functools import wraps

    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _LOCK_IO:
            return fn(*args, **kwargs)
    return wrapped


def _safe_name(s: str) -> str:
    raw = str(s or "").strip()
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", raw).strip("._")
    if not cleaned:
        cleaned = "item"
    h = hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:8]
    return f"{cleaned[:40]}_{h}"


def machine_name(st=None) -> str:
    """本机展示名（优先取设置里自定义名，否则用 Windows 电脑名）。"""
    if st is not None:
        custom = str(st.get("machine_name") or "").strip()
        if custom:
            return custom[:32]
    try:
        return (socket.gethostname() or "PC").strip()[:32]
    except Exception:
        return "PC"


def machine_id() -> str:
    """本机稳定短 ID（持久化在 data_dir/.machine_id，跨重启不变）。"""
    dd = str(data_dir())
    with _STATE_LOCK:
        if dd in _MACHINE_ID_CACHE:
            return _MACHINE_ID_CACHE[dd]
        p = Path(dd) / ".machine_id"
        mid = ""
        try:
            if p.is_file():
                mid = p.read_text("utf-8").strip()
        except OSError:
            mid = ""
        if not mid:
            host = re.sub(r"[^A-Za-z0-9_-]+", "", socket.gethostname() or "PC")[:16] or "PC"
            mid = f"{host}_{os.urandom(3).hex()}"
            try:
                p.write_text(mid, "utf-8")
            except OSError:
                pass
        _MACHINE_ID_CACHE[dd] = mid
        return mid


def owner_id() -> str:
    """当前运行实例唯一标识（电脑 ID + 进程号，防同机双开也互不撞车）。"""
    return f"{machine_id()}:{os.getpid()}"


def _is_under_temp_or_data(p: Path) -> bool:
    try:
        rp = os.path.normcase(os.path.abspath(str(p)))
    except OSError:
        return False
    bases = [tempfile.gettempdir(), str(data_dir())]
    env_dd = os.environ.get("QE_DATA_DIR", "").strip()
    if env_dd:
        bases.append(env_dd)
    for b in bases:
        try:
            rb = os.path.normcase(os.path.abspath(b))
            if rp == rb or rp.startswith(rb + os.sep):
                return True
        except OSError:
            continue
    return False


def sync_dir(st=None, create: bool = True) -> Path | None:
    """定位共享盘防撞车与同步目录 `<公共素材根>/.qe_sync`。
    - 测试隔离：若设了 `QE_SYNC_DIR`（非空且非 off/0）则直接用它；若在测试模式（QE_NO_WINFIX=1）且未设 QE_SYNC_DIR，
      仅当推导出的目录位于临时目录或 QE_DATA_DIR 下时才启用，绝不误碰真实 X: 盘。
    - 生产环境：自动取 `api_roots` 与 `material_root` 的公共父目录（如 `X:\\2企鹅号视频`）下的 `.qe_sync`。
    """
    env = os.environ.get("QE_SYNC_DIR", "").strip()
    if env:
        if env.lower() in ("0", "off", "none", "false"):
            return None
        p = Path(env)
        if create:
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError:
                return None
        return p

    base: Path | None = None
    if st is not None:
        explicit = str(st.get("shared_sync_dir") or "").strip()
        if explicit:
            base = Path(explicit)
        else:
            roots: list[str] = []
            for r in (st.get("api_roots") or []):
                rs = str(r or "").strip()
                if rs and os.path.isdir(rs):
                    roots.append(os.path.abspath(rs))
            mr = str(st.get("material_root") or "").strip()
            if mr and os.path.isdir(mr):
                roots.append(os.path.abspath(mr))
            if roots:
                try:
                    cp = Path(os.path.commonpath(roots))
                    # 若只配了一个目录，退到其父目录（避免把 .qe_sync 放到 游戏视频/ 里导致账号扫描看见）
                    if len(roots) == 1 and cp.parent != cp:
                        cp = cp.parent
                    # 防止退到盘符根目录（如 X:\）之外，盘符根目录本身允许
                    if cp.is_dir():
                        base = cp / ".qe_sync"
                except ValueError:
                    # 跨盘符（如 X: 和 E:）：取第一个存在的 api_root 的父目录
                    first = Path(roots[0])
                    parent = first.parent if first.parent != first else first
                    if parent.is_dir():
                        base = parent / ".qe_sync"

    if base is None:
        return None
    if os.environ.get("QE_NO_WINFIX") == "1" and not _is_under_temp_or_data(base):
        return None
    if create:
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    return base


def _locks_dir(st=None, create: bool = True) -> Path | None:
    sd = sync_dir(st, create=create)
    if sd is None:
        return None
    ld = sd / "locks"
    if create:
        try:
            ld.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    return ld


def _ledger_dir(st=None, create: bool = True) -> Path | None:
    sd = sync_dir(st, create=create)
    if sd is None:
        return None
    ld = sd / "ledger"
    if create:
        try:
            ld.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    return ld


# ---------------- 1. 本机分工模式（自动抢单 vs 固定划片） ----------------

def scope_mode(st) -> str:
    """'auto'（默认：自动抢单分工）或 'custom'（固定划片：仅自动处理选中的账号）。"""
    m = str((st.get("machine_scope_mode") if st is not None else "") or "auto").strip().lower()
    return "custom" if m == "custom" else "auto"


def scope_accounts(st) -> list[str]:
    if st is None:
        return []
    raw = st.get("machine_scope_accounts") or []
    return [str(x).strip() for x in raw if str(x or "").strip()]


def is_in_scope(st, nick: str) -> bool:
    """判断某账号是否属于本机分工范围。auto 模式全归本机抢单；custom 模式仅勾中的归本机（若全没勾则兜底放行避免锁死）。"""
    if st is None or scope_mode(st) != "custom":
        return True
    chosen = set(scope_accounts(st))
    if not chosen:
        return True
    return str(nick or "").strip() in chosen


def scope_summary(st) -> str:
    if st is None or scope_mode(st) != "custom":
        return "自动抢单分工"
    chosen = scope_accounts(st)
    if not chosen:
        return "自动抢单分工"
    return f"本机负责 {len(chosen)} 号"


# ---------------- 2. 共享盘账号级施工牌（原子占坑锁 + 心跳） ----------------

def _lock_file(ld: Path, account: str) -> Path:
    return ld / f"{_safe_name(account)}.lock.json"


def _read_lock(p: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(p.read_text("utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _is_expired(info: dict[str, Any] | None, now: float | None = None) -> bool:
    if not info:
        return True
    now_ts = time.time() if now is None else float(now)
    hb = float(info.get("heartbeat_at") or info.get("started_at") or 0.0)
    ttl = float(info.get("ttl") or DEFAULT_LOCK_TTL)
    return (now_ts - hb) >= max(15.0, ttl)


def _write_lock_atomic(p: Path, payload: dict[str, Any]) -> None:
    tmp = p.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    raw = json.dumps(payload, ensure_ascii=False)
    try:
        tmp.write_text(raw, "utf-8")
        os.replace(tmp, p)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        # NAS SMB 偶发 rename 占锁时退回原地覆写（仅用于自己已持有的锁续命）
        p.write_text(raw, "utf-8")


@_serialize_lock
def acquire_account(
    st,
    account: str,
    task: str = "发布中",
    ttl: float = DEFAULT_LOCK_TTL,
    my_owner: str | None = None,
    my_host: str | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """尝试为 `account` 贴上本机施工牌。
    返回 `(True, None)` 表示抢占成功（或本机原本就持有）；
    返回 `(False, peer_info)` 表示另一台电脑（或同机另一进程）正在处理该账号，应立刻跳过防撞车。
    若共享盘目录未配置/不可用，返回 `(True, None)`（降级单机运行，不阻塞正常业务）。
    """
    nick = str(account or "").strip()
    if not nick:
        return True, None
    ld = _locks_dir(st, create=True)
    if ld is None:
        return True, None

    me = my_owner or owner_id()
    host = my_host or machine_name(st)
    lp = _lock_file(ld, nick)
    now = time.time()
    payload = {
        "account": nick,
        "owner_id": me,
        "host": host,
        "pid": os.getpid(),
        "task": str(task or "发布中")[:40],
        "started_at": now,
        "heartbeat_at": now,
        "ttl": float(ttl),
    }

    for _attempt in range(3):
        # 1) 若已有锁文件，检查归属或是否过期
        if lp.exists():
            cur = _read_lock(lp)
            if cur and cur.get("owner_id") == me:
                payload["started_at"] = float(cur.get("started_at") or now)
                try:
                    _write_lock_atomic(lp, payload)
                except OSError:
                    pass
                with _STATE_LOCK:
                    key = os.path.normcase(str(lp))
                    _HELD_LOCKS[key] = (lp, me)
                    _LOCK_DEPTH[key] = _LOCK_DEPTH.get(key, 0) + 1
                return True, None
            if cur and not _is_expired(cur, now):
                age = max(0, int(now - float(cur.get("heartbeat_at") or now)))
                return False, dict(cur, age_sec=age)
            # 已过期或损坏：尝试删掉旧死锁再抢
            try:
                lp.unlink()
            except OSError:
                time.sleep(0.05)

        # 2) 用 O_CREAT | O_EXCL 原子建锁文件（两台电脑同一毫秒抢，只有一个会成功）
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            time.sleep(0.05)
            now = time.time()
            continue
        except OSError:
            return True, None
        try:
            os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        finally:
            os.close(fd)

        # 3) 回读确认确实归我（防极少数 SMB 缓存竞态）
        chk = _read_lock(lp)
        if chk and chk.get("owner_id") == me:
            with _STATE_LOCK:
                key = os.path.normcase(str(lp))
                _HELD_LOCKS[key] = (lp, me)
                _LOCK_DEPTH[key] = 1
            return True, None
        if chk and not _is_expired(chk, time.time()):
            age = max(0, int(time.time() - float(chk.get("heartbeat_at") or time.time())))
            return False, dict(chk, age_sec=age)
        time.sleep(0.05)

    cur = _read_lock(lp)
    if cur and cur.get("owner_id") != me and not _is_expired(cur, time.time()):
        age = max(0, int(time.time() - float(cur.get("heartbeat_at") or time.time())))
        return False, dict(cur, age_sec=age)
    return True, None


@_serialize_lock
def heartbeat_account(st, account: str, task: str | None = None, my_owner: str | None = None) -> bool:
    """刷新已持有施工牌的心跳时间。"""
    ld = _locks_dir(st, create=False)
    if ld is None:
        return False
    lp = _lock_file(ld, account)
    cur = _read_lock(lp)
    me = my_owner or owner_id()
    if not cur or cur.get("owner_id") != me:
        return False
    cur["heartbeat_at"] = time.time()
    if task:
        cur["task"] = str(task)[:40]
    try:
        _write_lock_atomic(lp, cur)
        return True
    except OSError:
        return False


@_serialize_lock
def release_account(st, account: str, my_owner: str | None = None) -> None:
    """撤掉本机在该账号上的施工牌（仅当确实归本机持有时才删）。"""
    ld = _locks_dir(st, create=False)
    if ld is None:
        return
    lp = _lock_file(ld, account)
    me = my_owner or owner_id()
    cur = _read_lock(lp)
    if cur and cur.get("owner_id") != me:
        return
    key = os.path.normcase(str(lp))
    with _STATE_LOCK:
        if _LOCK_DEPTH.get(key, 0) > 1:
            _LOCK_DEPTH[key] -= 1
            return
        _LOCK_DEPTH.pop(key, None)
    try:
        lp.unlink()
    except OSError:
        pass
    with _STATE_LOCK:
        _HELD_LOCKS.pop(key, None)


@_serialize_lock
def release_all_held() -> None:
    """软件退出时兜底清理本进程残留施工牌。"""
    with _STATE_LOCK:
        items = list(_HELD_LOCKS.values())
        _HELD_LOCKS.clear()
        _LOCK_DEPTH.clear()
    for lp, me in items:
        try:
            cur = _read_lock(lp)
            if cur is None or cur.get("owner_id") == me:
                lp.unlink()
        except OSError:
            pass


def peer_locks(st, my_owner: str | None = None) -> dict[str, dict[str, Any]]:
    """查询当前被【另一台电脑 / 另一个进程】占着施工牌的账号：{account: info}。"""
    ld = _locks_dir(st, create=False)
    if ld is None or not ld.is_dir():
        return {}
    me = my_owner or owner_id()
    now = time.time()
    out: dict[str, dict[str, Any]] = {}
    try:
        entries = list(ld.iterdir())
    except OSError:
        return {}
    for p in entries:
        if not p.name.endswith(".lock.json") or not p.is_file():
            continue
        info = _read_lock(p)
        if not info:
            continue
        if _is_expired(info, now):
            continue
        if info.get("owner_id") == me:
            continue
        acc = str(info.get("account") or "").strip()
        if not acc:
            continue
        age = max(0, int(now - float(info.get("heartbeat_at") or now)))
        out[acc] = dict(info, age_sec=age)
    return out


class AccountLockGroup:
    """批量持有一组账号施工牌 + 后台每 10 秒自动续命，退出或单个完成时立刻撤牌。"""

    def __init__(
        self,
        st,
        accounts: list[str],
        task: str = "发布中",
        ttl: float = DEFAULT_LOCK_TTL,
        heartbeat_sec: float = HEARTBEAT_SEC,
        my_owner: str | None = None,
        my_host: str | None = None,
    ):
        self.st = st
        self.requested = [str(a).strip() for a in accounts if str(a or "").strip()]
        self.task = task
        self.ttl = ttl
        self.heartbeat_sec = heartbeat_sec
        self.my_owner = my_owner or owner_id()
        self.my_host = my_host or machine_name(st)
        self.acquired: list[str] = []
        self.blocked: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thr: threading.Thread | None = None

    def verify(self, account: str, directory: Path | None):
        """定时发布要求实际持锁。未启用共享同步时沿用单机模式。"""
        if directory is None:
            return
        lock = _read_lock(_lock_file(directory / "locks", account))
        if not lock or lock.get("owner_id") != self.my_owner or _is_expired(lock, time.time()):
            raise OSError("未能确认共享盘账号锁")

    def acquire(self) -> tuple[list[str], dict[str, dict[str, Any]]]:
        seen: set[str] = set()
        for acc in self.requested:
            if acc in seen:
                continue
            seen.add(acc)
            ok, peer = acquire_account(
                self.st, acc, task=self.task, ttl=self.ttl,
                my_owner=self.my_owner, my_host=self.my_host,
            )
            if ok:
                with self._lock:
                    self.acquired.append(acc)
            else:
                self.blocked[acc] = peer or {"host": "另一台电脑", "task": "运行中", "age_sec": 0}
        if self.acquired and self._thr is None:
            self._stop_ev.clear()
            self._thr = threading.Thread(target=self._hb_loop, daemon=True, name="qe-lock-hb")
            self._thr.start()
        return list(self.acquired), dict(self.blocked)

    def _hb_loop(self) -> None:
        while not self._stop_ev.wait(self.heartbeat_sec):
            with self._lock:
                accs = list(self.acquired)
            for acc in accs:
                heartbeat_account(self.st, acc, task=self.task, my_owner=self.my_owner)

    def release_one(self, account: str) -> None:
        acc = str(account or "").strip()
        with self._lock:
            if acc not in self.acquired:
                return
            self.acquired.remove(acc)
        release_account(self.st, acc, my_owner=self.my_owner)

    def release_all(self) -> None:
        self._stop_ev.set()
        with self._lock:
            accs = list(self.acquired)
            self.acquired.clear()
        for acc in accs:
            release_account(self.st, acc, my_owner=self.my_owner)

    def __enter__(self) -> "AccountLockGroup":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release_all()


# ---------------- 3. 共享盘公共已发账本 + 自动汇总同步 ----------------

_AID_RE = re.compile(r"article_id=([\w-]+)")


def _extract_aid(note: str) -> str:
    m = _AID_RE.search(str(note or ""))
    return m.group(1) if m else ""


def _ledger_file_for(ld: Path, day_iso: str, mid: str | None = None) -> Path:
    d = str(day_iso or "")[:10] or bj_now().strftime("%Y-%m-%d")
    who = _safe_name(mid or machine_id())
    return ld / f"{d}__{who}.jsonl"


def _append_event(st, event: dict[str, Any], mid: str | None = None) -> bool:
    ld = _ledger_dir(st, create=True)
    if ld is None:
        return False
    day_iso = str(event.get("day") or str(event.get("published_at") or "")[:10] or bj_now().strftime("%Y-%m-%d"))[:10]
    ev = dict(event)
    ev["day"] = day_iso
    ev.setdefault("host", machine_name(st))
    ev.setdefault("machine_id", mid or machine_id())
    ev.setdefault("ts", round(time.time(), 3))
    fp = _ledger_file_for(ld, day_iso, mid=ev["machine_id"])
    line = json.dumps(ev, ensure_ascii=False) + "\n"
    try:
        with open(fp, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
        return True
    except OSError:
        return False


def emit_row_sent(st, row: dict[str, Any], mid: str | None = None) -> bool:
    """把一条已发记录写入共享盘公共账本（每台电脑写自己的 jsonl 文件，零并发冲突）。"""
    if not row:
        return False
    pub_at = str(row.get("published_at") or bj_str())
    note = str(row.get("note") or "")
    return _append_event(st, {
        "op": "sent",
        "day": pub_at[:10],
        "date": str(row.get("date") or ""),
        "account": str(row.get("account") or ""),
        "employee": str(row.get("employee") or ""),
        "title": str(row.get("title") or ""),
        "path": str(row.get("path") or ""),
        "pkey": str(row.get("pkey") or ""),
        "moved_pkey": str(row.get("moved_pkey") or ""),
        "cover_kind": str(row.get("cover_kind") or ""),
        "file_fp": str(row.get("file_fp") or ""),
        "batch": str(row.get("batch") or ""),
        "prepared_at": str(row.get("prepared_at") or ""),
        "published_at": pub_at,
        "note": note,
        "aid": _extract_aid(note),
    }, mid=mid)


def emit_row_moved(st, row: dict[str, Any], new_pkey: str, mid: str | None = None) -> bool:
    if not row or not new_pkey:
        return False
    pub_at = str(row.get("published_at") or bj_str())
    note = str(row.get("note") or "")
    return _append_event(st, {
        "op": "moved",
        "day": pub_at[:10],
        "account": str(row.get("account") or ""),
        "pkey": str(row.get("pkey") or ""),
        "moved_pkey": str(new_pkey),
        "title": str(row.get("title") or ""),
        "aid": _extract_aid(note),
    }, mid=mid)


def emit_row_unsent(st, row: dict[str, Any], status: str = "没发成", note: str = "", mid: str | None = None) -> bool:
    """某条记录被改回没发 / 作废时同步通知另一台电脑，保证两边汇总数字一致。"""
    if not row:
        return False
    pub_at = str(row.get("published_at") or bj_str())
    rn = str(row.get("note") or "")
    return _append_event(st, {
        "op": "unsent",
        "day": pub_at[:10],
        "account": str(row.get("account") or ""),
        "pkey": str(row.get("pkey") or ""),
        "moved_pkey": str(row.get("moved_pkey") or ""),
        "title": str(row.get("title") or ""),
        "aid": _extract_aid(rn),
        "new_status": str(status or "没发成"),
        "note": str(note or ""),
    }, mid=mid)


def backfill_recent_to_ledger(st, rec, days: int = 3, mid: str | None = None) -> int:
    """启动时把本机最近几天已发但还没进本机账本的记录补录一份（比如升级前今天已发的），
    让另一台电脑一启动就能看到完整汇总。同一天按 pkey/aid 去重，不重复写。"""
    ld = _ledger_dir(st, create=True)
    if ld is None or rec is None:
        return 0
    today = bj_now().date()
    my_mid = mid or machine_id()
    rec_key = str(getattr(rec, "path", "") or id(rec))
    sd_key = str(ld)
    written = 0
    for off in range(max(1, int(days))):
        d_iso = (today - timedelta(days=off)).isoformat()
        bf_key = (sd_key, rec_key, d_iso)
        try:
            if hasattr(rec, "sent_rows_on"):
                rows = rec.sent_rows_on(d_iso)
            else:
                rows = [
                    r for r in rec.rows()
                    if r.get("status") == "已发" and str(r.get("published_at") or "").startswith(d_iso)
                ]
        except Exception:
            continue
        if not rows:
            continue
        max_id = max(int(r.get("id") or 0) for r in rows)
        with _STATE_LOCK:
            if _BACKFILL_DONE.get(bf_key, -1) >= max_id:
                continue
        # 读本机当天账本已有条目的 key，避免重复追加
        fp = _ledger_file_for(ld, d_iso, mid=my_mid)
        have_aids: set[str] = set()
        have_pkeys: set[str] = set()
        if fp.is_file():
            try:
                for line in fp.read_text("utf-8", errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("op") == "sent":
                        if ev.get("aid"):
                            have_aids.add(str(ev["aid"]))
                        if ev.get("pkey"):
                            have_pkeys.add(str(ev["pkey"]))
            except OSError:
                pass
        for r in rows:
            note = str(r.get("note") or "")
            if "[同步自 " in note:
                continue  # 别的电脑同步过来的不再回写本机账本
            aid = _extract_aid(note)
            pk = str(r.get("pkey") or "")
            if (aid and aid in have_aids) or (pk and pk in have_pkeys):
                continue
            if emit_row_sent(st, r, mid=my_mid):
                written += 1
                if aid:
                    have_aids.add(aid)
                if pk:
                    have_pkeys.add(pk)
        with _STATE_LOCK:
            _BACKFILL_DONE[bf_key] = max_id
    return written


def sync_from_shared(
    st,
    rec,
    days: int = 35,
    my_mid: str | None = None,
    force_full: bool = False,
    *, strict: bool = False,
) -> dict[str, int]:
    """把共享盘公共账本里【其他电脑】的发布 / 撤回记录增量合并进本机 Records。
    利用字节偏移缓存，无变化时 <1ms 返回。返回 {'merged': int, 'unsent': int, 'moved': int}。"""
    out = {"merged": 0, "unsent": 0, "moved": 0}
    ld = _ledger_dir(st, create=False)
    if strict and ld is not None and hasattr(rec, "apply_shared_events"):
        ld.mkdir(parents=True, exist_ok=True)
    if ld is None or (not strict and not ld.is_dir()) or rec is None or not hasattr(rec, "apply_shared_events"):
        return out

    me = my_mid or machine_id()
    my_tag = f"__{_safe_name(me)}.jsonl"
    rec_key = str(getattr(rec, "path", "") or id(rec))
    sd_key = str(ld)
    cutoff = (bj_now().date() - timedelta(days=max(1, int(days)))).isoformat()

    try:
        files = sorted(ld.iterdir(), key=lambda p: p.name)
    except OSError:
        if strict:
            raise
        return out

    events: list[dict[str, Any]] = []
    pending_offsets: list[tuple[tuple[str, str, str], int]] = []
    for fp in files:
        name = fp.name
        if not name.endswith(".jsonl") or (not strict and not fp.is_file()):
            continue
        if name.endswith(my_tag):
            continue  # 跳过本机自己的账本
        if len(name) >= 10 and name[:10] < cutoff:
            continue
        okey = (sd_key, rec_key, name)
        try:
            fsize = fp.stat().st_size
        except OSError:
            if strict:
                raise
            continue
        with _STATE_LOCK:
            prev_off = 0 if force_full else _LEDGER_OFFSETS.get(okey, 0)
        if prev_off > fsize:
            prev_off = 0
        if prev_off == fsize:
            continue
        try:
            with open(fp, "rb") as f:
                f.seek(prev_off)
                chunk = f.read()
        except OSError:
            if strict:
                raise
            continue
        if strict and (len(chunk) < fsize - prev_off or not chunk.endswith(b"\n")):
            raise OSError("共享账本尚未写完")
        if not chunk:
            continue
        # 只消费完整换行结尾的行，防止刚好读到另一台电脑半行写入
        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            continue
        usable = chunk[: last_nl + 1]
        new_off = prev_off + len(usable)
        for raw_line in usable.decode("utf-8", "replace").splitlines():
            s = raw_line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                if strict:
                    raise
                continue
            if isinstance(ev, dict) and ev.get("machine_id") != me:
                events.append(ev)
        pending_offsets.append((okey, new_off))

    if events:
        try:
            res = rec.apply_shared_events(events)
            out["merged"] = int(res.get("merged") or 0)
            out["unsent"] = int(res.get("unsent") or 0)
            out["moved"] = int(res.get("moved") or 0)
        except Exception:
            if strict:
                raise
            return out

    if pending_offsets:
        with _STATE_LOCK:
            for okey, off in pending_offsets:
                _LEDGER_OFFSETS[okey] = off
    return out


def bind_records(st, rec) -> None:
    """把共享盘同步钩子挂到 Records 实例上，使每次发布/挪档/改回没发都自动写公共账本。"""
    if rec is None or not hasattr(rec, "set_shared_hook"):
        return

    def _hook(op: str, payload: dict[str, Any]):
        try:
            if op == "sent":
                emit_row_sent(st, payload)
            elif op == "moved":
                emit_row_moved(st, payload.get("row") or {}, str(payload.get("moved_pkey") or ""))
            elif op == "unsent":
                emit_row_unsent(st, payload.get("row") or {}, status=str(payload.get("status") or "没发成"), note=str(payload.get("note") or ""))
        except Exception:
            pass

    rec.set_shared_hook(_hook)


def status_info(st) -> dict[str, Any]:
    """给设置页和看板展示的简要状态。"""
    sd = sync_dir(st, create=False)
    locks = peer_locks(st) if sd is not None else {}
    return {
        "enabled": sd is not None,
        "sync_dir": str(sd) if sd is not None else "",
        "host": machine_name(st),
        "machine_id": machine_id(),
        "scope_mode": scope_mode(st),
        "scope_accounts": scope_accounts(st),
        "scope_summary": scope_summary(st),
        "peer_locks": locks,
    }
