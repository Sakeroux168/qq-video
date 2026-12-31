"""16 个号（游戏 / 动漫）全链路自动驾驶引擎（用户 2026-11-27 拍板定稿）：

流程（严格受控，只在用户点「确认启动全自动」后执行）：
  ① 扫今日目录：自动识别今日标准日期夹（含 11.27未改比例 / 括号后缀 / 已手选夹），无今日夹的账号跳过并提醒；
  ② 发前检查：严格按设置里勾选的 6 项开关执行（未勾项彻底不跑也不拦），叠加防重发 / 违禁平台词 / 标题日期 / 坏片硬保护；
  ③ 自动预处理：横屏 / 偏方自动转竖屏（删原片）、标题 / 话题自动整理并记台账（可撤销）；
  ④ 自动发布：严格守住每日规定条数闸 + 原子防重发锁（支持局域网主机锁），命中勾选检查异常的视频一律跳过汇总，只发完全没问题的；
  ⑤ 发后闭环：发完立刻清理空夹与残留（.meowload / 结尾原片 / Thumbs.db / 残留封面）→ 去后台核对漏发 → 对「确定没发上(sure=True)」的自动拎回并最多自动补发 1 轮；
  ⑥ 封面收尾：扫描本次涉及账号的黑封面 / 模糊封面并自动导出清晰替代封面 → 生成简洁战报。
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as _wait_futs
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from . import (
    aiconf, apiacc, apicover, apisrc, aplog, audiocheck, autocover, blackcover,
    checks, cropcheck, dupname, folder_intent as FI, folders, gamecheck, longcheck, omapi, omcover,
    outrocheck, plan, sharedsync, sharp, titleclean, titledate, topic, vertical, wmstore, worker_hub,
)
from .config import BJ, bj_now, bj_str, data_dir
from .lansync import LanError
from . import dupok
from .records import find_content_dups, pkey

CHECK_LABELS = [
    ("sharp_check", "视频模糊"),
    ("crop_check", "字幕被裁"),
    ("outro_check", "求关注结尾"),
    ("audio_check", "无声音检查"),
    ("long_check", "超过10分钟"),
]

# AI 助手自动发布同名处理阈值（用户 2026-12-07）：单号本批同名 ≤ 4 条自动 AI 改名直接发；> 4 条全部拦下等用户拍板
AUTO_RENAME_DUP_MAX = 4


class _QuotaFull(Exception):
    pass


class _Taken(Exception):
    pass


def _adaptive_vert_workers(deps: dict | None = None) -> int:
    """按本机当前剩余可用内存自动决定转竖屏并行路数，防止 16GB 电脑开罐头时转码顶满卡死：
    可用 < 3.0 GB -> 1 路；< 5.5 GB -> 2 路；充裕 -> 3 路。"""
    if deps and "vert_workers" in deps:
        return max(1, int(deps["vert_workers"]))
    try:
        import psutil
        avail_gb = psutil.virtual_memory().available / (1024 ** 3)
        if avail_gb < 3.0:
            return 1
        if avail_gb < 5.5:
            return 2
    except Exception:
        pass
    return 3


def _safe_size(p: str) -> int:
    try:
        return int(os.path.getsize(p)) if p and os.path.isfile(p) else 0
    except OSError:
        return 0


def _video_meta(path: str, chk: dict | None = None) -> tuple[int, str, int, float]:
    sz = _safe_size(path)
    c = chk or {}
    w, h = int(c.get("w") or 0), int(c.get("h") or 0)
    dur = float(c.get("dur") or 0.0)
    kbps = int(c.get("kbps") or 0)
    if not kbps and sz > 0 and dur > 0.5:
        kbps = int(sz * 8 / dur / 1000)
    res = f"{w}×{h}" if (w > 0 and h > 0) else ""
    return sz, res, kbps, dur


def _fmt_vert_delta(orig_b: int, new_b: int, elapsed: float) -> str:
    parts = []
    if orig_b > 0 and new_b > 0:
        pct = (orig_b - new_b) / orig_b * 100.0
        tag = f"大幅压缩 -{pct:.0f}%" if pct >= 15.0 else (f"保真 -{pct:.0f}%" if pct >= 1.0 else (f"保真 +{abs(pct):.0f}%" if pct <= -1.0 else "保真"))
        parts.append(f"{aplog.fmt_mb(orig_b)}→{aplog.fmt_mb(new_b)}，{tag}")
    if elapsed > 0:
        parts.append(f"{elapsed:.1f}s")
    return f"（{' · '.join(parts)}）" if parts else ""


_ACC_LOCK = threading.Lock()
_ACC_LISTENERS: list[Callable[[dict], None]] = []
_TASK_LOCK = threading.Lock()
_TASK_LISTENERS: list[Callable[[dict], None]] = []
_ACTIVE_LOCK = threading.RLock()
_ACTIVE_RUNS: dict[int, dict[str, dict[str, Any]]] = {}  # run_id -> {nick: {stage, detail}}


def active_running() -> dict[str, dict[str, Any]]:
    """返回此刻全自动引擎正在处理/发布中的全部账号（线程安全、多批次并行互不覆盖），供组长看板实时锁定防冲突。"""
    out: dict[str, dict[str, Any]] = {}
    with _ACTIVE_LOCK:
        for mp in _ACTIVE_RUNS.values():
            for nk, info in mp.items():
                out[nk] = dict(info)
    return out


def _board_invalidate_safe() -> None:
    try:
        from . import leader_board as _lb
        _lb.invalidate_cache()
    except Exception:
        pass


def add_account_listener(fn: Callable[[dict], None]) -> None:
    """注册全自动单号实时状态监听器（用于看板每号一张卡片实时跳动）。"""
    with _ACC_LOCK:
        if fn not in _ACC_LISTENERS:
            _ACC_LISTENERS.append(fn)


def remove_account_listener(fn: Callable[[dict], None]) -> None:
    with _ACC_LOCK:
        try:
            _ACC_LISTENERS.remove(fn)
        except ValueError:
            pass


def add_task_listener(fn: Callable[[dict], None]) -> None:
    """注册全自动实时心跳任务监听器（用于双栏心跳驾驶舱展示每个活跃视频的真实物理进度）。"""
    with _TASK_LOCK:
        if fn not in _TASK_LISTENERS:
            _TASK_LISTENERS.append(fn)


def remove_task_listener(fn: Callable[[dict], None]) -> None:
    with _TASK_LOCK:
        try:
            _TASK_LISTENERS.remove(fn)
        except ValueError:
            pass


def _emit_task(ev: dict, deps: dict | None = None) -> None:
    """向全局监听器与 deps['on_task_event'] 推送结构化活跃任务 / 全局阶段心跳事件。"""
    cb = (deps or {}).get("on_task_event")
    if cb is not None:
        try:
            cb(dict(ev))
        except Exception:
            pass
    with _TASK_LOCK:
        ls = list(_TASK_LISTENERS)
    for fn in ls:
        try:
            fn(dict(ev))
        except Exception:
            pass


def fmt_mb_progress(done_bytes: int, total_bytes: int) -> tuple[str, str, int]:
    """格式化上传字节进度为真实物理量度：(完整文字 '14.5MB / 32.0MB', 卡片短文字 '14/32MB', 进度条百分比 0~100)。"""
    tot = max(0, int(total_bytes or 0))
    dn = max(0, min(int(done_bytes or 0), tot) if tot else int(done_bytes or 0))
    if tot <= 0:
        return "准备上传", "上传中", 0
    mb_d = dn / (1024 * 1024)
    mb_t = tot / (1024 * 1024)
    pct = max(0, min(100, int(round(dn * 100 / tot))))
    if mb_t >= 100:
        full = f"{mb_d:.0f}MB / {mb_t:.0f}MB"
        short = f"{mb_d:.0f}/{mb_t:.0f}MB"
    elif mb_t >= 1:
        full = f"{mb_d:.1f}MB / {mb_t:.1f}MB"
        short = f"{mb_d:.0f}/{mb_t:.0f}MB"
    else:
        kb_d = dn / 1024
        kb_t = max(1.0, tot / 1024)
        full = f"{kb_d:.0f}KB / {kb_t:.0f}KB"
        short = f"{kb_d:.0f}/{kb_t:.0f}KB"
    return full, short, pct


def fmt_dur_progress(done_sec: float, total_sec: float) -> tuple[str, str, int | None]:
    """格式化转竖屏/剪片尾编码时长为真实物理量度：(完整文字 '01:28 / 02:15' 或 '38s / 54s', 卡片短文字, 进度条百分比)。"""
    tot = max(0.0, float(total_sec or 0.0))
    dn = max(0.0, min(float(done_sec or 0.0), tot) if tot > 0 else float(done_sec or 0.0))
    if tot <= 0:
        s = int(dn)
        return (f"已编 {s}s" if s else "编码中"), (f"{s}s" if s else "转竖屏"), None
    pct = max(0, min(100, int(round(dn * 100 / tot))))
    if tot >= 60:
        d_i, t_i = int(dn), int(round(tot))
        full = f"{d_i // 60:02d}:{d_i % 60:02d} / {t_i // 60:02d}:{t_i % 60:02d}"
        short = f"{d_i // 60}:{d_i % 60:02d}/{t_i // 60}:{t_i % 60:02d}"
    else:
        d_i, t_i = int(dn), max(1, int(round(tot)))
        full = f"{d_i}s / {t_i}s"
        short = f"{d_i}/{t_i}s"
    return full, short, pct


def _fn_accepts(fn, param: str) -> bool:
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if param in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _emit_acc(ev: dict, deps: dict | None = None) -> None:
    """向全局监听器与 deps['on_account_event'] 推送结构化单号状态事件。"""
    cb = (deps or {}).get("on_account_event")
    if cb is not None:
        try:
            cb(dict(ev))
        except Exception:
            pass
    with _ACC_LOCK:
        ls = list(_ACC_LISTENERS)
    for fn in ls:
        try:
            fn(dict(ev))
        except Exception:
            pass


def snapshot_accounts(
    st,
    rec,
    day: str = "",
    accounts: list[str] | None = None,
    watch: "WatchState | None" = None,
    deps: dict | None = None,
) -> list[dict[str, Any]]:
    """快速只读快照：返回所有已启用 16 个号今天的看板状态（平时空闲也能直接铺满 16 张卡）。"""
    deps = deps or {}
    sharedsync.sync_from_shared(st, rec)
    plocks = sharedsync.peer_locks(st)
    prep = prepare(st, rec, day=day, accounts=accounts, deps=deps)
    day_iso = prep["day_iso"]
    sent_now = rec.sent_on(day_iso)
    ready_map = {x["account"]: x for x in prep.get("ready_accounts") or []}
    done_map = {x["account"]: x for x in prep.get("done_accounts") or []}
    wait_map: dict[str, list[dict]] = {}
    for wf in prep.get("waiting_folders") or []:
        wait_map.setdefault(wf["account"], []).append(wf)
    skip_set = set(watch.skip_accounts) if watch is not None else set()
    batch_blocks = dict(watch.batch_game_blocks) if watch is not None else {}
    md_s = str(prep.get("md") or _day_to_md(day_iso))

    out: list[dict[str, Any]] = []
    for a in _load_enabled_api_accounts(deps):
        nick = str(a.get("nick") or "").strip()
        if not nick or not _match_nick_filter(nick, accounts):
            continue
        sent = int(sent_now.get(nick, 0))
        q = int(plan.quota_on(st, nick, day_iso) or 0)
        is_free = bool(st.get("quota_open", False) or plan.is_free(st, nick))
        blk = batch_blocks.get(nick)
        if blk and gamecheck.store().batch_ok(nick, md_s):
            blk = None
        peer = plocks.get(nick)
        if peer is not None:
            age_s = int(peer.get("age_sec") or 0)
            age_txt = "刚刚" if age_s <= 2 else f"{age_s}秒前"
            out.append({
                "account": nick, "status": "peer", "stage": "他机运行中",
                "sent": sent, "target": (0 if is_free else q), "ready_count": 0,
                "detail": f"另一台电脑({peer.get('host') or '他机'})正在跑：{peer.get('task') or '发布'}（{age_txt}有心跳）",
                "skipped": 0, "outro_cut": 0, "failed": 0,
            })
        elif nick in skip_set:
            out.append({
                "account": nick, "status": "idle", "stage": "已跳过",
                "sent": sent, "target": (0 if is_free else q), "ready_count": 0,
                "detail": "已在本次值守中跳过", "skipped": 0, "outro_cut": 0, "failed": 0,
            })
        elif nick in done_map:
            t_val = q if q > 0 else sent
            out.append({
                "account": nick, "status": "done", "stage": "已发满",
                "sent": sent, "target": t_val, "ready_count": 0,
                "detail": f"今日已完成 {sent}/{t_val} 条", "skipped": 0, "outro_cut": 0, "failed": 0,
            })
        elif not sharedsync.is_in_scope(st, nick):
            out.append({
                "account": nick, "status": "idle", "stage": "他机负责",
                "sent": sent, "target": (0 if is_free else q), "ready_count": 0,
                "detail": "本机划片未勾此号（由另一台电脑负责，汇总实时同步）", "skipped": 0, "outro_cut": 0, "failed": 0,
            })
        elif blk is not None:
            hn = len(blk.get("hits") or [])
            tn = int(blk.get("total_count") or 0)
            out.append({
                "account": nick, "status": "error", "stage": "整批拦下",
                "sent": sent, "target": (0 if is_free else q), "ready_count": 0,
                "detail": f"关键词疑似串游戏（{hn}/{tn} 条），请在左侧战报拍板",
                "skipped": tn, "outro_cut": 0, "failed": 0,
            })
        elif nick in ready_map:
            rinfo = ready_map[nick]
            rc = int(rinfo.get("to_send") or rinfo.get("estimated_run") or rinfo.get("pending_count") or 0)
            t_val = (sent + rc) if (is_free or q <= 0) else q
            out.append({
                "account": nick, "status": "waiting", "stage": f"就绪 {rc} 条",
                "sent": sent, "target": max(t_val, sent + rc), "ready_count": rc,
                "detail": f"今日目录有 {rc} 条待发，随时可启动", "skipped": 0, "outro_cut": 0, "failed": 0,
            })
        elif nick in wait_map:
            wf0 = wait_map[nick][0]
            out.append({
                "account": nick, "status": "waiting", "stage": "等待素材",
                "sent": sent, "target": (0 if is_free else q), "ready_count": 0,
                "detail": f"等待「{wf0.get('folder_name', '')}」：{wf0.get('reason', '')}",
                "skipped": 0, "outro_cut": 0, "failed": 0,
            })
        else:
            out.append({
                "account": nick, "status": "idle", "stage": "无今日夹",
                "sent": sent, "target": (0 if is_free else q), "ready_count": 0,
                "detail": "今天素材文件夹还没放进来", "skipped": 0, "outro_cut": 0, "failed": 0,
            })
    return out


def check_summary(st) -> dict[str, Any]:
    """读取设置里 6 项自动检查开关状态。"""
    flags = {k: bool(st.get(k, True)) for k, _ in CHECK_LABELS}
    enabled = [lab for k, lab in CHECK_LABELS if flags[k]]
    disabled = [lab for k, lab in CHECK_LABELS if not flags[k]]
    return {"flags": flags, "enabled": enabled, "disabled": disabled}


def _match_nick_filter(nick: str, accounts_filter: list[str] | None) -> bool:
    if not accounts_filter:
        return True
    ws = [str(x or "").strip().casefold() for x in accounts_filter if str(x or "").strip()]
    if not ws:
        return True
    nl = nick.casefold()
    return any(w in nl or nl in w for w in ws)


def _day_to_md(day_iso: str) -> str:
    parts = (day_iso or "").split("-")
    if len(parts) == 3:
        try:
            return f"{int(parts[1])}.{int(parts[2])}"
        except ValueError:
            pass
    return apisrc.pub_day()


def _load_enabled_api_accounts(deps: dict | None = None) -> list[dict]:
    if deps and "api_accounts_fn" in deps:
        return list(deps["api_accounts_fn"]())
    return [a for a in apiacc.load() if a.get("enabled", True) and a.get("client_id") and a.get("secret")]


@dataclass
class WatchState:
    """全天自动值守会话状态（16 个号每 N 分钟巡检、数量等齐、指纹防重查、安静不刷屏）。"""
    day_iso: str
    md: str
    active: bool = True
    interval_min: int = 10
    cutoff_hm: str = "22:30"
    min_stable_sec: float = 30.0
    accounts_filter: list[str] = field(default_factory=list)
    skip_accounts: set[str] = field(default_factory=set)
    extra_folders: dict[str, list[str]] = field(default_factory=dict)
    count_tracker: dict[str, tuple[int, int]] = field(default_factory=dict)
    skipped_fingerprints: dict[str, tuple[int, int]] = field(default_factory=dict)
    reported_undated: set[str] = field(default_factory=set)
    key_alerted: set[str] = field(default_factory=set)
    rounds: int = 0
    last_tick_at: str = ""
    total_published: int = 0
    total_retried: int = 0
    total_failed: int = 0
    total_skipped: int = 0
    total_cleaned: int = 0
    waiting_summary: list[dict[str, Any]] = field(default_factory=list)
    undated_summary: list[dict[str, Any]] = field(default_factory=list)
    batch_game_blocks: dict[str, dict[str, Any]] = field(default_factory=dict)
    unsure_retries: dict[str, int] = field(default_factory=dict)
    recent_notes: list[str] = field(default_factory=list)

    def skip_account(self, nick: str, on: bool = True) -> None:
        if on:
            self.skip_accounts.add(nick)
        else:
            self.skip_accounts.discard(nick)

    def add_extra_folder(self, nick: str, folder_path: str) -> bool:
        norm = os.path.normpath(folder_path)
        lst = self.extra_folders.setdefault(nick, [])
        if any(os.path.normcase(x) == os.path.normcase(norm) for x in lst):
            return False
        lst.append(norm)
        return True

    def set_interval(self, minutes: int) -> int:
        self.interval_min = max(1, min(60, int(minutes)))
        return self.interval_min

    def record_note(self, text: str) -> None:
        if text:
            self.recent_notes.append(text)
            if len(self.recent_notes) > 30:
                self.recent_notes = self.recent_notes[-30:]

    def snapshot(self, st, rec) -> dict[str, Any]:
        sent = rec.sent_on(self.day_iso)
        s = plan.summary(rec, st, self.day_iso)
        api_q = sum(q for cat, n, q, _a in s["accounts"] if cat in plan.API_CATS and n not in (s.get("free") or []))
        api_a = sum(a for cat, n, _q, a in s["accounts"] if cat in plan.API_CATS and n not in (s.get("free") or []))
        return {
            "active": self.active,
            "day_iso": self.day_iso,
            "md": self.md,
            "interval_min": self.interval_min,
            "cutoff_hm": self.cutoff_hm,
            "rounds": self.rounds,
            "last_tick_at": self.last_tick_at,
            "api_sent": api_a,
            "api_quota": api_q,
            "total_published": self.total_published,
            "total_retried": self.total_retried,
            "total_skipped": self.total_skipped,
            "skip_accounts": sorted(self.skip_accounts),
            "extra_folders": {k: list(v) for k, v in self.extra_folders.items() if v},
            "waiting": list(self.waiting_summary),
            "undated": list(self.undated_summary),
            "sent_by_account": sent,
        }


def _file_fp(path: str) -> tuple[int, int] | None:
    try:
        s = os.stat(path)
        return (int(s.st_size), int(s.st_mtime))
    except OSError:
        return None


def _scan_smart_folders(
    st,
    rec,
    accs: list[dict],
    md: str,
    day_iso: str,
    watch: WatchState | None = None,
    check_stability: bool = False,
    deps: dict | None = None,
    respect_scope: bool = False,
) -> dict[str, Any]:
    """结合文件夹备注理解引擎（规则+AI缓存）、落稳检测、共享盘防撞车施工牌与数量标注，扫描今日所有待发/等待/无日期变动文件夹。"""
    deps = deps or {}
    sharedsync.sync_from_shared(st, rec)
    plocks = sharedsync.peer_locks(st)
    roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
    picked = dict((st.get("api_picked") or {}).get(md) or {})
    nicks = [str(a.get("nick") or "") for a in accs]
    known = set(nicks) if nicks else None
    acc_dirs_map = apisrc.account_folder_list(roots, known) if nicks else {}
    sent_today = rec.sent_on(day_iso)
    now_ts = deps.get("now_ts")
    min_age = watch.min_stable_sec if watch is not None else 0.0
    ask_fn = deps.get("remark_ask_fn")

    ready_videos: list[apisrc.ApiVideo] = []
    ready_by_nick: dict[str, list[apisrc.ApiVideo]] = {}
    waiting_folders: list[dict[str, Any]] = []
    undated_discovered: list[dict[str, Any]] = []
    casual_adopted: list[dict[str, Any]] = []
    count_notes: list[str] = []
    done_accounts: list[dict[str, Any]] = []
    missing_accounts: list[str] = []
    peer_locked_accounts: list[dict[str, Any]] = []

    for a in accs:
        nick = str(a.get("nick") or "")
        if watch is not None and nick in watch.skip_accounts:
            continue
        left = plan.left_today(rec, st, nick, day=day_iso, sent=sent_today)
        if left == 0:
            done_accounts.append({"account": nick, "sent": sent_today.get(nick, 0), "quota": plan.quota_on(st, nick, day_iso)})
            continue
        if respect_scope and not sharedsync.is_in_scope(st, nick):
            continue
        if nick in plocks:
            peer_locked_accounts.append({"account": nick, "host": plocks[nick].get("host") or "另一台电脑", "task": plocks[nick].get("task") or "运行中"})
            continue

        # 收集这个号今天的候选文件夹：(path, is_explicit, intent_dict)
        cand_dirs: list[tuple[str, bool, dict[str, Any]]] = []
        seen_dir_keys: set[str] = set()

        def _add_dir(p: str, explicit: bool, intent: dict[str, Any]):
            if not p or not os.path.isdir(p):
                return
            k = os.path.normcase(os.path.abspath(p))
            if k in seen_dir_keys:
                return
            seen_dir_keys.add(k)
            cand_dirs.append((p, explicit, intent))

        pk = picked.get(nick)
        acc_dirs = acc_dirs_map.get(nick) or []
        acc_dir_keys = {os.path.normcase(os.path.abspath(ad)) for ad in acc_dirs if ad}
        if pk and os.path.isdir(pk):
            pk_key = os.path.normcase(os.path.abspath(pk))
            # 手选夹若直接有视频（或不是账号根目录），加入候选；若误选了账号根目录且直属无视频，绝不挡住下面的今日日期子夹
            try:
                pk_entries = os.listdir(pk)
            except OSError:
                pk_entries = []
            has_direct_vid = any(
                os.path.splitext(fn)[1].lower() in apisrc.VIDEO_EXTS and os.path.isfile(os.path.join(pk, fn))
                for fn in pk_entries
            )
            if has_direct_vid or pk_key not in acc_dir_keys:
                _add_dir(pk, True, {"action": "ready", "expected_count": None, "reason": "已手选文件夹", "source": "rule"})
        if watch is not None:
            for ep in watch.extra_folders.get(nick) or []:
                _add_dir(ep, True, {"action": "ready", "expected_count": None, "reason": "已加入今日值守", "source": "rule"})

        # 始终同时扫描账号根目录下的今日标准日期夹（已由 seen_dir_keys 去重），避免旧手选/误选账号根目录挡住新放进来的今日夹
        try:
            is_sunday = (datetime.strptime(day_iso, "%Y-%m-%d").weekday() == 6)
        except ValueError:
            is_sunday = False
        for acc_dir in acc_dirs:
            for sub in sorted(apisrc._subdirs(acc_dir)):
                sp = os.path.join(acc_dir, sub)
                sub_md, _rem = FI.parse_date_and_remark(sub)
                is_sun_dir, sun_rem = (False, "") if sub_md else FI.is_sunday_folder(sub)
                if sub_md == md or (is_sun_dir and is_sunday):
                    if is_sun_dir and not sun_rem:
                        intent = {"action": "ready", "expected_count": None, "needs_vertical_hint": False,
                                  "priority": False, "reason": "星期天专用目录", "source": "rule"}
                    else:
                        intent = FI.interpret_folder(sub, st=st, ask_fn=ask_fn)
                    if intent["action"] == "ignore":
                        continue
                    if intent["action"] == "wait":
                        waiting_folders.append({
                            "account": nick, "folder_name": sub, "path": sp,
                            "reason": intent["reason"], "kind": "remark_wait",
                        })
                        continue
                    _add_dir(sp, False, intent)
                elif is_sun_dir and not is_sunday:
                    # 工作室规矩：「周末 / 星期天 / 周日」留着星期天发，周六及平时静默跳过不误发也不打扰
                    continue
                elif not sub_md:
                    # 无日期文件夹智能分流（方案 B）：
                    # - 明显敷衍名（如 1 / 2 / 新建文件夹 / aaa / 今天 / 未改比例）且近 48 小时新入盘有未发片 → 自动收编发布
                    # - 含待审核/处理中/别动等等待词 → 记入 waiting_folders 绝不误发
                    # - 含原片/存货/备用/明天/不能用等红线词 → 静默忽略
                    # - 其他不认识的怪名 → 绝不擅自发，静默提示卡片让用户一键加入或改名成今天
                    cu = FI.classify_undated_folder(sub, day_iso=day_iso)
                    if cu["kind"] == "ignore":
                        continue
                    fk = os.path.normcase(os.path.abspath(sp))
                    if fk in seen_dir_keys:
                        continue
                    stab = FI.check_folder_stability(sp, min_age_sec=0.0, now=now_ts)
                    if not stab["video_paths"]:
                        continue
                    act_ts = FI.folder_activity_ts(sp, stab["video_paths"])
                    if act_ts <= 0:
                        continue
                    today_iso_real = bj_now().strftime("%Y-%m-%d")
                    if now_ts is not None:
                        ref_end = float(now_ts)
                    elif day_iso == today_iso_real:
                        ref_end = time.time()
                    else:
                        try:
                            ref_end = datetime.strptime(day_iso + " 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ).timestamp()
                        except ValueError:
                            ref_end = time.time()
                    # 近 48 小时入盘活跃窗口（覆盖昨晚拷进来准备今天发 + 今天新拷进来的，挡掉陈年旧夹）
                    age_sec = ref_end - act_ts
                    if age_sec < -6 * 3600 or age_sec > 48 * 3600:
                        continue
                    unsent_cnt = 0
                    for vp in stab["video_paths"]:
                        try:
                            if not rec.blocked(vp):
                                unsent_cnt += 1
                        except Exception:
                            unsent_cnt += 1
                    if unsent_cnt <= 0:
                        continue
                    if cu["kind"] == "wait":
                        waiting_folders.append({
                            "account": nick, "folder_name": sub, "path": sp,
                            "reason": cu["reason"], "kind": "remark_wait",
                        })
                        continue
                    if cu["kind"] == "casual":
                        _add_dir(sp, False, {
                            "action": "ready",
                            "expected_count": cu["expected_count"],
                            "needs_vertical_hint": cu["needs_vertical_hint"],
                            "priority": cu["priority"],
                            "reason": cu["reason"],
                            "source": "casual",
                        })
                        casual_adopted.append({
                            "account": nick, "folder_name": sub, "path": sp,
                            "video_count": unsent_cnt, "reason": cu["reason"],
                        })
                        continue
                    if watch is not None and fk in watch.reported_undated:
                        continue
                    undated_discovered.append({
                        "account": nick, "folder_name": sub, "path": sp, "video_count": unsent_cnt,
                    })

            # 账号根目录直接散放的新视频（同事懒得建文件夹，直接把视频丢在账号根目录下，如 国漫趣谈\*.mp4）
            ak_root = os.path.normcase(os.path.abspath(acc_dir))
            if ak_root not in seen_dir_keys:
                stab_r = FI.check_folder_stability(acc_dir, min_age_sec=0.0, now=now_ts)
                if stab_r["video_paths"]:
                    today_iso_real = bj_now().strftime("%Y-%m-%d")
                    if now_ts is not None:
                        ref_end_r = float(now_ts)
                    elif day_iso == today_iso_real:
                        ref_end_r = time.time()
                    else:
                        try:
                            ref_end_r = datetime.strptime(day_iso + " 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ).timestamp()
                        except ValueError:
                            ref_end_r = time.time()
                    fresh_unsent = 0
                    for vp in stab_r["video_paths"]:
                        try:
                            st_v = os.stat(vp)
                            vt = max(float(st_v.st_mtime or 0.0), float(st_v.st_ctime or 0.0))
                            age_v = ref_end_r - vt
                            if age_v < -6 * 3600 or age_v > 48 * 3600:
                                continue
                        except OSError:
                            continue
                        try:
                            if not rec.blocked(vp):
                                fresh_unsent += 1
                        except Exception:
                            fresh_unsent += 1
                    if fresh_unsent > 0:
                        _add_dir(acc_dir, False, {
                            "action": "ready",
                            "expected_count": None,
                            "needs_vertical_hint": False,
                            "priority": False,
                            "reason": "账号根目录散放新视频",
                            "source": "root_loose",
                            "_ref_end": ref_end_r,
                        })
                        casual_adopted.append({
                            "account": nick, "folder_name": "(账号根目录散放)", "path": acc_dir,
                            "video_count": fresh_unsent, "reason": "账号根目录直接散放的新视频",
                        })

        # 时效性文件夹（如 11.28时效性）排最前优先发，防止超时过期
        cand_dirs.sort(key=lambda x: (0 if x[2].get("priority") else 1))

        acc_ready: list[apisrc.ApiVideo] = []
        acc_waiting = any(w["account"] == nick for w in waiting_folders)
        for d_path, is_explicit, intent in cand_dirs:
            sub_name = os.path.basename(d_path)
            stab = FI.check_folder_stability(d_path, min_age_sec=(min_age if check_stability else 0.0), now=now_ts)
            if check_stability and not stab["stable"]:
                waiting_folders.append({
                    "account": nick, "folder_name": sub_name, "path": d_path,
                    "reason": stab["reason"], "kind": "unstable",
                })
                acc_waiting = True
                continue

            # 过滤已发/阻塞的，以及值守期间已经拦过且文件没变化的异常片
            raw_vids = apisrc._videos_in(d_path, nick, md)
            pending_vids = []
            is_root_loose = (intent.get("source") == "root_loose")
            ref_end_loose = float(intent.get("_ref_end") or 0.0)
            for v in raw_vids:
                if is_root_loose and ref_end_loose > 0:
                    try:
                        st_v = os.stat(v.path)
                        vt = max(float(st_v.st_mtime or 0.0), float(st_v.st_ctime or 0.0))
                        age_v = ref_end_loose - vt
                        if age_v < -6 * 3600 or age_v > 48 * 3600:
                            continue
                    except OSError:
                        continue
                try:
                    if rec.blocked(v.path):
                        continue
                except Exception:
                    pass
                if watch is not None:
                    fp_now = _file_fp(v.path)
                    if fp_now is not None and watch.skipped_fingerprints.get(pkey(v.path)) == fp_now:
                        continue
                pending_vids.append(v)

            if not pending_vids:
                continue

            # 数量标注检查（如 11.27(15)）：未凑够则继续巡检；连续 2 次巡检数量未涨则先行发布并提醒
            # 注意：只叠加“已从这个目录里发出去归档的条数”，既不把别的文件夹算进来，也不让发了 9 条剩 1 条重发时被误卡等待
            exp = intent.get("expected_count")
            if watch is not None and exp is not None and not is_explicit:
                try:
                    sent_n = int(rec.sent_in_dir(nick, d_path) or 0) if hasattr(rec, "sent_in_dir") else 0
                except Exception:
                    sent_n = 0
                actual_n = len(raw_vids)
                total_seen = actual_n + sent_n
                fk = os.path.normcase(os.path.abspath(d_path))
                if total_seen < exp:
                    prev_n, stag = watch.count_tracker.get(fk, (-1, 0))
                    if prev_n == total_seen:
                        stag += 1
                    else:
                        stag = 0
                    watch.count_tracker[fk] = (total_seen, stag)
                    if stag < 2:
                        waiting_folders.append({
                            "account": nick, "folder_name": sub_name, "path": d_path,
                            "reason": (
                                f"文件夹标明 {exp} 条，当前已发 {sent_n} 条、夹内 {actual_n} 条（已等 {stag}/2 轮），继续等齐"
                                if sent_n else
                                f"文件夹标明 {exp} 条，当前只有 {actual_n} 条（已等 {stag}/2 轮），继续等齐"
                            ),
                            "kind": "count_wait",
                        })
                        acc_waiting = True
                        continue
                    count_notes.append(f"[{nick}] {sub_name} 标 {exp} 条实际 {total_seen} 条（连续 2 轮未涨，已先行处理）")
                    watch.count_tracker.pop(fk, None)
                else:
                    watch.count_tracker.pop(fk, None)

            acc_ready.extend(pending_vids)

        if acc_ready:
            ready_by_nick[nick] = acc_ready
            ready_videos.extend(acc_ready)
        elif not acc_waiting:
            missing_accounts.append(nick)

    return {
        "ready_videos": ready_videos,
        "ready_by_nick": ready_by_nick,
        "waiting_folders": waiting_folders,
        "undated_discovered": undated_discovered,
        "casual_adopted": casual_adopted,
        "count_notes": count_notes,
        "done_accounts": done_accounts,
        "missing_accounts": missing_accounts,
        "peer_locked_accounts": peer_locked_accounts,
        "sent_today": sent_today,
    }


def prepare(
    st,
    rec,
    day: str = "",
    accounts: list[str] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """只读预演：快速扫描今天 16 个号待发情况（含备注理解，能识别「正在处理」等等待中目录），返回确认卡片数据。"""
    deps = deps or {}
    from .assistant import parse_day
    day_iso = parse_day(day, deps.get("today_fn"))
    md = _day_to_md(day_iso)

    accs = [a for a in _load_enabled_api_accounts(deps) if _match_nick_filter(str(a.get("nick") or ""), accounts)]
    scan = _scan_smart_folders(st, rec, accs, md, day_iso, watch=None, check_stability=False, deps=deps, respect_scope=not bool(accounts))
    sent_today = scan["sent_today"]

    ready_accounts = []
    total_estimated = 0
    for a in accs:
        nick = str(a.get("nick") or "")
        pending = scan["ready_by_nick"].get(nick) or []
        if not pending:
            continue
        left = plan.left_today(rec, st, nick, day=day_iso, sent=sent_today)
        est = min(len(pending), left) if left is not None else len(pending)
        folder_names = sorted({os.path.basename(v.folder) for v in pending if v.folder})
        ready_accounts.append({
            "account": nick,
            "folder_name": " / ".join(folder_names[:2]),
            "pending_count": len(pending),
            "quota_left": left,
            "estimated_run": est,
        })
        total_estimated += est

    chk = check_summary(st)
    # 即使此刻盘里还没到货，开启「全天值守」依然可以启动并等待同事放视频！
    has_unfilled = bool(ready_accounts or scan["waiting_folders"] or scan["missing_accounts"])
    return {
        "day_iso": day_iso,
        "md": md,
        "accounts_filter": list(accounts or []),
        "ready_accounts": ready_accounts,
        "waiting_folders": scan["waiting_folders"],
        "casual_adopted": scan.get("casual_adopted") or [],
        "undated_discovered": scan.get("undated_discovered") or [],
        "missing_accounts": scan["missing_accounts"],
        "done_accounts": scan["done_accounts"],
        "ready_count": len(ready_accounts),
        "total_estimated": total_estimated,
        "checks": chk,
        "can_start": bool(accs) and (total_estimated > 0 or has_unfilled),
        "can_start_once": total_estimated > 0,
        "reason_cannot_start": (
            "" if (bool(accs) and has_unfilled) else (
                "没有找到已启用的 16 个号账号。" if not accs else
                "今天所有 16 个号都已经发满规定条数啦 ✓"
            )
        ),
    }


def _clean_emptied_dirs(st, pub_dirs: dict[str, dict]) -> list[str]:
    """清理本次发布后已发空的日期 / 手选 / 敷衍 / 周末文件夹及直属空竖屏夹（含 .meowload / 结尾原片 / 竖屏\\结尾原片 / Thumbs.db / 残留封面）。"""
    roots = {os.path.normcase(os.path.abspath(r)) for r in (st.get("api_roots") or apisrc.DEFAULT_ROOTS)}
    acc_dirs = {
        os.path.normcase(os.path.abspath(p))
        for ps in apisrc.account_folder_list(st.get("api_roots") or apisrc.DEFAULT_ROOTS).values()
        for p in ps
    }
    picked = {
        os.path.normcase(os.path.abspath(p))
        for m in (st.get("api_picked") or {}).values()
        for p in (m or {}).values()
        if p
    }
    # 若发的是「日期夹\\竖屏\\xxx.mp4」，必须把上一级真正的日期/敷衍夹也纳入清理，否则发空后永远剩一个空日期夹
    cand_dirs: dict[str, dict] = {}
    for d, acc in list(pub_dirs.items()):
        if not d:
            continue
        cand_dirs[d] = acc
        if os.path.basename(d.rstrip("\\/")) == vertical.VERT_DIR:
            parent_d = os.path.dirname(d.rstrip("\\/"))
            if parent_d:
                cand_dirs.setdefault(parent_d, acc)

    removed: list[str] = []
    # 先清更深层（如账号根目录下的 竖屏），再清外层日期/敷衍夹
    for d, acc in sorted(cand_dirs.items(), key=lambda kv: len(kv[0]), reverse=True):
        key = os.path.normcase(os.path.abspath(d))
        if key in roots or key in acc_dirs or not os.path.isdir(d):
            continue
        parent_key = os.path.normcase(os.path.dirname(os.path.abspath(d)))
        if parent_key in roots:
            continue
        base_d = os.path.basename(d)
        is_direct_vert = (base_d == vertical.VERT_DIR and parent_key in acc_dirs)
        is_casual = FI.classify_undated_folder(base_d, day_iso=plan.today())["kind"] == "casual"
        is_sun = FI.is_sunday_folder(base_d)[0]
        if not (
            apisrc.date_key(base_d)
            or FI.parse_date_and_remark(base_d)[0]
            or key in picked
            or is_casual
            or is_sun
            or is_direct_vert
        ):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        paths = [os.path.join(d, x) for x in names]
        if any(os.path.splitext(x)[1].lower() in apisrc.VIDEO_EXTS and os.path.isfile(os.path.join(d, x)) for x in names):
            continue
        subdirs = [p for p in paths if os.path.isdir(p)]
        vert_subs: list[str] = []
        keep_sub = False
        for sp in subdirs:
            sn = os.path.basename(sp)
            if apisrc.is_removable_subdir(sn):
                continue
            if sn == vertical.VERT_DIR and apisrc.is_cleanable_vert_dir(sp):
                vert_subs.append(sp)
                continue
            try:
                if os.listdir(sp):
                    keep_sub = True
                    break
            except OSError:
                keep_sub = True
                break
        if keep_sub:
            continue
        files = [p for p in paths if os.path.isfile(p)]
        rest = [p for p in files if not apisrc.is_junk_file(os.path.basename(p))]
        junk = [p for p in files if os.path.basename(p).lower() in apisrc.JUNK_FILES]
        if len(rest) + len(junk) != len(files):
            continue  # 下载/转码临时文件可能仍在写入
        try:
            dest = apisrc.archive_dir(st, "", acc)
            for vp_sub in vert_subs:
                v_dest = os.path.join(dest, vertical.VERT_DIR)
                for vn in list(os.listdir(vp_sub)):
                    vfp = os.path.join(vp_sub, vn)
                    if os.path.splitext(vn)[1].lower() in apisrc.VIDEO_EXTS:
                        raise OSError("清理期间有新视频写入，保留目录")
                    if os.path.isfile(vfp) and not apisrc.is_junk_file(vn):
                        plan.move_noclobber(vfp, v_dest)
            for p in rest:
                plan.move_noclobber(p, dest)
            for p in junk:
                os.remove(p)
            for sp in subdirs:
                if apisrc.is_removable_subdir(os.path.basename(sp)):
                    shutil.rmtree(sp)  # 仅显式列出的备份、缓存
                    continue
                if sp in vert_subs:
                    for child in os.scandir(sp):
                        if child.is_dir(follow_symlinks=False):
                            if apisrc.is_removable_subdir(child.name):
                                shutil.rmtree(child.path)
                            else:
                                os.rmdir(child.path)
                        elif child.name.lower() in apisrc.JUNK_FILES:
                            os.remove(child.path)
                os.rmdir(sp)  # 共享盘可能刚写入新素材，非空即保留
            os.rmdir(d)
            removed.append(d)
        except OSError:
            continue
    return removed


_LOCAL_CHK_FF_SEM = threading.Semaphore(2)


def _check_video_issues(
    v: apisrc.ApiVideo,
    st,
    flags: dict[str, bool],
    ff: str,
    words,
    deps: dict,
    stopped: Callable[[], bool] | None,
) -> tuple[dict, list[str], bool, dict | None]:
    """对单条视频执行检查（严格按设置 6 项开关）。
    返回 (checks_dict, blocking_reasons, needs_vertical, outro_cut_plan)。
    横屏/偏方、话题格式、可安全剪切的头像片尾卡片都会走自动修复，不放进 blocking_reasons。
    2026-12-24: 所有落在本机跑的 FFmpeg 检查均经 _LOCAL_CHK_FF_SEM(2) 限流，防止 12 路并发把主机 CPU/SMB 打满卡死；
    派给远程 5 台子端和问阿里百炼的 IO 依然全并发不阻塞。"""
    check_one_fn = deps.get("check_one_fn", checks.check_one)
    if check_one_fn is checks.check_one:
        with _LOCAL_CHK_FF_SEM:
            c = check_one_fn(v, words, ff)
    else:
        c = check_one_fn(v, words, ff)
    v.checks = c
    reasons: list[str] = []

    if c.get("bad_read"):
        reasons.append("视频打不开/文件损坏")
        return c, reasons, False, None

    if c.get("platform") and not (words is not None and len(words) == 0):
        # 2026-12-30: 含平台词的 #话题 或正文平台词一律在③步自动处理（AI 区分真平台与「虎牙」类普通词，
        # 真平台改写或直接删掉），绝不因平台词把视频拦停！
        body_hits = titleclean.body_platform_hits(v.title, words)
        if body_hits:
            ai_cfg = aiconf.text(st, str(st.get("topic_model") or aiconf.TEXT_MODEL))
            res_t, _hits, kept_non_plat = titleclean.resolve_platform_title(
                v.title, ai_cfg, words=words,
                cache_path=deps.get("platform_cache_path"),
                post=deps.get("platform_ai_post"),
            )
            if kept_non_plat:
                c["_platform_kept"] = True
            elif res_t:
                c["_platform_fixed"] = res_t

    wr = titleclean.warn_remark_problem(v.title)
    if wr:
        reasons.append(wr)

    ad = titleclean.ad_problem(v.account, v.title)
    if ad:
        reasons.append(ad)

    td = titledate.problem(v.account, v.title)
    if td:
        reasons.append(td)

    if wmstore.blocks(c.get("wm")):
        reasons.append("检测到水印")
    if wmstore.blocks(c.get("ads")):
        reasons.append("检测到口播广告")

    # 1) 超过 10 分钟（按设置 long_check）
    if flags.get("long_check", True):
        lp = longcheck.problem(v.account, v.title, c.get("dur"))
        if lp:
            reasons.append(f"超过10分钟({longcheck.fmt_dur(c.get('dur'))})")

    duration = float(c.get("dur") or 0) or 1.0
    # 2) 视频模糊（按设置 sharp_check）
    if flags.get("sharp_check", True) and not (stopped and stopped()):
        s_res = sharp.STORE.get(v.path)
        if s_res is None:
            s_fn = deps.get("sharp_check_fn", sharp.check)
            try:
                if s_fn is sharp.check:
                    with _LOCAL_CHK_FF_SEM:
                        s_res = sharp.STORE.put(v.path, s_fn(v.path, ff, duration, stop=stopped))
                else:
                    s_res = sharp.STORE.put(v.path, s_fn(v.path, ff))
            except Exception as exc:
                s_res = None
                aplog.write("②检查", f"清晰度检查失败：{v.title} ({type(exc).__name__})", level="WARN", account=v.account)
        if s_res and sharp.flagged(s_res):
            reasons.append("画面模糊")

    # 3) 字幕被裁（按设置 crop_check）
    _whub_chk = deps.get("worker_hub") or worker_hub.active_hub()
    if flags.get("crop_check", True) and not (stopped and stopped()):
        cr_res = wmstore.CROP.get(v.path)
        if cr_res is None and (deps.get("crop_check_fn") or aiconf.vision(st).key):
            cr_fn = deps.get("crop_check_fn", cropcheck.check)
            try:
                pre_c = None
                if cr_fn is cropcheck.check and _whub_chk is not None:
                    _w_c = _whub_chk.pick_worker(v.account, "extract_frames", st)
                    if _w_c:
                        try:
                            _d_c, pre_c = _whub_chk.run_extract_frames(
                                st, v.path, mode="crop", dur=float(c.get("dur") or 0),
                                account=v.account, title=v.title, worker_id=_w_c, stopped=stopped,
                            )
                        except Exception:
                            pre_c = None
                if cr_fn is cropcheck.check and pre_c is not None:
                    cr_res = wmstore.CROP.put(v.path, cropcheck.check(v.path, ff, float(c.get("dur") or 0) or 1.0, aiconf.vision(st), pre_frames=pre_c))
                elif cr_fn is cropcheck.check:
                    with _LOCAL_CHK_FF_SEM:
                        cr_res = wmstore.CROP.put(v.path, cr_fn(v.path, ff, duration, aiconf.vision(st), stop=stopped))
                else:
                    cr_res = wmstore.CROP.put(v.path, cr_fn(v.path, aiconf.vision(st), ff))
            except Exception as exc:
                cr_res = None
                aplog.write("②检查", f"字幕检查失败：{v.title} ({type(exc).__name__})", level="WARN", account=v.account)
        if cr_res and wmstore.blocks(cr_res):
            reasons.append("字幕被裁")

    # 4) 头像片尾卡片（按设置 outro_check；命中后交给阶段③自动剪掉并记录到战报抽检卡片组）
    outro_plan: dict | None = None
    if flags.get("outro_check", True) and not (stopped and stopped()):
        ou_res = wmstore.OUTRO.get(v.path)
        if ou_res is None and (deps.get("outro_check_fn") or aiconf.vision(st).key):
            ou_fn = deps.get("outro_check_fn", outrocheck.check)
            try:
                pre_o = None
                if ou_fn is outrocheck.check and _whub_chk is not None:
                    _w_o = _whub_chk.pick_worker(v.account, "extract_frames", st)
                    if _w_o:
                        try:
                            _d_o, pre_o = _whub_chk.run_extract_frames(
                                st, v.path, mode="outro", dur=float(c.get("dur") or 0),
                                account=v.account, title=v.title, worker_id=_w_o, stopped=stopped,
                            )
                        except Exception:
                            pre_o = None
                if ou_fn is outrocheck.check and pre_o is not None:
                    ou_res = wmstore.OUTRO.put(v.path, outrocheck.check(v.path, ff, float(c.get("dur") or 0) or 1.0, aiconf.vision(st), pre_frames=pre_o))
                elif ou_fn is outrocheck.check:
                    with _LOCAL_CHK_FF_SEM:
                        ou_res = wmstore.OUTRO.put(v.path, ou_fn(v.path, ff, duration, aiconf.vision(st), stop=stopped))
                else:
                    ou_res = wmstore.OUTRO.put(v.path, ou_fn(v.path, aiconf.vision(st), ff))
            except Exception as exc:
                ou_res = None
                aplog.write("②检查", f"片尾检查失败：{v.title} ({type(exc).__name__})", level="WARN", account=v.account)
        if ou_res and wmstore.blocks(ou_res):
            hits = list(ou_res.get("hits") or [])
            st_sec = float((hits[0] or {}).get("start") or 0) if hits else 0.0
            if st_sec >= 1.0:
                outro_plan = {
                    "start": st_sec,
                    "reason": str((hits[0] or {}).get("reason") or (hits[0] or {}).get("kind") or "头像片尾卡片"),
                    "shot": str(ou_res.get("shot") or ""),
                    "hits": hits,
                }
            else:
                reasons.append("结尾有头像片尾卡片(剪点太靠前，请人工确认)")

    # 5) 声音检查（按设置 audio_check）
    if flags.get("audio_check", True) and not (stopped and stopped()):
        au_res = audiocheck.STORE.get(v.path)
        if au_res is None:
            au_fn = deps.get("audio_check_fn", audiocheck.check)
            try:
                rem_au = None
                if au_fn is audiocheck.check and _whub_chk is not None and c.get("has_audio") is not False:
                    _w_a = _whub_chk.pick_worker(v.account, "audio_check", st)
                    if _w_a:
                        try:
                            rem_au = _whub_chk.run_audio_check(
                                st, v.path, dur=float(c.get("dur") or 0), has_audio=c.get("has_audio"),
                                account=v.account, title=v.title, worker_id=_w_a, stopped=stopped,
                            )
                        except Exception:
                            rem_au = None
                if rem_au is not None:
                    au_res = audiocheck.STORE.put(v.path, rem_au)
                elif au_fn is audiocheck.check:
                    with _LOCAL_CHK_FF_SEM:
                        au_res = audiocheck.STORE.put(v.path, au_fn(v.path, ff, has_audio=c.get("has_audio"), dur=c.get("dur")))
                else:
                    au_res = audiocheck.STORE.put(v.path, au_fn(v.path, ff, has_audio=c.get("has_audio"), dur=c.get("dur")))
            except Exception:
                au_res = None
        if au_res and audiocheck.flagged(au_res):
            reasons.append(audiocheck.text(au_res) or "没有声音")

    # 6) 串游戏本地关键词（标题里明明白白写了别的游戏名）
    gw = gamecheck.alien(v.account, v.title)
    if gw:
        own_g = gamecheck.account_game(v.account)
        reasons.append(f"标题提到《{gw}》（不是《{own_g}》）" if own_g else f"标题提到《{gw}》")

    needs_vert = bool(c.get("landscape") or c.get("squarish"))
    return c, reasons, needs_vert, outro_plan


class _StreamPublisher:
    """高考交卷式流式发布器（用户 2026-12-15）：
    阶段③预处理（改名 / 转竖屏 / 剪片尾）每完成 1 条视频，立刻 feed(v) 推进对应账号的发布队列，
    与还在进行的转竖屏 / 剪片尾并行上传，不必等整批或整号全部处理完再开传。
    严格守住：api_threads（并发账号上限）、api_per_acc（单号滑动窗口）、全局 upload_sem=8、
    每日规定条数闸、原子防重发锁、单号发布间隔与致命密钥熔断。"""

    def __init__(
        self,
        st,
        rec,
        day_iso: str,
        accs_by_nick: dict[str, dict],
        nicks: list[str],
        expected_total: int,
        pub_dirs: dict[str, dict],
        on_progress: Callable[[str], None] | None,
        stopped: Callable[[], bool] | None,
        deps: dict,
        stage_prefix: str = "④/⑥ 自动发布",
        acc_state: dict[str, dict[str, Any]] | None = None,
        state_lock: threading.Lock | None = None,
    ):
        self.st = st
        self.rec = rec
        self.day_iso = day_iso
        self.accs_by_nick = accs_by_nick
        self.pub_dirs = pub_dirs
        self.on_progress = on_progress
        self.stopped = stopped
        self.deps = deps
        self.stage_prefix = stage_prefix
        self.acc_state = acc_state

        self.gap = max(0, int(deps.get("api_interval", st.get("api_interval", 5)) or 0))
        self.par = max(1, int(deps.get("api_threads", st.get("api_threads", 1)) or 1))
        self.per_acc = max(1, int(deps.get("api_per_acc", st.get("api_per_acc", 1)) or 1))
        self.cmode = str(st.get("api_cover") or "原样")
        self.make_client = deps.get("make_client") or (lambda a: omapi.Client(a["client_id"], apiacc.unseal(a["secret"])))
        self.cover_upload_fn = deps.get("cover_upload_fn", omcover.upload)
        self.autocover_fn = deps.get("autocover_fn", autocover.pick)
        self.sleep_fn = deps.get("sleep_fn", time.sleep)
        self.stage_tag = stage_prefix.split(" ")[0] if " " in stage_prefix else "④发布"
        self.stage_short = "自动补发" if "补发" in stage_prefix else "发布中"

        self.cap_of: dict[str, int | None] = {}
        self.published: list[dict[str, Any]] = []
        self.failed: list[dict[str, Any]] = []
        self.unsure: list[dict[str, Any]] = []
        self.quota_skipped: list[dict[str, Any]] = []
        self.key_errors: list[dict[str, Any]] = []

        self.slock = state_lock or threading.Lock()
        self.upsem = threading.Semaphore(8)
        self.acc_sem = threading.Semaphore(max(1, min(self.par, max(1, len(nicks)))))
        self.expected_total = [max(0, int(expected_total))]
        self.started_cnt = [0]
        self.done_cnt = [0]
        self.lan_broken = threading.Event()

        self._cond = threading.Condition()
        self._closed = False
        self._queues: dict[str, deque[apisrc.ApiVideo]] = {}
        self._halted: dict[str, str] = {}
        self._init_err: dict[str, str] = {}
        self._threads: list[threading.Thread] = []

        uniq_nicks = list(dict.fromkeys(nicks))
        for nk in uniq_nicks:
            self._init_cap(nk)
            self._queues[nk] = deque()

        if self.expected_total[0] > 0:
            _emit_task({"op": "phase", "stage_idx": 4, "label": self.stage_short, "done": 0, "total": self.expected_total[0], "unit": "条"}, deps)

        for nk in uniq_nicks:
            t = threading.Thread(target=self._acc_worker, args=(nk,), daemon=True, name=f"ap-pub-{nk}")
            self._threads.append(t)
            t.start()

    def _init_cap(self, nick: str):
        if nick in self.cap_of:
            return
        if self.st.get("quota_open", False) or plan.is_free(self.st, nick):
            self.cap_of[nick] = None
        else:
            q = plan.quota_on(self.st, nick, self.day_iso)
            self.cap_of[nick] = q if q else None

    def _upd_acc(self, nick: str, **kw):
        if self.acc_state is None:
            return
        with self.slock:
            cur = self.acc_state.setdefault(nick, {
                "account": nick, "status": "running", "stage": self.stage_short,
                "sent": 0, "target": 0, "ready_count": 0, "detail": "",
                "skipped": 0, "outro_cut": 0, "failed": 0,
            })
            if "sent_delta" in kw:
                cur["sent"] = int(cur.get("sent") or 0) + int(kw.pop("sent_delta"))
            if "fail_delta" in kw:
                cur["failed"] = int(cur.get("failed") or 0) + int(kw.pop("fail_delta"))
            cur.update(kw)
            snap = dict(cur)
        _emit_acc(snap, self.deps)

    def _is_closed(self) -> bool:
        with self._cond:
            return self._closed

    def is_account_halted(self, nick: str) -> bool:
        """某号已经触发密钥失效 / 满额 / 配置异常时返回 True，上游预处理可跳过该号剩余转竖屏省显卡。"""
        if self.lan_broken.is_set() or (self.stopped and self.stopped()):
            return True
        with self._cond:
            return nick in self._halted

    def drop_one(self):
        """上游某条视频在转竖屏/剪片尾失败或因该号熔断被跳过，不进入发布队列时同步调小总计。"""
        with self.slock:
            if self.expected_total[0] > 0:
                self.expected_total[0] -= 1
            tot = self.expected_total[0]
            dn = self.done_cnt[0]
        _emit_task({"op": "phase", "stage_idx": 4, "label": self.stage_short, "done": dn, "total": tot, "unit": "条"}, self.deps)

    def feed(self, v: apisrc.ApiVideo):
        """把 1 条已经处理好（改名/转竖屏/剪片尾完成）的视频立刻推进该号发布队列。"""
        nick = v.account
        halted_kind = ""
        err_s = ""
        with self._cond:
            halted_kind = self._halted.get(nick, "")
            if halted_kind == "init_err":
                err_s = self._init_err.get(nick, "账号初始化失败")
            elif not halted_kind:
                if nick not in self._queues:
                    self._init_cap(nick)
                    self._queues[nick] = deque()
                    t = threading.Thread(target=self._acc_worker, args=(nick,), daemon=True, name=f"ap-pub-{nick}")
                    self._threads.append(t)
                    t.start()
                self._queues[nick].append(v)
                self._cond.notify_all()
                return
        # 绝不在持有 _cond 时再拿 slock，避免任何锁顺序交叉
        if halted_kind == "quota":
            with self.slock:
                self.quota_skipped.append({"account": nick, "title": v.title})
        elif halted_kind == "init_err":
            with self.slock:
                self.failed.append({"account": nick, "title": v.title, "error": err_s})
            self._upd_acc(nick, fail_delta=1)

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait(self) -> dict[str, Any]:
        self.close()
        for t in list(self._threads):
            t.join()
        return {
            "published": self.published, "failed": self.failed, "unsure": self.unsure,
            "quota_skipped": self.quota_skipped, "key_errors": self.key_errors,
        }

    def _pop_nowait(self, nick: str) -> apisrc.ApiVideo | None:
        with self._cond:
            q = self._queues.get(nick)
            return q.popleft() if q else None

    def _drain_queue(self, nick: str) -> list[apisrc.ApiVideo]:
        with self._cond:
            q = self._queues.get(nick)
            if not q:
                return []
            out = list(q)
            q.clear()
            return out

    def _set_halted(self, nick: str, kind: str, init_err: str = ""):
        with self._cond:
            self._halted[nick] = kind
            if init_err:
                self._init_err[nick] = init_err
            self._cond.notify_all()

    def _acquire_acc_slot(self) -> bool:
        while True:
            if (self.stopped and self.stopped()) or self.lan_broken.is_set():
                return False
            if self.acc_sem.acquire(timeout=0.2):
                return True

    def _acc_worker(self, nick: str):
        # 1) 等这个号至少收到 1 条就绪视频再初始化客户端（若整号在阶段③全失败则干净退出）
        while True:
            with self._cond:
                if (self.stopped and self.stopped()) or self.lan_broken.is_set():
                    return
                if self._queues.get(nick):
                    break
                if self._closed:
                    return
                self._cond.wait(timeout=0.25)

        a = self.accs_by_nick.get(nick)
        if not a:
            err_s = "找不到账号配置"
            self._set_halted(nick, "init_err", err_s)
            rem = self._drain_queue(nick)
            with self.slock:
                for v in rem:
                    self.failed.append({"account": nick, "title": v.title, "error": err_s})
            self._upd_acc(nick, status="error", stage="配置异常", detail=err_s, fail_delta=len(rem))
            return
        try:
            cat = int(a.get("category"))
        except (TypeError, ValueError):
            err_s = f"账号分类无效({a.get('category')!r})"
            self._set_halted(nick, "init_err", err_s)
            rem = self._drain_queue(nick)
            with self.slock:
                for v in rem:
                    self.failed.append({"account": nick, "title": v.title, "error": err_s})
            self._upd_acc(nick, status="error", stage="配置异常", detail="账号分类无效", fail_delta=len(rem))
            return
        try:
            cl = self.make_client(a)
        except Exception as e:
            err_s = f"账号密钥初始化失败:{e}"
            self._set_halted(nick, "init_err", err_s)
            rem = self._drain_queue(nick)
            with self.slock:
                for v in rem:
                    self.failed.append({"account": nick, "title": v.title, "error": err_s})
                self.key_errors.append({"account": nick, "error": err_s})
            self._upd_acc(nick, status="error", stage="密钥失效", detail=err_s[:50], fail_delta=len(rem))
            return

        gap = self.gap
        per_acc = self.per_acc
        last_ts = [0.0]
        pub_lock = threading.Lock()
        pub_last = [0.0]
        pub_pace = (min(float(gap), max(1.0, float(gap) / per_acc)) if (gap > 0 and per_acc > 1) else 0.0)
        sent_attempts = [0]
        okc = [0]
        need_acc = plan.left_today(self.rec, self.st, nick, day=plan.today()) if per_acc > 1 else None

        def _wait_gap() -> bool:
            if gap <= 0 or last_ts[0] <= 0:
                return True
            rem_t = (last_ts[0] + gap) - time.time()
            while rem_t > 0:
                if (self.stopped and self.stopped()) or self.lan_broken.is_set():
                    return False
                self.sleep_fn(min(0.25, rem_t))
                rem_t = (last_ts[0] + gap) - time.time()
            return not ((self.stopped and self.stopped()) or self.lan_broken.is_set())

        def _send_one(v: apisrc.ApiVideo) -> str:
            if (self.stopped and self.stopped()) or self.lan_broken.is_set():
                return "stop"
            try:
                if self.rec.blocked(v.path):
                    return "skip"
            except LanError as e:
                self.lan_broken.set()
                with self.slock:
                    self.failed.append({"account": nick, "title": v.title, "error": f"连不上局域网主机({e})"})
                self._upd_acc(nick, status="error", stage="网络异常", detail=f"连不上局域网主机({e})", fail_delta=1)
                return "stop"

            left_now = plan.left_today(self.rec, self.st, nick, day=plan.today())
            if left_now == 0:
                with self.slock:
                    self.quota_skipped.append({"account": nick, "title": v.title})
                return "quota"

            with self.slock:
                self.started_cnt[0] += 1
                cur_idx = self.started_cnt[0]
                tot_now = max(cur_idx, self.expected_total[0])
            if self.on_progress:
                self.on_progress(f"{self.stage_prefix}（{cur_idx}/{tot_now}）：[{nick}] {v.title[:22]}…")
            self._upd_acc(nick, status="running", stage=self.stage_short, detail=f"正在上传：《{v.title[:22]}》")
            aplog.write(
                self.stage_tag,
                f"开始上传发布（{cur_idx}/{tot_now}）：《{v.title}》",
                level="INFO", account=nick, day_iso=self.day_iso,
            )

            rid: dict[str, Any] = {}

            def begin(vid, _v=v, _rid=rid):
                if pub_pace > 0:
                    with pub_lock:
                        while time.time() < pub_last[0] + pub_pace:
                            if (self.stopped and self.stopped()) or self.lan_broken.is_set():
                                raise omapi.Stopped("停下了")
                            self.sleep_fn(min(0.15, max(0.02, (pub_last[0] + pub_pace) - time.time())))
                        pub_last[0] = time.time()
                # 素材计划可能来自昨天。最后一道额度检查只按北京实际提交日。
                publish_day = plan.today()
                cap = self.cap_of.get(nick)
                if publish_day != self.day_iso and not (self.st.get("quota_open") or plan.is_free(self.st, nick)):
                    cap = plan.quota_on(self.st, nick, publish_day) or None
                got = self.rec.try_begin(_v, f"vid={vid}", day=publish_day, cap=cap)
                if got == -1:
                    raise _QuotaFull()
                if got is None:
                    raise _Taken()
                _rid["id"] = got
                _rid["vid"] = vid

            src = apicover.find(v.path) if self.cmode != "不传" else ""
            if src and (blackcover.is_black(src) or blackcover.is_blurry(src)):
                src = ""
            auto_cov = False
            if not src and self.cmode != "不传":
                try:
                    src = self.autocover_fn(v.path) or ""
                    auto_cov = bool(src)
                except Exception:
                    src = ""
            try:
                cimg = apicover.prepare(src, self.cmode) if src else ""
            except Exception:
                cimg = ""

            try:
                fsize = os.path.getsize(v.path)
            except OSError:
                fsize = 0
            tid_pub = f"pub:{id(v)}:{cur_idx}"
            init_full, init_short, _ = fmt_mb_progress(0, fsize)
            _emit_task({
                "op": "start", "id": tid_pub, "stage": "上传中", "tone": "ok",
                "account": nick, "title": v.title, "metric": init_full, "pct": 0,
            }, self.deps)
            self._upd_acc(nick, status="running", stage=f"上传·{init_short}" if fsize else self.stage_short, detail=f"正在上传：《{v.title[:22]}》")

            try:
                def _sub_log(sub_msg: str, _nk=nick, _v=v, _tid=tid_pub):
                    s = str(sub_msg or "").strip()
                    if not s:
                        return
                    if "排队" in s:
                        _emit_task({
                            "op": "update", "id": _tid, "stage": "排队上传", "tone": "warn",
                            "metric": "等上传通道", "pct": None, "wait_max": 0,
                        }, self.deps)
                        self._upd_acc(_nk, status="running", stage="排队上传", detail=f"排队等通道：《{_v.title[:20]}》")
                    elif "处理" in s or "vid" in s.lower():
                        _emit_task({
                            "op": "update", "id": _tid, "stage": "等平台", "tone": "warn",
                            "metric": "0s / 90s", "pct": 0, "wait_max": 90,
                        }, self.deps)
                        self._upd_acc(_nk, status="running", stage="等平台", detail=f"{s}：《{_v.title[:20]}》")
                    elif "封面" in s:
                        _emit_task({
                            "op": "update", "id": _tid, "stage": "传封面", "tone": "acc",
                            "metric": "上传封面中", "pct": None, "wait_max": 0,
                        }, self.deps)
                        self._upd_acc(_nk, status="running", stage="传封面", detail=f"{s}：《{_v.title[:20]}》")
                    elif "发布" in s:
                        _emit_task({
                            "op": "update", "id": _tid, "stage": "提交发布", "tone": "acc",
                            "metric": "提交中", "pct": None, "wait_max": 0,
                        }, self.deps)
                        self._upd_acc(_nk, status="running", stage="发布中", detail=f"{s}：《{_v.title[:20]}》")
                    else:
                        self._upd_acc(_nk, status="running", stage=s[:8], detail=f"{s}：《{_v.title[:20]}》")

                def _on_up_prog(done_b: int, tot_b: int, _nk=nick, _v=v, _tid=tid_pub):
                    full_s, short_s, pct_v = fmt_mb_progress(done_b, tot_b)
                    _emit_task({
                        "op": "update", "id": _tid, "stage": "上传中", "tone": "ok",
                        "metric": full_s, "pct": pct_v, "wait_max": 0,
                    }, self.deps)
                    self._upd_acc(_nk, status="running", stage=f"上传·{short_s}", detail=f"正在上传 {full_s}：《{_v.title[:18]}》")

                r = None
                _used_worker = ""
                _t_pub0 = time.monotonic()
                _pub_bytes, _pub_res, _pub_kbps, _pub_dur = _video_meta(v.path, v.checks)
                _hub = self.deps.get("worker_hub") or worker_hub.active_hub()
                _wid = _hub.pick_worker(nick, "publish_video", self.st) if (_hub is not None and hasattr(cl, "token")) else None
                if _wid and _hub is not None:
                    _wname = _hub.worker_name(_wid)
                    _cov_pic = ""
                    if cimg and self.cover_upload_fn:
                        _sub_log(f"[{_wname}]传封面")
                        try:
                            _cov_pic = self.cover_upload_fn(cimg)
                        except Exception:
                            _cov_pic = ""
                    _sub_log(f"派给[{_wname}]上传")
                    try:
                        r = _hub.run_publish(
                            self.st, v.path, account=nick, title=v.title.strip(), cat=cat,
                            token_fn=cl.token, aigc="2", self_declare=0, cover_pic=_cov_pic,
                            archive_dir=apisrc.archive_dir(self.st, "", a),
                            worker_id=_wid, before_publish=begin,
                            on_progress=lambda s, _wn=_wname: _sub_log(f"[{_wn}]{s}"),
                            stopped=self.stopped,
                        )
                        _used_worker = r.get("worker_name") or _wname
                    except worker_hub.WorkerLostError as we:
                        aplog.write("④发布", f"子端「{_wname}」离线/退回({we})，自动切回本机发布：《{v.title}》", level="WARN", account=nick, day_iso=self.day_iso)
                        r = None

                if r is None:
                    send_kw: dict[str, Any] = {
                        "stop": self.stopped, "before_publish": begin, "log": _sub_log,
                        "cover": cimg, "cover_upload": self.cover_upload_fn,
                    }
                    if _fn_accepts(cl.send, "on_progress"):
                        send_kw["on_progress"] = _on_up_prog
                    if _fn_accepts(cl.send, "upload_sem"):
                        send_kw["upload_sem"] = self.upsem
                    r = cl.send(v.path, v.title.strip(), cat, **send_kw)
            except omapi.Stopped:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "已停止"}, self.deps)
                apicover.cleanup(cimg, src)
                return "stop"
            except _QuotaFull:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "已满额"}, self.deps)
                apicover.cleanup(cimg, src)
                with self.slock:
                    self.quota_skipped.append({"account": nick, "title": v.title})
                return "quota"
            except LanError as e:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "网络异常"}, self.deps)
                apicover.cleanup(cimg, src)
                self.lan_broken.set()
                with self.slock:
                    self.failed.append({"account": nick, "title": v.title, "path": v.path, "error": f"连不上局域网主机({e})"})
                self._upd_acc(nick, status="error", stage="网络异常", detail=f"连不上局域网主机({e})", fail_delta=1)
                return "stop"
            except _Taken:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "已跳过"}, self.deps)
                apicover.cleanup(cimg, src)
                return "skip"
            except omapi.Unknown as e:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "结果不明"}, self.deps)
                apicover.cleanup(cimg, src)
                keep = f"vid={rid['vid']};" if rid.get("vid") else ""
                if "id" in rid:
                    self.rec.api_finish(rid["id"], "结果不明", keep + str(e))
                else:
                    self.rec.api_result(v, "结果不明", keep + str(e))
                with self.slock:
                    self.unsure.append({"account": nick, "title": v.title, "path": v.path, "error": str(e)[:80]})
                aplog.write("④发布", f"结果不明：《{v.title}》—— {str(e)[:80]}", level="WARN", account=nick, day_iso=self.day_iso)
                aplog.record_event(
                    nick, v.title, "unsure", source="全自动", ok=False, path=v.path,
                    new_bytes=_pub_bytes, orig_res=_pub_res, orig_kbps=_pub_kbps,
                    reason=str(e)[:120], day_iso=self.day_iso,
                )
                self._upd_acc(nick, detail=f"结果不明：《{v.title[:20]}》")
                return "unsure"
            except Exception as e:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "发布失败"}, self.deps)
                apicover.cleanup(cimg, src)
                raw = omapi.redact(str(e))
                if "id" in rid:
                    self.rec.api_finish(rid["id"], "没发成", raw)
                else:
                    self.rec.api_result(v, "没发成", raw)
                is_fatal = bool(getattr(e, "fatal", False))
                with self.slock:
                    self.failed.append({"account": nick, "title": v.title, "path": v.path, "error": raw[:80]})
                    if is_fatal:
                        self.key_errors.append({"account": nick, "error": raw[:100]})
                aplog.write(
                    "④发布",
                    f"{'密钥失效/' if is_fatal else ''}发布失败：《{v.title}》—— {raw[:100]}",
                    level="ERROR", account=nick, day_iso=self.day_iso,
                )
                aplog.record_event(
                    nick, v.title, "fail", source="全自动", ok=False, path=v.path,
                    new_bytes=_pub_bytes, orig_res=_pub_res, orig_kbps=_pub_kbps,
                    reason=raw[:120], day_iso=self.day_iso,
                )
                if is_fatal:
                    self._upd_acc(nick, status="error", stage="密钥失效", detail=f"密钥失效：{raw[:40]}", fail_delta=1)
                    return "fatal"
                self._upd_acc(nick, detail=f"失败：《{v.title[:18]}》", fail_delta=1)
                return "fail"

            apicover.cleanup(cimg, src)
            note = (
                f"article_id={r.get('article_id', '')} vid={r.get('vid', '')}"
                + ("" if r.get("status") == "成功" else "(平台还在处理)")
                + (f";封面{r.get('cover')}" if r.get("cover") else "")
                + (";封面是软件自动挑的一帧" if auto_cov else "")
            )
            try:
                if "id" in rid:
                    self.rec.api_finish(rid["id"], "已发", note)
                else:
                    self.rec.api_result(v, "已发", note)
            except Exception as e:
                _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": "写库失败"}, self.deps)
                with self.slock:
                    self.unsure.append({"account": nick, "title": v.title, "error": f"已发但写库失败:{type(e).__name__}"})
                aplog.write("④发布", f"已发但写库失败：《{v.title}》—— {type(e).__name__}", level="ERROR", account=nick, day_iso=self.day_iso)
                return "unsure"

            try:
                old_dir = os.path.dirname(v.path)
                moved_remote = str(r.get("moved_path") or "")
                if moved_remote and os.path.isfile(moved_remote):
                    new_p = moved_remote
                else:
                    new_p = apisrc.move_published(v.path, apisrc.archive_dir(self.st, "", a))
                v.path = new_p
                with self.slock:
                    self.pub_dirs[old_dir] = a
                    if os.path.basename(old_dir.rstrip("\\/")) == vertical.VERT_DIR:
                        parent_od = os.path.dirname(old_dir.rstrip("\\/"))
                        if parent_od:
                            self.pub_dirs[parent_od] = a
                if "id" in rid:
                    self.rec.mark_moved(rid["id"], new_p)
            except OSError as e:
                aplog.write("④归档", f"视频已发但挪归档失败：《{v.title}》—— {e}", level="WARN", account=nick, day_iso=self.day_iso)

            with self.slock:
                self.published.append({"account": nick, "title": v.title, "path": v.path, "worker": _used_worker or "本机"})
                self.done_cnt[0] += 1
                dn_now = self.done_cnt[0]
                tot_now = max(dn_now, self.expected_total[0])
            _wtag = f"[{_used_worker}] " if _used_worker else ""
            _emit_task({"op": "done", "id": tid_pub, "account": nick, "title": v.title, "summary": f"{_wtag}已发布"}, self.deps)
            _emit_task({"op": "phase", "stage_idx": 4, "label": self.stage_short, "done": dn_now, "total": tot_now, "unit": "条"}, self.deps)
            _pub_elapsed = max(0.1, time.monotonic() - _t_pub0)
            aplog.write(
                self.stage_tag,
                f"{_wtag}发布成功：《{v.title}》（article_id={r.get('article_id', '')}）",
                level="OK", account=nick, day_iso=self.day_iso,
            )
            aplog.record_event(
                nick, v.title, "publish", source="全自动", ok=True, path=v.path,
                new_bytes=_pub_bytes, orig_res=_pub_res, orig_kbps=_pub_kbps,
                worker=_used_worker or "本机", elapsed_sec=_pub_elapsed,
                article_id=str(r.get("article_id") or ""), day_iso=self.day_iso,
            )
            self._upd_acc(nick, status="running", stage=self.stage_short, detail=f"已发：《{v.title[:22]}》", sent_delta=1)
            return "ok"

        # 2) 流式消费主循环：有就绪片就抢账号并发槽发，队列暂时空了立刻让出槽位给其他有片的号
        halted = ""
        while True:
            with self._cond:
                if (self.stopped and self.stopped()) or self.lan_broken.is_set():
                    return
                if not self._queues.get(nick):
                    if self._closed:
                        return
                    self._cond.wait(timeout=0.25)
                    continue
            if not self._acquire_acc_slot():
                return
            try:
                if per_acc <= 1:
                    while not halted and not (self.stopped and self.stopped()) and not self.lan_broken.is_set():
                        v = self._pop_nowait(nick)
                        if v is None:
                            break
                        left_acc = plan.left_today(self.rec, self.st, nick, day=plan.today())
                        if left_acc == 0:
                            halted = "quota"
                            with self.slock:
                                self.quota_skipped.append({"account": nick, "title": v.title})
                            break
                        if sent_attempts[0] > 0 and not _wait_gap():
                            halted = "stop"
                            break
                        res1 = _send_one(v)
                        sent_attempts[0] += 1
                        last_ts[0] = time.time()
                        if res1 in ("fatal", "stop", "quota"):
                            halted = res1
                            break
                else:
                    pending: set = set()
                    with ThreadPoolExecutor(per_acc) as gex:
                        while True:
                            while (not halted and not (self.stopped and self.stopped()) and not self.lan_broken.is_set()
                                   and len(pending) < per_acc
                                   and (need_acc is None or okc[0] + len(pending) < need_acc)):
                                v_next = self._pop_nowait(nick)
                                if v_next is None:
                                    break
                                pending.add(gex.submit(_send_one, v_next))
                            if not pending:
                                break
                            wait_t = 0.2 if (not halted and len(pending) < per_acc and not self._is_closed()) else None
                            done_futs, pending = _wait_futs(pending, timeout=wait_t, return_when=FIRST_COMPLETED)
                            for f in done_futs:
                                r1 = f.result()
                                if r1 in ("ok", "unsure"):
                                    okc[0] += 1
                                elif r1 in ("fatal", "stop", "quota"):
                                    halted = r1
                    if (not halted and not (self.stopped and self.stopped()) and not self.lan_broken.is_set()
                            and need_acc is not None and okc[0] >= need_acc):
                        halted = "quota"
            finally:
                self.acc_sem.release()

            if halted:
                self._set_halted(nick, halted)
                if halted == "quota":
                    rem = self._drain_queue(nick)
                    if rem:
                        with self.slock:
                            for rv in rem:
                                self.quota_skipped.append({"account": nick, "title": rv.title})
                return


def _publish_batch(
    st,
    rec,
    day_iso: str,
    accs_by_nick: dict[str, dict],
    videos_to_send: list[apisrc.ApiVideo],
    pub_dirs: dict[str, dict],
    on_progress: Callable[[str], None] | None,
    stopped: Callable[[], bool] | None,
    deps: dict,
    stage_prefix: str = "④/⑥ 自动发布",
    acc_state: dict[str, dict[str, Any]] | None = None,
    state_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    """发一批已经通过检查与预处理的视频：
    严格按设置里的 api_threads（几个号一起发）与 api_per_acc（单号一次传几条，全局上传限 8 路并发）并行发，
    并守住每日规定条数闸、原子防重发锁、单号发布间隔与致命密钥熔断。"""
    if not videos_to_send:
        return {"published": [], "failed": [], "unsure": [], "quota_skipped": [], "key_errors": []}
    nicks = list(dict.fromkeys(v.account for v in videos_to_send))
    pub = _StreamPublisher(
        st, rec, day_iso, accs_by_nick, nicks, len(videos_to_send), pub_dirs,
        on_progress=on_progress, stopped=stopped, deps=deps,
        stage_prefix=stage_prefix, acc_state=acc_state, state_lock=state_lock,
    )
    for v in videos_to_send:
        pub.feed(v)
    return pub.wait()


def run(
    st,
    rec,
    day: str = "",
    accounts: list[str] | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
    explicit_videos: list[apisrc.ApiVideo] | None = None,
    watch: WatchState | None = None,
    ignore_platform_words: bool = False,
    skip_batch_game_guard: bool = False,
) -> dict[str, Any]:
    """执行 16 个号全链路自动驾驶（6 阶段），返回结构化战报 dict。全程持有共享盘账号施工牌防多机撞车。"""
    held_groups: list[sharedsync.AccountLockGroup] = []
    run_id = id(held_groups)
    try:
        return _run_impl(
            st, rec, day=day, accounts=accounts, on_progress=on_progress, stopped=stopped,
            deps=deps, explicit_videos=explicit_videos, watch=watch,
            ignore_platform_words=ignore_platform_words, skip_batch_game_guard=skip_batch_game_guard,
            _held_groups=held_groups, _run_id=run_id,
        )
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_RUNS.pop(run_id, None)
        _board_invalidate_safe()
        for grp in held_groups:
            try:
                grp.release_all()
            except Exception:
                pass
        try:
            import gc
            gc.collect()
        except Exception:
            pass


def reconcile_unsure_rows(
    st,
    rec,
    accs_list: list[dict[str, Any]],
    day_iso: str,
    *,
    watch: WatchState | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
    max_auto_retries: int = 2,
) -> dict[str, list[dict[str, Any]]]:
    """自动核查本机范围内今天的「结果不明 / 发布中」视频：
    - 去企鹅号后台查（含 加工中 / 审核中 / 已发布 / 定时发布）：
      * 查到在后台 → 自动补记「已发」，若原视频还在素材夹一并归档（绝不重发）；
      * 后台查无此条（实时网页满 3 分钟 / 接口已同步更新视频且满 5 分钟 / 满 15 分钟）→
        自动把状态改成「没发成」解锁并放回本轮队列自动重发（同一视频最多自动重发 2 次防死循环）；
      * 后台显示审核不通过/已删除 → 留痕提醒，不盲目重发；
      * 刚发不久暂未见 → 留待下轮巡检继续核查。"""
    from . import unsure
    deps = deps or {}
    out: dict[str, list[dict[str, Any]]] = {
        "found_on": [], "requeued": [], "rejected": [], "waiting": [], "errors": [],
    }
    if not hasattr(rec, "unsure_paths"):
        return out
    try:
        rows = list(rec.unsure_paths() or [])
    except Exception:
        return out
    if not rows:
        return out

    accs_by_nick = {str(a.get("nick") or "").strip(): a for a in (accs_list or []) if a.get("nick")}
    if not accs_by_nick:
        return out

    now_dt = deps.get("now_dt_fn")() if deps.get("now_dt_fn") else bj_now().replace(tzinfo=None)
    make_client = deps.get("make_client") or (lambda a: omapi.Client(a["client_id"], apiacc.unseal(a["secret"])))
    probe_fn = deps.get("unsure_probe_fn")
    clients: dict[str, Any] = {}

    for r in rows:
        if stopped and stopped():
            break
        nick = str(r.get("account") or "").strip()
        acc = accs_by_nick.get(nick)
        if not acc:
            continue
        # 只自动接手近 24 小时内（或属于今天）的「结果不明」，不擅动陈年旧账
        prep_s = str(r.get("prepared_at") or r.get("published_at") or "")
        age_m = unsure.elapsed_min(r, now_dt)
        if not prep_s.startswith(day_iso) and age_m > 24 * 60:
            continue
        path = str(r.get("path") or "").strip()
        title = str(r.get("title") or "").strip()
        pk = pkey(path) if path else ""

        if on_progress:
            on_progress(f"正在去企鹅号后台核查「结果不明」：[{nick}] 《{title[:18]}》…")

        try:
            if probe_fn is not None:
                res = probe_fn(acc, r, now_dt)
            else:
                if nick not in clients:
                    if not acc.get("client_id") or not acc.get("secret"):
                        continue
                    clients[nick] = make_client(acc)
                res = unsure.probe_status(clients[nick], r, nick=nick, now=now_dt)
        except Exception as e:
            out["errors"].append({"account": nick, "title": title, "path": path, "error": str(e)[:80]})
            continue

        outcome = str((res or {}).get("outcome") or "error")
        if outcome == "found_on":
            try:
                changed = rec.resolve_snapshot(
                    int(r["id"]), r["status"], int(r.get("sync_rev") or 0), True,
                    str(res.get("pub_time") or ""),
                    str(res.get("aid") or ""),
                    str(res.get("vid") or ""),
                )
                if not changed:
                    continue
            except Exception as e:
                out["errors"].append({"account": nick, "title": title, "path": path, "error": str(e)[:80]})
                continue
            if path and os.path.isfile(path):
                try:
                    new_p = apisrc.move_published(path, apisrc.archive_dir(st, "", acc))
                    if hasattr(rec, "mark_moved"):
                        rec.mark_moved(int(r["id"]), new_p)
                except OSError:
                    pass
            if watch is not None and pk:
                watch.skipped_fingerprints.pop(pk, None)
                watch.unsure_retries.pop(pk, None)
            lbl = str(res.get("flag_label") or "已发布")
            aplog.write(
                "结果不明复查",
                f"后台已找到（{lbl}），已自动补记已发并归档：《{title}》",
                level="OK", account=nick, day_iso=day_iso,
            )
            out["found_on"].append({"account": nick, "title": title, "path": path, "flag": lbl})

        elif outcome == "confirmed_missing":
            note_cnt = str(r.get("note") or "").count(unsure.AUTO_RETRY_TAG)
            mem_cnt = (watch.unsure_retries.get(pk, 0) if (watch is not None and pk) else 0)
            tried = max(note_cnt, mem_cnt, int(r.get("retry_count") or 0))
            if tried >= max_auto_retries:
                aplog.write(
                    "结果不明复查",
                    f"已自动复查重发 {tried} 次仍结果不明，暂不再自动重试（请人工核对）：《{title}》",
                    level="WARN", account=nick, day_iso=day_iso,
                )
                out["errors"].append({"account": nick, "title": title, "path": path, "error": f"已自动重发 {tried} 次仍结果不明"})
                continue
            try:
                if not path or not rec.resolve_snapshot(
                        int(r["id"]), r["status"], int(r.get("sync_rev") or 0), False):
                    continue
            except Exception as e:
                out["errors"].append({"account": nick, "title": title, "path": path, "error": str(e)[:80]})
                continue
            if watch is not None and pk:
                watch.skipped_fingerprints.pop(pk, None)
                watch.unsure_retries[pk] = tried + 1
            rsn = str(res.get("reason") or "后台查无此条")
            aplog.write(
                "结果不明复查",
                f"{rsn}，已自动解锁并放回队列重新发布：《{title}》",
                level="INFO", account=nick, day_iso=day_iso,
            )
            out["requeued"].append({"account": nick, "title": title, "path": path, "reason": rsn})

        elif outcome == "found_rejected":
            rsn = str(res.get("reason") or "后台审核不通过/已删除")
            aplog.write("结果不明复查", f"{rsn}：《{title}》", level="WARN", account=nick, day_iso=day_iso)
            out["rejected"].append({"account": nick, "title": title, "path": path, "reason": rsn})

        elif outcome == "wait":
            out["waiting"].append({"account": nick, "title": title, "path": path, "reason": str(res.get("reason") or "")})

        else:
            out["errors"].append({"account": nick, "title": title, "path": path, "error": str(res.get("reason") or "查询失败")})

    return out


def _run_impl(
    st,
    rec,
    day: str = "",
    accounts: list[str] | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
    explicit_videos: list[apisrc.ApiVideo] | None = None,
    watch: WatchState | None = None,
    ignore_platform_words: bool = False,
    skip_batch_game_guard: bool = False,
    _held_groups: list | None = None,
    _run_id: int | None = None,
) -> dict[str, Any]:
    """执行 16 个号全链路自动驾驶（6 阶段）内部实现。"""
    deps = deps or {}
    sharedsync.sync_from_shared(st, rec)
    gamecheck.configure(st)
    longcheck.configure(st)
    chk = check_summary(st)
    flags = chk["flags"]

    if on_progress:
        on_progress("①/⑥ 正在扫描今日 16 个号目录与规定条数…")
    accs_list = [a for a in _load_enabled_api_accounts(deps) if _match_nick_filter(str(a.get("nick") or ""), accounts)]
    accs_by_nick = {str(a.get("nick") or ""): a for a in accs_list}
    if explicit_videos is None:
        from .assistant import parse_day as _parse_day
        _day_pre = _parse_day(day, deps.get("today_fn"))
        reconcile_unsure_rows(
            st, rec, accs_list, _day_pre,
            watch=watch, on_progress=on_progress, stopped=stopped, deps=deps,
        )
    prep = prepare(st, rec, day=day, accounts=accounts, deps=deps)
    day_iso, md = prep["day_iso"], prep["md"]
    aplog.prune_old()
    aplog.write(
        "①扫描",
        f"开始全自动批次（{md}，已开检查：{'·'.join(chk['enabled']) or '无'}）",
        level="INFO", day_iso=day_iso,
    )

    if explicit_videos is not None:
        cand_vs = list(explicit_videos)
        ready_nicks = {v.account for v in cand_vs}
    else:
        ready_nicks = {x["account"] for x in prep["ready_accounts"]}
        scan = _scan_smart_folders(st, rec, accs_list, md, day_iso, watch=watch, check_stability=False, deps=deps, respect_scope=not bool(accounts))
        cand_vs = list(scan["ready_videos"])

    # 共享盘原子占坑锁：给本轮涉及的每个账号贴施工牌，被另一台电脑占走的自动跳过防撞车
    peer_blocked_locks: dict[str, dict[str, Any]] = {}
    if cand_vs:
        req_nicks = sorted({v.account for v in cand_vs if v.account})
        lock_group = sharedsync.AccountLockGroup(st, req_nicks, task="全自动发布")
        acquired_nicks, peer_blocked_locks = lock_group.acquire()
        if _held_groups is not None:
            _held_groups.append(lock_group)
        if peer_blocked_locks:
            for bnk, binfo in peer_blocked_locks.items():
                aplog.write(
                    "①防撞车",
                    f"跳过「{bnk}」：另一台电脑（{binfo.get('host') or '他机'}）正在处理（{binfo.get('task') or '运行中'}）",
                    level="INFO", account=bnk, day_iso=day_iso,
                )
            acq_set = set(acquired_nicks)
            cand_vs = [v for v in cand_vs if v.account in acq_set]
            ready_nicks = {v.account for v in cand_vs}
        if acquired_nicks:
            # 抢到锁后再同步一次账本，确保另一台刚发完撤牌的那批视频立刻落库防重发
            sharedsync.sync_from_shared(st, rec)
            if hasattr(rec, "sync_now"):
                rec.sync_now(strict=True)
            cand_vs = [v for v in cand_vs if not rec.blocked(v.path)]
            ready_nicks = {v.account for v in cand_vs}

    # 初始化各账号实时状态表（供右栏每号一张卡片实时跳动）
    state_lock = threading.Lock()
    acc_state: dict[str, dict[str, Any]] = {}
    sent_init = rec.sent_on(day_iso)
    done_set = {x["account"] for x in prep.get("done_accounts") or []}
    wait_by_acc = {wf["account"]: wf for wf in prep.get("waiting_folders") or []}
    if watch is not None:
        for wf in (getattr(watch, "waiting_summary", None) or []):
            if isinstance(wf, dict) and wf.get("account"):
                wait_by_acc.setdefault(wf["account"], wf)
    ready_by_acc = {x["account"]: x for x in prep.get("ready_accounts") or []}
    cand_cnt_by_acc: dict[str, int] = {}
    for v in cand_vs:
        cand_cnt_by_acc[v.account] = cand_cnt_by_acc.get(v.account, 0) + 1
    for a in accs_list:
        nk = str(a.get("nick") or "").strip()
        if not nk:
            continue
        s0 = int(sent_init.get(nk, 0))
        q0 = int(plan.quota_on(st, nk, day_iso) or 0)
        is_free = bool(st.get("quota_open", False) or plan.is_free(st, nk))
        cn = cand_cnt_by_acc.get(nk, 0)
        if cn > 0:
            t0 = (s0 + cn) if (is_free or q0 <= 0) else min(q0, s0 + cn) if q0 < s0 + cn else q0
            acc_state[nk] = {
                "account": nk, "status": "running", "stage": "排队检查",
                "sent": s0, "target": t0, "ready_count": cn,
                "detail": f"共 {cn} 条素材，等待检查", "skipped": 0, "outro_cut": 0, "failed": 0,
            }
        elif nk in done_set:
            acc_state[nk] = {
                "account": nk, "status": "done", "stage": "已发满",
                "sent": s0, "target": (q0 or s0), "ready_count": 0,
                "detail": f"今日已完成 {s0}/{q0 or s0} 条", "skipped": 0, "outro_cut": 0, "failed": 0,
            }
        elif nk in wait_by_acc:
            wf = wait_by_acc[nk]
            acc_state[nk] = {
                "account": nk, "status": "waiting", "stage": "等待素材",
                "sent": s0, "target": (0 if is_free else q0), "ready_count": 0,
                "detail": f"等待「{wf.get('folder_name', '')}」：{wf.get('reason', '')}",
                "skipped": 0, "outro_cut": 0, "failed": 0,
            }
        elif nk in ready_by_acc:
            ri = ready_by_acc[nk]
            rc = int(ri.get("estimated_run") or ri.get("pending_count") or 0)
            acc_state[nk] = {
                "account": nk, "status": "waiting", "stage": f"就绪 {rc} 条",
                "sent": s0, "target": (0 if is_free else q0), "ready_count": rc,
                "detail": f"今日目录有 {rc} 条待发，等待下轮处理",
                "skipped": 0, "outro_cut": 0, "failed": 0,
            }
        else:
            acc_state[nk] = {
                "account": nk, "status": "idle", "stage": "无今日夹",
                "sent": s0, "target": (0 if is_free else q0), "ready_count": 0,
                "detail": "今天素材文件夹还没放进来", "skipped": 0, "outro_cut": 0, "failed": 0,
            }
    _emit_acc({"__batch__": list(acc_state.values())}, deps)
    if _run_id is not None:
        init_active = {
            nk: {
                "stage": str(info.get("stage") or "发布中"),
                "detail": str(info.get("detail") or "主机正在处理，已锁定"),
            }
            for nk, info in acc_state.items()
            if info.get("status") == "running"
        }
        if init_active:
            with _ACTIVE_LOCK:
                _ACTIVE_RUNS[_run_id] = init_active
            _board_invalidate_safe()

    def _set_acc(nk: str, **kw):
        with state_lock:
            cur = acc_state.setdefault(nk, {
                "account": nk, "status": "running", "stage": "",
                "sent": 0, "target": 0, "ready_count": 0, "detail": "",
                "skipped": 0, "outro_cut": 0, "failed": 0,
            })
            if "skip_delta" in kw:
                cur["skipped"] = int(cur.get("skipped") or 0) + int(kw.pop("skip_delta"))
            if "outro_delta" in kw:
                cur["outro_cut"] = int(cur.get("outro_cut") or 0) + int(kw.pop("outro_delta"))
            if "fail_delta" in kw:
                cur["failed"] = int(cur.get("failed") or 0) + int(kw.pop("fail_delta"))
            cur.update(kw)
            snap = dict(cur)
        if _run_id is not None:
            with _ACTIVE_LOCK:
                mp = _ACTIVE_RUNS.setdefault(_run_id, {})
                if snap.get("status") == "running":
                    mp[nk] = {
                        "stage": str(snap.get("stage") or "发布中"),
                        "detail": str(snap.get("detail") or "主机正在处理，已锁定"),
                    }
        _emit_acc(snap, deps)

    if not cand_vs:
        return {
            "day_iso": day_iso,
            "md": md,
            "stopped": False,
            "published_count": 0,
            "retried_count": 0,
            "failed_count": 0,
            "unsure_count": 0,
            "unsure_items": [],
            "skipped_count": 0,
            "converted_count": 0,
            "outro_cut_count": 0,
            "outro_cut_items": [],
            "renamed_count": 0,
            "cleaned_dirs_count": 0,
            "black_covers": [],
            "exported_covers_count": 0,
            "uncertain_missing": [],
            "skipped_items": [],
            "failed_items": [],
            "key_errors": [],
            "missing_accounts": prep["missing_accounts"],
            "waiting_folders": prep.get("waiting_folders") or [],
            "done_accounts": prep["done_accounts"],
            "per_account": [],
            "enabled_checks": chk["enabled"],
            "summary": prep["reason_cannot_start"] or "目前盘里暂无已落稳可发的视频。",
        }

    # 预先统计本轮涉及账号历史上发过的规范标题与文件内容指纹（只查涉及账号，避免全表扫 3 万行占内存）
    if hasattr(rec, "sent_titles_by_account"):
        sent_title_keys = rec.sent_titles_by_account(ready_nicks)
    else:
        sent_title_keys = {}
        for r in rec.rows():
            if r.get("status") == "已发":
                nt = folders.norm_name(r.get("title") or "")
                if nt:
                    sent_title_keys.setdefault(str(r.get("account") or ""), set()).add(nt)
    sent_fps_by_acc = rec.sent_fps_by_account(ready_nicks) if hasattr(rec, "sent_fps_by_account") else {}

    # ②/⑥ 发前检查（严格按设置开关 + 纯程序关键词串游戏分级拦截）
    ff = deps.get("ffmpeg_path") or vertical.ffmpeg_path()
    words = [] if ignore_platform_words else (st.get("api_platform_words") or None)
    skipped_items: list[dict[str, Any]] = []
    batch_game_blocks: list[dict[str, Any]] = []
    clean_vs: list[apisrc.ApiVideo] = []
    needs_vert_ids: set[int] = set()
    outro_plans: dict[int, dict] = {}
    seen_batch_titles: dict[str, set[str]] = {}

    # ②a 先按账号跑纯程序关键词整批预检（命中 >= 3 条 或 >= 2 条且 >= 20% 整批停住并生成拍板专卡，不占单条清单）
    if not skip_batch_game_guard and cand_vs and not (stopped and stopped()):
        by_acc_all: dict[str, list[apisrc.ApiVideo]] = {}
        for v in cand_vs:
            by_acc_all.setdefault(v.account, []).append(v)
        blocked_accs: set[str] = set()
        for nick, vs_acc in by_acc_all.items():
            own_g = gamecheck.account_game(nick)
            if not own_g or gamecheck.store().batch_ok(nick, md):
                continue
            hits = [(v, gamecheck.alien(nick, v.title)) for v in vs_acc]
            hits = [(v, g) for v, g in hits if g]
            if gamecheck.is_batch_blocked(len(hits), len(vs_acc)):
                blocked_accs.add(nick)
                hit_ids = {id(v) for v, _g in hits}
                folder_p = os.path.dirname(vs_acc[0].path) if vs_acc else ""
                blk = {
                    "account": nick,
                    "own_game": own_g,
                    "folder": folder_p,
                    "folder_name": os.path.basename(folder_p) if folder_p else "",
                    "total_count": len(vs_acc),
                    "hits": [
                        {
                            "account": nick,
                            "title": v.title,
                            "path": v.path,
                            "alien_game": g,
                            "target_account": gamecheck.account_of_game(g),
                        }
                        for v, g in hits
                    ],
                    "all_items": [{"account": nick, "title": v.title, "path": v.path} for v in vs_acc],
                    "clean_items": [{"account": nick, "title": v.title, "path": v.path} for v in vs_acc if id(v) not in hit_ids],
                    "day_iso": day_iso,
                    "md": md,
                }
                batch_game_blocks.append(blk)
                aplog.write(
                    "②检查",
                    f"关键词串游戏整批拦截（{len(hits)}/{len(vs_acc)} 条标题含别的游戏名），暂停该号待拍板",
                    level="WARN", account=nick, day_iso=day_iso,
                )
                _set_acc(
                    nick, status="error", stage="整批拦下",
                    detail=f"关键词疑似串游戏（{len(hits)}/{len(vs_acc)} 条），请在左侧战报拍板",
                    skip_delta=len(vs_acc),
                )
                if watch is not None:
                    watch.batch_game_blocks[nick] = blk
                    for v in vs_acc:
                        fp_v = _file_fp(v.path)
                        if fp_v is not None:
                            watch.skipped_fingerprints[pkey(v.path)] = fp_v
        if blocked_accs:
            cand_vs = [v for v in cand_vs if v.account not in blocked_accs]

    if cand_vs:
        _emit_task({"op": "phase", "stage_idx": 2, "label": "发前检查", "done": 0, "total": len(cand_vs), "unit": "条"}, deps)
    # 按视频文件内容指纹查重（头中尾各64KB，保留真正的集数 (2)/(3)，精准硬拦内容一模一样的副本且绝不自动改名重发）
    cdup_detail: dict = {}
    content_dups = find_content_dups([(id(v), v.account, v.path, v.title) for v in cand_vs], sent_fps_by_acc, detail=cdup_detail)
    dup_only_cands: list[tuple[apisrc.ApiVideo, str, bool, Any]] = []
    dup_count_by_acc: dict[str, int] = {}

    # 并发执行发前检查（抽帧 / 查无声 / 问百炼看图 / 读视频参数）：
    # 按在线算力子端总检查槽位动态放开到最高 16 路并行，彻底打满 5 台空置电脑的 20 路通道；
    # 查完后再按原 cand_vs 顺序汇总判重与入队，保证结果 100% 确定性不串行。
    _whub_chk0 = deps.get("worker_hub") or worker_hub.active_hub()
    _rem_chk_cap = _whub_chk0.remote_check_capacity() if _whub_chk0 is not None else 0
    _chk_cap_cfg = deps.get("check_workers")
    chk_workers = max(1, int(_chk_cap_cfg)) if _chk_cap_cfg is not None else min(max(3, _rem_chk_cap), 12)
    chk_results: list[tuple[dict, list[str], bool, dict | None] | None] = [None] * len(cand_vs)
    chk_lock = threading.Lock()
    chk_done = [0]

    def _run_check_one(pos_i: int, v: apisrc.ApiVideo):
        if stopped and stopped():
            return
        tid_chk = f"chk:{id(v)}"
        _emit_task({
            "op": "start", "id": tid_chk, "stage": "检查中", "tone": "acc",
            "account": v.account, "title": v.title, "metric": f"并发 {chk_workers} 路", "pct": None,
        }, deps)
        _set_acc(v.account, status="running", stage="检查中", detail=f"检查：《{v.title[:20]}》")
        res_one = _check_video_issues(v, st, flags, ff, words, deps, stopped)
        chk_results[pos_i] = res_one
        with chk_lock:
            chk_done[0] += 1
            k_done = chk_done[0]
        if on_progress:
            on_progress(f"②/⑥ 发前检查（{k_done}/{len(cand_vs)}）：[{v.account}] {v.title[:20]}…")
        _emit_task({"op": "done", "id": tid_chk, "account": v.account, "title": v.title, "summary": "检查完"}, deps)
        _emit_task({"op": "phase", "stage_idx": 2, "label": "发前检查", "done": k_done, "total": len(cand_vs), "unit": "条"}, deps)

    if len(cand_vs) <= 1 or chk_workers <= 1:
        for pos_i, v in enumerate(cand_vs):
            if stopped and stopped():
                break
            _run_check_one(pos_i, v)
    else:
        with ThreadPoolExecutor(max_workers=min(chk_workers, len(cand_vs))) as chk_ex:
            chk_futs = [chk_ex.submit(_run_check_one, pos_i, v) for pos_i, v in enumerate(cand_vs)]
            for f in chk_futs:
                f.result()

    for pos_i, v in enumerate(cand_vs):
        if stopped and stopped():
            break
        res_one = chk_results[pos_i]
        if res_one is None:
            continue
        _c, reasons, needs_v, o_plan = res_one
        cdup = content_dups.get(id(v))
        if cdup and dupok.ok(v.account, v.title):         # 人看过确认不是重复的(右键「看过了,不是重复的,放行」)
            cdup = None
        if cdup:
            ckind, cref = cdup
            if ckind == "history":
                reasons.append("这个号以前发过内容完全相同的视频" + (f"（原片《{cref[:18]}》）" if cref else ""))
            else:
                reasons.append("本批里有内容完全相同的重复视频" + (f"（与《{cref[:18]}》完全一样）" if cref else ""))
        nt = folders.norm_name(v.title)
        dup_reason = ""
        if not cdup:
            if nt and nt in sent_title_keys.get(v.account, set()):
                dup_reason = "这个号以前发过同名视频"
            elif nt and nt in seen_batch_titles.get(v.account, set()):
                dup_reason = "本批里有同名重复视频"
        if dup_reason:
            dup_count_by_acc[v.account] = dup_count_by_acc.get(v.account, 0) + 1
            if not reasons:
                dup_only_cands.append((v, dup_reason, needs_v, o_plan))
                continue
            reasons.append(dup_reason)
        if reasons:
            sk_entry: dict[str, Any] = {"account": v.account, "title": v.title, "reasons": reasons, "path": v.path}
            if cdup and id(v) in cdup_detail:
                ref_info = dict(cdup_detail[id(v)])
                if ref_info.get("kind") == "history":
                    rp = ref_info.get("path") or ""
                    if not (rp and os.path.isfile(rp)):
                        try:
                            from . import redo
                            loc = redo.locate(st, {
                                "account": v.account, "employee": "接口",
                                "title": ref_info.get("title") or "",
                                "date": ref_info.get("date") or "",
                                "published_at": ref_info.get("published_at") or "",
                                "path": rp,
                                "moved_pkey": ref_info.get("moved_pkey") or "",
                            })
                            if loc:
                                ref_info["path"] = loc
                        except Exception:
                            pass
                sk_entry["dup_ref"] = ref_info
            gw_one = gamecheck.alien(v.account, v.title)
            if gw_one:
                sk_entry["alien_game"] = gw_one
                sk_entry["target_account"] = gamecheck.account_of_game(gw_one)
            skipped_items.append(sk_entry)
            aplog.write("②检查", f"拦截跳过：《{v.title}》—— {'、'.join(reasons)}", level="SKIP", account=v.account, day_iso=day_iso)
            aplog.record_event(
                v.account, v.title, "skip", source="全自动", ok=False, path=v.path,
                reason="、".join(reasons), day_iso=day_iso,
            )
            _set_acc(v.account, detail=f"跳过：《{v.title[:18]}》", skip_delta=1)
        else:
            if nt:
                seen_batch_titles.setdefault(v.account, set()).add(nt)
            clean_vs.append(v)
            if needs_v:
                needs_vert_ids.add(id(v))
            if o_plan is not None:
                outro_plans[id(v)] = o_plan

    # ②b 同名自动改名策略（用户 2026-12-07）：单号本批同名 ≤ 4 条自动 AI 改名并直接进入发布；> 4 条全部拦下待拍板
    auto_dup_renamed: list[dict[str, Any]] = []
    if dup_only_cands and not (stopped and stopped()):
        dup_by_acc: dict[str, list[tuple[apisrc.ApiVideo, str, bool, Any]]] = {}
        for item_d in dup_only_cands:
            dup_by_acc.setdefault(item_d[0].account, []).append(item_d)
        ai_cfg_dup = aiconf.text(st, str(st.get("topic_model") or aiconf.TEXT_MODEL))
        dup_asker = deps.get("dup_asker")
        ledger_dup = topic.Ledger(data_dir() / "改名记录.json")
        batch_at_dup = f"{bj_str()}¦AI助手同名自动改名"
        for nick, cands_d in dup_by_acc.items():
            if stopped and stopped():
                break
            total_dups = dup_count_by_acc.get(nick, len(cands_d))
            if total_dups > AUTO_RENAME_DUP_MAX:
                aplog.write(
                    "②重名拦截",
                    f"该号本批同名共 {total_dups} 条（超过 {AUTO_RENAME_DUP_MAX} 条上限），全部拦下等你拍板",
                    level="WARN", account=nick, day_iso=day_iso,
                )
                for v, dup_reason, _nv, _op in cands_d:
                    skipped_items.append({"account": nick, "title": v.title, "reasons": [dup_reason], "path": v.path})
                    aplog.write("②检查", f"拦截跳过：《{v.title}》—— {dup_reason}（该号同名共 {total_dups} 条，超 {AUTO_RENAME_DUP_MAX} 条需拍板）", level="SKIP", account=nick, day_iso=day_iso)
                    aplog.record_event(
                        nick, v.title, "skip", source="全自动", ok=False, path=v.path,
                        reason=f"{dup_reason}（同批 {total_dups} 条超限需拍板）", day_iso=day_iso,
                    )
                    _set_acc(nick, detail=f"跳过：《{v.title[:18]}》", skip_delta=1)
                continue
            if dup_asker is None and not ai_cfg_dup.key:
                for v, dup_reason, _nv, _op in cands_d:
                    skipped_items.append({"account": nick, "title": v.title, "reasons": [dup_reason], "path": v.path})
                    aplog.write("②检查", f"拦截跳过：《{v.title}》—— {dup_reason}（未配 AI Key 无法自动改名）", level="SKIP", account=nick, day_iso=day_iso)
                    aplog.record_event(
                        nick, v.title, "skip", source="全自动", ok=False, path=v.path,
                        reason=f"{dup_reason}（未配 AI Key）", day_iso=day_iso,
                    )
                    _set_acc(nick, detail=f"跳过：《{v.title[:18]}》", skip_delta=1)
                continue
            used_set = set(sent_title_keys.get(nick, set())) | set(seen_batch_titles.get(nick, set()))
            scanned_dirs: set[str] = set()
            for v, _dr, _nv, _op in cands_d:
                d_dir = os.path.dirname(v.path)
                if d_dir and d_dir not in scanned_dirs and os.path.isdir(d_dir):
                    scanned_dirs.add(d_dir)
                    try:
                        for fn in os.listdir(d_dir):
                            st_fn, ex_fn = os.path.splitext(fn)
                            if ex_fn.lower() in apisrc.VIDEO_EXTS:
                                nt_fn = folders.norm_name(st_fn)
                                if nt_fn:
                                    used_set.add(nt_fn)
                    except OSError:
                        pass
            for idx_d, (v, dup_reason, needs_v, o_plan) in enumerate(cands_d, 1):
                if stopped and stopped():
                    break
                old_title = v.title
                old_path = v.path
                if on_progress:
                    on_progress(f"②/⑥ 同名自动改名（{idx_d}/{len(cands_d)}）：[{nick}] 《{old_title[:18]}》…")
                _set_acc(nick, status="running", stage="同名自动改名", detail=f"同名≤{AUTO_RENAME_DUP_MAX}条自动改名：《{old_title[:16]}》")
                if folders.norm_name(old_title):
                    used_set.add(folders.norm_name(old_title))

                def _is_taken(cand: str, _s=used_set, _d=os.path.dirname(old_path), _ext=os.path.splitext(old_path)[1]) -> bool:
                    nc = folders.norm_name(cand)
                    if not nc or nc in _s:
                        return True
                    if os.path.exists(os.path.join(_d, cand + _ext)):
                        return True
                    return False

                err_why = ""
                new_t = ""
                try:
                    new_t = dupname.new_title(old_title, _is_taken, ai_cfg_dup, asker=dup_asker)
                    if not new_t:
                        err_why = "AI 未生成合适的不重名标题"
                except Exception as e:
                    err_why = str(e)[:60]

                if new_t:
                    try:
                        new_p = _rename_video_and_covers(old_path, new_t)
                        try:
                            ledger_dup.add(batch_at_dup, old_path, new_p)
                        except Exception:
                            pass
                        v.path = new_p
                        v.title = new_t
                        nt_new = folders.norm_name(new_t)
                        if nt_new:
                            used_set.add(nt_new)
                            seen_batch_titles.setdefault(nick, set()).add(nt_new)
                        if watch is not None:
                            watch.skipped_fingerprints.pop(pkey(old_path), None)
                        clean_vs.append(v)
                        if needs_v:
                            needs_vert_ids.add(id(v))
                        if o_plan is not None:
                            outro_plans[id(v)] = o_plan
                        auto_dup_renamed.append({
                            "account": nick, "old_title": old_title, "new_title": new_t,
                            "old_path": old_path, "new_path": new_p,
                        })
                        aplog.write(
                            "②重名自动改",
                            f"同号同名共 {total_dups} 条（≤{AUTO_RENAME_DUP_MAX}），自动改名并继续发布：《{old_title}》→《{new_t}》",
                            level="OK", account=nick, day_iso=day_iso,
                        )
                        aplog.record_event(
                            nick, new_t, "rename", source="全自动", ok=True, path=new_p,
                            old_title=old_title, new_title=new_t, reason="防重名自动改名", day_iso=day_iso,
                        )
                        continue
                    except Exception as e:
                        err_why = f"文件改名失败:{str(e)[:50]}"

                skipped_items.append({"account": nick, "title": old_title, "reasons": [dup_reason], "path": old_path})
                aplog.write("②重名自动改", f"自动改名未成（退回待拍板）：《{old_title}》—— {err_why}", level="WARN", account=nick, day_iso=day_iso)
                _set_acc(nick, detail=f"改名失败待拍板：《{old_title[:16]}》", skip_delta=1)

    # 按每个号剩余规定条数截断，避免给今天超额用不上的视频做无谓的转竖屏
    trimmed_vs: list[apisrc.ApiVideo] = []
    sent_now = rec.sent_on(day_iso)
    per_acc_count: dict[str, int] = {}
    for v in clean_vs:
        left = plan.left_today(rec, st, v.account, day=day_iso, sent=sent_now)
        cur = per_acc_count.get(v.account, 0)
        if left is not None and cur >= left:
            continue
        per_acc_count[v.account] = cur + 1
        trimmed_vs.append(v)

    # ③+④/⑥ 高考交卷式流水线：改名 / 转竖屏 / 剪片尾 与 发布并行跑！
    # - 本来就是竖屏且无需剪片尾的「快车道」视频：整理好标题立刻推进发布队列开传；
    # - 要转竖屏 / 剪片尾的「重车道」视频：显卡转完 1 条、整理好标题立刻推进发布队列 1 条；
    # - 全程严守每条内部顺序（转竖屏 → 剪片尾 → 整理标题 → 发布）以及并发、间隔、额度、密钥熔断红线；
    # - 等所有预处理和发布全部收工后，再统一清空文件夹、后台查漏补发与扫黑封面。
    converted_count = 0
    renamed_count = 0
    outro_cut_items: list[dict[str, Any]] = []
    outro_cut_by_vid: dict[int, dict[str, Any]] = {}
    pub_dirs: dict[str, dict] = {}
    batch1: dict[str, Any] = {"published": [], "failed": [], "unsure": [], "quota_skipped": [], "key_errors": []}

    if trimmed_vs and not (stopped and stopped()):
        to_vert_fn = deps.get("to_vertical_fn", vertical.to_vertical)
        slim_vert_fn = deps.get("slim_vertical_fn", vertical.slim_vertical)
        outro_cut_fn = deps.get("outro_cut_fn", outrocheck.cut)
        vw = _adaptive_vert_workers(deps)
        vert_sem = threading.Semaphore(vw)
        outro_sem = threading.Semaphore(2)
        p_lock = threading.Lock()
        rename_lock = threading.Lock()

        # 4K / 高码率竖屏大胖子瘦身（仅压超 1080p 或 >=4500kbps & >=25MB，低码率竖屏原片直发不动）
        enable_slim = bool(deps.get("enable_slim", st.get("enable_slim_vertical", True)))
        needs_slim_ids: set[int] = set()
        if enable_slim:
            for v in trimmed_vs:
                if id(v) not in needs_vert_ids and vertical.needs_slim(v.checks, v.path):
                    needs_slim_ids.add(id(v))

        vert_total = sum(1 for v in trimmed_vs if id(v) in needs_vert_ids or id(v) in needs_slim_ids)
        outro_total = sum(1 for v in trimmed_vs if id(v) in outro_plans)
        v_done = [0]
        o_done = [0]
        r_done = [0]

        ledger = topic.Ledger(data_dir() / "改名记录.json")
        batch_at = f"{bj_str()}¦AI自动驾驶整理标题"
        ai_cfg = aiconf.text(st, str(st.get("topic_model") or aiconf.TEXT_MODEL))
        topic_pick_fn = deps.get("topic_pick_fn")

        def _pick(body: str, tags: list[str]) -> str:
            if topic_pick_fn is not None:
                return topic_pick_fn(body, tags)
            if ai_cfg.key:
                return topic.ask_ai(body, tags, ai_cfg)
            return tags[0]

        def _rename_one(v: apisrc.ApiVideo):
            nonlocal renamed_count
            if stopped and stopped():
                return
            cur_title = v.title
            promo_note = ""
            try:
                # 0) 自动处理含平台词的 #话题与正文平台词（AI 区分真平台与「虎牙」类普通词；真平台改写或直接删，绝不停发）
                if not (words is not None and len(words) == 0):
                    res_p, p_hits, kept_non_plat = titleclean.resolve_platform_title(
                        cur_title, ai_cfg, words=words,
                        cache_path=deps.get("platform_cache_path"),
                        post=deps.get("platform_ai_post"),
                    )
                    if res_p and res_p != cur_title:
                        promo_note = f"自动去平台词「{'/'.join(p_hits[:2])}」" if p_hits else "自动去平台词"
                        cur_title = res_p
                    elif kept_non_plat:
                        aplog.write("③改标题", f"《{v.title}》中的词非站外平台，已自动保留原样直发", level="INFO", account=v.account, day_iso=day_iso)
                # 1) Layer 1 精准去引流/乱码（0ms）；若删完后仍含疑似引流触发词（约 0.03%），再问一次文本 AI 兜底
                c1 = titleclean.clean(cur_title) or cur_title
                p1 = titleclean.promo_runs(cur_title)
                if p1 and c1 != cur_title:
                    promo_note = (f"{promo_note} + " if promo_note else "") + f"规则去掉引流「{' / '.join(p1[:2])}」"
                cur_title = c1
                if titleclean.is_promo_suspect(cur_title) and (deps.get("promo_ai_post") is not None or ai_cfg.key):
                    ai_new, ai_rem = titleclean.ai_clean_promo(
                        cur_title, ai_cfg,
                        cache_path=deps.get("promo_cache_path"),
                        post=deps.get("promo_ai_post"),
                    )
                    if ai_new and ai_new != cur_title:
                        promo_note = (f"{promo_note} + " if promo_note else "") + f"AI 去掉引流「{ai_rem or '引流段'}」"
                        cur_title = ai_new
                nn = topic.new_name(cur_title, pick=_pick, platform_words=words) or (cur_title if cur_title != v.title else None)
            except Exception:
                nn = cur_title if cur_title != v.title else None
            if nn and nn != v.title:
                with p_lock:
                    r_done[0] += 1
                    rn_idx = r_done[0]
                if on_progress:
                    on_progress(f"③/⑥ 整理标题/话题（{rn_idx}/{len(trimmed_vs)}）：{v.title[:20]}…")
                try:
                    old_title = v.title
                    with rename_lock:
                        moves = topic.rename_logged(v.path, nn, ledger, batch_at)
                    v.path = moves[0][1]
                    v.title = os.path.splitext(os.path.basename(v.path))[0]
                    with p_lock:
                        if id(v) in outro_cut_by_vid:
                            outro_cut_by_vid[id(v)]["title"] = v.title
                        renamed_count += 1
                    extra_s = f"（{promo_note}）" if promo_note else ""
                    aplog.write("③改标题", f"《{old_title}》 → 《{v.title}》{extra_s}", level="OK", account=v.account, day_iso=day_iso)
                    aplog.record_event(
                        v.account, v.title, "rename", source="全自动", ok=True, path=v.path,
                        old_title=old_title, new_title=v.title, reason=promo_note or "整理标题/话题", day_iso=day_iso,
                    )
                except Exception as e:
                    aplog.write("③改标题", f"改名失败：《{v.title}》—— {e}", level="WARN", account=v.account, day_iso=day_iso)

        # 发布前预热传封面通道（独立网页或创作罐头），只在真实发布且需要传封面时执行，不拦截测试 mock
        if str(st.get("api_cover") or "原样") != "不传" and "cover_upload_fn" not in deps:
            try:
                _cov_why = omcover.check()
                if _cov_why:
                    aplog.write("④发布", f"⚠ 封面通道暂不可用（{_cov_why}）；可去左下角「设置 → 登录传封面网页」扫码一次即可全部号通用。本次将继续发布（封面由平台自动截帧）", level="WARN", day_iso=day_iso)
                    if on_progress:
                        on_progress(f"⚠ 封面暂传不上（{_cov_why}），本次继续发布，建议稍后去设置里登录独立传封面网页")
            except Exception:
                pass

        stream_nicks = list(dict.fromkeys(v.account for v in trimmed_vs))
        pub = _StreamPublisher(
            st, rec, day_iso, accs_by_nick, stream_nicks, len(trimmed_vs), pub_dirs,
            on_progress=on_progress, stopped=stopped, deps=deps,
            stage_prefix="④/⑥ 自动发布",
            acc_state=acc_state, state_lock=state_lock,
        )

        # 大文件(>=5MB)优先起跑：防止 200~360MB 巨无霸视频排在最后独自拖尾干等；小于 5MB 的保持原顺序
        def _big_first_key(v):
            try:
                sz = os.path.getsize(v.path)
            except OSError:
                sz = 0
            return (1, sz) if sz >= 5 * 1024 * 1024 else (0, 0)

        fast_vs = sorted(
            [v for v in trimmed_vs if id(v) not in needs_vert_ids and id(v) not in needs_slim_ids and id(v) not in outro_plans],
            key=_big_first_key, reverse=True,
        )
        heavy_vs = sorted(
            [v for v in trimmed_vs if id(v) in needs_vert_ids or id(v) in needs_slim_ids or id(v) in outro_plans],
            key=_big_first_key, reverse=True,
        )

        if vert_total:
            _emit_task({"op": "phase", "stage_idx": 3, "label": "自动转竖屏", "done": 0, "total": vert_total, "unit": "条"}, deps)
            if on_progress:
                on_progress(f"③/⑥ 流水线启动：{len(fast_vs)} 条竖屏立即开传，{vert_total} 条横屏边转竖屏边发布（显卡并发 {vw} 条）…")
        elif outro_total:
            _emit_task({"op": "phase", "stage_idx": 3, "label": "自动剪片尾", "done": 0, "total": outro_total, "unit": "条"}, deps)

        def _process_heavy(v: apisrc.ApiVideo):
            if (stopped and stopped()) or pub.is_account_halted(v.account):
                pub.drop_one()
                return
            _whub = deps.get("worker_hub") or worker_hub.active_hub()
            # 1) 横屏 / 偏方转竖屏（优先派给空闲远程子端显卡，不占本机显卡槽；掉线自动回退本机）
            if id(v) in needs_vert_ids:
                tid_v = f"vert:{id(v)}"
                _orig_b, _orig_res, _orig_k, v_dur = _video_meta(v.path, v.checks)
                _cq_used = vertical.clamp_cq(st.get("vertical_cq", vertical.DEFAULT_CQ))
                init_full, init_short, _ = fmt_dur_progress(0.0, v_dur)
                _rem_ok = False
                _rwid = _whub.pick_worker(v.account, "vertical", st) if _whub is not None else None
                if _rwid and _whub is not None:
                    _rwname = _whub.worker_name(_rwid)
                    _t_v0 = time.monotonic()
                    _emit_task({
                        "op": "start", "id": tid_v, "stage": f"{_rwname}转竖屏", "tone": "acc",
                        "account": v.account, "title": v.title, "metric": f"派给[{_rwname}]", "pct": None,
                    }, deps)
                    _set_acc(v.account, status="running", stage=f"{_rwname}转竖屏", detail=f"已派给[{_rwname}]转竖屏：《{v.title[:18]}》")
                    aplog.write("③转竖屏", f"派给子端「{_rwname}」转竖屏：《{v.title}》", level="INFO", account=v.account, day_iso=day_iso)
                    try:
                        new_p, _orig = _whub.run_vertical(
                            st, v.path, account=v.account, title=v.title,
                            cq=_cq_used,
                            keep_orig=True, worker_id=_rwid, stopped=stopped,
                        )
                        v.path = new_p
                        _rem_ok = True
                        _v_el = max(0.1, time.monotonic() - _t_v0)
                        _new_b = _safe_size(new_p)
                        _new_k = int(_new_b * 8 / v_dur / 1000) if (_new_b > 0 and v_dur > 0.5) else 0
                        aplog.write("③转竖屏", f"[{_rwname}] 转竖屏成功：《{v.title}》{_fmt_vert_delta(_orig_b, _new_b, _v_el)}", level="OK", account=v.account, day_iso=day_iso)
                        aplog.record_event(
                            v.account, v.title, "vertical", source="全自动", ok=True, path=new_p,
                            orig_bytes=_orig_b, new_bytes=_new_b, orig_res=_orig_res, new_res="1080×1920",
                            orig_kbps=_orig_k, new_kbps=_new_k, cq=_cq_used, worker=_rwname,
                            elapsed_sec=_v_el, day_iso=day_iso,
                        )
                        _set_acc(v.account, status="running", stage="转竖屏", detail=f"[{_rwname}]已转竖屏：《{v.title[:18]}》")
                        with p_lock:
                            v_done[0] += 1
                            vd_n = v_done[0]
                            if on_progress:
                                on_progress(f"③/⑥ 自动转竖屏（{vd_n}/{vert_total}）：{v.title[:20]}…")
                        _emit_task({"op": "done", "id": tid_v, "account": v.account, "title": v.title, "summary": f"[{_rwname}]转竖屏完成"}, deps)
                        _emit_task({"op": "phase", "stage_idx": 3, "label": "自动转竖屏", "done": vd_n, "total": vert_total, "unit": "条"}, deps)
                    except worker_hub.WorkerLostError as we:
                        aplog.write("③转竖屏", f"子端「{_rwname}」转竖屏中断({we})，自动回退本机：《{v.title}》", level="WARN", account=v.account, day_iso=day_iso)
                    except omapi.Stopped:
                        pub.drop_one()
                        return

                if not _rem_ok:
                    with vert_sem:
                        if (stopped and stopped()) or pub.is_account_halted(v.account):
                            pub.drop_one()
                            return
                        _emit_task({
                            "op": "start", "id": tid_v, "stage": "转竖屏", "tone": "acc",
                            "account": v.account, "title": v.title, "metric": init_full, "pct": 0 if v_dur > 0 else None,
                        }, deps)
                        _set_acc(v.account, status="running", stage=f"转竖屏·{init_short}" if v_dur > 0 else "转竖屏", detail=f"正在转竖屏：《{v.title[:20]}》")
                        aplog.write("③转竖屏", f"开始转竖屏：《{v.title}》", level="INFO", account=v.account, day_iso=day_iso)

                        def _on_v_prog(done_s: float, tot_s: float, _v=v, _tid=tid_v):
                            full_s, short_s, pct_v = fmt_dur_progress(done_s, tot_s)
                            _emit_task({
                                "op": "update", "id": _tid, "stage": "转竖屏", "tone": "acc",
                                "metric": full_s, "pct": pct_v,
                            }, deps)
                            _set_acc(_v.account, status="running", stage=f"转竖屏·{short_s}", detail=f"正在转 {full_s}：《{_v.title[:18]}》")

                        _t_v0 = time.monotonic()
                        try:
                            v_kw: dict[str, Any] = {"stop": stopped, "keep_orig": False}
                            if _fn_accepts(to_vert_fn, "out_subdir"):
                                v_kw["out_subdir"] = vertical.VERT_DIR
                            if _fn_accepts(to_vert_fn, "on_progress"):
                                v_kw["on_progress"] = _on_v_prog
                            if _fn_accepts(to_vert_fn, "total_dur"):
                                v_kw["total_dur"] = v_dur
                            if _fn_accepts(to_vert_fn, "cq"):
                                v_kw["cq"] = _cq_used
                            new_p, _orig = to_vert_fn(v.path, ff, **v_kw)
                            v.path = new_p
                            _v_el = max(0.1, time.monotonic() - _t_v0)
                            _new_b = _safe_size(new_p)
                            _new_k = int(_new_b * 8 / v_dur / 1000) if (_new_b > 0 and v_dur > 0.5) else 0
                            aplog.write("③转竖屏", f"转竖屏成功：《{v.title}》{_fmt_vert_delta(_orig_b, _new_b, _v_el)}", level="OK", account=v.account, day_iso=day_iso)
                            aplog.record_event(
                                v.account, v.title, "vertical", source="全自动", ok=True, path=new_p,
                                orig_bytes=_orig_b, new_bytes=_new_b, orig_res=_orig_res, new_res="1080×1920",
                                orig_kbps=_orig_k, new_kbps=_new_k, cq=_cq_used, worker="本机",
                                elapsed_sec=_v_el, day_iso=day_iso,
                            )
                            _set_acc(v.account, status="running", stage="转竖屏", detail=f"已转竖屏：《{v.title[:20]}》")
                            with p_lock:
                                v_done[0] += 1
                                vd_n = v_done[0]
                                if on_progress:
                                    on_progress(f"③/⑥ 自动转竖屏（{vd_n}/{vert_total}）：{v.title[:20]}…")
                            _emit_task({"op": "done", "id": tid_v, "account": v.account, "title": v.title, "summary": "转竖屏完成"}, deps)
                            _emit_task({"op": "phase", "stage_idx": 3, "label": "自动转竖屏", "done": vd_n, "total": vert_total, "unit": "条"}, deps)
                        except Exception as e:
                            _emit_task({"op": "done", "id": tid_v, "account": v.account, "title": v.title, "summary": "转竖屏失败"}, deps)
                            aplog.write("③转竖屏", f"转竖屏失败：《{v.title}》—— {str(e)[:80]}", level="ERROR", account=v.account, day_iso=day_iso)
                            aplog.record_event(
                                v.account, v.title, "vertical", source="全自动", ok=False, path=v.path,
                                orig_bytes=_orig_b, orig_res=_orig_res, orig_kbps=_orig_k, worker="本机",
                                reason=str(e)[:120], day_iso=day_iso,
                            )
                            _set_acc(v.account, detail=f"转竖屏失败：《{v.title[:16]}》", skip_delta=1)
                            with p_lock:
                                skipped_items.append({"account": v.account, "title": v.title, "reasons": [f"转竖屏失败:{str(e)[:40]}"], "path": v.path})
                            pub.drop_one()
                            return

            # 1b) 4K / 高码率竖屏「大胖子瘦身」（优先派给 5 台 2060 子端；省不到 20% 自动留原片）
            if id(v) in needs_slim_ids:
                tid_s = f"slim:{id(v)}"
                _orig_b, _orig_res, _orig_k, v_dur = _video_meta(v.path, v.checks)
                _cq_used = vertical.clamp_cq(st.get("vertical_cq", vertical.DEFAULT_CQ))
                _s_ok = False
                _slimmed = False
                _used_wk = "本机"
                _new_p = v.path
                _t_s0 = time.monotonic()
                _swid = _whub.pick_worker(v.account, "slim_vertical", st) if _whub is not None else None
                if _swid and _whub is not None:
                    _swname = _whub.worker_name(_swid)
                    _emit_task({
                        "op": "start", "id": tid_s, "stage": f"{_swname}高码率瘦身", "tone": "acc",
                        "account": v.account, "title": v.title, "metric": f"派给[{_swname}]", "pct": None,
                    }, deps)
                    _set_acc(v.account, status="running", stage=f"{_swname}瘦身", detail=f"已派给[{_swname}]压大体积竖屏：《{v.title[:16]}》")
                    try:
                        _new_p, _orig, _slimmed = _whub.run_slim_vertical(
                            st, v.path, account=v.account, title=v.title,
                            cq=_cq_used, worker_id=_swid, stopped=stopped,
                        )
                        _used_wk = _swname
                        _s_ok = True
                    except worker_hub.WorkerLostError as we:
                        aplog.write("③瘦身", f"子端「{_swname}」瘦身中断({we})，回退本机：《{v.title}》", level="WARN", account=v.account, day_iso=day_iso)
                    except omapi.Stopped:
                        pub.drop_one()
                        return
                if not _s_ok:
                    with vert_sem:
                        if (stopped and stopped()) or pub.is_account_halted(v.account):
                            pub.drop_one()
                            return
                        _emit_task({
                            "op": "start", "id": tid_s, "stage": "高码率瘦身", "tone": "acc",
                            "account": v.account, "title": v.title, "metric": f"{_orig_b / 1048576:.0f}MB", "pct": None,
                        }, deps)
                        try:
                            _new_p, _orig, _slimmed = slim_vert_fn(
                                v.path, ff, stop=stopped, cq=_cq_used, out_subdir=vertical.VERT_DIR,
                            )
                            _used_wk = "本机"
                            _s_ok = True
                        except Exception as e:
                            # 瘦身失败绝不阻断原片直发，记一条 WARN 直接放行原片
                            aplog.write("③瘦身", f"高码率瘦身失败（改原片直发）：《{v.title}》—— {str(e)[:60]}", level="WARN", account=v.account, day_iso=day_iso)
                            _slimmed = False
                            _s_ok = True
                _s_el = max(0.1, time.monotonic() - _t_s0)
                if _slimmed and _new_p:
                    v.path = _new_p
                    _new_b = _safe_size(_new_p)
                    _new_k = int(_new_b * 8 / v_dur / 1000) if (_new_b > 0 and v_dur > 0.5) else 0
                    aplog.write("③瘦身", f"[{_used_wk}] 高码率竖屏瘦身成功：《{v.title}》{_fmt_vert_delta(_orig_b, _new_b, _s_el)}", level="OK", account=v.account, day_iso=day_iso)
                    aplog.record_event(
                        v.account, v.title, "vertical", source="全自动", ok=True, path=_new_p,
                        orig_bytes=_orig_b, new_bytes=_new_b, orig_res=_orig_res, new_res="1080×1920",
                        orig_kbps=_orig_k, new_kbps=_new_k, cq=_cq_used, worker=_used_wk,
                        elapsed_sec=_s_el, day_iso=day_iso,
                    )
                else:
                    aplog.write("③瘦身", f"[{_used_wk}] 压后省不到 20%，保留原片直发：《{v.title}》", level="INFO", account=v.account, day_iso=day_iso)
                with p_lock:
                    v_done[0] += 1
                    vd_n = v_done[0]
                    if on_progress:
                        on_progress(f"③/⑥ 预处理（{vd_n}/{vert_total}）：{v.title[:20]}…")
                _emit_task({"op": "done", "id": tid_s, "account": v.account, "title": v.title, "summary": f"[{_used_wk}]瘦身完成" if _slimmed else "保留原片"}, deps)
                _emit_task({"op": "phase", "stage_idx": 3, "label": "自动转竖屏", "done": vd_n, "total": vert_total, "unit": "条"}, deps)

            # 2) 自动剪掉头像片尾卡片（优先派给空闲子端显卡，掉线自动回退本机）
            if id(v) in outro_plans:
                if (stopped and stopped()) or pub.is_account_halted(v.account):
                    pub.drop_one()
                    return
                pl = outro_plans[id(v)]
                tid_o = f"outro:{id(v)}"
                _o_wk = "本机"
                _o_done_ok = False
                new_p = v.path
                gone = 0.0
                _owid = _whub.pick_worker(v.account, "outro_cut", st) if _whub is not None else None
                if _owid and _whub is not None:
                    _owname = _whub.worker_name(_owid)
                    _emit_task({
                        "op": "start", "id": tid_o, "stage": f"{_owname}剪片尾", "tone": "acc",
                        "account": v.account, "title": v.title, "metric": f"从 {outrocheck.fmt_time(pl['start'])} 剪", "pct": None,
                    }, deps)
                    _set_acc(v.account, status="running", stage=f"{_owname}剪片尾", detail=f"已派给[{_owname}]剪片尾：《{v.title[:18]}》")
                    aplog.write("③剪结尾", f"派给子端「{_owname}」剪片尾（从 {outrocheck.fmt_time(pl['start'])} 剪）：《{v.title}》", level="INFO", account=v.account, day_iso=day_iso)
                    try:
                        new_p, _orig = _whub.run_outro_cut(
                            st, v.path, account=v.account, title=v.title,
                            start_sec=float(pl["start"]), worker_id=_owid, stopped=stopped,
                        )
                        dur_o = float((v.checks or {}).get("dur") or 0.0)
                        gone = max(0.0, round(dur_o - float(pl["start"]), 1)) if dur_o > float(pl["start"]) else 0.0
                        _o_wk = _owname
                        _o_done_ok = True
                    except worker_hub.WorkerLostError as we:
                        aplog.write("③剪结尾", f"子端「{_owname}」剪片尾中断({we})，自动回退本机：《{v.title}》", level="WARN", account=v.account, day_iso=day_iso)
                    except omapi.Stopped:
                        pub.drop_one()
                        return
                try:
                    if not _o_done_ok:
                        with outro_sem:
                            if (stopped and stopped()) or pub.is_account_halted(v.account):
                                pub.drop_one()
                                return
                            _emit_task({
                                "op": "start", "id": tid_o, "stage": "剪片尾", "tone": "acc",
                                "account": v.account, "title": v.title, "metric": f"从 {outrocheck.fmt_time(pl['start'])} 剪", "pct": None,
                            }, deps)
                            _set_acc(v.account, status="running", stage="剪片尾", detail=f"正在剪片尾：《{v.title[:20]}》")
                            aplog.write("③剪结尾", f"开始剪片尾（从 {outrocheck.fmt_time(pl['start'])} 剪）：《{v.title}》", level="INFO", account=v.account, day_iso=day_iso)
                            new_p, _orig, gone = outro_cut_fn(v.path, pl["start"], ff, stop=stopped)
                            _o_wk = "本机"
                    v.path = new_p
                    wmstore.OUTRO.put(new_p, {"hits": pl.get("hits") or [{"start": pl["start"], "cut": gone}], "shot": pl.get("shot") or ""}, ok=True, blurred=True)
                    rec_item = {
                        "account": v.account,
                        "title": v.title,
                        "start_sec": round(float(pl["start"]), 2),
                        "cut_sec": round(float(gone or 0), 2),
                        "reason": pl.get("reason") or "头像片尾卡片",
                        "shot": pl.get("shot") or "",
                        "day_iso": day_iso,
                    }
                    aplog.write("③剪结尾", f"[{_o_wk}] 剪片尾成功（剪掉末尾 {gone:.1f} 秒）：《{v.title}》", level="OK", account=v.account, day_iso=day_iso)
                    aplog.record_event(
                        v.account, v.title, "outro", source="全自动", ok=True, path=new_p,
                        cut_sec=float(gone or 0), worker=_o_wk, day_iso=day_iso,
                    )
                    _set_acc(v.account, status="running", stage="剪片尾", detail=f"[{_o_wk}]已剪片尾 {gone:.1f}s：《{v.title[:18]}》", outro_delta=1)
                    with p_lock:
                        o_done[0] += 1
                        od_n = o_done[0]
                        outro_cut_items.append(rec_item)
                        outro_cut_by_vid[id(v)] = rec_item
                        if on_progress:
                            on_progress(f"③/⑥ 自动剪片尾（{od_n}/{outro_total}）：{v.title[:20]}…")
                    _emit_task({"op": "done", "id": tid_o, "account": v.account, "title": v.title, "summary": f"[{_o_wk}]已剪末尾 {gone:.1f}s"}, deps)
                    _emit_task({"op": "phase", "stage_idx": 3, "label": "自动剪片尾", "done": od_n, "total": outro_total, "unit": "条"}, deps)
                except Exception as e:
                    _emit_task({"op": "done", "id": tid_o, "account": v.account, "title": v.title, "summary": "剪片尾失败"}, deps)
                    aplog.write("③剪结尾", f"剪片尾失败：《{v.title}》—— {str(e)[:80]}", level="ERROR", account=v.account, day_iso=day_iso)
                    aplog.record_event(
                        v.account, v.title, "outro", source="全自动", ok=False, path=v.path,
                        reason=str(e)[:120], day_iso=day_iso,
                    )
                    _set_acc(v.account, detail=f"剪片尾失败：《{v.title[:16]}》", skip_delta=1)
                    with p_lock:
                        skipped_items.append({"account": v.account, "title": v.title, "reasons": [f"自动剪片尾失败:{str(e)[:40]}"], "path": v.path})
                    pub.drop_one()
                    return

            if (stopped and stopped()) or pub.is_account_halted(v.account):
                pub.drop_one()
                return
            # 3) 整理标题 / 话题后立刻“提前交卷”送进发布队列
            _rename_one(v)
            if stopped and stopped():
                return
            pub.feed(v)

        try:
            heavy_futs = []
            if heavy_vs:
                _wh = deps.get("worker_hub") or worker_hub.active_hub()
                _rem_cap = sum(int(w.get("max_vert") or 1) for w in (_wh.list_workers() if _wh else []) if w.get("online") and not w.get("paused"))
                heavy_pool = ThreadPoolExecutor(max_workers=max(vw + _rem_cap, 2))
            else:
                heavy_pool = None
            try:
                if heavy_pool is not None:
                    heavy_futs = [heavy_pool.submit(_process_heavy, v) for v in heavy_vs]
                # 快车道（本来就是竖屏且无需剪片尾）不等重车道，改完标题立刻推进发布队列开传
                for v in fast_vs:
                    if stopped and stopped():
                        break
                    if pub.is_account_halted(v.account):
                        pub.drop_one()
                        continue
                    _rename_one(v)
                    if stopped and stopped():
                        break
                    pub.feed(v)
                for f in heavy_futs:
                    f.result()
            finally:
                if heavy_pool is not None:
                    heavy_pool.shutdown(wait=True)
        finally:
            pub.close()

        converted_count = v_done[0]
        batch1 = pub.wait()

    cleaned_dirs = _clean_emptied_dirs(st, pub_dirs)
    for cd in cleaned_dirs:
        aplog.write("④清理", f"已清残留并删空目录：{cd}", level="OK", day_iso=day_iso)

    # ⑤/⑥ 发后后台核对 + 对「确定没发上」自动拎回并最多自动补发 1 轮
    from .assistant import AssistantAgent
    agent = AssistantAgent(st, rec, deps=deps)
    touched_nicks = sorted({x["account"] for x in batch1["published"]})
    retried_ok: list[dict] = []
    retried_fail: list[dict] = []
    unsure_items = list(batch1["unsure"])
    uncertain_missing: list[dict] = []

    key_errors = list(batch1.get("key_errors") or [])
    if touched_nicks and not (stopped and stopped()):
        _emit_task({"op": "phase", "stage_idx": 5, "label": "后台查漏发", "done": 0, "total": len(touched_nicks), "unit": "个号"}, deps)
        _emit_task({"op": "start", "id": "verify:all", "stage": "查漏发", "tone": "acc", "account": f"{len(touched_nicks)}个号", "title": "核对企鹅号后台已发作品", "metric": f"共 {len(touched_nicks)} 个号", "pct": None}, deps)
        for nk in touched_nicks:
            _set_acc(nk, status="running", stage="后台核对", detail="正在核对企鹅号后台有没有漏发…")
        if on_progress:
            on_progress(f"⑤/⑥ 正在去后台核对刚才发布的 {len(touched_nicks)} 个账号有没有漏发…")
        vres = agent.tool_verify_backend(day=day_iso, accounts=touched_nicks, on_progress=on_progress, stopped=stopped)
        _emit_task({"op": "done", "id": "verify:all", "account": f"{len(touched_nicks)}个号", "title": "后台漏发核对", "summary": "核对完成"}, deps)
        _emit_task({"op": "phase", "stage_idx": 5, "label": "后台查漏发", "done": len(touched_nicks), "total": len(touched_nicks), "unit": "个号"}, deps)
        uncertain_missing = list(vres.get("uncertain_missing") or [])
        conf_miss = [
            x for x in (vres.get("confirmed_missing") or [])
            if x.get("can_pull_back") and x.get("row_id") is not None
        ]
        if conf_miss and not (stopped and stopped()):
            aplog.write("⑤核对", f"发现 {len(conf_miss)} 条确定没发上，开始自动拎回并补发（最多 1 轮）", level="WARN", day_iso=day_iso)
            if on_progress:
                on_progress(f"⑤/⑥ 发现 {len(conf_miss)} 条确定没发上，正在自动拎回并补发（最多 1 轮）…")
            pb = agent.tool_pull_back_for_republish(
                [{"row_id": x["row_id"], "account": x["account"], "title": x["title"]} for x in conf_miss],
                target_day=day_iso,
                confirmed_only=True,
                on_progress=on_progress,
            )
            retry_vs = [
                apisrc.ApiVideo(
                    path=m["new_path"],
                    title=os.path.splitext(os.path.basename(m["new_path"]))[0],
                    account=m["account"],
                    date=md,
                    folder=os.path.dirname(m["new_path"]),
                )
                for m in (pb.get("moved") or [])
                if m.get("new_path") and os.path.isfile(m["new_path"])
            ]
            if retry_vs and not (stopped and stopped()):
                pub_dirs2: dict[str, dict] = {}
                batch2 = _publish_batch(
                    st, rec, day_iso, accs_by_nick, retry_vs, pub_dirs2,
                    on_progress=on_progress, stopped=stopped, deps=deps,
                    stage_prefix="⑤/⑥ 自动补发漏发",
                    acc_state=acc_state, state_lock=state_lock,
                )
                retried_ok = batch2["published"]
                retried_fail = batch2["failed"]
                unsure_items.extend(batch2["unsure"])
                key_errors += list(batch2.get("key_errors") or [])
                cleaned_dirs += _clean_emptied_dirs(st, pub_dirs2)

    # ⑥/⑥ 扫描黑封面 / 模糊封面 + 自动截清晰图
    black_items: list[dict] = []
    exported_covers = 0
    if touched_nicks and not (stopped and stopped()):
        _emit_task({"op": "phase", "stage_idx": 6, "label": "扫描封面", "done": 0, "total": len(touched_nicks), "unit": "个号"}, deps)
        _emit_task({"op": "start", "id": "cover:all", "stage": "查封面", "tone": "acc", "account": f"{len(touched_nicks)}个号", "title": "扫描黑封面与模糊封面", "metric": f"共 {len(touched_nicks)} 个号", "pct": None}, deps)
        for nk in touched_nicks:
            _set_acc(nk, status="running", stage="查封面", detail="正在扫描黑封面 / 模糊封面…")
        if on_progress:
            on_progress(f"⑥/⑥ 正在扫描本次 {len(touched_nicks)} 个账号的黑封面 / 模糊封面…")
        bres = agent.tool_check_black_covers(
            day=day_iso, accounts=touched_nicks, auto_export=True,
            on_progress=on_progress, stopped=stopped,
        )
        _emit_task({"op": "done", "id": "cover:all", "account": f"{len(touched_nicks)}个号", "title": "封面扫描", "summary": "扫描完成"}, deps)
        _emit_task({"op": "phase", "stage_idx": 6, "label": "扫描封面", "done": len(touched_nicks), "total": len(touched_nicks), "unit": "个号"}, deps)
        black_items = list(bres.get("items") or [])
        exported_covers = int(bres.get("exported_count") or 0)
        if black_items:
            aplog.write("⑥封面", f"发现问题封面 {len(black_items)} 条，已自动导出清晰封面 {exported_covers} 张", level="WARN", day_iso=day_iso)
        else:
            aplog.write("⑥封面", "封面扫描完毕，未发现黑封面/模糊封面", level="OK", day_iso=day_iso)

    # 结算每个参与账号的最终卡片状态
    sent_final = rec.sent_on(day_iso)
    key_err_nicks = {e.get("account") for e in key_errors}
    batch_block_map = {b["account"]: b for b in batch_game_blocks}
    was_stopped_now = bool(stopped and stopped())
    for nk in sorted(ready_nicks):
        s_now = int(sent_final.get(nk, 0))
        q_now = int(plan.quota_on(st, nk, day_iso) or 0)
        is_free = bool(st.get("quota_open", False) or plan.is_free(st, nk))
        pub_k = sum(1 for x in batch1["published"] if x["account"] == nk)
        unsure_k = sum(1 for x in unsure_items if x["account"] == nk)
        fail_k = sum(1 for x in batch1["failed"] + retried_fail if x["account"] == nk)
        skip_k = sum(1 for x in skipped_items if x["account"] == nk)
        if nk in key_err_nicks:
            _set_acc(nk, status="error", stage="密钥失效", sent=s_now, detail="密钥失效，请到设置重新搬账号")
        elif nk in batch_block_map:
            blk_n = batch_block_map[nk]
            hn, tn = len(blk_n.get("hits") or []), int(blk_n.get("total_count") or 0)
            _set_acc(nk, status="error", stage="整批拦下", sent=s_now,
                     detail=f"关键词疑似串游戏（{hn}/{tn} 条），请在左侧战报拍板")
        elif was_stopped_now:
            _set_acc(nk, status="waiting", stage="已停止", sent=s_now, detail=f"已手动停止（本轮已发 {pub_k} 条）")
        elif unsure_k:
            _set_acc(nk, status="error", stage="待核对", sent=s_now, detail=f"结果不明 {unsure_k} 条，失败 {fail_k} 条")
        elif fail_k > 0:
            _set_acc(nk, status="error", stage="部分失败", sent=s_now, detail=f"本轮已发 {pub_k} 条，失败 {fail_k} 条")
        elif (not is_free) and q_now > 0 and s_now >= q_now:
            _set_acc(nk, status="done", stage="已发满", sent=s_now, target=q_now, detail=f"今日已发满 {s_now}/{q_now} 条")
        elif skip_k > 0 and pub_k == 0:
            _set_acc(nk, status="error", stage="待拍板", sent=s_now, detail=f"本轮 {skip_k} 条被检查拦下，待拍板")
        else:
            _set_acc(nk, status="done", stage="已完成", sent=s_now, detail=f"本轮已发 {pub_k} 条" + (f"，拦下 {skip_k} 条" if skip_k else ""))

    # 汇总按账号统计
    all_nicks = sorted(ready_nicks)
    per_account = []
    for nk in all_nicks:
        per_account.append({
            "account": nk,
            "published": sum(1 for x in batch1["published"] if x["account"] == nk),
            "unsure": sum(1 for x in unsure_items if x["account"] == nk),
            "retried": sum(1 for x in retried_ok if x["account"] == nk),
            "failed": sum(1 for x in batch1["failed"] + retried_fail if x["account"] == nk),
            "skipped": sum(1 for x in skipped_items if x["account"] == nk),
        })

    was_stopped = bool(stopped and stopped())
    pub_n = len(batch1["published"])
    ret_n = len(retried_ok)
    fail_n = len(batch1["failed"]) + len(retried_fail)
    uns_n = len(unsure_items)
    skip_n = len(skipped_items)
    blk_acc_n = len(batch_game_blocks)
    auto_dup_n = len(auto_dup_renamed)
    summary = (
        ("已手动停止。" if was_stopped else "今日 16 个号全自动运行完成。")
        + f" 共发布 {pub_n} 条"
        + (f"（含自动补发 {ret_n} 条）" if ret_n else "")
        + (f"，同名自动改名 {auto_dup_n} 条" if auto_dup_n else "")
        + (f"，整批串游戏拦截 {blk_acc_n} 个号" if blk_acc_n else "")
        + (f"，拦下异常 {skip_n} 条" if skip_n else "")
        + (f"，失败 {fail_n} 条" if fail_n else "")
        + (f"，结果不明 {uns_n} 条，待核对" if uns_n else "")
        + (f"，发现问题封面 {len(black_items)} 条" if black_items else "，无黑封面")
        + "。"
    )
    aplog.write("批次结束", summary, level=("WARN" if (fail_n or uns_n or blk_acc_n or was_stopped) else "OK"), day_iso=day_iso)
    if (pub_n > 0 or ret_n > 0) and not deps:
        try:
            from . import wecom_sheet as _ws
            _ws.schedule_auto_fill(st, rec, day_iso)
        except Exception:
            pass

    return {
        "day_iso": day_iso,
        "md": md,
        "stopped": was_stopped,
        "published_count": pub_n,
        "retried_count": ret_n,
        "failed_count": fail_n,
        "unsure_count": uns_n,
        "unsure_items": unsure_items,
        "skipped_count": skip_n,
        "converted_count": converted_count,
        "outro_cut_count": len(outro_cut_items),
        "outro_cut_items": outro_cut_items,
        "renamed_count": renamed_count,
        "auto_dup_renamed_count": auto_dup_n,
        "auto_dup_renamed_items": auto_dup_renamed,
        "cleaned_dirs_count": len(cleaned_dirs),
        "black_covers": black_items,
        "exported_covers_count": exported_covers,
        "uncertain_missing": uncertain_missing,
        "skipped_items": skipped_items,
        "batch_game_blocks": batch_game_blocks,
        "failed_items": batch1["failed"] + retried_fail,
        "key_errors": key_errors,
        "missing_accounts": prep["missing_accounts"],
        "waiting_folders": prep.get("waiting_folders") or [],
        "done_accounts": prep["done_accounts"],
        "per_account": per_account,
        "enabled_checks": chk["enabled"],
        "summary": summary,
    }


HARD_SKIP_KEYWORDS = ("视频打不开", "文件损坏", "0 字节", "0字节", "以前发过同名", "本批里有同名", "内容完全相同", "密钥失效")


def classify_issue_item(item: dict[str, Any]) -> dict[str, str]:
    """把一条待拍板 / 失败视频归类，给战报卡片与 AI 助手提供对症处理方案。

    kind 取值：
      - dup_file   : 文件内容字节完全相同的重复副本（不可改名重发，只能移到重复删除）
      - dup        : 历史发过同名（可 AI 改名并发布 / 移到重复删除）
      - dup_batch  : 本批里有同名重复（可 AI 改名并发布 / 移到重复删除）
      - retry      : 转竖屏 / 剪片尾 / 上传发布失败（可重试/重转补发 / 移走不发）
      - override   : 内容质检疑似误拦（可放行补发 / 移走不发）
      - corrupt    : 0 字节 / 打不开 / 文件损坏（只能移到重复删除）
      - key_error  : 账号密钥失效（需去设置重填）
    """
    reasons = [str(r) for r in (item.get("reasons") or []) if r]
    if item.get("error"):
        reasons.append(str(item["error"]))
    if item.get("desc"):
        reasons.append(str(item["desc"]))
    joined = " ".join(reasons)

    if "密钥失效" in joined:
        return {"kind": "key_error", "badge": "密钥失效", "tone": "bad", "action_label": ""}
    if any(k in joined for k in ("视频打不开", "文件损坏", "0 字节", "0字节")):
        return {"kind": "corrupt", "badge": "文件损坏", "tone": "bad", "action_label": ""}
    if "内容完全相同" in joined:
        return {"kind": "dup_file", "badge": "重复文件", "tone": "bad", "action_label": ""}
    if "本批里有同名" in joined:
        return {"kind": "dup_batch", "badge": "批内重名", "tone": "warn", "action_label": "✦ AI 改名并发布"}
    if "以前发过同名" in joined or "发过同名" in joined or "改名失败" in joined or "手动改名未生效" in joined:
        return {"kind": "dup", "badge": "重名", "tone": "warn", "action_label": "✦ AI 改名并发布"}
    if "转竖屏失败" in joined:
        return {"kind": "retry", "badge": "转竖屏失败", "tone": "bad", "action_label": "↻ 重转并补发"}
    if "剪片尾失败" in joined or "自动剪片尾失败" in joined:
        return {"kind": "retry", "badge": "剪片尾失败", "tone": "bad", "action_label": "↻ 重试并补发"}
    if any(k in joined for k in ("发布失败", "上传失败", "超时", "另一个程序", "网络")):
        return {"kind": "retry", "badge": "发布失败", "tone": "bad", "action_label": "↻ 重试补发"}

    # 内容质检误拦：提炼一眼看懂的短胶囊标签
    badge = "待核"
    if "10分钟" in joined or "超长" in joined:
        badge = "疑似超长"
    elif "没有声音" in joined or "无音轨" in joined or "静音" in joined:
        badge = "疑似无声"
    elif "像《" in joined or "提到《" in joined or "放错" in joined or "串游戏" in joined:
        badge = "疑似串游戏"
    elif "水印" in joined:
        badge = "疑似水印"
    elif "口播" in joined or "广告" in joined:
        badge = "疑似广告"
    elif "日期" in joined:
        badge = "标题日期"
    elif "糊" in joined or "清晰" in joined:
        badge = "画质偏糊"
    elif "片尾" in joined or "结尾" in joined:
        badge = "片尾待核"
    elif "平台" in joined or "敏感" in joined or "禁词" in joined:
        badge = "标题敏感词"
    return {"kind": "override", "badge": badge, "tone": "acc", "action_label": "✓ 没问题，放行补发"}


def is_overridable_item(item: dict[str, Any]) -> bool:
    """判断一条待拍板/失败视频是否允许用户一键放行/重试补发（重名与损坏片不直接放行）。"""
    path = str(item.get("path") or "").strip()
    if not path:
        return False
    cls = classify_issue_item(item)
    return cls["kind"] in ("override", "retry")


def trash_issue_items(
    items: list[dict[str, Any]],
    *,
    day: str = "",
    watch: WatchState | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """把选中的重复/损坏/不发视频连同名封面安全移进旁边的「重复删除」文件夹（不真删）。"""
    deps = deps or {}
    from .assistant import parse_day
    day_iso = parse_day(day, deps.get("today_fn"))
    moved: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_p: set[str] = set()
    for it in items or []:
        nick = str(it.get("account") or "").strip()
        path = str(it.get("path") or "").strip()
        title = str(it.get("title") or (os.path.splitext(os.path.basename(path))[0] if path else "")).strip()
        if not path:
            errors.append({"account": nick, "title": title, "error": "缺少文件路径"})
            continue
        pk = pkey(path)
        if pk in seen_p:
            continue
        seen_p.add(pk)
        if not os.path.isfile(path):
            errors.append({"account": nick, "title": title, "error": "文件已不在原目录（可能已移走或已发）"})
            continue
        try:
            pair_p = vertical.paired_orig(path) or vertical.paired_vert(path)
            covs = apicover.find_all(path)
            dsts = dupname.trash(path, covers=covs)
            if watch is not None:
                watch.skipped_fingerprints.pop(pk, None)
                if pair_p:
                    watch.skipped_fingerprints.pop(pkey(pair_p), None)
            moved.append({"account": nick, "title": title, "old_path": path, "new_path": dsts[0] if dsts else ""})
            aplog.write("移重复删除", f"已移入「{dupname.TRASH}」：《{title}》", level="OK", account=nick, day_iso=day_iso)
        except Exception as e:
            errors.append({"account": nick, "title": title, "error": str(e)[:80]})
            aplog.write("移重复删除", f"移入失败：《{title}》—— {str(e)[:80]}", level="ERROR", account=nick, day_iso=day_iso)
    parts = []
    if moved:
        parts.append(f"已将 {len(moved)} 条视频安全移入「{dupname.TRASH}」文件夹（随时可找回）")
    if errors:
        parts.append(f"{len(errors)} 条未能移动：" + "；".join(f"《{x['title'][:16]}》({x['error']})" for x in errors[:3]))
    return {
        "ok": bool(moved) and not errors,
        "moved": moved,
        "moved_count": len(moved),
        "errors": errors,
        "summary": "；".join(parts) if parts else "没有可移入「重复删除」的文件。",
    }


def _rename_video_and_covers(old_path: str, new_title: str) -> str:
    """安全将视频及同级同名封面/说明文件改名为 new_title，不覆盖已有文件。
    2026-12-24: 双向同步配对的「竖屏\\」转好版与外层原片，杜绝闲时预热+AI改名后残留旧名孤儿竖屏副本。"""
    from .vertical import VERT_DIR, paired_orig
    d, base = os.path.split(old_path)
    old_stem, ext = os.path.splitext(base)
    new_path = os.path.join(d, new_title + ext)
    if os.path.normcase(os.path.abspath(new_path)) == os.path.normcase(os.path.abspath(old_path)):
        return old_path
    if os.path.exists(new_path):
        raise FileExistsError(f"目标文件已存在：{os.path.basename(new_path)}")
    # 改名前先记下配对文件路径（外层原片 <-> 竖屏\子文件）
    pair_src = ""
    if os.path.basename(d) == VERT_DIR:
        pair_src = paired_orig(old_path)
    else:
        vdir = os.path.join(d, VERT_DIR)
        if os.path.isdir(vdir):
            try:
                for fn in os.listdir(vdir):
                    sv, ev = os.path.splitext(fn)
                    if ev.lower() in apisrc.VIDEO_EXTS and sv.strip().casefold() == old_stem.strip().casefold():
                        cand = os.path.join(vdir, fn)
                        if os.path.isfile(cand):
                            pair_src = cand
                            break
            except OSError:
                pass
    os.rename(old_path, new_path)

    def _rename_sidecars(folder: str, stem_old: str, stem_new: str):
        try:
            entries = os.listdir(folder)
        except OSError:
            return
        for fn in entries:
            s2, e2 = os.path.splitext(fn)
            if s2.strip() == stem_old.strip() and e2.lower() in (".jpg", ".jpeg", ".png", ".webp", ".txt"):
                src_c = os.path.join(folder, fn)
                dst_c = os.path.join(folder, stem_new + e2)
                if os.path.isfile(src_c) and not os.path.exists(dst_c):
                    try:
                        os.rename(src_c, dst_c)
                    except OSError:
                        pass

    _rename_sidecars(d, old_stem, new_title)
    if pair_src and os.path.isfile(pair_src):
        pd, pbase = os.path.split(pair_src)
        pstem, pext = os.path.splitext(pbase)
        ptgt = os.path.join(pd, new_title + pext)
        if not os.path.exists(ptgt):
            try:
                os.rename(pair_src, ptgt)
                _rename_sidecars(pd, pstem, new_title)
            except OSError:
                pass
    return new_path


def rename_and_publish(
    st,
    rec,
    items: list[dict[str, Any]],
    *,
    day: str = "",
    watch: WatchState | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """对同名重名视频调用 AI 换相近标题（保留 #话题，避开历史与本批已用标题），改名后立刻走全自动发布闭环。"""
    deps = deps or {}
    from .assistant import day_to_md, parse_day
    day_iso = parse_day(day, deps.get("today_fn"))
    md = day_to_md(day_iso)

    ai_cfg = aiconf.text(st, str(st.get("topic_model") or aiconf.TEXT_MODEL))
    dup_asker = deps.get("dup_asker")
    if dup_asker is None and not ai_cfg.key:
        no_key_sk = [
            {
                "account": str(it.get("account") or "").strip(),
                "title": str(it.get("title") or "").strip(),
                "path": str(it.get("path") or "").strip(),
                "reasons": ["以前发过同名，AI 改名失败：未配置阿里百炼 Key（可点「手动改名」直接起新标题）"],
            }
            for it in (items or [])
            if str(it.get("path") or "").strip() or str(it.get("title") or "").strip()
        ]
        return {
            "day_iso": day_iso, "md": md, "stopped": False,
            "published_count": 0, "retried_count": 0, "failed_count": 0, "unsure_count": 0,
            "skipped_count": len(no_key_sk), "converted_count": 0, "outro_cut_count": 0, "outro_cut_items": [],
            "renamed_count": 0, "cleaned_dirs_count": 0, "black_covers": [], "exported_covers_count": 0,
            "uncertain_missing": [], "skipped_items": no_key_sk, "failed_items": [], "key_errors": [],
            "missing_accounts": [], "waiting_folders": [], "done_accounts": [], "per_account": [],
            "enabled_checks": [], "renamed_items": [], "rename_errors": [{"title": "", "error": "未配置阿里百炼 Key"}],
            "summary": "AI 改名需要先在「设置」里填好阿里百炼 Key（也可直接点「手动改名」）。",
        }

    # 为涉及的每个账号收集所有不能撞名的标题集合（走索引只查涉及账号标题，避免全表扫 3 万行）
    accs_needed = {str(it.get("account") or "").strip() for it in (items or []) if str(it.get("account") or "").strip()}
    if hasattr(rec, "sent_titles_by_account"):
        taken_by_acc = rec.sent_titles_by_account(accs_needed)
    else:
        taken_by_acc = {}
        for r_row in rec.rows():
            if r_row.get("status") == "已发":
                rk_acc = str(r_row.get("account") or "").strip()
                if rk_acc in accs_needed:
                    nt_r = folders.norm_name(r_row.get("title") or "")
                    if nt_r:
                        taken_by_acc.setdefault(rk_acc, set()).add(nt_r)
    for it in items or []:
        nk = str(it.get("account") or "").strip()
        p_it = str(it.get("path") or "").strip()
        if nk and p_it and os.path.isdir(os.path.dirname(p_it)):
            try:
                for fn in os.listdir(os.path.dirname(p_it)):
                    st_fn, ex_fn = os.path.splitext(fn)
                    if ex_fn.lower() in apisrc.VIDEO_EXTS:
                        nt_fn = folders.norm_name(st_fn)
                        if nt_fn:
                            taken_by_acc.setdefault(nk, set()).add(nt_fn)
            except OSError:
                pass

    ledger = topic.Ledger(data_dir() / "改名记录.json")
    batch_at = f"{bj_str()}¦AI助手重名改名"
    renamed_vs: list[apisrc.ApiVideo] = []
    renamed_items: list[dict[str, Any]] = []
    rename_errors: list[dict[str, Any]] = []
    seen_p: set[str] = set()

    for idx, it in enumerate(items or [], 1):
        if stopped and stopped():
            break
        nick = str(it.get("account") or "").strip()
        path = str(it.get("path") or "").strip()
        title = str(it.get("title") or (os.path.splitext(os.path.basename(path))[0] if path else "")).strip()
        if not nick or not path:
            rename_errors.append({"account": nick, "title": title, "path": path, "error": "缺少账号或文件路径"})
            continue
        cls = classify_issue_item(it)
        if cls["kind"] not in ("dup", "dup_batch"):
            rename_errors.append({"account": nick, "title": title, "path": path, "error": "非同名重复视频，无需改名"})
            continue
        if not os.path.isfile(path):
            rename_errors.append({"account": nick, "title": title, "path": path, "error": "原视频文件已不在原目录"})
            continue
        pk = pkey(path)
        if pk in seen_p:
            continue
        seen_p.add(pk)

        if on_progress:
            on_progress(f"AI 改名中（{idx}/{len(items)}）：[{nick}] 《{title[:18]}》…")

        used_set = taken_by_acc.setdefault(nick, set())
        if folders.norm_name(title):
            used_set.add(folders.norm_name(title))

        def _is_taken(cand: str, _s=used_set, _d=os.path.dirname(path), _ext=os.path.splitext(path)[1]) -> bool:
            nc = folders.norm_name(cand)
            if not nc or nc in _s:
                return True
            if os.path.exists(os.path.join(_d, cand + _ext)):
                return True
            return False

        try:
            new_t = dupname.new_title(title, _is_taken, ai_cfg, asker=dup_asker)
        except Exception as e:
            rename_errors.append({"account": nick, "title": title, "path": path, "error": str(e)[:80]})
            aplog.write("重名改名", f"AI 改名出错：《{title}》—— {str(e)[:80]}", level="ERROR", account=nick, day_iso=day_iso)
            continue

        if not new_t:
            rename_errors.append({"account": nick, "title": title, "path": path, "error": "AI 多次尝试仍未生成不撞名的合适标题"})
            aplog.write("重名改名", f"AI 改名失败（未生成合适新标题）：《{title}》", level="WARN", account=nick, day_iso=day_iso)
            continue

        try:
            new_p = _rename_video_and_covers(path, new_t)
            try:
                ledger.add(batch_at, path, new_p)
            except Exception:
                pass
        except Exception as e:
            rename_errors.append({"account": nick, "title": title, "path": path, "error": f"文件改名失败：{str(e)[:60]}"})
            aplog.write("重名改名", f"文件改名失败：《{title}》→《{new_t}》—— {str(e)[:60]}", level="ERROR", account=nick, day_iso=day_iso)
            continue

        used_set.add(folders.norm_name(new_t))
        if watch is not None:
            watch.skipped_fingerprints.pop(pk, None)
        renamed_items.append({
            "account": nick, "old_title": title, "new_title": new_t,
            "old_path": path, "new_path": new_p,
        })
        aplog.write("重名改名", f"AI 改名成功：《{title}》→《{new_t}》", level="OK", account=nick, day_iso=day_iso)
        renamed_vs.append(apisrc.ApiVideo(path=new_p, title=new_t, account=nick, date=md, folder=os.path.dirname(new_p)))

    err_skipped = [
        {
            "account": r.get("account") or "",
            "title": r.get("title") or "",
            "path": r.get("path") or "",
            "reasons": [f"以前发过同名，AI 改名失败：{r.get('error') or '未知原因'}（可点「手动改名」直接起新标题）"],
        }
        for r in rename_errors
        if r.get("title") or r.get("path")
    ]

    if not renamed_vs:
        why_s = "；".join(f"《{r['title'][:16]}》({r['error']})" for r in rename_errors[:3]) or "没有可改名的同名视频"
        return {
            "day_iso": day_iso, "md": md, "stopped": False,
            "published_count": 0, "retried_count": 0, "failed_count": 0, "unsure_count": 0,
            "skipped_count": len(err_skipped), "converted_count": 0, "outro_cut_count": 0, "outro_cut_items": [],
            "renamed_count": 0, "cleaned_dirs_count": 0, "black_covers": [], "exported_covers_count": 0,
            "uncertain_missing": [], "skipped_items": err_skipped, "failed_items": [], "key_errors": [],
            "missing_accounts": [], "waiting_folders": [], "done_accounts": [], "per_account": [],
            "enabled_checks": [], "renamed_items": [], "rename_errors": rename_errors,
            "summary": f"未能完成 AI 改名补发：{why_s}。",
        }

    rep = run(
        st, rec,
        day=day_iso,
        explicit_videos=renamed_vs,
        watch=watch,
        on_progress=on_progress,
        stopped=stopped,
        deps=deps,
        skip_batch_game_guard=True,
    )
    if err_skipped:
        rep["skipped_items"] = list(rep.get("skipped_items") or []) + err_skipped
        rep["skipped_count"] = int(rep.get("skipped_count") or 0) + len(err_skipped)
    rep["renamed_items"] = renamed_items
    rep["rename_errors"] = rename_errors
    rep["renamed_count"] = int(rep.get("renamed_count") or 0) + len(renamed_items)
    pre = f"已 AI 改名 {len(renamed_items)} 条"
    if rename_errors:
        pre += f"（另有 {len(rename_errors)} 条改名失败）"
    rep["summary"] = f"{pre}。" + str(rep.get("summary") or "")
    return rep


def manual_rename_and_publish(
    st,
    rec,
    item: dict[str, Any],
    new_title: str,
    *,
    day: str = "",
    watch: WatchState | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """把一条重名视频改成用户手写的新标题（同步改同名封面与竖屏副本），并立刻走全自动发布闭环。"""
    deps = deps or {}
    from .assistant import day_to_md, parse_day
    day_iso = parse_day(day, deps.get("today_fn"))
    md = day_to_md(day_iso)

    nick = str((item or {}).get("account") or "").strip()
    path = str((item or {}).get("path") or "").strip()
    old_title = str((item or {}).get("title") or (os.path.splitext(os.path.basename(path))[0] if path else "")).strip()
    clean_new = topic.sanitize(str(new_title or "").strip())

    def _err_rep(err_msg: str) -> dict[str, Any]:
        err_item = {
            "account": nick, "title": old_title, "path": path,
            "reasons": [f"以前发过同名，手动改名未生效：{err_msg}"],
        }
        return {
            "day_iso": day_iso, "md": md, "stopped": False,
            "published_count": 0, "retried_count": 0, "failed_count": 0, "unsure_count": 0,
            "skipped_count": 1, "converted_count": 0, "outro_cut_count": 0, "outro_cut_items": [],
            "renamed_count": 0, "cleaned_dirs_count": 0, "black_covers": [], "exported_covers_count": 0,
            "uncertain_missing": [], "skipped_items": [err_item], "failed_items": [], "key_errors": [],
            "missing_accounts": [], "waiting_folders": [], "done_accounts": [], "per_account": [],
            "enabled_checks": [], "renamed_items": [],
            "rename_errors": [{"account": nick, "title": old_title, "path": path, "error": err_msg}],
            "summary": f"手动改名未生效：《{old_title[:16]}》({err_msg})。",
        }

    if not nick or not path:
        return _err_rep("缺少账号或文件路径")
    if not os.path.isfile(path):
        return _err_rep("原视频文件已不在原目录")
    if not clean_new or not folders.norm_name(clean_new):
        return _err_rep("新标题不能为空或全是符号")
    if folders.norm_name(clean_new) == folders.norm_name(old_title):
        return _err_rep("新标题和原标题一样，请换个不同的名字")

    if hasattr(rec, "sent_titles_by_account"):
        used_set = set(rec.sent_titles_by_account({nick}).get(nick) or set())
    else:
        used_set = {
            folders.norm_name(r_row.get("title") or "")
            for r_row in rec.rows()
            if r_row.get("status") == "已发" and str(r_row.get("account") or "").strip() == nick
        }
    if folders.norm_name(clean_new) in used_set:
        return _err_rep(f"新标题《{clean_new[:20]}》和这个号以前发过的还是重名，请换一个")
    ext = os.path.splitext(path)[1]
    dst_check = os.path.join(os.path.dirname(path), clean_new + ext)
    if os.path.normcase(os.path.abspath(dst_check)) != os.path.normcase(os.path.abspath(path)) and os.path.exists(dst_check):
        return _err_rep(f"文件夹里已经有同名文件《{clean_new[:20]}》，请换一个")

    if on_progress:
        on_progress(f"正在改名并准备发布：[{nick}] 《{old_title[:16]}》→《{clean_new[:16]}》…")

    try:
        new_p = _rename_video_and_covers(path, clean_new)
        try:
            topic.Ledger(data_dir() / "改名记录.json").add(f"{bj_str()}¦AI助手手动改名", path, new_p)
        except Exception:
            pass
    except Exception as e:
        aplog.write("重名改名", f"手动改名失败：《{old_title}》→《{clean_new}》—— {str(e)[:60]}", level="ERROR", account=nick, day_iso=day_iso)
        return _err_rep(f"文件改名失败：{str(e)[:60]}")

    if watch is not None:
        watch.skipped_fingerprints.pop(pkey(path), None)
    aplog.write("重名改名", f"手动改名成功：《{old_title}》→《{clean_new}》", level="OK", account=nick, day_iso=day_iso)
    v_new = apisrc.ApiVideo(path=new_p, title=clean_new, account=nick, date=md, folder=os.path.dirname(new_p))
    rep = run(
        st, rec,
        day=day_iso,
        explicit_videos=[v_new],
        watch=watch,
        on_progress=on_progress,
        stopped=stopped,
        deps=deps,
        skip_batch_game_guard=True,
    )
    rep["renamed_items"] = [{"account": nick, "old_title": old_title, "new_title": clean_new, "old_path": path, "new_path": new_p}]
    rep["rename_errors"] = []
    rep["renamed_count"] = int(rep.get("renamed_count") or 0) + 1
    rep["summary"] = f"已手动改名为《{clean_new}》。" + str(rep.get("summary") or "")
    return rep


def override_and_publish(
    st,
    rec,
    items: list[dict[str, Any]],
    *,
    day: str = "",
    watch: WatchState | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """用户看过待拍板/失败视频确认没问题后，一键写入对应检查放行记录并立刻走全自动补发闭环。"""
    deps = deps or {}
    from .assistant import day_to_md, parse_day
    day_iso = parse_day(day, deps.get("today_fn"))
    md = day_to_md(day_iso)

    override_vs: list[apisrc.ApiVideo] = []
    rejected: list[dict[str, Any]] = []
    seen_p: set[str] = set()
    for it in items or []:
        nick = str(it.get("account") or "").strip()
        path = str(it.get("path") or "").strip()
        title = str(it.get("title") or (os.path.splitext(os.path.basename(path))[0] if path else "")).strip()
        if not nick or not path:
            rejected.append({"account": nick, "title": title, "why": "缺少账号或文件路径"})
            continue
        cls_it = classify_issue_item(it)
        is_dup_release = (cls_it["kind"] == "dup_file" and bool(it.get("allow_dup_file")))
        if not is_overridable_item(it) and not is_dup_release:
            rejected.append({"account": nick, "title": title, "why": "属于防重发或文件损坏红线，不可直接放行"})
            continue
        if not os.path.isfile(path):
            rejected.append({"account": nick, "title": title, "why": "原视频文件已不在原目录（可能已发或被移走）"})
            continue
        pk = pkey(path)
        if pk in seen_p:
            continue
        seen_p.add(pk)

        if is_dup_release:
            try:
                dupok.release(nick, title, True)
            except Exception:
                pass
        reasons_txt = " ".join(str(r) for r in (it.get("reasons") or []))
        # 写入各类检查放行标记（仅影响这条视频，下次扫描也不再重复拦）
        try:
            gamecheck.store().set_ok(nick, title, True)
            if "整批" in reasons_txt or "放错" in reasons_txt:
                gamecheck.store().set_batch_ok(nick, md, True)
        except Exception:
            pass
        for store_obj, args in (
            (titledate.store(), (nick, title, True)),
            (longcheck.store(), (nick, title, True)),
            (titleclean.store(), (nick, title, True)),
        ):
            try:
                store_obj.set(*args)
            except Exception:
                pass
        for s_store in (audiocheck.STORE, sharp.STORE, wmstore.CROP, wmstore.OUTRO, wmstore.WM, wmstore.ADS):
            try:
                if s_store.get(path) is not None:
                    s_store.set_ok(path, True)
            except Exception:
                pass
        if watch is not None:
            watch.skipped_fingerprints.pop(pk, None)

        aplog.write("人工放行", f"用户确认没问题，放行补发：《{title}》", level="INFO", account=nick, day_iso=day_iso)
        override_vs.append(apisrc.ApiVideo(path=path, title=title, account=nick, date=md, folder=os.path.dirname(path)))

    if not override_vs:
        why_s = "；".join(f"《{r['title']}》({r['why']})" for r in rejected[:4]) or "没有可放行补发的视频"
        return {
            "day_iso": day_iso, "md": md, "stopped": False,
            "published_count": 0, "retried_count": 0, "failed_count": 0, "unsure_count": 0,
            "skipped_count": 0, "converted_count": 0, "outro_cut_count": 0, "outro_cut_items": [],
            "renamed_count": 0, "cleaned_dirs_count": 0, "black_covers": [], "exported_covers_count": 0,
            "uncertain_missing": [], "skipped_items": [], "failed_items": [], "key_errors": [],
            "missing_accounts": [], "waiting_folders": [], "done_accounts": [], "per_account": [],
            "enabled_checks": [], "rejected_overrides": rejected,
            "summary": f"未能放行补发：{why_s}。",
        }

    rep = run(
        st, rec,
        day=day_iso,
        explicit_videos=override_vs,
        watch=watch,
        on_progress=on_progress,
        stopped=stopped,
        deps=deps,
        ignore_platform_words=True,
        skip_batch_game_guard=True,
    )
    if rejected:
        rep["rejected_overrides"] = rejected
    return rep


def move_to_game_account(
    st,
    items: list[dict[str, Any]],
    *,
    day: str = "",
    watch: WatchState | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """把单条串游戏视频连同名封面安全挪到正确游戏号的今日文件夹（绝不覆盖已有文件）。"""
    deps = deps or {}
    from .assistant import day_to_md, parse_day
    day_iso = parse_day(day, deps.get("today_fn"))
    md = day_to_md(day_iso)
    roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
    known = {str(a.get("nick") or "") for a in _load_enabled_api_accounts(deps) if a.get("nick")}
    acc_dirs = apisrc.account_folders(roots, known or None)

    moved: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for it in items or []:
        src_acc = str(it.get("account") or "").strip()
        path = str(it.get("path") or "").strip()
        title = str(it.get("title") or (os.path.splitext(os.path.basename(path))[0] if path else "")).strip()
        alien_g = str(it.get("alien_game") or gamecheck.alien(src_acc, title) or "").strip()
        dst_acc = str(it.get("target_account") or gamecheck.account_of_game(alien_g) or "").strip()
        if not path or not os.path.isfile(path):
            errors.append({"title": title, "error": "原视频文件已不在原目录"})
            continue
        if not dst_acc:
            errors.append({"title": title, "error": f"咱们 16 个号里没有《{alien_g or '该游戏'}》对应的账号"})
            continue
        base_dir = acc_dirs.get(dst_acc)
        if not base_dir or not os.path.isdir(base_dir):
            errors.append({"title": title, "error": f"找不到「{dst_acc}」的素材目录"})
            continue
        dst_dir = os.path.join(base_dir, md)
        os.makedirs(dst_dir, exist_ok=True)
        try:
            pair_orig = vertical.paired_orig(path)
            pair_vert = vertical.paired_vert(path)
            covs = apicover.find_all(path)
            if pair_orig:
                # 当前是「竖屏\」里的转好版：竖屏版进目标「竖屏\」，外层原片进目标目录，绝不在原号留下残片
                dst_vert = os.path.join(dst_dir, vertical.VERT_DIR)
                os.makedirs(dst_vert, exist_ok=True)
                new_p = plan.move_noclobber(path, dst_vert)
                for c in covs:
                    if os.path.isfile(c):
                        try:
                            plan.move_noclobber(c, dst_vert if os.path.basename(os.path.dirname(c)) == vertical.VERT_DIR else dst_dir)
                        except OSError:
                            pass
                if os.path.isfile(pair_orig):
                    try:
                        orig_covs = apicover.find_all(pair_orig)
                        plan.move_noclobber(pair_orig, dst_dir)
                        for oc in orig_covs:
                            if os.path.isfile(oc):
                                try:
                                    plan.move_noclobber(oc, dst_dir)
                                except OSError:
                                    pass
                    except OSError:
                        pass
            else:
                new_p = plan.move_noclobber(path, dst_dir)
                for c in covs:
                    if os.path.isfile(c):
                        try:
                            plan.move_noclobber(c, dst_dir)
                        except OSError:
                            pass
                if pair_vert and os.path.isfile(pair_vert):
                    try:
                        dst_vert = os.path.join(dst_dir, vertical.VERT_DIR)
                        os.makedirs(dst_vert, exist_ok=True)
                        vcovs = apicover.find_all(pair_vert)
                        plan.move_noclobber(pair_vert, dst_vert)
                        for vc in vcovs:
                            if os.path.isfile(vc):
                                try:
                                    plan.move_noclobber(vc, dst_vert)
                                except OSError:
                                    pass
                    except OSError:
                        pass
            if watch is not None:
                watch.skipped_fingerprints.pop(pkey(path), None)
                if pair_orig:
                    watch.skipped_fingerprints.pop(pkey(pair_orig), None)
                if pair_vert:
                    watch.skipped_fingerprints.pop(pkey(pair_vert), None)
            if watch is not None:
                watch.skipped_fingerprints.pop(pkey(path), None)
            moved.append({"from_account": src_acc, "to_account": dst_acc, "title": title, "old_path": path, "new_path": new_p})
            aplog.write("跨号挪移", f"已将《{title}》从「{src_acc}」挪到「{dst_acc}/{md}」", level="OK", account=dst_acc, day_iso=day_iso)
        except Exception as e:
            errors.append({"title": title, "error": str(e)[:80]})
            aplog.write("跨号挪移", f"挪移失败：《{title}》—— {str(e)[:80]}", level="ERROR", account=src_acc, day_iso=day_iso)

    parts = []
    if moved:
        to_names = "、".join(dict.fromkeys(m["to_account"] for m in moved))
        parts.append(f"已将 {len(moved)} 条视频连同封面挪到「{to_names}」今日文件夹（{md}）")
    if errors:
        parts.append(f"{len(errors)} 条未能挪移：" + "；".join(f"《{x['title'][:14]}》({x['error']})" for x in errors[:3]))
    return {
        "ok": bool(moved) and not errors,
        "moved": moved,
        "moved_count": len(moved),
        "errors": errors,
        "summary": "；".join(parts) if parts else "没有可跨号挪移的视频。",
    }


def resolve_batch_game_block(
    st,
    rec,
    block: dict[str, Any],
    *,
    mode: str = "release_all",
    day: str = "",
    watch: WatchState | None = None,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """处理「整批串游戏拦截专卡」的拍板操作：
      - mode='release_all' : 确认没放错，给整批和命中条写放行标记并立刻发布全部；
      - mode='clean_only'  : 写本批放行标记，只把未命中的干净视频立刻发出去，命中的留在原夹不动。
    """
    deps = deps or {}
    from .assistant import day_to_md, parse_day
    day_iso = parse_day(day or str(block.get("day_iso") or ""), deps.get("today_fn"))
    md = str(block.get("md") or day_to_md(day_iso))
    nick = str(block.get("account") or "").strip()

    try:
        if nick:
            gamecheck.store().set_batch_ok(nick, md, True)
    except Exception:
        pass

    if mode == "release_all":
        raw_items = list(block.get("all_items") or [])
        for h in block.get("hits") or []:
            try:
                gamecheck.store().set_ok(nick, str(h.get("title") or ""), True)
            except Exception:
                pass
        act_note = f"用户确认「{nick}」没放错文件夹，整批放行发布（{len(raw_items)} 条）"
    else:
        raw_items = list(block.get("clean_items") or [])
        act_note = f"用户选择跳过疑似串游戏条，仅发布「{nick}」其余 {len(raw_items)} 条干净视频"

    aplog.write("整批拍板", act_note, level="INFO", account=nick, day_iso=day_iso)
    if watch is not None and nick:
        watch.batch_game_blocks.pop(nick, None)

    vs_to_go: list[apisrc.ApiVideo] = []
    for it in raw_items:
        p = str(it.get("path") or "").strip()
        t = str(it.get("title") or (os.path.splitext(os.path.basename(p))[0] if p else "")).strip()
        if p and os.path.isfile(p):
            if watch is not None:
                watch.skipped_fingerprints.pop(pkey(p), None)
            vs_to_go.append(apisrc.ApiVideo(path=p, title=t, account=nick, date=md, folder=os.path.dirname(p)))

    if not vs_to_go:
        return {
            "day_iso": day_iso, "md": md, "stopped": False,
            "published_count": 0, "retried_count": 0, "failed_count": 0, "unsure_count": 0,
            "skipped_count": 0, "converted_count": 0, "outro_cut_count": 0, "outro_cut_items": [],
            "renamed_count": 0, "cleaned_dirs_count": 0, "black_covers": [], "exported_covers_count": 0,
            "uncertain_missing": [], "skipped_items": [], "batch_game_blocks": [], "failed_items": [],
            "key_errors": [], "missing_accounts": [], "waiting_folders": [], "done_accounts": [],
            "per_account": [], "enabled_checks": [],
            "summary": f"「{nick}」当前目录里没有待发视频了（可能已发或已移走）。",
        }

    return run(
        st, rec,
        day=day_iso,
        explicit_videos=vs_to_go,
        watch=watch,
        on_progress=on_progress,
        stopped=stopped,
        deps=deps,
        skip_batch_game_guard=True,
    )


def _now_hm(deps: dict | None = None) -> str:
    if deps and "now_hm_fn" in deps:
        return str(deps["now_hm_fn"]())
    return bj_now().strftime("%H:%M")


def run_watch_tick(
    st,
    rec,
    watch: WatchState,
    on_progress: Callable[[str], None] | None = None,
    stopped: Callable[[], bool] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """执行一次全天值守巡检（静默无打扰，只在有新片/无日期变动/密钥失效/收工时产出汇报）。"""
    deps = deps or {}
    if not watch.active:
        return {"quiet": True, "has_work": False, "ended": True, "end_reason": "值守已结束", "key_errors": [], "undated_discovered": []}

    hm = _now_hm(deps)
    if watch.cutoff_hm and hm >= watch.cutoff_hm:
        watch.active = False
        msg_end = f"已到晚上收工时间（{watch.cutoff_hm}），自动结束今日值守。"
        aplog.write("值守收工", msg_end, level="OK", day_iso=watch.day_iso)
        return {
            "quiet": False,
            "has_work": False,
            "ended": True,
            "end_reason": msg_end,
            "key_errors": [],
            "undated_discovered": [],
            "snapshot": watch.snapshot(st, rec),
        }

    accs = [a for a in _load_enabled_api_accounts(deps) if _match_nick_filter(str(a.get("nick") or ""), watch.accounts_filter)]
    active_accs = [
        a for a in accs
        if str(a.get("nick") or "") not in watch.skip_accounts
        and (bool(watch.accounts_filter) or sharedsync.is_in_scope(st, str(a.get("nick") or "")))
    ]
    watch.rounds += 1
    watch.last_tick_at = hm

    # 巡检前先同步另一台电脑的已发账本，保证配额与去重实时一致
    sharedsync.sync_from_shared(st, rec)
    # 先去企鹅号后台核查本机范围内的「结果不明」视频：在审核/加工/已发的自动补记归档，查无此条的自动解锁重发
    unsure_res = reconcile_unsure_rows(
        st, rec, active_accs, watch.day_iso,
        watch=watch, on_progress=on_progress, stopped=stopped, deps=deps,
    )
    # 检查是否所有本机负责且有规定条数的账号都已发满（若还有刚发不久待复查的「结果不明」，先不提前收工）
    sent_now = rec.sent_on(watch.day_iso)
    quota_accs = [a for a in active_accs if plan.quota_on(st, str(a.get("nick") or ""), watch.day_iso) > 0 and not plan.is_free(st, str(a.get("nick") or ""))]
    if (
        quota_accs
        and not unsure_res["waiting"]
        and not unsure_res["requeued"]
        and all(plan.left_today(rec, st, str(a.get("nick") or ""), day=watch.day_iso, sent=sent_now) == 0 for a in quota_accs)
    ):
        watch.active = False
        msg_full = "今日所有有规定条数的 16 个号已全部发满，自动收工 ✓"
        aplog.write("值守收工", msg_full, level="OK", day_iso=watch.day_iso)
        return {
            "quiet": False,
            "has_work": False,
            "ended": True,
            "end_reason": msg_full,
            "key_errors": [],
            "undated_discovered": [],
            "snapshot": watch.snapshot(st, rec),
        }

    scan = _scan_smart_folders(st, rec, active_accs, watch.md, watch.day_iso, watch=watch, check_stability=True, deps=deps, respect_scope=not bool(watch.accounts_filter))
    watch.waiting_summary = list(scan["waiting_folders"])
    if scan["undated_discovered"]:
        seen_u = {os.path.normcase(os.path.abspath(x["path"])) for x in watch.undated_summary if x.get("path")}
        for u in scan["undated_discovered"]:
            fk_u = os.path.normcase(os.path.abspath(u["path"]))
            if fk_u not in seen_u:
                watch.undated_summary.append(dict(u))
                seen_u.add(fk_u)
    for wf in scan["waiting_folders"]:
        aplog.write("巡检等待", f"暂不动「{wf['folder_name']}」：{wf['reason']}", level="INFO", account=wf["account"], day_iso=watch.day_iso)
    for ca in scan.get("casual_adopted") or []:
        aplog.write("敷衍夹收编", f"自动收编无日期敷衍目录「{ca['folder_name']}」（{ca['video_count']} 条未发，{ca['reason']}）", level="INFO", account=ca["account"], day_iso=watch.day_iso)
    for note in scan["count_notes"]:
        watch.record_note(note)
        aplog.write("巡检数量", note, level="WARN", day_iso=watch.day_iso)

    new_undated = []
    for u in scan["undated_discovered"]:
        fk = os.path.normcase(os.path.abspath(u["path"]))
        if fk not in watch.reported_undated:
            watch.reported_undated.add(fk)
            new_undated.append(u)
            aplog.write("无日期夹", f"发现今日新变动无日期目录「{u['folder_name']}」（{u['video_count']} 条未发，未擅自发）", level="INFO", account=u["account"], day_iso=watch.day_iso)

    ready_vs = scan["ready_videos"]
    if not ready_vs:
        aplog.write(
            "值守巡检",
            f"第 {watch.rounds} 轮巡检完成：无新落稳视频（等待中 {len(scan['waiting_folders'])} 个目录）",
            level="INFO", day_iso=watch.day_iso,
        )
        return {
            "quiet": len(new_undated) == 0,
            "has_work": False,
            "ended": False,
            "end_reason": "",
            "waiting_folders": scan["waiting_folders"],
            "undated_discovered": new_undated,
            "count_notes": scan["count_notes"],
            "key_errors": [],
            "snapshot": watch.snapshot(st, rec),
        }

    rep = run(
        st, rec,
        day=watch.day_iso,
        accounts=watch.accounts_filter,
        on_progress=on_progress,
        stopped=stopped,
        deps=deps,
        explicit_videos=ready_vs,
        watch=watch,
    )
    # 记住本轮被拦下异常片的文件指纹，下轮巡检不再重复检查/刷屏
    for sk in rep.get("skipped_items") or []:
        fp_v = _file_fp(sk.get("path") or "")
        if fp_v is not None:
            watch.skipped_fingerprints[pkey(sk["path"])] = fp_v

    watch.total_published += int(rep.get("published_count") or 0)
    watch.total_retried += int(rep.get("retried_count") or 0)
    watch.total_failed += int(rep.get("failed_count") or 0)
    watch.total_skipped += int(rep.get("skipped_count") or 0)
    watch.total_cleaned += int(rep.get("cleaned_dirs_count") or 0)

    new_key_errors = []
    for ke in rep.get("key_errors") or []:
        nk = ke.get("account") or ""
        if nk and nk not in watch.key_alerted:
            watch.key_alerted.add(nk)
            new_key_errors.append(ke)

    # 跑完这一批后再看一眼：是不是已经全部发满了？
    sent_after = rec.sent_on(watch.day_iso)
    ended = False
    end_reason = ""
    if quota_accs and all(plan.left_today(rec, st, str(a.get("nick") or ""), day=watch.day_iso, sent=sent_after) == 0 for a in quota_accs):
        watch.active = False
        ended = True
        end_reason = "今日所有有规定条数的 16 个号已全部发满，自动收工 ✓"

    if scan["count_notes"]:
        rep["count_notes"] = list(scan["count_notes"])
    return {
        "quiet": False,
        "has_work": True,
        "ended": ended,
        "end_reason": end_reason,
        "report": rep,
        "waiting_folders": scan["waiting_folders"],
        "undated_discovered": new_undated,
        "count_notes": scan["count_notes"],
        "key_errors": new_key_errors,
        "snapshot": watch.snapshot(st, rec),
    }
