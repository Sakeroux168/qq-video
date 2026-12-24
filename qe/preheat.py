"""算力子端「闲时自动预热」（2026-12-23）：
当主机没在发布 / 没在跑全自动、且局域网 2060 子端空闲时，悄悄扫一眼共享盘里今天已落稳的新文件夹，
提前让子端把「横屏转竖屏」和「4K / 高码率竖屏大胖子瘦身」做好放进同目录「竖屏」子文件夹。

安全红线：
- 只用在线空闲子端显卡，绝不抢占主机显卡/CPU；
- 只处理最后修改时间 >= 15 秒的落稳文件（绝不碰同事正在拷贝的视频）；
- 只做预处理输出到「竖屏」目录，原片不动，绝不改标题、绝不发稿、绝不动发布记录；
- 主机一旦开始发布或全自动，立刻暂停停止新派单，把全部子端算力秒让给正式任务。
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import apiacc, apisrc, aplog, checks, dimcache, vertical, worker_hub
from .config import bj_now


def _has_vert_sibling(video_path: str) -> bool:
    p = Path(video_path)
    if p.parent.name == vertical.VERT_DIR:
        return True
    cand = p.parent / vertical.VERT_DIR / f"{p.stem}.mp4"
    try:
        return cand.is_file() and cand.stat().st_size > 1024
    except OSError:
        return False


def _is_settled_file(path: str, min_age_sec: float = 15.0) -> bool:
    try:
        st = os.stat(path)
        if st.st_size <= 1024:
            return False
        if min_age_sec > 0 and (time.time() - st.st_mtime) < min_age_sec:
            return False
        return True
    except OSError:
        return False


def _scan_candidates(st, rec, md: str, *, min_age_sec: float = 15.0, deps: dict | None = None) -> list:
    """找出今天未发、已落稳、且尚未生成「竖屏」成品的候选视频。"""
    if deps and "scan_fn" in deps:
        raw_vs = list(deps["scan_fn"](st, md) or [])
    else:
        roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
        known = set(apiacc.nicks()) or None
        picked = dict((st.get("api_picked") or {}).get(md) or {})
        raw_vs = apisrc.videos(roots, md, known=known, picked=picked)
    out = []
    for v in raw_vs:
        if not v.path or _has_vert_sibling(v.path):
            continue
        if not _is_settled_file(v.path, min_age_sec=min_age_sec):
            continue
        if rec is not None:
            try:
                if rec.sent_row(v.path):
                    continue
            except Exception:
                pass
        out.append(v)
    return out


def run_preheat_once(
    st,
    rec,
    hub=None,
    *,
    md: str = "",
    day_iso: str = "",
    is_busy=None,
    stopped=None,
    max_items: int = 18,
    min_age_sec: float = 15.0,
    deps: dict | None = None,
) -> dict:
    """执行一轮闲时预热（仅派给在线空闲子端）。"""
    hub = hub or worker_hub.active_hub()
    now = bj_now()
    if not md:
        md = f"{now.month}.{now.day}"
    if not day_iso:
        day_iso = now.strftime("%Y-%m-%d")

    res = {
        "ok": True,
        "skipped_reason": "",
        "checked": 0,
        "vert_done": 0,
        "slim_done": 0,
        "kept_orig": 0,
        "saved_bytes": 0,
        "errors": [],
    }
    if hub is None or hub.remote_vert_capacity() <= 0:
        res["skipped_reason"] = "暂无在线算力子端"
        return res
    if is_busy and is_busy():
        res["skipped_reason"] = "主机正在执行正式任务"
        return res

    cands = _scan_candidates(st, rec, md, min_age_sec=min_age_sec, deps=deps)
    if not cands:
        res["skipped_reason"] = "今天暂无需要预热的新素材"
        return res

    ff = (deps or {}).get("ffmpeg_path") or vertical.ffmpeg_path()
    probe_fn = (deps or {}).get("probe_fn") or (lambda p: vertical.probe(p, ff))
    enable_slim = bool((deps or {}).get("enable_slim", st.get("enable_slim_vertical", True)))
    cq = vertical.clamp_cq(st.get("vertical_cq", vertical.DEFAULT_CQ))

    jobs: list[tuple[str, object, dict]] = []  # (kind: 'vertical'|'slim', video, info)
    for v in cands:
        if (stopped and stopped()) or (is_busy and is_busy()):
            break
        if len(jobs) >= max_items:
            break
        res["checked"] += 1
        try:
            info = probe_fn(v.path) or {}
        except Exception:
            continue
        w, h = int(info.get("w") or 0), int(info.get("h") or 0)
        if w <= 0 or h <= 0:
            continue
        try:
            dimcache.put(v.path, w, h, dur=float(info.get("dur") or 0.0))
        except Exception:
            pass
        c_dict = {
            "w": w, "h": h, "dur": float(info.get("dur") or 0.0),
            "fps": float(info.get("fps") or 0.0), "kbps": int(info.get("kbps") or 0),
            "landscape": vertical.is_landscape(info),
            "squarish": vertical.is_squarish(info),
        }
        if checks.needs_vertical(c_dict):
            jobs.append(("vertical", v, c_dict))
        elif enable_slim and vertical.needs_slim(c_dict, v.path):
            jobs.append(("slim", v, c_dict))

    if not jobs:
        res["skipped_reason"] = "新素材均已合规，无需预热"
        return res

    def _run_one(kind: str, v, c_dict: dict) -> tuple[str, int, str]:
        if (stopped and stopped()) or (is_busy and is_busy()):
            return "stop", 0, ""
        wkind = "vertical" if kind == "vertical" else "slim_vertical"
        wid = hub.pick_worker(v.account, wkind, st)
        if not wid:
            return "busy", 0, ""
        wname = hub.worker_name(wid)
        orig_b = os.path.getsize(v.path) if os.path.isfile(v.path) else 0
        t0 = time.monotonic()
        try:
            if kind == "vertical":
                new_p, _orig = hub.run_vertical(
                    st, v.path, account=v.account, title=v.title,
                    cq=cq, keep_orig=True, worker_id=wid, stopped=stopped,
                )
                new_b = os.path.getsize(new_p) if os.path.isfile(new_p) else 0
                el = max(0.1, time.monotonic() - t0)
                aplog.write(
                    "闲时预热",
                    f"[{wname}] 提前转竖屏：《{v.title}》({orig_b/1048576:.1f}MB → {new_b/1048576:.1f}MB，{el:.1f}s)",
                    level="OK", account=v.account, day_iso=day_iso,
                )
                return "vert", max(0, orig_b - new_b), ""
            new_p, _orig, slimmed = hub.run_slim_vertical(
                st, v.path, account=v.account, title=v.title,
                cq=cq, worker_id=wid, stopped=stopped,
            )
            if slimmed:
                new_b = os.path.getsize(new_p) if os.path.isfile(new_p) else 0
                el = max(0.1, time.monotonic() - t0)
                aplog.write(
                    "闲时预热",
                    f"[{wname}] 提前大胖子瘦身：《{v.title}》({orig_b/1048576:.1f}MB → {new_b/1048576:.1f}MB，省 {(orig_b-new_b)/1048576:.1f}MB，{el:.1f}s)",
                    level="OK", account=v.account, day_iso=day_iso,
                )
                return "slim", max(0, orig_b - new_b), ""
            return "kept", 0, ""
        except Exception as e:
            return "err", 0, f"{v.account}/{v.title[:16]}:{str(e)[:50]}"

    cap = max(1, min(hub.remote_vert_capacity(), len(jobs), 12))
    with ThreadPoolExecutor(max_workers=cap) as ex:
        futs = [ex.submit(_run_one, k, v, c) for k, v, c in jobs]
        for f in as_completed(futs):
            tag, saved, err = f.result()
            if tag == "vert":
                res["vert_done"] += 1
                res["saved_bytes"] += saved
            elif tag == "slim":
                res["slim_done"] += 1
                res["saved_bytes"] += saved
            elif tag == "kept":
                res["kept_orig"] += 1
            elif tag == "err" and err:
                res["errors"].append(err)
    return res


class PreheatController:
    """挂在主窗口上的轻量闲时预热控制器（防重叠运行，记住最近一次预热摘要）。"""

    def __init__(self, st, rec, is_busy):
        self.st = st
        self.rec = rec
        self.is_busy = is_busy
        self._lock = threading.Lock()
        self._running = False
        self._stop_ev = threading.Event()
        self.last_summary: str = ""
        self.last_at: float = 0.0

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def stop(self):
        self._stop_ev.set()

    def trigger_async(self, *, force: bool = False, on_done=None) -> bool:
        """异步触发一轮预热；已在跑、未开启（非 force）或主机忙碌时静默跳过。"""
        if not force and not self.st.get("worker_preheat", True):
            return False
        if self.is_busy():
            return False
        hub = worker_hub.active_hub()
        if hub is None or hub.remote_vert_capacity() <= 0:
            return False
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._stop_ev.clear()

        def _worker():
            try:
                r = run_preheat_once(
                    self.st, self.rec, hub,
                    is_busy=self.is_busy,
                    stopped=self._stop_ev.is_set,
                )
                done_n = r["vert_done"] + r["slim_done"]
                if done_n > 0:
                    saved_mb = r["saved_bytes"] / 1048576.0
                    extra = f"（帮省 {saved_mb:.0f} MB）" if saved_mb >= 1.0 else ""
                    self.last_summary = f"上次预热完成 {done_n} 条（转竖屏 {r['vert_done']} · 瘦身 {r['slim_done']}）{extra}"
                elif r.get("skipped_reason"):
                    self.last_summary = r["skipped_reason"]
                else:
                    self.last_summary = "本轮无需预热"
                self.last_at = time.time()
                if on_done:
                    try:
                        on_done(r)
                    except Exception:
                        pass
            finally:
                with self._lock:
                    self._running = False

        threading.Thread(target=_worker, daemon=True, name="qe-preheat").start()
        return True
