"""主控算力节点管理器与远程派单中心（用户 2026-12-19）：

设计原则（安全、零密钥落盘、防重发、防超额）：
1. 大脑全在主控：扫描、检查、AI 改名/去引流、每日条数闸、SQLite 记账、永久密钥全部锁在主控；
2. 子端纯空壳苦力：子端通过局域网配对码（复用 lansync 18620 端口）连主控，只领原子任务：
   - vertical（显卡转竖屏，本地 SSD 中转写回共享盘 竖屏\\）
   - outro_cut（剪片尾）
   - publish_video（拿主控下发的临时 access_token 直传企鹅号、发前向主控领原子发车票、发布并挪归档）
3. 永久密钥 client_secret 绝不离开主控，只给子端当前任务有效的临时 access_token（内存用完即弃）；
4. 盘符自动适配：主控与子端统一传相对于共享盘公共根（如 X:\\2企鹅号视频）的相对路径，子端拼自己的盘符；
5. 心跳与故障自动接管：子端每 5 秒发心跳，>18 秒失联自动标离线：
   - 尚未调发布接口的任务自动回收到本机或其他空闲子端，绝不卡死全自动；
   - 已领发车票正在调发布接口的任务失联则抛 omapi.Unknown，记「结果不明」交由阶段⑤核对，保证 0 重复。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, Callable

from . import omapi
from .config import data_dir

HEARTBEAT_TIMEOUT = 18.0
MODE_FULL = "full"                      # 转码 + 发布全包
MODE_TRANSCODE_ONLY = "transcode_only"  # 仅帮转竖屏 / 剪片尾，上传发布留本机


class WorkerLostError(RuntimeError):
    """子端中途离线 / 暂停 / 失败（未进入发布提交阶段，可安全回退本机重试）。"""


def common_share_root(st: dict) -> str:
    """推导主控的共享盘公共根目录（如 X:\\2企鹅号视频）。"""
    cands: list[str] = []
    for p in list(st.get("api_roots") or []):
        if p:
            cands.append(os.path.normpath(str(p)))
    arc = str(st.get("api_archive") or "")
    if arc:
        head = arc.split("{", 1)[0].rstrip("\\/")
        if head:
            cands.append(os.path.normpath(head))
    mat = str(st.get("material_root") or "")
    if mat:
        cands.append(os.path.normpath(mat))
    if not cands:
        return ""
    try:
        # 只取同一盘符下的最长公共路径
        drv0 = os.path.splitdrive(cands[0])[0].lower()
        same_drv = [p for p in cands if os.path.splitdrive(p)[0].lower() == drv0]
        cp = os.path.commonpath(same_drv)
        # 如果公共路径正好就是盘根 (如 X:\)，优先取第一个 api_root 的上一级目录（如 X:\2企鹅号视频）
        if len(cp.rstrip("\\/")) <= 2 and same_drv:
            parent = os.path.dirname(same_drv[0])
            if parent and len(parent.rstrip("\\/")) > 2:
                return parent
        return cp
    except ValueError:
        return os.path.dirname(cands[0]) if cands else ""


def to_rel_path(abs_path: str, share_root: str) -> str:
    """把主控绝对路径转为共享盘相对路径；若不在共享盘下返回 ""。"""
    if not abs_path or not share_root:
        return ""
    try:
        ap = os.path.normpath(os.path.abspath(abs_path))
        sr = os.path.normpath(os.path.abspath(share_root))
        rel = os.path.relpath(ap, sr)
    except ValueError:
        return ""
    if rel in (".", "") or rel.startswith("..") or os.path.isabs(rel):
        return ""
    return rel


def from_rel_path(rel_path: str, share_root: str) -> str:
    """把共享盘相对路径安全拼回本机绝对路径（防 .. 越权）。"""
    if not rel_path or not share_root:
        return ""
    rp = str(rel_path).replace("/", os.sep).lstrip("\\/")
    if not rp or os.path.isabs(rp):
        return ""
    sr = os.path.normpath(os.path.abspath(share_root))
    full = os.path.normpath(os.path.join(sr, rp))
    try:
        if os.path.commonpath([sr, full]) != sr:
            return ""
    except ValueError:
        return ""
    return full


class _TaskSlot:
    def __init__(self, task_id: str, worker_id: str, kind: str, payload: dict,
                 *, before_publish=None, on_progress=None, token_fn=None):
        self.task_id = task_id
        self.worker_id = worker_id
        self.kind = kind
        self.payload = payload
        self.before_publish = before_publish
        self.on_progress = on_progress
        self.token_fn = token_fn
        self.created_at = time.time()
        self.claimed_at = 0.0
        self.pub_started = False          # True = 已通过 before_publish 正在调企鹅号发布接口
        self.stage = "等待认领"
        self.done = threading.Event()
        self.result: dict[str, Any] = {}


class WorkerHub:
    """主控算力节点注册表与同步派单中心。"""

    def __init__(self, on_change: Callable[[], None] | None = None):
        self._lock = threading.RLock()
        self._workers: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, _TaskSlot] = {}
        self._pending: dict[str, list[str]] = {}    # worker_id -> [task_id, ...]
        self._rr_idx = 0
        self.on_change = on_change

    def _emit_change(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    # ---------------- 节点管理与心跳 ----------------
    def heartbeat(self, info: dict, remote_ip: str = "") -> dict:
        wid = str(info.get("worker_id") or "").strip()
        if not wid:
            raise ValueError("missing worker_id")
        now = time.time()
        changed = False
        with self._lock:
            w = self._workers.get(wid)
            if w is None:
                w = {
                    "worker_id": wid,
                    "name": str(info.get("name") or info.get("hostname") or wid[:8]).strip(),
                    "hostname": str(info.get("hostname") or ""),
                    "ip": remote_ip or str(info.get("ip") or ""),
                    "gpu": str(info.get("gpu") or ""),
                    "share_root": str(info.get("share_root") or ""),
                    "share_ok": bool(info.get("share_ok", True)),
                    "version": str(info.get("version") or "1"),
                    "self_paused": bool(info.get("paused", False)),
                    "master_paused": False,
                    "cmd": "",
                    "max_vert": max(1, min(5, int(info.get("max_vert") or 3))),
                    "max_pub": max(0, min(6, int(info["max_pub"]))) if "max_pub" in info and info["max_pub"] is not None else 2,
                    "max_check": max(0, min(8, int(info.get("max_check") or 0))),
                    "last_seen": now,
                    "connected_at": now,
                    "consec_env_fail": 0,
                    "last_error": "",
                    "stats": {"vert_ok": 0, "check_ok": 0, "pub_ok": 0, "fail": 0},
                }
                self._workers[wid] = w
                changed = True
            else:
                new_paused = bool(info.get("paused", False))
                new_name = str(info.get("name") or w["name"]).strip()
                new_share_ok = bool(info.get("share_ok", w.get("share_ok", True)))
                if new_paused != w["self_paused"] or new_name != w["name"] or new_share_ok != w.get("share_ok", True):
                    changed = True
                w["name"] = new_name
                if info.get("hostname"):
                    w["hostname"] = str(info["hostname"])
                if remote_ip:
                    w["ip"] = remote_ip
                if info.get("gpu"):
                    w["gpu"] = str(info["gpu"])
                if info.get("share_root"):
                    w["share_root"] = str(info["share_root"])
                if new_share_ok and not w.get("share_ok", True):
                    w["consec_env_fail"] = 0
                    w["last_error"] = ""
                w["share_ok"] = new_share_ok
                w["max_vert"] = max(1, min(5, int(info.get("max_vert") or w["max_vert"])))
                if "max_pub" in info and info["max_pub"] is not None:
                    w["max_pub"] = max(0, min(6, int(info["max_pub"])))
                if "max_check" in info:
                    w["max_check"] = max(0, min(8, int(info.get("max_check") or 0)))
                w["self_paused"] = new_paused
                w["last_seen"] = now
            cmd = w["cmd"]
            if cmd in ("pause", "resume"):
                w["cmd"] = ""
            pending_n = len(self._pending.get(wid) or [])
        if changed:
            self._emit_change()
        return {"ok": True, "cmd": cmd, "pending": pending_n, "server_time": now}

    def set_master_pause(self, worker_id: str, paused: bool) -> bool:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return False
            w["master_paused"] = bool(paused)
            w["cmd"] = "pause" if paused else "resume"
            if not paused:
                w["consec_env_fail"] = 0
                w["last_error"] = ""
        self._emit_change()
        return True

    def request_shutdown(self, worker_id: str) -> bool:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return False
            w["master_paused"] = True
            w["cmd"] = "shutdown"
            # 把排队但还没被认领的任务立即释放，让主控立刻改派本机
            self._fail_worker_tasks_locked(worker_id, "主控已远程关闭该子端", only_unclaimed=True)
        self._emit_change()
        return True

    def remove_offline(self, worker_id: str) -> bool:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return False
            if self._is_online_locked(w):
                return False
            self._workers.pop(worker_id, None)
            self._pending.pop(worker_id, None)
        self._emit_change()
        return True

    def _is_online_locked(self, w: dict, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (now - float(w.get("last_seen") or 0)) <= HEARTBEAT_TIMEOUT and w.get("cmd") != "shutdown"

    def _active_counts_locked(self, worker_id: str) -> tuple[int, int, int, list[dict]]:
        vc = pc = cc = 0
        busy: list[dict] = []
        for t in self._tasks.values():
            if t.worker_id == worker_id and not t.done.is_set():
                if t.kind in ("vertical", "outro_cut"):
                    vc += 1
                elif t.kind in ("audio_check", "extract_frames"):
                    cc += 1
                else:
                    pc += 1
                busy.append({
                    "task_id": t.task_id, "kind": t.kind,
                    "account": t.payload.get("account", ""),
                    "title": t.payload.get("title", ""),
                    "stage": t.stage,
                })
        return vc, pc, cc, busy

    def reap_dead_workers(self) -> int:
        """检查超时失联子端，自动回收其未完成的任务。"""
        now = time.time()
        dead: list[str] = []
        with self._lock:
            for wid, w in self._workers.items():
                if not self._is_online_locked(w, now):
                    if any(t.worker_id == wid and not t.done.is_set() for t in self._tasks.values()):
                        dead.append(wid)
            for wid in dead:
                self._fail_worker_tasks_locked(wid, "子端心跳超时离线，主控已自动回收任务", only_unclaimed=False)
        if dead:
            self._emit_change()
        return len(dead)

    def _fail_worker_tasks_locked(self, worker_id: str, reason: str, *, only_unclaimed: bool = False):
        q = self._pending.get(worker_id) or []
        kept_q = []
        for tid in q:
            slot = self._tasks.get(tid)
            if slot and not slot.done.is_set():
                slot.result = {"ok": False, "lost": True, "unknown": False, "error": reason}
                slot.done.set()
            else:
                kept_q.append(tid)
        self._pending[worker_id] = kept_q
        if not only_unclaimed:
            for slot in self._tasks.values():
                if slot.worker_id == worker_id and not slot.done.is_set():
                    slot.result = {
                        "ok": False, "lost": True,
                        "unknown": bool(slot.pub_started),
                        "error": reason,
                    }
                    slot.done.set()

    def list_workers(self) -> list[dict[str, Any]]:
        self.reap_dead_workers()
        now = time.time()
        out = []
        with self._lock:
            for wid, w in self._workers.items():
                online = self._is_online_locked(w, now)
                vc, pc, cc, busy = self._active_counts_locked(wid)
                paused = bool(w["self_paused"] or w["master_paused"])
                share_ok = bool(w.get("share_ok", True))
                if not online:
                    state = "离线"
                elif w.get("cmd") == "shutdown":
                    state = "关闭中"
                elif not share_ok:
                    state = "共享盘未连通"
                elif paused:
                    state = "暂停"
                elif busy:
                    state = f"干活中({len(busy)})"
                else:
                    state = "空闲"
                out.append({
                    "worker_id": wid,
                    "name": w["name"],
                    "hostname": w["hostname"],
                    "ip": w["ip"],
                    "gpu": w["gpu"],
                    "share_root": w["share_root"],
                    "share_ok": share_ok,
                    "last_error": str(w.get("last_error") or ""),
                    "online": online,
                    "paused": paused,
                    "self_paused": w["self_paused"],
                    "master_paused": w["master_paused"],
                    "state": state,
                    "vert_busy": vc, "max_vert": w["max_vert"],
                    "pub_busy": pc, "max_pub": w["max_pub"],
                    "check_busy": cc, "max_check": int(w.get("max_check") or 0),
                    "busy_tasks": busy,
                    "stats": dict(w["stats"]),
                    "last_seen_ago": round(max(0.0, now - float(w["last_seen"])), 1),
                })
        out.sort(key=lambda x: (0 if x["online"] else 1, x["name"]))
        return out

    def find_worker_by_name(self, name_or_id: str) -> str:
        kw = str(name_or_id or "").strip().casefold()
        if not kw:
            return ""
        with self._lock:
            for wid, w in self._workers.items():
                if wid.casefold() == kw or w["name"].casefold() == kw or w["hostname"].casefold() == kw:
                    return wid
            for wid, w in self._workers.items():
                if kw in w["name"].casefold() or kw in w["hostname"].casefold():
                    return wid
        return ""

    # ---------------- 子端拉取 / 回调接口 ----------------
    def poll_task(self, worker_id: str) -> dict | None:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return None
            w["last_seen"] = time.time()
            if w["self_paused"] or w["master_paused"] or w.get("cmd") == "shutdown":
                return None
            q = self._pending.get(worker_id)
            while q:
                tid = q.pop(0)
                slot = self._tasks.get(tid)
                if slot is None or slot.done.is_set():
                    continue
                slot.claimed_at = time.time()
                slot.stage = "已认领"
                payload = dict(slot.payload)
                payload["task_id"] = tid
                payload["kind"] = slot.kind
                return payload
        return None

    def report_progress(self, worker_id: str, task_id: str, stage: str) -> dict:
        cb = None
        with self._lock:
            w = self._workers.get(worker_id)
            if w:
                w["last_seen"] = time.time()
            slot = self._tasks.get(task_id)
            if slot and slot.worker_id == worker_id and not slot.done.is_set():
                slot.stage = str(stage or "")[:80]
                cb = slot.on_progress
        if cb:
            try:
                cb(stage)
            except Exception:
                pass
        return {"ok": True}

    def handle_before_publish(self, worker_id: str, task_id: str, vid: str) -> dict:
        """子端传完视频拿到 vid 后、真正调企鹅号发布接口前，向主控领原子发车票 + 刷新临时 token。"""
        with self._lock:
            w = self._workers.get(worker_id)
            if w:
                w["last_seen"] = time.time()
            slot = self._tasks.get(task_id)
            if not slot or slot.worker_id != worker_id or slot.done.is_set():
                return {"ok": False, "stop": True, "reason": "任务已取消或超时"}
            bp = slot.before_publish
            tfn = slot.token_fn
        try:
            if bp:
                bp(str(vid or ""))
            fresh_tok = tfn() if tfn else ""
        except Exception as e:
            return {"ok": False, "stop": True, "reason": str(e)}
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot:
                slot.pub_started = True
                slot.stage = "发布提交中"
        return {"ok": True, "access_token": fresh_tok}

    def refresh_token(self, worker_id: str, task_id: str) -> dict:
        """子端只凭当前认领的任务 ID 刷新该账号的临时 access_token，永不接触 client_secret。"""
        with self._lock:
            w = self._workers.get(worker_id)
            if w:
                w["last_seen"] = time.time()
            slot = self._tasks.get(task_id)
            if not slot or slot.worker_id != worker_id or slot.done.is_set():
                return {"ok": False, "err": "无效任务或已结束"}
            tfn = slot.token_fn
        if not tfn:
            return {"ok": False, "err": "该任务不支持 token"}
        try:
            return {"ok": True, "access_token": tfn()}
        except Exception as e:
            return {"ok": False, "err": str(e)}

    def complete_task(self, worker_id: str, task_id: str, res: dict) -> dict:
        changed = False
        with self._lock:
            w = self._workers.get(worker_id)
            if w:
                w["last_seen"] = time.time()
            slot = self._tasks.get(task_id)
            if slot and slot.worker_id == worker_id and not slot.done.is_set():
                ok = bool(res.get("ok"))
                if w:
                    if ok:
                        w["consec_env_fail"] = 0
                        w["last_error"] = ""
                        if slot.kind in ("vertical", "outro_cut"):
                            w["stats"]["vert_ok"] += 1
                        elif slot.kind in ("audio_check", "extract_frames"):
                            w["stats"]["check_ok"] = int(w["stats"].get("check_ok") or 0) + 1
                        else:
                            w["stats"]["pub_ok"] += 1
                    else:
                        w["stats"]["fail"] += 1
                        err_s = str(res.get("error") or "")
                        if any(k in err_s for k in ("共享盘找不到", "未找到 ffmpeg", "未找到视频")):
                            w["consec_env_fail"] = int(w.get("consec_env_fail") or 0) + 1
                            w["last_error"] = err_s[:120]
                            # 连续 3 次找不到共享盘原片/ffmpeg → 自动熔断暂停，防止白派 80 次把主控拖卡
                            if w["consec_env_fail"] >= 3 and not w["master_paused"]:
                                w["master_paused"] = True
                                w["last_error"] = f"连续找不到共享盘文件已自动暂停（请检查该电脑的共享盘映射或 worker.json）：{err_s[:80]}"
                slot.result = dict(res)
                slot.done.set()
                changed = True
        if changed:
            self._emit_change()
        return {"ok": True}

    # ---------------- 主控智能挑节点 + 同步派单执行 ----------------
    def pick_worker(self, account: str, kind: str, st: dict) -> str | None:
        """按账号指定策略 + 当前空闲负载挑一个可用子端；没有合适的返回 None（留本机跑）。
        kind: 'vertical' | 'outro_cut' | 'publish_video'。"""
        self.reap_dead_workers()
        mode = str(st.get("worker_mode") or MODE_FULL)
        if kind == "publish_video" and mode == MODE_TRANSCODE_ONLY:
            return None
        assign = st.get("worker_assign") or {}
        pref = str(assign.get(account) or "auto").strip()
        if pref == "local":
            return None

        now = time.time()
        with self._lock:
            cands: list[tuple[float, str]] = []
            for wid, w in self._workers.items():
                if not self._is_online_locked(w, now):
                    continue
                if w["self_paused"] or w["master_paused"]:
                    continue
                if not w.get("share_ok", True):
                    continue
                if pref not in ("", "auto"):
                    if wid != pref and w["name"] != pref and w["hostname"] != pref:
                        continue
                vc, pc, cc, _ = self._active_counts_locked(wid)
                if kind in ("vertical", "outro_cut"):
                    if vc >= w["max_vert"]:
                        continue
                    load = vc / max(1, w["max_vert"])
                elif kind in ("audio_check", "extract_frames"):
                    mc = int(w.get("max_check") or 0)
                    if mc <= 0 or cc >= mc:
                        continue
                    load = cc / mc
                else:
                    mp = int(w.get("max_pub") or 0)
                    if mp <= 0 or pc >= mp:
                        continue
                    load = pc / mp
                cands.append((load, wid))
            if not cands:
                return None
            cands.sort(key=lambda x: x[0])
            # 负载相同时轮询均摊
            min_load = cands[0][0]
            tied = [wid for ld, wid in cands if ld == min_load]
            self._rr_idx = (self._rr_idx + 1) % len(tied)
            return tied[self._rr_idx]

    def remote_vert_capacity(self) -> int:
        return sum(
            int(w.get("max_vert") or 1)
            for w in self.list_workers()
            if w.get("online") and not w.get("paused") and w.get("share_ok", True)
        )

    def remote_check_capacity(self) -> int:
        return sum(
            int(w.get("max_check") or 0)
            for w in self.list_workers()
            if w.get("online") and not w.get("paused") and w.get("share_ok", True)
        )

    def worker_name(self, worker_id: str) -> str:
        with self._lock:
            w = self._workers.get(worker_id)
            return w["name"] if w else worker_id[:8]

    def _submit_and_wait(
        self,
        worker_id: str,
        kind: str,
        payload: dict,
        *,
        timeout: float = 600.0,
        stopped: Callable[[], bool] | None = None,
        before_publish=None,
        on_progress=None,
        token_fn=None,
    ) -> dict:
        tid = uuid.uuid4().hex[:16]
        slot = _TaskSlot(
            tid, worker_id, kind, payload,
            before_publish=before_publish, on_progress=on_progress, token_fn=token_fn,
        )
        with self._lock:
            w = self._workers.get(worker_id)
            if not w or not self._is_online_locked(w) or w["self_paused"] or w["master_paused"]:
                raise WorkerLostError("子端当前不可用")
            self._tasks[tid] = slot
            self._pending.setdefault(worker_id, []).append(tid)
        self._emit_change()

        end = time.time() + timeout
        try:
            while not slot.done.wait(timeout=1.0):
                self.reap_dead_workers()
                if stopped and stopped():
                    with self._lock:
                        if not slot.done.is_set():
                            slot.done.set()
                    raise omapi.Stopped("停下了")
                if time.time() >= end:
                    with self._lock:
                        if not slot.done.is_set():
                            slot.done.set()
                    if slot.pub_started:
                        raise omapi.Unknown("子端发布超时未回话，可能已发，请核对后台")
                    raise WorkerLostError("子端执行超时")
            res = dict(slot.result)
        finally:
            with self._lock:
                self._tasks.pop(tid, None)
                q = self._pending.get(worker_id)
                if q and tid in q:
                    q.remove(tid)
            self._emit_change()

        if res.get("unknown"):
            raise omapi.Unknown(str(res.get("error") or "子端发布结果不明"))
        if res.get("lost"):
            raise WorkerLostError(str(res.get("error") or "子端已离线"))
        return res

    def run_vertical(
        self,
        st: dict,
        video_path: str,
        *,
        account: str,
        title: str,
        cq: int,
        keep_orig: bool,
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 600.0,
    ) -> tuple[str, str]:
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下，改由本机转码")
        res = self._submit_and_wait(
            worker_id, "vertical",
            {"rel_path": rel, "account": account, "title": title, "cq": int(cq), "keep_orig": bool(keep_orig)},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok"):
            raise WorkerLostError(str(res.get("error") or "子端转竖屏失败"))
        out_rel = str(res.get("out_rel") or "")
        orig_rel = str(res.get("orig_rel") or "")
        out_abs = from_rel_path(out_rel, sr) if out_rel else ""
        orig_abs = from_rel_path(orig_rel, sr) if orig_rel else ""
        if not out_abs:
            raise WorkerLostError("子端转竖屏后共享盘找不到成品文件")
        # SMB 局域网缓存偶发延迟 50~150ms，短重试几次避免误回退
        for _ in range(5):
            if os.path.isfile(out_abs):
                break
            time.sleep(0.15)
        if not os.path.isfile(out_abs):
            raise WorkerLostError("子端转竖屏后共享盘找不到成品文件")
        return out_abs, orig_abs

    def run_audio_check(
        self,
        st: dict,
        video_path: str,
        *,
        dur: float = 0.0,
        has_audio: bool | None = None,
        account: str = "",
        title: str = "",
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 90.0,
    ) -> dict:
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下")
        res = self._submit_and_wait(
            worker_id, "audio_check",
            {"rel_path": rel, "dur": float(dur or 0.0), "has_audio": has_audio, "account": account, "title": title},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok") or not isinstance(res.get("res"), dict):
            raise WorkerLostError(str(res.get("error") or "子端声音检查失败"))
        return dict(res["res"])

    def run_extract_frames(
        self,
        st: dict,
        video_path: str,
        *,
        mode: str = "outro",
        dur: float = 0.0,
        account: str = "",
        title: str = "",
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 90.0,
    ) -> tuple[float, list]:
        """让子端用 ffmpeg 抽帧返回压缩 JPEG，主机解码成 PIL.Image 列表（子端永不碰 AI Key）。"""
        import base64
        import io
        from PIL import Image
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下")
        res = self._submit_and_wait(
            worker_id, "extract_frames",
            {"rel_path": rel, "mode": mode, "dur": float(dur or 0.0), "account": account, "title": title},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok") or not res.get("frames"):
            raise WorkerLostError(str(res.get("error") or "子端抽帧失败"))
        ims = []
        for item in res["frames"]:
            b64 = item.get("b64") or ""
            if b64:
                ims.append(Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB"))
        if not ims:
            raise WorkerLostError("子端抽帧为空")
        return float(res.get("dur") or dur or 0.0), ims

    def run_outro_cut(
        self,
        st: dict,
        video_path: str,
        *,
        account: str,
        title: str,
        start_sec: float,
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 300.0,
    ) -> tuple[str, str]:
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下，改由本机剪片尾")
        res = self._submit_and_wait(
            worker_id, "outro_cut",
            {"rel_path": rel, "account": account, "title": title, "start_sec": float(start_sec)},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok"):
            raise WorkerLostError(str(res.get("error") or "子端剪片尾失败"))
        out_rel = str(res.get("out_rel") or rel)
        bak_rel = str(res.get("bak_rel") or "")
        return from_rel_path(out_rel, sr), (from_rel_path(bak_rel, sr) if bak_rel else "")

    def run_publish(
        self,
        st: dict,
        video_path: str,
        *,
        account: str,
        title: str,
        cat: int,
        token_fn: Callable[[], str],
        aigc: str = "2",
        self_declare: int | None = 0,
        cover_pic: str = "",
        archive_dir: str = "",
        worker_id: str,
        before_publish: Callable[[str], None] | None = None,
        on_progress: Callable[[str], None] | None = None,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 900.0,
    ) -> dict:
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        arc_rel = to_rel_path(archive_dir, sr) if archive_dir else ""
        if not rel:
            raise WorkerLostError("视频不在共享盘下，改由本机发布")
        # 提前换一次临时 token（若密钥失效直接在本机报 fatal，绝不白派给子端）
        init_tok = token_fn()
        res = self._submit_and_wait(
            worker_id, "publish_video",
            {
                "rel_path": rel, "archive_rel": arc_rel,
                "account": account, "title": title, "cat": int(cat),
                "access_token": init_tok, "aigc": aigc,
                "self_declare": self_declare, "cover_pic": cover_pic,
            },
            timeout=timeout, stopped=stopped,
            before_publish=before_publish, on_progress=on_progress, token_fn=token_fn,
        )
        if not res.get("ok"):
            code = str(res.get("code") or "")
            fatal = bool(res.get("fatal"))
            err = str(res.get("error") or "子端发布失败")
            if code or fatal:
                raise omapi.ApiError(err, code=code, fatal=fatal)
            raise WorkerLostError(err)
        moved_rel = str(res.get("moved_rel") or "")
        return {
            "vid": str(res.get("vid") or ""),
            "article_id": str(res.get("article_id") or ""),
            "transaction_id": str(res.get("transaction_id") or ""),
            "status": str(res.get("status") or "成功"),
            "cover": str(res.get("cover") or ""),
            "moved_path": from_rel_path(moved_rel, sr) if moved_rel else "",
            "worker_name": self.worker_name(worker_id),
        }


# ---------------- 全局挂钩（按 data_dir 隔离，不串单元测试） ----------------
_HUB_LOCK = threading.RLock()
_HUB: WorkerHub | None = None
_HUB_DATA = ""


def active_hub(create: bool = False, on_change: Callable[[], None] | None = None) -> WorkerHub | None:
    global _HUB, _HUB_DATA
    cur = str(data_dir())
    with _HUB_LOCK:
        if _HUB is not None and _HUB_DATA == cur:
            if on_change is not None:
                _HUB.on_change = on_change
            return _HUB
        if not create:
            return None
        _HUB = WorkerHub(on_change=on_change)
        _HUB_DATA = cur
        return _HUB


def reset_hub() -> None:
    global _HUB, _HUB_DATA
    with _HUB_LOCK:
        _HUB = None
        _HUB_DATA = ""
