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

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from . import omapi
from .config import app_dir, data_dir

HEARTBEAT_TIMEOUT = 18.0
MODE_FULL = "full"                      # 转码 + 发布全包
MODE_TRANSCODE_ONLY = "transcode_only"  # 仅帮转竖屏 / 剪片尾，上传发布留本机

_BIN_LOCK = threading.Lock()
_BIN_CACHE: dict[str, Any] = {"key": None, "info": {}}
_BIN_OVERRIDE: str = ""


def set_binary_override(path: str = "") -> None:
    """测试专用：临时指定主机分发的子端 exe 路径。"""
    global _BIN_OVERRIDE
    with _BIN_LOCK:
        _BIN_OVERRIDE = str(path or "").strip()
        _BIN_CACHE["key"] = None
        _BIN_CACHE["info"] = {}


def find_worker_exe() -> str:
    """找 Nuitka 编译好的纯后台子端 exe（pronporm.exe，兼容旧名 minecraft.exe / 算力子端.exe）。"""
    if _BIN_OVERRIDE and os.path.isfile(_BIN_OVERRIDE):
        return _BIN_OVERRIDE
    ad = app_dir()
    cands = [
        ad / "dist_worker" / "pronporm.exe",
        ad / "dist_worker" / "pronporm" / "pronporm.exe",
        ad / "_internal" / "算力子端" / "pronporm.exe",
        ad / "算力子端" / "pronporm.exe",
        ad / "dist_worker" / "minecraft.exe",
        ad / "dist_worker" / "minecraft" / "minecraft.exe",
        ad / "_internal" / "算力子端" / "minecraft.exe",
        ad / "算力子端" / "minecraft.exe",
        ad / "dist_worker" / "算力子端.exe",
        ad / "dist_worker" / "worker_node.dist" / "算力子端.exe",
        ad / "dist_worker" / "worker_node.dist" / "worker_node.exe",
        ad / "算力子端" / "算力子端.exe",
        ad / "_internal" / "算力子端" / "算力子端.exe",
    ]
    for p in cands:
        if p.is_file():
            return str(p)
    return ""


def worker_binary_info() -> dict[str, Any]:
    """返回主机最新子端 exe 的路径、体积与 SHA-256（按 mtime+size 缓存，UI 刷新零开销）。"""
    p = find_worker_exe()
    if not p or not os.path.isfile(p):
        return {"path": "", "sha256": "", "size": 0, "mtime": 0.0}
    try:
        st = os.stat(p)
    except OSError:
        return {"path": "", "sha256": "", "size": 0, "mtime": 0.0}
    key = (p, int(st.st_size), float(st.st_mtime))
    with _BIN_LOCK:
        if _BIN_CACHE["key"] == key and _BIN_CACHE["info"]:
            return dict(_BIN_CACHE["info"])
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return {"path": "", "sha256": "", "size": 0, "mtime": 0.0}
    info = {"path": p, "sha256": h.hexdigest().lower(), "size": int(st.st_size), "mtime": float(st.st_mtime)}
    with _BIN_LOCK:
        _BIN_CACHE["key"] = key
        _BIN_CACHE["info"] = info
    return dict(info)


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


def _wait_smb_file(path: str, tries: int = 32, interval: float = 0.25, timeout: float | None = None) -> bool:
    """等待子端写入 NAS 共享盘的新文件对主机可见：
    Windows SMB 默认有 5 秒目录/不存在缓存，且新建「竖屏」子目录时需要同时刷新上一级目录缓存；
    默认最多等 8 秒（文件已可见时 0ms 立即返回），避免白白误回退本机重转。"""
    if not path:
        return False
    if timeout is not None and interval > 0:
        tries = max(1, int(round(float(timeout) / interval)))
    parent = os.path.dirname(path)
    grandparent = os.path.dirname(parent) if parent else ""
    for _ in range(max(1, tries)):
        if os.path.isfile(path):
            return True
        if grandparent and grandparent != parent:
            try:
                os.listdir(grandparent)
            except OSError:
                pass
        if parent:
            try:
                os.listdir(parent)
            except OSError:
                pass
        if os.path.isfile(path):
            return True
        time.sleep(interval)
    return os.path.isfile(path)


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
    """主控算力节点注册表与同步派单中心（支持持久化记忆节点与自定义备注名）。"""

    def __init__(self, on_change: Callable[[], None] | None = None, store_path: str | Path | None = None):
        self._lock = threading.RLock()
        self._workers: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, _TaskSlot] = {}
        self._pending: dict[str, list[str]] = {}    # worker_id -> [task_id, ...]
        self._rr_idx = 0
        self.on_change = on_change
        self._store_path = Path(store_path) if store_path else (data_dir() / "known_workers.json")
        self._load_known()

    def _load_known(self):
        if not self._store_path.is_file():
            return
        try:
            raw = json.loads(self._store_path.read_text("utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        for wid, item in raw.items():
            if not wid or not isinstance(item, dict):
                continue
            alias = str(item.get("alias") or "").strip()
            raw_name = str(item.get("raw_name") or item.get("name") or "").strip()
            hostname = str(item.get("hostname") or "").strip()
            disp = alias or raw_name or hostname or wid[:8]
            self._workers[wid] = {
                "worker_id": wid,
                "alias": alias,
                "raw_name": raw_name or disp,
                "name": disp,
                "hostname": hostname,
                "ip": str(item.get("ip") or ""),
                "pid": 0,
                "gpu": str(item.get("gpu") or ""),
                "share_root": str(item.get("share_root") or ""),
                "share_ok": True,
                "version": str(item.get("version") or ""),
                "exe_sha256": str(item.get("exe_sha256") or ""),
                "can_update": bool(item.get("can_update", False)),
                "updating": False,
                "update_state": "",
                "update_ts": 0.0,
                "self_paused": False,
                "master_paused": False,
                "cmd": "",
                "cmd_meta": None,
                "max_vert": max(1, min(5, int(item.get("max_vert") or 3))),
                "max_pub": max(0, min(6, int(item["max_pub"]))) if "max_pub" in item and item["max_pub"] is not None else 0,
                "max_check": max(0, min(8, int(item.get("max_check") or 0))),
                "last_seen": float(item.get("last_seen") or 0.0),
                "connected_at": float(item.get("last_seen") or 0.0),
                "consec_env_fail": 0,
                "last_error": "",
                "stats": {"vert_ok": 0, "check_ok": 0, "pub_ok": 0, "fail": 0},
            }

    def _save_known_locked(self):
        data = {}
        for wid, w in self._workers.items():
            data[wid] = {
                "worker_id": wid,
                "alias": str(w.get("alias") or ""),
                "raw_name": str(w.get("raw_name") or w.get("name") or ""),
                "name": str(w.get("name") or ""),
                "hostname": str(w.get("hostname") or ""),
                "ip": str(w.get("ip") or ""),
                "gpu": str(w.get("gpu") or ""),
                "share_root": str(w.get("share_root") or ""),
                "version": str(w.get("version") or ""),
                "exe_sha256": str(w.get("exe_sha256") or ""),
                "can_update": bool(w.get("can_update", False)),
                "max_vert": int(w.get("max_vert") or 3),
                "max_pub": int(w.get("max_pub") or 0),
                "max_check": int(w.get("max_check") or 0),
                "last_seen": float(w.get("last_seen") or 0.0),
            }
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._store_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._store_path)
        except OSError:
            pass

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
        need_save = False
        host_sha = str(worker_binary_info().get("sha256") or "")
        with self._lock:
            w = self._workers.get(wid)
            if w is None:
                raw_name = str(info.get("name") or info.get("hostname") or wid[:8]).strip()
                w = {
                    "worker_id": wid,
                    "alias": "",
                    "raw_name": raw_name,
                    "name": raw_name,
                    "hostname": str(info.get("hostname") or ""),
                    "ip": remote_ip or str(info.get("ip") or ""),
                    "pid": int(info.get("pid") or 0),
                    "gpu": str(info.get("gpu") or ""),
                    "share_root": str(info.get("share_root") or ""),
                    "share_ok": bool(info.get("share_ok", True)),
                    "version": str(info.get("version") or "1"),
                    "exe_sha256": str(info.get("exe_sha256") or "").strip().lower(),
                    "can_update": bool(info.get("can_update", False)),
                    "updating": False,
                    "update_state": "",
                    "update_ts": 0.0,
                    "self_paused": bool(info.get("paused", False)),
                    "master_paused": False,
                    "cmd": "",
                    "cmd_meta": None,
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
                need_save = True
            else:
                was_online = self._is_online_locked(w, now)
                new_paused = bool(info.get("paused", False))
                in_raw_name = str(info.get("name") or w.get("raw_name") or w["name"]).strip()
                alias = str(w.get("alias") or "").strip()
                new_name = alias or in_raw_name
                new_share_ok = bool(info.get("share_ok", w.get("share_ok", True)))
                new_sha = str(info.get("exe_sha256") or "").strip().lower()
                old_sha = str(w.get("exe_sha256") or "").strip().lower()
                new_pid = int(info.get("pid") or 0)
                old_pid = int(w.get("pid") or 0)
                if (
                    not was_online
                    or new_paused != w["self_paused"]
                    or new_name != w["name"]
                    or new_share_ok != w.get("share_ok", True)
                    or new_sha != old_sha
                ):
                    changed = True
                if not was_online or in_raw_name != w.get("raw_name", "") or new_sha != old_sha:
                    need_save = True
                w["raw_name"] = in_raw_name
                w["name"] = new_name
                if info.get("hostname") and str(info["hostname"]) != w.get("hostname", ""):
                    w["hostname"] = str(info["hostname"])
                    need_save = True
                if remote_ip and remote_ip != w.get("ip", ""):
                    w["ip"] = remote_ip
                    need_save = True
                if info.get("gpu") and str(info["gpu"]) != w.get("gpu", ""):
                    w["gpu"] = str(info["gpu"])
                    need_save = True
                if info.get("share_root") and str(info["share_root"]) != w.get("share_root", ""):
                    w["share_root"] = str(info["share_root"])
                    need_save = True
                if new_share_ok and not w.get("share_ok", True):
                    w["consec_env_fail"] = 0
                    w["last_error"] = ""
                w["share_ok"] = new_share_ok
                if "exe_sha256" in info:
                    w["exe_sha256"] = new_sha
                if "can_update" in info:
                    w["can_update"] = bool(info.get("can_update", False))
                if new_pid:
                    w["pid"] = new_pid
                if info.get("version"):
                    w["version"] = str(info["version"])
                timed_out_prev = (now - float(w.get("last_seen") or 0.0)) > HEARTBEAT_TIMEOUT
                if w.get("cmd") == "shutdown" and (timed_out_prev or (new_pid and old_pid and new_pid != old_pid)):
                    # 彻底退出后重启/再次手动打开上线，清除旧的 shutdown 标记
                    w["cmd"] = ""
                    w["master_paused"] = False
                # 若正在静默更新且指令已发出，新进程重新连入（或指纹变为最新版）时自动收口
                if w.get("updating") and w.get("cmd") != "update":
                    restarted = bool(new_pid and old_pid and new_pid != old_pid)
                    sha_upgraded = bool(host_sha and new_sha and new_sha == host_sha and old_sha != new_sha)
                    timed_out = (now - float(w.get("update_ts") or 0.0)) > 180.0
                    if restarted or sha_upgraded or timed_out:
                        w["updating"] = False
                        w["update_state"] = ""
                        w["cmd_meta"] = None
                        if restarted or sha_upgraded:
                            w["last_error"] = ""
                        changed = True
                        need_save = True
                w["max_vert"] = max(1, min(5, int(info.get("max_vert") or w["max_vert"])))
                if "max_pub" in info and info["max_pub"] is not None:
                    w["max_pub"] = max(0, min(6, int(info["max_pub"])))
                if "max_check" in info:
                    w["max_check"] = max(0, min(8, int(info.get("max_check") or 0)))
                w["self_paused"] = new_paused
                w["last_seen"] = now
            if need_save:
                self._save_known_locked()
            cmd = w["cmd"]
            cmd_meta = w.get("cmd_meta") if cmd == "update" else None
            if cmd in ("pause", "resume", "update"):
                w["cmd"] = ""
            pending_n = len(self._pending.get(wid) or [])
        if changed:
            self._emit_change()
        resp: dict[str, Any] = {"ok": True, "cmd": cmd, "pending": pending_n, "server_time": now}
        if cmd == "update" and isinstance(cmd_meta, dict):
            resp["update"] = dict(cmd_meta)
        return resp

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

    def request_update(self, worker_id: str) -> tuple[bool, str]:
        """向指定在线子端下发静默热更新指令（方案 A：手动点击触发，子端零弹窗）。"""
        bi = worker_binary_info()
        if not bi.get("path") or not bi.get("sha256"):
            return False, "主机未找到编译好的新版 pronporm.exe"
        with self._lock:
            w = self._workers.get(worker_id)
            if not w or not self._is_online_locked(w):
                return False, "该子端当前不在线"
            if not w.get("can_update"):
                return False, "该子端为旧版，尚不支持远程静默更新；请最后一次手动替换为新版 pronporm.exe"
            if w.get("updating"):
                return True, "该子端正在静默更新中"
            w["cmd"] = "update"
            w["cmd_meta"] = {"sha256": bi["sha256"], "size": bi["size"]}
            w["updating"] = True
            w["update_state"] = "已下发更新，等待子端接单…"
            w["update_ts"] = time.time()
            w["last_error"] = ""
            # 释放尚未认领的排队任务，避免等更新卡住队列
            self._fail_worker_tasks_locked(worker_id, "子端准备静默更新，任务改派本机", only_unclaimed=True)
        self._emit_change()
        return True, "已下发静默更新指令"

    def report_update_status(self, worker_id: str, state: str, detail: str = "") -> dict:
        st_s = str(state or "").strip().lower()
        det = str(detail or st_s)[:120]
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return {"ok": False}
            w["last_seen"] = time.time()
            w["update_ts"] = time.time()
            if st_s == "failed":
                w["updating"] = False
                w["update_state"] = ""
                w["last_error"] = f"静默更新失败：{det}"
            else:
                w["updating"] = True
                w["update_state"] = det
        self._emit_change()
        return {"ok": True}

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

    def rename_worker(self, worker_id: str, new_name: str, st=None) -> tuple[bool, str]:
        """给子端起主机端永久备注名（在线/离线都能改，重连与更新后自动保持），并同步按账号指派表。"""
        clean = str(new_name or "").strip()[:32]
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return False, "未找到该子端"
            old_name = str(w.get("name") or "")
            w["alias"] = clean
            final_name = clean or str(w.get("raw_name") or "") or str(w.get("hostname") or "") or worker_id[:8]
            w["name"] = final_name
            self._save_known_locked()
        if st is not None and old_name and old_name != final_name:
            try:
                cur_map = dict(st.get("worker_assign") or {})
                touched = False
                for acc, target in list(cur_map.items()):
                    if target == old_name:
                        cur_map[acc] = final_name
                        touched = True
                if touched:
                    st["worker_assign"] = cur_map
                    st.save()
            except Exception:
                pass
        self._emit_change()
        return True, final_name

    def remove_offline(self, worker_id: str) -> bool:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return False
            if self._is_online_locked(w):
                return False
            self._workers.pop(worker_id, None)
            self._pending.pop(worker_id, None)
            self._save_known_locked()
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
                if t.kind in ("vertical", "slim_vertical", "custom_transcode", "outro_cut", "blur_video", "cut_video"):
                    vc += 1
                elif t.kind in ("audio_check", "extract_frames", "uplink_bench"):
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
        host_sha = str(worker_binary_info().get("sha256") or "")
        out = []
        with self._lock:
            for wid, w in self._workers.items():
                online = self._is_online_locked(w, now)
                vc, pc, cc, busy = self._active_counts_locked(wid)
                paused = bool(w["self_paused"] or w["master_paused"])
                share_ok = bool(w.get("share_ok", True))
                updating = bool(w.get("updating", False))
                upd_age = now - float(w.get("update_ts") or 0.0)
                if updating and not online and upd_age > 60.0:
                    # 超过 60 秒仍未重连，自动收口不再死卡「更新中…」按钮
                    w["updating"] = False
                    w["update_state"] = ""
                    w["cmd_meta"] = None
                    if not w.get("last_error"):
                        w["last_error"] = "静默重启超时未重连（可能原跑在共享盘路径被拦截），请在该电脑双击一次 run.bat"
                    updating = False
                w_sha = str(w.get("exe_sha256") or "")
                can_upd = bool(w.get("can_update", False))
                upd_avail = bool(online and host_sha and (w_sha != host_sha))
                if updating and upd_age <= 60.0:
                    state = "静默更新中"
                elif not online:
                    state = "离线"
                elif w.get("cmd") == "shutdown":
                    state = "关闭中"
                elif not share_ok:
                    state = "共享盘未连通"
                elif paused:
                    state = "待机"
                elif busy:
                    state = f"干活中({len(busy)})"
                else:
                    state = "空闲"
                out.append({
                    "worker_id": wid,
                    "name": w["name"],
                    "alias": str(w.get("alias") or ""),
                    "raw_name": str(w.get("raw_name") or w["name"]),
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
                    "updating": updating,
                    "update_state": str(w.get("update_state") or ""),
                    "exe_sha256": w_sha,
                    "can_update": can_upd,
                    "update_available": upd_avail,
                    "up_to_date": bool(online and host_sha and w_sha == host_sha),
                    "state": state,
                    "vert_busy": vc, "max_vert": w["max_vert"],
                    "pub_busy": pc, "max_pub": w["max_pub"],
                    "check_busy": cc, "max_check": int(w.get("max_check") or 0),
                    "busy_tasks": busy,
                    "stats": dict(w["stats"]),
                    "last_seen": float(w.get("last_seen") or 0.0),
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
                if (
                    wid.casefold() == kw
                    or w["name"].casefold() == kw
                    or str(w.get("alias") or "").casefold() == kw
                    or str(w.get("raw_name") or "").casefold() == kw
                    or w["hostname"].casefold() == kw
                ):
                    return wid
            for wid, w in self._workers.items():
                if (
                    kw in w["name"].casefold()
                    or kw in str(w.get("raw_name") or "").casefold()
                    or kw in w["hostname"].casefold()
                ):
                    return wid
        return ""

    # ---------------- 子端拉取 / 回调接口 ----------------
    def poll_task(self, worker_id: str) -> dict | None:
        with self._lock:
            w = self._workers.get(worker_id)
            if not w:
                return None
            w["last_seen"] = time.time()
            if w["self_paused"] or w["master_paused"] or w.get("updating") or w.get("cmd") in ("shutdown", "update"):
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
                        if slot.kind in ("vertical", "slim_vertical", "custom_transcode", "outro_cut", "blur_video", "cut_video"):
                            w["stats"]["vert_ok"] += 1
                        elif slot.kind in ("audio_check", "extract_frames", "uplink_bench"):
                            w["stats"]["check_ok"] = int(w["stats"].get("check_ok") or 0) + 1
                        else:
                            w["stats"]["pub_ok"] += 1
                    else:
                        w["stats"]["fail"] += 1
                        err_s = str(res.get("error") or "")
                        if (res.get("error_code") in ("source_missing", "ffmpeg_missing")
                                or err_s.lower().startswith(("source not found:", "missing ffmpeg.exe"))
                                or any(k in err_s for k in ("共享盘找不到", "未找到 ffmpeg", "未找到视频"))):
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
                if w["self_paused"] or w["master_paused"] or w.get("updating") or w.get("cmd") in ("shutdown", "update"):
                    continue
                if not w.get("share_ok", True):
                    continue
                if pref not in ("", "auto"):
                    if wid != pref and w["name"] != pref and w["hostname"] != pref:
                        continue
                vc, pc, cc, _ = self._active_counts_locked(wid)
                if kind in ("vertical", "slim_vertical", "custom_transcode", "outro_cut", "blur_video", "cut_video"):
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
        if not out_abs or not _wait_smb_file(out_abs):
            raise WorkerLostError("子端转竖屏后共享盘找不到成品文件")
        return out_abs, orig_abs

    def run_custom_transcode(
        self,
        st: dict,
        src_path: str,
        out_path: str,
        cfg_dict: dict[str, Any],
        *,
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 600.0,
    ) -> dict[str, Any]:
        """派给子端执行自定义尺寸/恒定码率转码。
        若源/成品路径不在共享盘上，自动通过共享盘 .vtool_stage 中转并在完成后自动清理，本机盘文件也能享受全集群加速。"""
        import shutil
        sr = common_share_root(st)
        if not sr or not os.path.isdir(sr):
            raise WorkerLostError("未配置或无法访问共享盘根目录")
        if not src_path or not os.path.isfile(src_path):
            raise WorkerLostError("源视频文件不存在")

        in_rel = to_rel_path(src_path, sr)
        out_rel = to_rel_path(out_path, sr) if out_path else ""
        staged_in = ""
        staged_out = ""
        stage_dir = os.path.join(sr, ".vtool_stage")
        jid = uuid.uuid4().hex[:10]
        try:
            if not in_rel:
                os.makedirs(stage_dir, exist_ok=True)
                ext = os.path.splitext(src_path)[1] or ".mp4"
                staged_in = os.path.join(stage_dir, f"{jid}_in{ext}")
                shutil.copyfile(src_path, staged_in)
                in_rel = to_rel_path(staged_in, sr)
            if not out_rel:
                os.makedirs(stage_dir, exist_ok=True)
                staged_out = os.path.join(stage_dir, f"{jid}_out.mp4")
                out_rel = to_rel_path(staged_out, sr)
            else:
                os.makedirs(os.path.dirname(out_path), exist_ok=True)

            payload = {
                "rel_path": in_rel,
                "out_rel": out_rel,
                "title": os.path.basename(src_path),
                "enable_resize": bool(cfg_dict.get("enable_resize", True)),
                "orientation": str(cfg_dict.get("orientation") or "auto"),
                "bg_style": str(cfg_dict.get("bg_style") or "black"),
                "enable_bitrate": bool(cfg_dict.get("enable_bitrate", True)),
                "target_kbps": int(cfg_dict.get("target_kbps") or 6000),
                "audio_kbps": int(cfg_dict.get("audio_kbps") or 128),
                "w": int(cfg_dict.get("w") or 0),
                "h": int(cfg_dict.get("h") or 0),
            }
            res = self._submit_and_wait(worker_id, "custom_transcode", payload, timeout=timeout, stopped=stopped)
            if not res.get("ok"):
                raise WorkerLostError(str(res.get("error") or "子端转码失败"))

            produced_rel = str(res.get("out_rel") or out_rel)
            produced_abs = from_rel_path(produced_rel, sr) if produced_rel else ""
            if not produced_abs or not _wait_smb_file(produced_abs):
                raise WorkerLostError("子端转码后共享盘找不到成品文件")

            if staged_out:
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                tmp_final = os.path.join(os.path.dirname(out_path), f"_处理中_{jid}.mp4")
                try:
                    shutil.copyfile(produced_abs, tmp_final)
                    os.replace(tmp_final, out_path)
                finally:
                    if os.path.exists(tmp_final):
                        try:
                            os.remove(tmp_final)
                        except OSError:
                            pass
            return {
                "ok": True,
                "out_path": out_path,
                "worker_name": self.worker_name(worker_id),
                "new_w": int(res.get("new_w") or 0),
                "new_h": int(res.get("new_h") or 0),
                "new_kbps": int(res.get("new_kbps") or 0),
                "new_bytes": int(res.get("new_bytes") or (os.path.getsize(out_path) if os.path.isfile(out_path) else 0)),
                "encoder": f"子端「{self.worker_name(worker_id)}」",
            }
        finally:
            for p_tmp in (staged_in, staged_out):
                if p_tmp and os.path.exists(p_tmp):
                    try:
                        os.remove(p_tmp)
                    except OSError:
                        pass

    def run_custom_transcode_unc(
        self,
        unc_src: str,
        unc_out: str,
        cfg_dict: dict[str, Any],
        *,
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 600.0,
    ) -> dict[str, Any]:
        """零拷贝直连 NAS 转码：源片与成品都在 \\\\10.1.16.9\\ 共享盘时，子端直接读 NAS -> 本地 SSD 转码 -> 直接写回 NAS，
        主控与发起端全程 0 字节中转，彻底避免 6 次重复网络拷贝！"""
        ns = os.path.normpath(str(unc_src or "").strip())
        no = os.path.normpath(str(unc_out or "").strip())
        if not ns.startswith("\\\\10.1.16.9\\") or not no.startswith("\\\\10.1.16.9\\"):
            raise WorkerLostError("非共享盘 UNC 路径")
        if ".." in ns.split("\\") or ".." in no.split("\\"):
            raise WorkerLostError("非法路径")
        payload = {
            "unc_src": ns,
            "unc_out": no,
            "title": os.path.basename(ns),
            "enable_resize": bool(cfg_dict.get("enable_resize", True)),
            "orientation": str(cfg_dict.get("orientation") or "auto"),
            "bg_style": str(cfg_dict.get("bg_style") or "black"),
            "enable_bitrate": bool(cfg_dict.get("enable_bitrate", True)),
            "target_kbps": int(cfg_dict.get("target_kbps") or 6000),
            "audio_kbps": int(cfg_dict.get("audio_kbps") or 128),
            "w": int(cfg_dict.get("w") or 0),
            "h": int(cfg_dict.get("h") or 0),
        }
        res = self._submit_and_wait(worker_id, "custom_transcode", payload, timeout=timeout, stopped=stopped)
        if not res.get("ok"):
            raise WorkerLostError(str(res.get("error") or "子端直连 NAS 转码失败"))
        if not _wait_smb_file(no, tries=25):
            raise WorkerLostError("子端转码后共享盘找不到成品文件")
        return {
            "ok": True,
            "out_path": no,
            "worker_name": self.worker_name(worker_id),
            "new_w": int(res.get("new_w") or 0),
            "new_h": int(res.get("new_h") or 0),
            "new_kbps": int(res.get("new_kbps") or 0),
            "new_bytes": int(res.get("new_bytes") or (os.path.getsize(no) if os.path.isfile(no) else 0)),
            "encoder": f"子端「{self.worker_name(worker_id)}」",
        }

    def run_slim_vertical(
        self,
        st: dict,
        video_path: str,
        *,
        account: str,
        title: str,
        cq: int = 23,
        min_save_ratio: float = 0.20,
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 600.0,
    ) -> tuple[str, str, bool]:
        """派给子端压缩 4K / 高码率竖屏大胖子；返回 (成品路径, 原片路径, 是否采用压缩稿)。"""
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下，改由本机处理")
        res = self._submit_and_wait(
            worker_id, "slim_vertical",
            {"rel_path": rel, "account": account, "title": title, "cq": int(cq), "min_save_ratio": float(min_save_ratio)},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok"):
            raise WorkerLostError(str(res.get("error") or "子端高码率瘦身失败"))
        if not res.get("slimmed"):
            return video_path, video_path, False
        out_rel = str(res.get("out_rel") or "")
        orig_rel = str(res.get("orig_rel") or "")
        out_abs = from_rel_path(out_rel, sr) if out_rel else ""
        orig_abs = from_rel_path(orig_rel, sr) if orig_rel else video_path
        if not out_abs or not _wait_smb_file(out_abs):
            raise WorkerLostError("子端瘦身后共享盘找不到成品文件")
        return out_abs, orig_abs, True

    def run_extract_frames_raw(
        self,
        st: dict,
        video_path: str,
        *,
        mode: str = "autocover",
        dur: float = 0.0,
        t: float = 0.0,
        account: str = "",
        title: str = "",
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 60.0,
    ) -> tuple[float, list[tuple[float, bytes]]]:
        """让子端抽帧并返回原始 (时间秒, jpeg字节) 列表（供自动挑封面快速打分与取原图）。"""
        import base64
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下")
        res = self._submit_and_wait(
            worker_id, "extract_frames",
            {"rel_path": rel, "mode": mode, "dur": float(dur or 0.0), "t": float(t or 0.0),
             "account": account, "title": title},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok") or not res.get("frames"):
            raise WorkerLostError(str(res.get("error") or "子端抽帧失败"))
        out: list[tuple[float, bytes]] = []
        for item in res["frames"]:
            b64 = item.get("b64") or ""
            if b64:
                out.append((float(item.get("t") or 0.0), base64.b64decode(b64)))
        if not out:
            raise WorkerLostError("子端抽帧为空")
        return float(res.get("dur") or dur or 0.0), out

    def run_blur_video(
        self,
        st: dict,
        video_path: str,
        *,
        boxes: list[dict],
        account: str = "",
        title: str = "",
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 600.0,
    ) -> tuple[str, str]:
        """派给子端显卡做水印高斯模糊，原片自动挪进「水印原片」。"""
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下，改由本机模糊")
        res = self._submit_and_wait(
            worker_id, "blur_video",
            {"rel_path": rel, "boxes": boxes, "account": account, "title": title},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok"):
            raise WorkerLostError(str(res.get("error") or "子端模糊水印失败"))
        out_abs = from_rel_path(str(res.get("out_rel") or rel), sr)
        orig_abs = from_rel_path(str(res.get("orig_rel") or ""), sr) if res.get("orig_rel") else ""
        if not out_abs or not _wait_smb_file(out_abs):
            raise WorkerLostError("子端模糊后找不到新视频")
        return out_abs, orig_abs

    def run_cut_video(
        self,
        st: dict,
        video_path: str,
        *,
        spans: list[tuple[float, float]],
        account: str = "",
        title: str = "",
        worker_id: str,
        stopped: Callable[[], bool] | None = None,
        timeout: float = 600.0,
    ) -> tuple[str, str]:
        """派给子端显卡剪掉口播广告段，原片自动挪进「广告原片」。"""
        sr = common_share_root(st)
        rel = to_rel_path(video_path, sr)
        if not rel:
            raise WorkerLostError("文件不在共享盘下，改由本机剪广告")
        res = self._submit_and_wait(
            worker_id, "cut_video",
            {"rel_path": rel, "spans": [[float(a), float(b)] for a, b in spans], "account": account, "title": title},
            timeout=timeout, stopped=stopped,
        )
        if not res.get("ok"):
            raise WorkerLostError(str(res.get("error") or "子端剪广告失败"))
        out_abs = from_rel_path(str(res.get("out_rel") or rel), sr)
        orig_abs = from_rel_path(str(res.get("orig_rel") or ""), sr) if res.get("orig_rel") else ""
        if not out_abs or not _wait_smb_file(out_abs):
            raise WorkerLostError("子端剪广告后找不到新视频")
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

    def run_uplink_bench(
        self,
        worker_id: str,
        *,
        duration: float = 12.0,
        threads: int = 16,
        probe_ip: bool = True,
        delay: float = 0.0,
        url: str = "http://speedtest1.online.sh.cn:8080/speedtest/upload.php",
        stopped: Callable[[], bool] | None = None,
        timeout: float = 90.0,
    ) -> dict:
        """让指定子端跑一轮公网上行测速（仅测网速，不碰任何视频/账号）。"""
        res = self._submit_and_wait(
            worker_id,
            "uplink_bench",
            {
                "url": url,
                "duration": float(duration),
                "threads": int(threads),
                "probe_ip": bool(probe_ip),
                "delay": float(delay),
                "account": "测速",
                "title": "上行宽带检测",
            },
            timeout=timeout,
            stopped=stopped,
        )
        if not res.get("ok"):
            err = str(res.get("error") or "子端测速失败")
            if "unsupported task" in err:
                raise WorkerLostError("这台子端还是旧版，请先点「远程更新」（约 8 秒静默升级）后再点「测上行宽带」")
            raise WorkerLostError(err)
        return dict(res)

    def test_uplink_isolation(
        self,
        worker_id: str,
        *,
        duration: float = 12.0,
        threads: int = 16,
        url: str = "http://speedtest1.online.sh.cn:8080/speedtest/upload.php",
        on_progress: Callable[[int, str], None] | None = None,
        stopped: Callable[[], bool] | None = None,
        local_bench_fn: Callable[..., dict] | None = None,
    ) -> dict:
        """三轮对照测速（主机单跑 / 子端单跑 / 双机同秒同跑），准确判断是否共用上行宽带。"""
        from concurrent.futures import ThreadPoolExecutor

        wname = self.worker_name(worker_id)
        bench_local = local_bench_fn or measure_local_uplink

        # 第 1 轮：仅主机单跑
        if on_progress:
            on_progress(1, f"[第 1/3 轮] 仅【主机】单跑上传（{int(duration)} 秒）…")
        r1 = bench_local(duration=duration, threads=threads, url=url, probe_ip=True, stopped=stopped)
        if stopped and stopped():
            raise omapi.Stopped("已取消测速")

        # 第 2 轮：仅目标子端单跑
        if on_progress:
            on_progress(2, f"[第 2/3 轮] 仅【{wname}】单跑上传（{int(duration)} 秒）…")
        r2 = self.run_uplink_bench(
            worker_id, duration=duration, threads=threads, probe_ip=True, delay=0.0, url=url, stopped=stopped,
        )
        if stopped and stopped():
            raise omapi.Stopped("已取消测速")

        # 第 3 轮：主机 + 子端同一秒同时上传（子端多 0.35s 对齐 poll 延迟，主机晚 0.45s 同步起跑）
        if on_progress:
            on_progress(3, f"[第 3/3 轮] 【主机 + {wname}】同一秒同时上传（{int(duration)} 秒）…")
        with ThreadPoolExecutor(max_workers=2) as ex:
            fut_w = ex.submit(
                self.run_uplink_bench,
                worker_id,
                duration=duration,
                threads=threads,
                probe_ip=False,
                delay=0.35,
                url=url,
                stopped=stopped,
            )
            time.sleep(0.45 if local_bench_fn is None else 0.0)
            r3_h = bench_local(duration=duration, threads=threads, url=url, probe_ip=False, stopped=stopped)
            r3_w = fut_w.result()

        h1_mbs, h1_mbps = float(r1.get("mbs") or 0.0), float(r1.get("mbps") or 0.0)
        w2_mbs, w2_mbps = float(r2.get("mbs") or 0.0), float(r2.get("mbps") or 0.0)
        h3_mbs, h3_mbps = float(r3_h.get("mbs") or 0.0), float(r3_h.get("mbps") or 0.0)
        w3_mbs, w3_mbps = float(r3_w.get("mbs") or 0.0), float(r3_w.get("mbps") or 0.0)

        sum_mbs = round(h3_mbs + w3_mbs, 2)
        sum_mbps = round(h3_mbps + w3_mbps, 1)
        avg_single = (h1_mbs + w2_mbs) / 2.0
        max_single = max(h1_mbs, w2_mbs)
        ratio_avg = round(sum_mbs / avg_single, 2) if avg_single > 0.05 else 0.0
        ratio_max = round(sum_mbs / max_single, 2) if max_single > 0.05 else 0.0

        h_ips = list(r1.get("public_ips") or [])
        w_ips = list(r2.get("public_ips") or [])
        all_ips = list(dict.fromkeys(h_ips + w_ips))
        ip_overlap = sorted(set(h_ips) & set(w_ips))

        if ratio_max >= 1.50:
            verdict_kind = "independent"
            verdict_short = f"独立上行宽带！双机同传合计 {sum_mbs:.2f} MB/s（{sum_mbps:.1f} Mbps），是单机的 {ratio_avg:.2f} 倍"
            verdict_detail = (
                f"【独立上行宽带】「{wname}」与主机不共用同一条上行宽带！"
                f"双机同传叠加到单机均值的 {ratio_avg:.2f} 倍（最高单机的 {ratio_max:.2f} 倍），"
                "如果后续给这台开启上传分流，全天上传速度可直接提速一大截！"
            )
        elif ratio_max >= 1.22:
            verdict_kind = "partial"
            verdict_short = f"部分叠加：双机同传合计 {sum_mbs:.2f} MB/s（{sum_mbps:.1f} Mbps），相对单机最高 {ratio_max:.2f} 倍"
            verdict_detail = (
                f"【部分独立 / 存在一定共用或限流】「{wname}」与主机同传有一定涨幅（{ratio_max:.2f} 倍），"
                "但未达到 2 倍独立宽带水平，可结合出口 IP 判断是否多线负载均衡。"
            )
        else:
            verdict_kind = "shared"
            verdict_short = f"共用同一条上行宽带：双机同传合计 {sum_mbs:.2f} MB/s（相对单机最高 {ratio_max:.2f} 倍）"
            verdict_detail = (
                f"【共用同一条上行宽带】「{wname}」和主机走的是同一条公司出口上行，两台同时传总量基本没涨，"
                "继续保持「仅帮转竖屏与检查，上传留主机」最稳最快！"
            )

        lines = [
            f"================ 上行宽带三轮实测（主机 vs {wname}） ================",
            f"[第 1/3 轮] 仅【主机】单跑上传 ({int(duration)} 秒):",
            f"  -> 主机单跑   : {h1_mbs:6.2f} MB/s  ({h1_mbps:5.1f} Mbps)",
            f"[第 2/3 轮] 仅【{wname}】单跑上传 ({int(duration)} 秒):",
            f"  -> {wname}单跑 : {w2_mbs:6.2f} MB/s  ({w2_mbps:5.1f} Mbps)",
            f"[第 3/3 轮] 【主机 + {wname}】同一秒同时上传 ({int(duration)} 秒):",
            f"  -> 同跑-主机  : {h3_mbs:6.2f} MB/s  ({h3_mbps:5.1f} Mbps)",
            f"  -> 同跑-{wname} : {w3_mbs:6.2f} MB/s  ({w3_mbps:5.1f} Mbps)",
            "----------------------------------------------------------------------",
            f"  公网出口 IP   : 主机 {h_ips} | {wname} {w_ips} (重合: {ip_overlap or '无'}, 合计 {len(all_ips)} 个)",
            f"  双机同跑合计  : {sum_mbs:6.2f} MB/s  ({sum_mbps:5.1f} Mbps)",
            f"  双机叠加倍数  : 相对单机均值 {ratio_avg:.2f} 倍 (相对单机最高 {ratio_max:.2f} 倍)",
            "----------------------------------------------------------------------",
            f"  结论：{verdict_detail}",
            "======================================================================",
        ]
        return {
            "worker_id": worker_id,
            "worker_name": wname,
            "host_single": r1,
            "worker_single": r2,
            "both_host": r3_h,
            "both_worker": r3_w,
            "sum_mbs": sum_mbs,
            "sum_mbps": sum_mbps,
            "ratio_avg": ratio_avg,
            "ratio_max": ratio_max,
            "host_ips": h_ips,
            "worker_ips": w_ips,
            "ip_overlap": ip_overlap,
            "verdict_kind": verdict_kind,
            "verdict_short": verdict_short,
            "verdict_detail": verdict_detail,
            "report": "\n".join(lines),
        }


def measure_local_uplink(
    *,
    duration: float = 12.0,
    threads: int = 16,
    chunk_bytes: int = 1024 * 1024,
    url: str = "http://speedtest1.online.sh.cn:8080/speedtest/upload.php",
    probe_ip: bool = True,
    stopped: Callable[[], bool] | None = None,
) -> dict:
    """主机本机跑一轮公网上行测速 + 出口 IP 探测（纯标准库，绕开系统代理）。"""
    import re as _re
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor

    public_ips: list[str] = []
    if probe_ip:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ip_urls = ("http://ip.3322.net/", "https://myip.ipip.net/s")
        for i in range(6):
            if stopped and stopped():
                break
            u = ip_urls[i % len(ip_urls)]
            try:
                req = urllib.request.Request(u, headers={"User-Agent": "curl/8.0"})
                with op.open(req, timeout=4) as r:
                    txt = r.read(128).decode("utf-8", "replace").strip()
                m = _re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", txt)
                if m and m.group(0) not in public_ips:
                    public_ips.append(m.group(0))
            except Exception:
                pass

    payload = b"0" * max(65536, int(chunk_bytes))
    t_start = time.perf_counter()
    deadline = t_start + max(2.0, float(duration))

    def _up_worker() -> int:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        sent = 0
        while time.perf_counter() < deadline and not (stopped and stopped()):
            try:
                req = urllib.request.Request(
                    url,
                    data=payload,
                    method="POST",
                    headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/octet-stream"},
                )
                with op.open(req, timeout=12) as r:
                    r.read(64)
                    if getattr(r, "status", 200) == 200:
                        sent += len(payload)
            except Exception:
                time.sleep(0.1)
        return sent

    with ThreadPoolExecutor(max_workers=max(1, min(24, int(threads)))) as ex:
        totals = list(ex.map(lambda _: _up_worker(), range(max(1, min(24, int(threads))))))

    elapsed = max(time.perf_counter() - t_start, 0.01)
    total_bytes = sum(totals)
    mbs = (total_bytes / (1024 * 1024)) / elapsed
    mbps = (total_bytes * 8 / 1_000_000) / elapsed
    return {
        "ok": True,
        "bytes": total_bytes,
        "elapsed": round(elapsed, 2),
        "mbs": round(mbs, 2),
        "mbps": round(mbps, 1),
        "public_ips": public_ips,
    }


# ---------------- 全局挂钩（按 data_dir 隔离，不串单元测试） ----------------
_HUB_LOCK = threading.RLock()
_HUB: WorkerHub | None = None
_HUB_DATA = ""


def active_hub(
    create: bool = False,
    on_change: Callable[[], None] | None = None,
    store_path: str | Path | None = None,
) -> WorkerHub | None:
    global _HUB, _HUB_DATA
    sp = Path(store_path) if store_path else (data_dir() / "known_workers.json")
    cur = str(sp)
    with _HUB_LOCK:
        if _HUB is not None and (_HUB_DATA == cur or (store_path is None and _HUB is not None)):
            if on_change is not None:
                _HUB.on_change = on_change
            return _HUB
        if not create:
            return None
        _HUB = WorkerHub(on_change=on_change, store_path=sp)
        _HUB_DATA = cur
        return _HUB


def reset_hub() -> None:
    global _HUB, _HUB_DATA
    with _HUB_LOCK:
        _HUB = None
        _HUB_DATA = ""
