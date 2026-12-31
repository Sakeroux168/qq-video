"""组长局域网实时看板（/board，2026-12-29）：
- 对方电脑零安装：纯局域网网页（手机 / 电脑浏览器直接打开，4~6 位口令登录一次记住）；
- 零技术暴露：不显示接口钥匙、子端算力、底层模型等任何技术细节，只展示实时发布量圆环与简洁质检清单；
- 仅开放 5 类硬伤质检：损坏 / 重名 / 超长 / 无声 / 片尾求关注，支持浏览器内直接看截帧与 MP4 预览；
- 与本机巡检无缝协作：账号若本机正在发布，看板显示「发布中 · 不予检查」；若本机尚未巡检到或标了待审核，
  组长可逐条放行/改名/移走后点「已检查，可发」立即插队触发本机发布（依然严守配额与安全红线）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from typing import Any, Callable

from . import (
    aiconf,
    apiacc,
    apisrc,
    aplog,
    audiocheck,
    blackcover,
    dimcache,
    dupok,
    folder_intent as FI,
    folders,
    gamecheck,
    longcheck,
    outrocheck,
    plan,
    redo,
    remote_manage,
    sharedsync,
    titleclean,
    titledate,
    topic,
    vertical,
    wmstore,
    worker_hub,
)
from .config import BJ, bj_now, data_dir
from .records import pkey

_NOWIN = 0x08000000 if os.name == "nt" else 0
_LOCK = threading.RLock()
_LOCAL_FF_SEM = threading.Semaphore(2)              # 本机 FFmpeg 最多 2 路，其余全部自动分流给在线子端并行跑
_MEDIA_MAP: dict[str, dict[str, Any]] = {}          # vid_id -> {path, account, title, dur, shot, kind, day_iso}
_DUR_CACHE: dict[tuple[str, int, int], float] = {}  # (norm_path, size, mtime_ns) -> exact duration sec
_BG_PROBE_SEEN: set[str] = set()                    # 已排队后台探针的非 MP4 文件，避免重复起线程
_SCAN_CACHE: dict[str, Any] = {"ts": 0.0, "day": "", "data": None}
_SCAN_COOLDOWN = 12.0                               # 组长手动刷新冷却秒数，防狂点打满磁盘/CPU
_BOARD_RUNNING: dict[str, dict[str, Any]] = {}      # 本模块正在后台发布的账号 -> {stage, detail, started_at}
_BOARD_STOP_EVENTS: dict[str, threading.Event] = {} # 正在后台发布的账号的急停信号 -> Event
_BOARD_LAST_RESULT: dict[str, dict[str, Any]] = {}  # 上次点放行未发出/出错的原因 -> {day_iso, time, note, tone}
_BOARD_CHECKING: dict[str, dict[str, Any]] = {}     # 本模块正在后台质检/转竖屏/剪片尾的账号 -> {done, total, detail, label, ...}
_BOARD_SUBMISSIONS: dict[str, dict[str, Any]] = {}  # 成员已提交待组长复核的账号 -> {member, note, count, time, day_iso}
_EDU_RELEASED: dict[str, dict[str, Any]] = {}       # 组长已放行的教育号 -> {day_iso, time, count}
_BOARD_NOTICES: list[dict[str, Any]] = []           # 组长右下角实时通知队列
_NOTICE_SEQ: int = 0
PENDING_STALE_SEC = 7200.0                          # 加工中 / 审核中发布超过 2 小时才纳入后台异常
ANOMALY_AUTO_INTERVAL_SEC = 7200.0                  # 每隔 2 小时自动查一次后台异常（组长端与成员端共享同步）
_ANOMALY_SCAN_COOLDOWN = 45.0                       # 手动刷新后台异常的最小间隔秒数
_ANOMALY_MAP: dict[str, dict[str, Any]] = {}        # anom_id -> {id, nick, aid, vid, title, kind, ...}
_ANOMALY_JOB: dict[str, dict[str, Any]] = {}        # anom_id -> {status: working|done|failed, label, err, ts}
_ANOMALY_IMG_CACHE: dict[str, tuple[float, bytes]] = {}
_ANOMALY_SCAN: dict[str, Any] = {
    "running": False, "done": 0, "total": 0, "detail": "",
    "last_ts": 0.0, "last_day": "", "last_time": "", "next_time": "", "auto_hours": 2,
}
_ANOMALY_SCHED_STOP = threading.Event()
_ANOMALY_SCHED_THREAD: threading.Thread | None = None
_RUNTIME_HOOKS: dict[str, Callable | None] = {
    "get_running": None,                            # () -> {nick: {stage, detail}}
    "trigger_publish": None,                        # (nick, videos, day_iso) -> (ok, msg)
    "on_mutated": None,                             # () -> None (通知主界面刷新)
    "on_release_event": None,                       # (kind, nick, payload) -> None (通知 AI 助手看板同步显示组长放行发布进度)
}
_SECRET_SALT = "qe_leader_board_v1_salt_2026"
_ALLOWED_KINDS = ("corrupt", "dup", "long", "audio", "outro")


# ---------------- 口令与鉴权 ----------------

def ensure_pin(st) -> str:
    """确保配置里有 4~6 位数字口令；首次为空时自动生成 4 位口令并保存。"""
    pin = str((st.get("board_pin") if st is not None else "") or "").strip()
    if len(pin) >= 4:
        return pin
    pin = f"{random.randint(1000, 9999)}"
    if st is not None:
        try:
            st["board_pin"] = pin
            st.save()
        except Exception:
            pass
    return pin


def make_token(pin: str) -> str:
    p = str(pin or "").strip()
    if not p:
        return ""
    return hmac.new(_SECRET_SALT.encode("utf-8"), f"pin:{p}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def make_member_token(name: str, pin: str) -> str:
    n = str(name or "").strip()
    p = str(pin or "").strip()
    if not n or not p:
        return ""
    return "m_" + hmac.new(_SECRET_SALT.encode("utf-8"), f"member:{n}:{p}".encode("utf-8"), hashlib.sha256).hexdigest()[:30]


def list_members(st) -> list[dict[str, Any]]:
    """读取配置里启用的多成员访问码列表。"""
    raw = (st.get("board_members") if st is not None else None) or []
    out: list[dict[str, Any]] = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        pin = str(it.get("pin") or "").strip()
        if not name or len(pin) < 4:
            continue
        accs = [str(x).strip() for x in (it.get("accounts") or []) if str(x).strip()]
        tools = [str(x).strip() for x in (it.get("tools") or ["vertical", "outro", "cover", "title"]) if str(x).strip()]
        if not it.get("tools_v2"):
            for extra_t in ("cover", "title"):
                if extra_t not in tools:
                    tools.append(extra_t)
        out.append({
            "name": name,
            "pin": pin,
            "accounts": accs,
            "tools": tools or ["vertical", "outro", "cover", "title"],
            "tools_v2": bool(it.get("tools_v2")),
            "enabled": bool(it.get("enabled", True)),
        })
    return out


def authenticate_pin(st, pin: str) -> dict[str, Any] | None:
    """用口令登录：自动识别组长口令或成员专属口令，返回身份字典（不通过返回 None）。"""
    got = str(pin or "").strip()
    if not got:
        return None
    leader_pin = ensure_pin(st)
    if leader_pin and hmac.compare_digest(leader_pin, got):
        return {
            "role": "leader",
            "name": "组长",
            "accounts": None,
            "tools": ["all"],
            "token": make_token(leader_pin),
        }
    for m in list_members(st):
        if not m["enabled"]:
            continue
        if hmac.compare_digest(m["pin"], got):
            return {
                "role": "member",
                "name": m["name"],
                "accounts": list(m["accounts"]),
                "tools": list(m["tools"]),
                "token": make_member_token(m["name"], m["pin"]),
            }
    return None


def resolve_token(st, token: str) -> dict[str, Any] | None:
    """校验会话 token 并还原角色、姓名与可访问账号白名单。"""
    got = str(token or "").strip()
    if not got:
        return None
    leader_tok = make_token(ensure_pin(st))
    if leader_tok and hmac.compare_digest(leader_tok, got):
        return {"role": "leader", "name": "组长", "accounts": None, "tools": ["all"], "token": leader_tok}
    for m in list_members(st):
        if not m["enabled"]:
            continue
        mtok = make_member_token(m["name"], m["pin"])
        if mtok and hmac.compare_digest(mtok, got):
            return {
                "role": "member",
                "name": m["name"],
                "accounts": list(m["accounts"]),
                "tools": list(m["tools"]),
                "token": mtok,
            }
    return None


def can_access_media(auth: dict[str, Any] | None, vid_id: str) -> bool:
    """成员只能预览/截帧自己负责账号下的视频，严禁越权访问其他账号。"""
    if not auth or auth.get("role") == "leader":
        return True
    ent = get_media_entry(vid_id)
    if not ent:
        return False
    allowed = set(auth.get("accounts") or [])
    return ent.get("account") in allowed


def verify_pin(st, pin: str) -> bool:
    return authenticate_pin(st, pin) is not None


def verify_token(st, token: str) -> bool:
    return resolve_token(st, token) is not None


def extract_token_from_headers(headers, query: dict | None = None) -> str:
    """从 Header / Cookie / Query 提取会话 token（支持 <video> 与 <img> 直接带 Cookie）。"""
    tok = str(headers.get("X-Board-Token") or "").strip() if headers is not None else ""
    if tok:
        return tok
    raw_ck = str(headers.get("Cookie") or "") if headers is not None else ""
    if raw_ck:
        try:
            ck = SimpleCookie()
            ck.load(raw_ck)
            if "lb_tok" in ck:
                v = str(ck["lb_tok"].value or "").strip()
                if v:
                    return v
        except Exception:
            pass
    if query:
        vals = query.get("tok") or query.get("token") or []
        if vals:
            return str(vals[0] or "").strip()
    return ""


def is_enabled(st) -> bool:
    return bool(st.get("board_enabled", True)) if st is not None else True


def register_runtime(
    get_running: Callable[[], dict[str, dict]] | None = None,
    trigger_publish: Callable[[str, list, str], tuple[bool, str]] | None = None,
    on_mutated: Callable[[], None] | None = None,
    on_release_event: Callable[[str, str, dict], None] | None = None,
):
    with _LOCK:
        _RUNTIME_HOOKS["get_running"] = get_running
        _RUNTIME_HOOKS["trigger_publish"] = trigger_publish
        _RUNTIME_HOOKS["on_mutated"] = on_mutated
        _RUNTIME_HOOKS["on_release_event"] = on_release_event


def _emit_release_event(kind: str, nick: str, payload: dict):
    with _LOCK:
        cb = _RUNTIME_HOOKS.get("on_release_event")
    if cb is not None:
        try:
            cb(kind, nick, dict(payload))
        except Exception:
            pass


def _all_running(st=None) -> dict[str, dict[str, Any]]:
    """汇总所有正在处理/发布中的账号（看板直发 + 全自动引擎核心锁 + 主窗口人工任务 + 局域网他机施工牌）。"""
    out: dict[str, dict[str, Any]] = {}
    with _LOCK:
        for k, v in _BOARD_RUNNING.items():
            out[k] = dict(v)
        fn = _RUNTIME_HOOKS.get("get_running")
    try:
        from . import autopilot as _AP
        for k, v in (_AP.active_running() or {}).items():
            out[k] = dict(v) if isinstance(v, dict) else {"stage": "发布中", "detail": str(v)}
    except Exception:
        pass
    if fn is not None:
        try:
            ext = fn() or {}
            if isinstance(ext, dict):
                for k, v in ext.items():
                    out[k] = dict(v) if isinstance(v, dict) else {"stage": "发布中", "detail": str(v)}
        except Exception:
            pass
    if st is not None:
        try:
            for k, info in (sharedsync.peer_locks(st) or {}).items():
                if k and k not in out:
                    out[k] = {
                        "stage": "他机发布中",
                        "detail": f"另一台电脑（{info.get('host') or '他机'}）正在处理此号，已自动锁定",
                    }
        except Exception:
            pass
    return out


def _is_checking(nick: str) -> bool:
    with _LOCK:
        return str(nick or "") in _BOARD_CHECKING


def _fast_mp4_dur(path: str) -> float | None:
    """毫秒级读取 MP4/MOV/M4V 的 moov->mvhd 精确时长（纯 Python 读头，不起 FFmpeg，零卡顿）。"""
    try:
        st_f = os.stat(path)
        if st_f.st_size < 1024:
            return None
        ck = (os.path.normcase(path), int(st_f.st_size), int(st_f.st_mtime_ns))
        if ck in _DUR_CACHE:
            return _DUR_CACHE[ck]
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".mp4", ".mov", ".m4v"):
            return None
        fsize = st_f.st_size
        with open(path, "rb") as f:
            pos = 0
            for _ in range(64):
                if pos + 8 > fsize:
                    break
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size, btype = struct.unpack(">I4s", hdr)
                hdr_len = 8
                if size == 1:
                    ext8 = f.read(8)
                    if len(ext8) < 8:
                        break
                    size = struct.unpack(">Q", ext8)[0]
                    hdr_len = 16
                elif size == 0:
                    size = fsize - pos
                if size < hdr_len:
                    break
                if btype == b"moov":
                    end_moov = min(fsize, pos + size)
                    sub_pos = pos + hdr_len
                    for _ in range(64):
                        if sub_pos + 8 > end_moov:
                            break
                        f.seek(sub_pos)
                        sh = f.read(8)
                        if len(sh) < 8:
                            break
                        ssize, stype = struct.unpack(">I4s", sh)
                        sh_len = 8
                        if ssize == 1:
                            s8 = f.read(8)
                            if len(s8) < 8:
                                break
                            ssize = struct.unpack(">Q", s8)[0]
                            sh_len = 16
                        elif ssize == 0:
                            ssize = end_moov - sub_pos
                        if ssize < sh_len:
                            break
                        if stype == b"mvhd":
                            data = f.read(min(40, ssize - sh_len))
                            if len(data) >= 20:
                                ver = data[0]
                                if ver == 0:
                                    timescale, duration = struct.unpack(">II", data[12:20])
                                elif ver == 1 and len(data) >= 32:
                                    timescale, duration = struct.unpack(">IQ", data[20:32])
                                else:
                                    timescale, duration = 0, 0
                                if timescale > 0 and duration > 0:
                                    dur_s = round(duration / timescale, 2)
                                    if len(_DUR_CACHE) > 4000:
                                        _DUR_CACHE.clear()
                                    _DUR_CACHE[ck] = dur_s
                                    return dur_s
                            break
                        sub_pos += ssize
                    break
                pos += size
    except OSError:
        return None
    return None


def _enqueue_bg_probe(paths: list[str], ff: str):
    """对非 MP4 或未能快速读出时长的少量视频，后台静默限流探针一次并写入 dimcache。"""
    if not ff or not paths:
        return
    todo: list[str] = []
    with _LOCK:
        for p in paths:
            kp = os.path.normcase(p)
            if kp not in _BG_PROBE_SEEN:
                _BG_PROBE_SEEN.add(kp)
                todo.append(p)
    if not todo:
        return

    def _run():
        changed = False
        for p in todo[:60]:
            try:
                if not os.path.isfile(p) or os.path.getsize(p) < 1024:
                    continue
                with _LOCAL_FF_SEM:
                    info = vertical.probe(p, ff)
                if info.get("w"):
                    dimcache.put(p, int(info["w"]), int(info["h"]), dur=float(info.get("dur") or 0.0))
                    changed = True
            except Exception:
                pass
        if changed:
            dimcache.save()
            invalidate_cache()

    threading.Thread(target=_run, daemon=True, name="board_bg_probe").start()


def _vid_id(path: str) -> str:
    return hashlib.sha256(os.path.normcase(os.path.abspath(path)).encode("utf-8", errors="ignore")).hexdigest()[:16]


def get_media_entry(vid_id: str) -> dict[str, Any] | None:
    with _LOCK:
        ent = _MEDIA_MAP.get(str(vid_id or "").strip())
        return dict(ent) if ent else None


# ---------------- 质检与状态汇总（仅 5 项硬伤 + 实时发布量） ----------------

def _today_iso_and_md(day_iso: str = "") -> tuple[str, str]:
    now = bj_now()
    if day_iso and re.match(r"^\d{4}-\d{2}-\d{2}$", day_iso):
        y, m, d = (int(x) for x in day_iso.split("-"))
        return day_iso, f"{m}.{d}"
    return now.strftime("%Y-%m-%d"), f"{now.month}.{now.day}"


def _build_rings(st, rec, day_iso: str) -> tuple[list[dict], dict, str]:
    try:
        sharedsync.sync_from_shared(st, rec)
    except Exception:
        pass
    s = plan.summary(rec, st, day_iso)
    ring_colors = {"游戏": "acc", "教育": "ok", "动漫": "warn", "娱乐": "warn", "影视": "warn", "总": "acc"}
    rex = s.get("rows_extra") or [0] * len(s["rows"])
    rrule = s.get("rows_rule") or [q - e for (_l, q, _a), e in zip(s["rows"], rex)]

    rings: list[dict[str, Any]] = []
    copy_lines = [f"今日企鹅号发布汇总（{day_iso}）"]
    for (lab, q, a), e, rq in zip(s["rows"], rex, rrule):
        key = lab.replace("总发布量", "")
        note = f"（含补发 {e}）" if e else ""
        if q and a > q:
            sub, tone = f"多发 {a - q} 条", "warn"
        elif a >= q:
            sub, tone = ("够了 ✓" + note if e else "够了 ✓"), "ok"
        else:
            sub, tone = f"还差 {q - a} 条{note}", ""
        pct = min(1.0, (a / q) if q else (1.0 if a else 0.0))
        rings.append({
            "key": key, "label": key, "sent": int(a), "rule": int(rq), "quota": int(q),
            "extra": int(e), "sub": sub, "tone": tone, "color": ring_colors.get(key, "acc"), "pct": round(pct, 4),
        })
        copy_lines.append(f"· {key}：{a} / {rq}（{sub}）")

    tq, ta = s["total"]
    te = int(s.get("total_extra", 0))
    trule = int(s.get("total_rule", tq - te))
    tsub = "都够了 ✓" if ta >= tq else f"还差 {tq - ta} 条" + (f"（含补发 {te}）" if te else "")
    rings.append({
        "key": "总", "label": "总发布量", "sent": int(ta), "rule": trule, "quota": int(tq),
        "extra": te, "sub": tsub, "tone": "ok" if ta >= tq else "", "color": "acc",
        "pct": round(min(1.0, (ta / tq) if tq else 0.0), 4),
    })
    copy_lines.append(f"· 总发布量：{ta} / {trule}（{tsub}）")
    short = plan.short_list(s)
    if short:
        copy_lines.append("未达标：" + "、".join(f"{n}(差{q - a})" for n, q, a in short[:12]))
    return rings, s, "\n".join(copy_lines)


def _list_dir_videos(dp: str, nick: str, md: str) -> list[apisrc.ApiVideo]:
    """列出单个日期/待审核目录下的未发视频（优先 竖屏/ 里的转好成品，跳过备份夹）。"""
    out: list[apisrc.ApiVideo] = []
    seen_stems: set[str] = set()
    vert_d = os.path.join(dp, vertical.VERT_DIR)
    scan_dirs = [d for d in (vert_d, dp) if os.path.isdir(d)]
    for sd in scan_dirs:
        try:
            entries = sorted(os.scandir(sd), key=lambda e: apisrc.natural_key(e.name))
        except OSError:
            continue
        for e in entries:
            if not e.is_file():
                continue
            stem, ext = os.path.splitext(e.name)
            if ext.lower() not in apisrc.VIDEO_EXTS or apisrc.is_junk_file(e.name):
                continue
            sk = os.path.normcase(stem.strip())
            if sk in seen_stems:
                continue
            seen_stems.add(sk)
            out.append(apisrc.ApiVideo(path=e.path, title=stem, account=nick, date=md, folder=dp))
    return out


def _scan_account_videos(st, rec, nick: str, md: str, day_iso: str, roots: list[str], acc_folders: list[str],
                         ff: str, allow_probe: bool) -> dict[str, Any]:
    """扫描单个接口账号今日目录（含待审核目录），只识别 5 类硬伤：损坏/重名/超长/无声/片尾求关注。"""
    picked_dir = ((st.get("api_picked") or {}).get(md) or {}).get(nick) or ""
    cand_dirs: list[tuple[str, str, bool]] = []      # (dir_path, label, is_wait_review)
    seen_dirs: set[str] = set()

    def _add(dp: str, lbl: str, is_wait: bool):
        if not dp or not os.path.isdir(dp):
            return
        k = os.path.normcase(os.path.abspath(dp))
        if k in seen_dirs:
            return
        seen_dirs.add(k)
        cand_dirs.append((dp, lbl, is_wait))

    if picked_dir and os.path.isdir(picked_dir):
        _add(picked_dir, os.path.basename(picked_dir), False)

    for ad in acc_folders:
        if not os.path.isdir(ad):
            continue
        try:
            entries = sorted(os.scandir(ad), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if not e.is_dir():
                continue
            sub = e.name
            if sub in (vertical.VERT_DIR, "重复删除", "结尾原片", "水印原片", "原片"):
                continue
            dk_loose, _rmk = FI.parse_date_and_remark(sub)
            dk = dk_loose or apisrc.date_key(sub)
            if dk == md:
                intent = FI.interpret_folder(sub, st)
                if intent.get("action") == "ignore":
                    continue
                _add(e.path, sub, intent.get("action") == "wait")
            elif not dk:
                cu = FI.classify_undated_folder(sub, day_iso=day_iso)
                if cu.get("kind") == "wait":
                    _add(e.path, sub, True)
                elif cu.get("kind") == "casual":
                    _add(e.path, sub, False)

    # 收集未发视频（优先竖屏/里的成品，避免原片与竖屏重复计算）
    videos: list[apisrc.ApiVideo] = []
    seen_stems: set[str] = set()
    has_wait_dir = False
    wait_labels: list[str] = []

    for dp, lbl, is_wait in cand_dirs:
        if is_wait:
            has_wait_dir = True
            wait_labels.append(lbl)
        for v in _list_dir_videos(dp, nick, md):
            if rec.blocked(v.path):
                continue
            sk = folders.norm_name(v.title) or os.path.normcase(os.path.basename(v.path))
            if sk in seen_stems:
                continue
            seen_stems.add(sk)
            videos.append(v)

    sent_titles: dict[str, str] = {}
    if videos:
        try:
            for _acc, _t, _pub_at, _p in (rec.sent_title_meta([nick]) or []):
                tk = folders.norm_name(_t)
                if tk and tk not in sent_titles:
                    sent_titles[tk] = str(_pub_at or "")
        except Exception:
            pass
    batch_seen: dict[str, str] = {}
    issues: list[dict[str, Any]] = []
    ready_vs: list[apisrc.ApiVideo] = []
    all_videos_out: list[dict[str, Any]] = []
    outro_items: list[dict[str, Any]] = []
    new_media: dict[str, dict[str, Any]] = {}
    unchecked_cnt = 0
    unprobed_cnt = 0
    landscape_cnt = 0
    outro_unchecked_cnt = 0
    title_dirty_cnt = 0
    pwords = st.get("api_platform_words") if st is not None else None
    has_vision_key = bool(aiconf.vision(st).key)
    bg_need_dur: list[str] = []

    for v in videos:
        vid = _vid_id(v.path)
        wh = dimcache.get(v.path)
        dur = dimcache.get_dur(v.path)
        bad_read = False
        if (wh is None or dur is None) and allow_probe and ff:
            try:
                info = vertical.probe(v.path, ff)
                if info.get("w"):
                    wh = (int(info["w"]), int(info["h"]))
                    dur = float(info.get("dur") or 0.0)
                    dimcache.put(v.path, *wh, dur=dur)
                    if info.get("has_audio") is False and audiocheck.STORE.get(v.path) is None:
                        audiocheck.STORE.put(v.path, {"hits": [{"kind": "none"}]})
                else:
                    bad_read = True
            except Exception:
                bad_read = True
        elif not os.path.isfile(v.path) or os.path.getsize(v.path) < 1024:
            bad_read = True
        if not bad_read and (dur is None or float(dur or 0.0) <= 0.0):
            fd = _fast_mp4_dur(v.path)
            if fd is not None and fd > 0:
                dur = fd
            else:
                bg_need_dur.append(v.path)

        dur_f = float(dur or 0.0)
        v_issues: list[dict[str, Any]] = []
        v_checked = True

        # 1. 损坏
        if bad_read:
            v_issues.append({
                "kind": "corrupt", "badge": "视频损坏", "tone": "bad",
                "desc": "视频打不开或文件损坏，需要剪辑重新导出上传",
                "can_approve": False, "can_rename": False, "can_trash": True, "shot": "",
            })
        else:
            if wh is None or dur is None:
                v_checked = False
            # 2. 重名（已发撞名 / 同批重名）
            nk_t = folders.norm_name(v.title)
            if nk_t and not dupok.ok(nick, v.title):
                if nk_t in sent_titles:
                    v_issues.append({
                        "kind": "dup", "badge": "重名", "tone": "warn",
                        "desc": f"与之前发过的视频重名（{sent_titles[nk_t][:10]}），建议改个标题或移走",
                        "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                    })
                elif nk_t in batch_seen:
                    v_issues.append({
                        "kind": "dup", "badge": "同批重名", "tone": "warn",
                        "desc": "今天文件夹里有两条标题一样的视频，建议改名或移走重复那条",
                        "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                    })
            if nk_t and nk_t not in batch_seen:
                batch_seen[nk_t] = v.path

            # 3. 超长（>10 分钟）
            if st.get("long_check", True) and dur_f > 600.0 and not longcheck.store().ok(nick, v.title):
                mins = int(dur_f // 60)
                secs = int(dur_f % 60)
                v_issues.append({
                    "kind": "long", "badge": "超长", "tone": "warn",
                    "desc": f"时长 {mins} 分 {secs:02d} 秒（超过 10 分钟），确认没问题可放行",
                    "can_approve": True, "can_rename": False, "can_trash": True, "shot": "",
                })

            # 4. 无声 / 静音
            if st.get("audio_check", True):
                au = audiocheck.STORE.get(v.path)
                if au is None:
                    v_checked = False
                elif audiocheck.flagged(au):
                    v_issues.append({
                        "kind": "audio", "badge": "无声", "tone": "warn",
                        "desc": audiocheck.text(au) or "检测到视频没有声音或整条静音，请预览确认",
                        "can_approve": True, "can_rename": False, "can_trash": True, "shot": "",
                    })

            # 5. 片尾求关注
            if st.get("outro_check", True):
                ou = wmstore.OUTRO.get(v.path)
                if ou is None:
                    if has_vision_key:
                        v_checked = False
                elif wmstore.blocks(ou):
                    hits = ou.get("hits") or []
                    shot_p = str(ou.get("shot") or "")
                    if not shot_p and hits and isinstance(hits[0], dict):
                        shot_p = str(hits[0].get("shot") or "")
                    v_issues.append({
                        "kind": "outro", "badge": "片尾求关注", "tone": "warn",
                        "desc": "结尾几秒疑似带求关注 / 别人账号 / 二维码，请看截帧或最后 8 秒预览",
                        "can_approve": True, "can_rename": False, "can_trash": True, "shot": shot_p,
                    })

            # 6. 标题阻断项（过期日期 / 疑似广告 / 备注警告 / 疑似串游戏）—— 与自动发布拦停口径完全对齐，不再默默发不出去
            td_msg = titledate.problem(nick, v.title)
            if td_msg:
                v_issues.append({
                    "kind": "titledate", "badge": "标题日期", "tone": "warn",
                    "desc": td_msg,
                    "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                })
            ad_msg = titleclean.ad_problem(nick, v.title)
            if ad_msg:
                v_issues.append({
                    "kind": "titlead", "badge": "标题疑似广告", "tone": "warn",
                    "desc": ad_msg,
                    "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                })
            wr_msg = titleclean.warn_remark_problem(v.title)
            if wr_msg:
                v_issues.append({
                    "kind": "titlewarn", "badge": "标题备注", "tone": "warn",
                    "desc": wr_msg,
                    "can_approve": False, "can_rename": True, "can_trash": True, "shot": "",
                })
            alien_g = gamecheck.alien(nick, v.title)
            if alien_g:
                v_issues.append({
                    "kind": "game", "badge": f"疑似串游戏({alien_g})", "tone": "warn",
                    "desc": f"标题像是《{alien_g}》的，请确认是否放错文件夹；无误可放行或改名",
                    "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                })

        if not v_checked:
            unchecked_cnt += 1

        is_land = False
        res_txt = ""
        if not bad_read:
            if wh is None:
                unprobed_cnt += 1
            else:
                res_txt = f"{wh[0]}×{wh[1]}"
                if vertical.is_landscape({"w": wh[0], "h": wh[1]}) or vertical.is_squarish({"w": wh[0], "h": wh[1]}):
                    is_land = True
                    landscape_cnt += 1
            ou_cur = wmstore.OUTRO.get(v.path)
            if ou_cur is None:
                outro_unchecked_cnt += 1
            elif wmstore.blocks(ou_cur):
                h_ou = outrocheck.hit_info(ou_cur) or {}
                shot_ou = str(ou_cur.get("shot") or h_ou.get("shot") or "")
                outro_items.append({
                    "id": vid,
                    "account": nick,
                    "title": v.title,
                    "dur": round(dur_f, 1),
                    "start": round(float(h_ou.get("start") or 0.0), 1),
                    "label": outrocheck.label(ou_cur) or "结尾疑似求关注",
                    "has_shot": bool(shot_ou and os.path.isfile(shot_ou)) or True,
                    "can_preview": True,
                    "seek_end": True,
                })

        primary = v_issues[0] if v_issues else None
        dup_peer = batch_seen.get(folders.norm_name(v.title), "")
        if dup_peer and os.path.normcase(dup_peer) == os.path.normcase(v.path):
            dup_peer = ""
        new_media[vid] = {
            "path": v.path, "account": nick, "title": v.title, "dur": dur_f,
            "shot": (primary["shot"] if primary else ""), "kind": (primary["kind"] if primary else ""),
            "day_iso": day_iso, "dup_peer_path": dup_peer,
        }
        badge_str = " / ".join(dict.fromkeys(x["badge"] for x in v_issues)) if v_issues else ""
        t_dirty, _t_rsns = _title_needs_clean(v.title, pwords)
        t_ads = titleclean.ad_words(v.title) if not bad_read else []
        if not bad_read and t_dirty:
            title_dirty_cnt += 1
        all_videos_out.append({
            "id": vid,
            "account": nick,
            "title": v.title,
            "dur": round(dur_f, 1),
            "res": res_txt,
            "needs_vertical": is_land,
            "outro_hit": any(x["kind"] == "outro" for x in v_issues),
            "title_dirty": (not bad_read) and t_dirty,
            "title_ad_words": t_ads[:3],
            "checked": v_checked,
            "badge": badge_str,
            "tone": ("bad" if any(x["kind"] == "corrupt" for x in v_issues) else ("warn" if v_issues else ("ok" if v_checked else ""))),
            "can_preview": not bad_read,
            "has_shot": not bad_read,
            "seek_end": any(x["kind"] == "outro" for x in v_issues),
        })
        if v_issues:
            all_desc = "；".join(x["desc"] for x in v_issues)
            all_kinds = [x["kind"] for x in v_issues]
            issues.append({
                "id": vid,
                "account": nick,
                "title": v.title,
                "kind": primary["kind"],
                "kinds": all_kinds,
                "badge": badge_str,
                "tone": "bad" if "corrupt" in all_kinds else "warn",
                "desc": all_desc,
                "dur": round(dur_f, 1),
                "has_shot": bool(primary["shot"] and os.path.isfile(primary["shot"])) or (not bad_read),
                "can_preview": not bad_read,
                "can_approve": ("corrupt" not in all_kinds and "titlewarn" not in all_kinds),
                "can_rename": any(k in all_kinds for k in ("dup", "titledate", "titlead", "titlewarn", "game")),
                "can_trash": True,
                "seek_end": ("outro" in all_kinds),
            })
        else:
            ready_vs.append(v)

    if bg_need_dur and ff:
        _enqueue_bg_probe(bg_need_dur, ff)
    return {
        "videos": videos,
        "ready_videos": ready_vs,
        "all_videos": all_videos_out,
        "issues": issues,
        "outro_items": outro_items,
        "unchecked_count": unchecked_cnt,
        "unprobed_count": unprobed_cnt,
        "landscape_count": landscape_cnt,
        "outro_unchecked_count": outro_unchecked_cnt,
        "title_dirty_count": title_dirty_cnt,
        "has_wait_dir": has_wait_dir,
        "wait_labels": wait_labels,
        "media": new_media,
    }


def _scan_edu_account_videos(st, rec, nick: str, md: str, day_iso: str, ff: str, allow_probe: bool) -> dict[str, Any]:
    """扫描教育号（如 家长小天地 / 家长研习空间）今日或最新日期目录下的未发视频，支持转竖屏、查/剪片尾、看/调封面及 5 项硬伤核查。"""
    from .adjust import Adjustments
    mr = str((st.get("material_root") if st is not None else "") or "").strip()
    videos: list[apisrc.ApiVideo] = []
    edu_cover_meta: dict[str, dict[str, str]] = {}
    seen_stems: set[str] = set()
    used_date = md
    if mr and os.path.isdir(mr):
        ad_map = folders.account_dirs(mr, md, st)
        dirs = list(ad_map.get(nick) or [])
        if not dirs:
            # 今天还没建日期夹时，尝试找素材盘里最新一个含该号的日期夹
            for d_cand in reversed(folders.all_dates(st)):
                ad2 = folders.account_dirs(mr, d_cand, st)
                if ad2.get(nick):
                    dirs = list(ad2[nick])
                    used_date = d_cand
                    break
        for ad in dirs:
            try:
                fvs = folders.scan_account(ad, nick, used_date)
            except Exception:
                fvs = []
            for fv in fvs:
                if rec.blocked(fv.path):
                    continue
                sk = folders.norm_name(fv.title) or os.path.normcase(os.path.basename(fv.path))
                if sk in seen_stems:
                    continue
                seen_stems.add(sk)
                videos.append(apisrc.ApiVideo(path=fv.path, title=fv.title, account=nick, date=used_date, folder=os.path.dirname(fv.path)))
                edu_cover_meta[fv.path] = {"png": str(fv.png or ""), "vpng": str(fv.vpng or ""), "jpg": str(fv.jpg or "")}

    if not videos:
        return {
            "videos": [], "ready_videos": [], "all_videos": [], "issues": [], "outro_items": [],
            "unchecked_count": 0, "unprobed_count": 0, "landscape_count": 0, "outro_unchecked_count": 0,
            "cover_count": 0, "cover_adjusted_count": 0, "cover_missing_count": 0,
            "has_wait_dir": False, "wait_labels": [], "media": {}, "date_label": used_date,
        }

    adj = Adjustments()
    cover_cnt = cover_adj_cnt = cover_miss_cnt = 0

    # 复用同一套 5 项硬伤 + 横屏/片尾分析逻辑
    sent_titles: dict[str, str] = {}
    try:
        for _acc, _t, _pub_at, _p in (rec.sent_title_meta([nick]) or []):
            tk = folders.norm_name(_t)
            if tk and tk not in sent_titles:
                sent_titles[tk] = str(_pub_at or "")
    except Exception:
        pass
    batch_seen: dict[str, str] = {}
    issues: list[dict[str, Any]] = []
    ready_vs: list[apisrc.ApiVideo] = []
    all_videos_out: list[dict[str, Any]] = []
    outro_items: list[dict[str, Any]] = []
    new_media: dict[str, dict[str, Any]] = {}
    unchecked_cnt = unprobed_cnt = landscape_cnt = outro_unchecked_cnt = title_dirty_cnt = 0
    pwords = st.get("api_platform_words") if st is not None else None
    has_vision_key = bool(aiconf.vision(st).key)
    edu_bg_need_dur: list[str] = []

    for v in videos:
        vid = _vid_id(v.path)
        wh = dimcache.get(v.path)
        dur = dimcache.get_dur(v.path)
        bad_read = False
        if (wh is None or dur is None) and allow_probe and ff:
            try:
                info = vertical.probe(v.path, ff)
                if info.get("w"):
                    wh = (int(info["w"]), int(info["h"]))
                    dur = float(info.get("dur") or 0.0)
                    dimcache.put(v.path, *wh, dur=dur)
                    if info.get("has_audio") is False and audiocheck.STORE.get(v.path) is None:
                        audiocheck.STORE.put(v.path, {"hits": [{"kind": "none"}]})
                else:
                    bad_read = True
            except Exception:
                bad_read = True
        elif not os.path.isfile(v.path) or os.path.getsize(v.path) < 1024:
            bad_read = True
        if not bad_read and (dur is None or float(dur or 0.0) <= 0.0):
            fd = _fast_mp4_dur(v.path)
            if fd is not None and fd > 0:
                dur = fd
            else:
                edu_bg_need_dur.append(v.path)

        dur_f = float(dur or 0.0)
        v_issues: list[dict[str, Any]] = []
        v_checked = True
        is_land = False
        res_txt = ""
        if bad_read:
            v_issues.append({
                "kind": "corrupt", "badge": "视频损坏", "tone": "bad",
                "desc": "视频打不开或文件损坏，需要重新导出上传",
                "can_approve": False, "can_rename": False, "can_trash": True, "shot": "",
            })
        else:
            if wh is None or dur is None:
                v_checked = False
                unprobed_cnt += 1
            else:
                res_txt = f"{wh[0]}×{wh[1]}"
                if vertical.is_landscape({"w": wh[0], "h": wh[1]}) or vertical.is_squarish({"w": wh[0], "h": wh[1]}):
                    is_land = True
                    landscape_cnt += 1
            nk_t = folders.norm_name(v.title)
            if nk_t and not dupok.ok(nick, v.title):
                if nk_t in sent_titles:
                    v_issues.append({
                        "kind": "dup", "badge": "重名", "tone": "warn",
                        "desc": f"与之前发过的视频重名（{sent_titles[nk_t][:10]}），建议改个标题或移走",
                        "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                    })
                elif nk_t in batch_seen:
                    v_issues.append({
                        "kind": "dup", "badge": "同批重名", "tone": "warn",
                        "desc": "文件夹里有两条标题一样的视频，建议改名或移走重复那条",
                        "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                    })
            if nk_t and nk_t not in batch_seen:
                batch_seen[nk_t] = v.path
            if st.get("long_check", True) and dur_f > 600.0 and not longcheck.store().ok(nick, v.title):
                mins, secs = int(dur_f // 60), int(dur_f % 60)
                v_issues.append({
                    "kind": "long", "badge": "超长", "tone": "warn",
                    "desc": f"时长 {mins} 分 {secs:02d} 秒（超过 10 分钟），确认没问题可放行",
                    "can_approve": True, "can_rename": False, "can_trash": True, "shot": "",
                })
            if st.get("audio_check", True):
                au = audiocheck.STORE.get(v.path)
                if au is None:
                    v_checked = False
                elif audiocheck.flagged(au):
                    v_issues.append({
                        "kind": "audio", "badge": "无声", "tone": "warn",
                        "desc": audiocheck.text(au) or "检测到视频没有声音或整条静音，请预览确认",
                        "can_approve": True, "can_rename": False, "can_trash": True, "shot": "",
                    })
            if st.get("outro_check", True):
                ou = wmstore.OUTRO.get(v.path)
                if ou is None:
                    outro_unchecked_cnt += 1
                    if has_vision_key:
                        v_checked = False
                elif wmstore.blocks(ou):
                    h_ou = outrocheck.hit_info(ou) or {}
                    shot_p = str(ou.get("shot") or h_ou.get("shot") or "")
                    v_issues.append({
                        "kind": "outro", "badge": "片尾求关注", "tone": "warn",
                        "desc": "结尾几秒疑似带求关注 / 别人账号 / 二维码，可直接点剪片尾或看最后 8 秒预览",
                        "can_approve": True, "can_rename": False, "can_trash": True, "shot": shot_p,
                    })
                    outro_items.append({
                        "id": vid, "account": nick, "title": v.title, "dur": round(dur_f, 1),
                        "start": round(float(h_ou.get("start") or 0.0), 1),
                        "label": outrocheck.label(ou) or "结尾疑似求关注",
                        "has_shot": bool(shot_p and os.path.isfile(shot_p)) or True,
                        "can_preview": True, "seek_end": True,
                    })
            td_msg = titledate.problem(nick, v.title)
            if td_msg:
                v_issues.append({
                    "kind": "titledate", "badge": "标题日期", "tone": "warn",
                    "desc": td_msg,
                    "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                })
            ad_msg = titleclean.ad_problem(nick, v.title)
            if ad_msg:
                v_issues.append({
                    "kind": "titlead", "badge": "标题疑似广告", "tone": "warn",
                    "desc": ad_msg,
                    "can_approve": True, "can_rename": True, "can_trash": True, "shot": "",
                })
            wr_msg = titleclean.warn_remark_problem(v.title)
            if wr_msg:
                v_issues.append({
                    "kind": "titlewarn", "badge": "标题备注", "tone": "warn",
                    "desc": wr_msg,
                    "can_approve": False, "can_rename": True, "can_trash": True, "shot": "",
                })
        if not v_checked:
            unchecked_cnt += 1
        cm = edu_cover_meta.get(v.path) or {}
        own_c = adj.own_cover(v.path)
        cov_src = own_c if (own_c and os.path.isfile(own_c)) else cm.get("png", "")
        has_cov = bool(cov_src and os.path.isfile(cov_src))
        cov_adj = bool(has_cov and adj.manual(v.path, cov_src, v.title))
        if has_cov:
            cover_cnt += 1
            if cov_adj:
                cover_adj_cnt += 1
        else:
            cover_miss_cnt += 1
        primary = v_issues[0] if v_issues else None
        dup_peer = batch_seen.get(folders.norm_name(v.title), "")
        if dup_peer and os.path.normcase(dup_peer) == os.path.normcase(v.path):
            dup_peer = ""
        new_media[vid] = {
            "path": v.path, "account": nick, "title": v.title, "dur": dur_f,
            "shot": (primary["shot"] if primary else ""), "kind": (primary["kind"] if primary else ""),
            "day_iso": day_iso, "is_edu": True, "dup_peer_path": dup_peer,
            "png": cm.get("png", ""), "vpng": cm.get("vpng", ""), "jpg": cm.get("jpg", ""),
        }
        badge_str = " / ".join(dict.fromkeys(x["badge"] for x in v_issues)) if v_issues else ""
        t_dirty, _t_rsns = _title_needs_clean(v.title, pwords, is_edu=True)
        t_ads = titleclean.ad_words(v.title) if not bad_read else []
        if not bad_read and t_dirty:
            title_dirty_cnt += 1
        all_videos_out.append({
            "id": vid, "account": nick, "title": v.title, "dur": round(dur_f, 1),
            "res": res_txt, "needs_vertical": is_land,
            "outro_hit": any(x["kind"] == "outro" for x in v_issues),
            "title_dirty": (not bad_read) and t_dirty,
            "title_ad_words": t_ads[:3],
            "has_cover": has_cov, "cover_adjusted": cov_adj,
            "checked": v_checked, "badge": badge_str,
            "tone": ("bad" if any(x["kind"] == "corrupt" for x in v_issues) else ("warn" if v_issues else ("ok" if v_checked else ""))),
            "can_preview": not bad_read, "has_shot": not bad_read,
            "seek_end": any(x["kind"] == "outro" for x in v_issues),
        })
        if v_issues:
            all_desc = "；".join(x["desc"] for x in v_issues)
            all_kinds = [x["kind"] for x in v_issues]
            issues.append({
                "id": vid, "account": nick, "title": v.title,
                "kind": primary["kind"], "kinds": all_kinds, "badge": badge_str,
                "tone": "bad" if "corrupt" in all_kinds else "warn", "desc": all_desc,
                "dur": round(dur_f, 1),
                "has_shot": bool(primary["shot"] and os.path.isfile(primary["shot"])) or (not bad_read),
                "can_preview": not bad_read,
                "can_approve": ("corrupt" not in all_kinds and "titlewarn" not in all_kinds),
                "can_rename": any(k in all_kinds for k in ("dup", "titledate", "titlead", "titlewarn")),
                "can_trash": True, "seek_end": ("outro" in all_kinds),
            })
        else:
            ready_vs.append(v)

    if edu_bg_need_dur and ff:
        _enqueue_bg_probe(edu_bg_need_dur, ff)
    return {
        "videos": videos, "ready_videos": ready_vs, "all_videos": all_videos_out,
        "issues": issues, "outro_items": outro_items,
        "unchecked_count": unchecked_cnt, "unprobed_count": unprobed_cnt,
        "landscape_count": landscape_cnt, "outro_unchecked_count": outro_unchecked_cnt,
        "title_dirty_count": title_dirty_cnt,
        "cover_count": cover_cnt, "cover_adjusted_count": cover_adj_cnt, "cover_missing_count": cover_miss_cnt,
        "has_wait_dir": False, "wait_labels": [], "media": new_media, "date_label": used_date,
    }


def _scan_any_account(st, rec, nick: str, md: str, day_iso: str, ff: str, allow_probe: bool = False) -> tuple[bool, dict[str, Any]]:
    """统一扫描任意账号（接口号或教育号），返回 (is_api_acc, scan_dict)。"""
    enabled_api = {a["nick"]: a for a in (apiacc.load() or []) if a.get("enabled", True)}
    if nick in enabled_api:
        roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
        fmap = apisrc.account_folder_list(roots, {nick})
        return True, _scan_account_videos(st, rec, nick, md, day_iso, roots, fmap.get(nick) or [], ff, allow_probe=allow_probe)
    return False, _scan_edu_account_videos(st, rec, nick, md, day_iso, ff, allow_probe=allow_probe)


def get_state(st, rec, day_iso: str = "", force_scan: bool = False, auth: dict[str, Any] | None = None) -> dict[str, Any]:
    """构建组长/成员看板完整 JSON 状态（按口令自动隔离角色与可见账号）。"""
    role = (auth or {}).get("role") or "leader"
    user_name = str((auth or {}).get("name") or ("组长" if role == "leader" else "成员"))
    allowed_set = set(auth.get("accounts") or []) if (role == "member" and auth is not None) else None
    user_tools = list((auth or {}).get("tools") or (["all"] if role == "leader" else ["vertical", "outro"]))

    day_iso, md = _today_iso_and_md(day_iso)
    rings, s, copy_text = _build_rings(st, rec, day_iso)
    running = _all_running(st)

    with _LOCK:
        cache_ok = (
            not force_scan
            and _SCAN_CACHE.get("day") == day_iso
            and _SCAN_CACHE.get("data") is not None
            and (time.monotonic() - float(_SCAN_CACHE.get("ts") or 0.0)) < _SCAN_COOLDOWN
        )
        cached_scan = dict(_SCAN_CACHE["data"]) if cache_ok else None

    enabled_api = {a["nick"]: a for a in (apiacc.load() or []) if a.get("enabled", True)}
    edu_nicks = set(st.account_names()) if hasattr(st, "account_names") else set()
    roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
    ff = vertical.ffmpeg_path()

    if cached_scan is None:
        folder_map = apisrc.account_folder_list(roots, set(enabled_api.keys()) or None)
        scanned: dict[str, dict[str, Any]] = {}
        merged_media: dict[str, dict[str, Any]] = {}
        for nick in enabled_api:
            if nick in running:
                scanned[nick] = {"videos": [], "ready_videos": [], "all_videos": [], "issues": [], "outro_items": [],
                                 "unchecked_count": 0, "unprobed_count": 0, "landscape_count": 0, "outro_unchecked_count": 0,
                                 "has_wait_dir": False, "wait_labels": [], "media": {}}
                continue
            sc = _scan_account_videos(st, rec, nick, md, day_iso, roots, folder_map.get(nick) or [], ff, allow_probe=force_scan)
            scanned[nick] = sc
            merged_media.update(sc["media"])
        for nick in edu_nicks:
            if nick in enabled_api:
                continue
            if nick in running:
                scanned[nick] = {"videos": [], "ready_videos": [], "all_videos": [], "issues": [], "outro_items": [],
                                 "unchecked_count": 0, "unprobed_count": 0, "landscape_count": 0, "outro_unchecked_count": 0,
                                 "has_wait_dir": False, "wait_labels": [], "media": {}}
                continue
            sc = _scan_edu_account_videos(st, rec, nick, md, day_iso, ff, allow_probe=force_scan)
            scanned[nick] = sc
            merged_media.update(sc["media"])
        dimcache.save()
        with _LOCK:
            _MEDIA_MAP.update(merged_media)
            _SCAN_CACHE["ts"] = time.monotonic()
            _SCAN_CACHE["day"] = day_iso
            _SCAN_CACHE["data"] = scanned
        cached_scan = scanned

    ex_map = s.get("extra") or {}
    rule_map = s.get("rule") or {}
    free_set = set(s.get("free") or [])
    with _LOCK:
        checking_map = {k: dict(v) for k, v in _BOARD_CHECKING.items()}
        sub_map = {k: dict(v) for k, v in _BOARD_SUBMISSIONS.items() if v.get("day_iso") == day_iso}
        edu_rel_map = {k: dict(v) for k, v in _EDU_RELEASED.items() if v.get("day_iso") == day_iso}
        unread_notices = [dict(x) for x in _BOARD_NOTICES if not x.get("read")] if role == "leader" else []
    accounts_out: list[dict[str, Any]] = []

    for cat, nick, quota, sent in s.get("accounts") or []:
        if allowed_set is not None and nick not in allowed_set:
            continue
        is_api_acc = nick in enabled_api
        is_edu_acc = (not is_api_acc) and (nick in edu_nicks)
        rq = int(rule_map.get(nick, max(0, quota - int(ex_map.get(nick, 0)))))
        is_free = nick in free_set
        run_info = running.get(nick)
        chk_info = checking_map.get(nick)
        sub_info = sub_map.get(nick)
        edu_rel = edu_rel_map.get(nick)
        sc = cached_scan.get(nick) or {}
        issues = list(sc.get("issues") or []) if (is_api_acc or is_edu_acc) else []
        outro_items = list(sc.get("outro_items") or []) if (is_api_acc or is_edu_acc) else []
        all_vids = list(sc.get("all_videos") or []) if (is_api_acc or is_edu_acc) else []
        ready_cnt = len(sc.get("ready_videos") or []) if (is_api_acc or is_edu_acc) else 0
        total_local = len(sc.get("videos") or []) if (is_api_acc or is_edu_acc) else 0
        unchecked_cnt = int(sc.get("unchecked_count") or 0) if (is_api_acc or is_edu_acc) else 0
        unprobed_cnt = int(sc.get("unprobed_count") or 0)
        landscape_cnt = int(sc.get("landscape_count") or 0)
        outro_unchk = int(sc.get("outro_unchecked_count") or 0)
        cover_cnt = int(sc.get("cover_count") or 0)
        cover_adj_cnt = int(sc.get("cover_adjusted_count") or 0)
        cover_miss_cnt = int(sc.get("cover_missing_count") or 0)
        has_wait = bool(sc.get("has_wait_dir"))
        can_check = False
        can_release = False
        can_vertical = False
        can_outro_check = False
        can_outro_cut = False
        can_trim = False
        can_cover = False
        can_title = False
        can_notify = False
        chk_prog = None
        title_dirty_cnt = int(sc.get("title_dirty_count") or 0) if (is_api_acc or is_edu_acc) else 0
        undo_batch = _board_ledger_last(nick) if (is_api_acc or is_edu_acc) else None

        allow_vert = ("all" in user_tools) or ("vertical" in user_tools)
        allow_outro = ("all" in user_tools) or ("outro" in user_tools)
        allow_cover = is_edu_acc and (("all" in user_tools) or ("cover" in user_tools))
        allow_title = ("all" in user_tools) or ("title" in user_tools)

        if run_info:
            state = "running"
            badge = "已通知发布"
            tone = "acc"
            detail = "已通知发布人员处理这个号的视频，暂时不能检查和修改"
            issues = []
            outro_items = []
            all_vids = []
        elif chk_info:
            state = "checking"
            c_done = int(chk_info.get("done") or 0)
            c_tot = max(1, int(chk_info.get("total") or 1))
            c_lbl = str(chk_info.get("label") or "检查中")
            badge = f"{c_lbl} {c_done}/{c_tot}"
            tone = "acc"
            detail = str(chk_info.get("detail") or f"正在处理（已完成 {c_done}/{c_tot} 条），完成后自动刷新…")
            issues = []
            outro_items = []
            all_vids = []
            chk_prog = {
                "done": c_done,
                "total": c_tot,
                "label": c_lbl,
                "current": str(chk_info.get("current") or ""),
                "steps": [dict(x) for x in (chk_info.get("steps") or [])],
            }
        elif role == "member":
            # 成员端极简视图：只聚焦转竖屏 + 剪片尾 + 通知组长（不暴露组长 5 项硬伤噪音和直接发布按钮）
            issues = []
            if total_local == 0:
                state = "empty"
                badge = "暂无待处理视频"
                tone = ""
                detail = "当前素材文件夹里还没有新视频"
            else:
                can_vertical = allow_vert and (landscape_cnt > 0 or unprobed_cnt > 0)
                can_outro_check = allow_outro and total_local > 0
                can_outro_cut = allow_outro and len(outro_items) > 0
                can_trim = allow_outro and total_local > 0
                can_cover = allow_cover and cover_cnt > 0
                can_title = allow_title and total_local > 0
                can_notify = True
                parts = [f"共 {total_local} 条视频"]
                if landscape_cnt:
                    parts.append(f"横屏待转竖屏 {landscape_cnt} 条")
                elif unprobed_cnt:
                    parts.append(f"{unprobed_cnt} 条待检测画幅")
                else:
                    parts.append("画幅均已竖屏 ✓")
                if outro_items:
                    parts.append(f"片尾求关注 {len(outro_items)} 条待剪")
                elif outro_unchk:
                    parts.append(f"片尾未查 {outro_unchk} 条")
                else:
                    parts.append("片尾已查完 ✓")
                if is_edu_acc:
                    if cover_miss_cnt:
                        parts.append(f"封面已调 {cover_adj_cnt}/{cover_cnt}（缺无字封面 {cover_miss_cnt} 条）")
                    elif cover_cnt:
                        parts.append(f"封面已调 {cover_adj_cnt}/{cover_cnt}（可调 9:16 和 2.35:1）")
                if sub_info:
                    state = "submitted"
                    badge = "已通知组长"
                    tone = "ok"
                    detail = f"已于 {sub_info.get('time','')} 通知组长检查（" + " · ".join(parts) + "）"
                elif outro_items or landscape_cnt:
                    state = "issues"
                    badge = "待处理"
                    tone = "warn"
                    detail = " · ".join(parts)
                else:
                    state = "ready"
                    badge = f"待提交 {total_local} 条"
                    tone = "acc"
                    detail = " · ".join(parts) + "，确认没问题点下方「通知组长」"
        elif quota > 0 and sent >= quota and not is_free:
            state = "done"
            badge = "已发满 ✓"
            tone = "ok"
            detail = f"今日已完成 {sent}/{rq} 条"
        elif is_edu_acc and total_local == 0:
            state = "edu"
            badge = "已发满 ✓" if (quota > 0 and sent >= quota) else f"今日 {sent}/{rq or '-'}"
            tone = "ok" if (quota > 0 and sent >= quota) else ""
            detail = "教育号（当前无待处理新素材）"
        elif sub_info and total_local > 0:
            # 成员已自检提交给组长：置顶标亮，让组长直接复核
            state = "submitted"
            badge = f"待复核 · {sub_info.get('member','成员')}已提交"
            tone = "acc"
            note_s = f"（备注：{sub_info['note']}）" if sub_info.get("note") else ""
            extra_s = f"；发现 {len(issues)} 条需核对" if issues else (f"；有 {unchecked_cnt} 条未跑全项检查" if unchecked_cnt else "；无硬伤")
            detail = f"{sub_info.get('member','成员')} 于 {sub_info.get('time','')} 提交了 {total_local} 条{note_s}{extra_s}"
            can_check = unchecked_cnt > 0 or total_local > 0
            can_release = ready_cnt > 0
            can_vertical = landscape_cnt > 0
            can_outro_cut = len(outro_items) > 0
        elif issues:
            state = "issues"
            badge = f"待核对 {len(issues)} 条"
            tone = "warn"
            parts = []
            if ready_cnt:
                parts.append(f"另有 {ready_cnt} 条可直接发")
            if unchecked_cnt:
                parts.append(f"还有 {unchecked_cnt} 条未查完声音/片尾")
            detail = "；".join(parts) or "请先处理下面问题视频"
            can_release = ready_cnt > 0
            can_check = unchecked_cnt > 0
            can_vertical = is_edu_acc and landscape_cnt > 0
            can_outro_cut = len(outro_items) > 0
        elif has_wait and ready_cnt > 0:
            state = "waiting"
            w_lbl = " / ".join(sc.get("wait_labels") or ["待审核"])
            if unchecked_cnt > 0:
                badge = f"待检查 {total_local} 条"
                tone = "warn"
                detail = f"「{w_lbl}」共 {total_local} 条，点「开始检查」核查：损坏、重名、超长、无声、片尾求关注"
                can_check = True
            else:
                badge = "已查完 · 待放行"
                tone = "ok"
                detail = f"「{w_lbl}」{ready_cnt} 条已查完无问题，点右侧「已检查，可发」立即安排发布"
            can_release = True
        elif ready_cnt > 0:
            state = "ready"
            if is_edu_acc and edu_rel:
                badge = "组长已放行 ✓"
                tone = "ok"
                detail = f"已于 {edu_rel.get('time','')} 通知发布人员可发（{ready_cnt} 条）"
                can_check = unchecked_cnt > 0
                can_release = False
            elif unchecked_cnt > 0:
                badge = f"待检查 {total_local} 条"
                tone = "acc"
                detail = f"今日素材共 {total_local} 条，点「开始检查」核查：损坏、重名、超长、无声、片尾求关注"
                can_check = True
                can_release = True
            else:
                badge = f"已查完 · {ready_cnt} 条"
                tone = "ok"
                detail = f"✓ {ready_cnt} 条已查完无问题，点右侧「已检查，可发」立即安排发布"
                can_release = True
            can_vertical = is_edu_acc and landscape_cnt > 0
        else:
            state = "empty"
            badge = "素材未到位"
            tone = ""
            detail = "今天文件夹还没放新视频"

        with _LOCK:
            last_res = dict(_BOARD_LAST_RESULT.get(nick) or {})
        if (last_res and last_res.get("day_iso") == day_iso and last_res.get("note")
                and state not in ("running", "checking", "done", "empty")):
            detail = f"⚠ {last_res['note']}（{detail}）" if detail else f"⚠ {last_res['note']}"
            if tone in ("", "ok"):
                tone = last_res.get("tone") or "warn"

        accounts_out.append({
            "cat": cat,
            "nick": nick,
            "is_api": is_api_acc,
            "is_edu": is_edu_acc,
            "sent": int(sent),
            "rule": rq,
            "quota": int(quota),
            "is_free": is_free,
            "state": state,
            "badge": badge,
            "tone": tone,
            "detail": detail,
            "ready_count": ready_cnt,
            "local_count": total_local,
            "unchecked_count": unchecked_cnt,
            "unprobed_count": unprobed_cnt,
            "landscape_count": landscape_cnt,
            "outro_unchecked_count": outro_unchk,
            "outro_items": outro_items,
            "issue_count": len(issues),
            "issues": issues,
            "videos": all_vids,
            "submitted": sub_info,
            "can_check": can_check,
            "can_release": can_release,
            "can_vertical": can_vertical,
            "can_outro_check": can_outro_check,
            "can_outro_cut": can_outro_cut,
            "can_trim": can_trim or (role == "leader" and total_local > 0 and not run_info and not chk_info),
            "can_cover": can_cover or (role == "leader" and is_edu_acc and cover_cnt > 0 and not run_info and not chk_info),
            "can_title": can_title or (role == "leader" and total_local > 0 and not run_info and not chk_info),
            "title_dirty_count": title_dirty_cnt,
            "can_undo_title": bool(undo_batch) and (allow_title or role == "leader") and not run_info and not chk_info,
            "undo_title_label": str(undo_batch.get("label") or "") if undo_batch else "",
            "cover_count": cover_cnt,
            "cover_adjusted_count": cover_adj_cnt,
            "cover_missing_count": cover_miss_cnt,
            "can_notify": can_notify,
            "check_progress": chk_prog,
        })

    # 排序：成员已提交待复核置顶 → 有硬伤 → 检查/处理中 → 发布中 → 待审核/待发 → 教育无素材 → 素材未到位 → 已发满沉底
    st_rank = {"submitted": -1, "issues": 0, "checking": 1, "running": 2, "waiting": 3, "ready": 4, "edu": 5, "empty": 6, "done": 7}
    accounts_out.sort(key=lambda x: (st_rank.get(x["state"], 9), x["cat"], x["nick"]))

    anomalies, anom_by_nick, anom_scan = _build_anomalies(st, rec, day_iso, allowed_set)
    for a_it in accounts_out:
        a_it["anomaly_count"] = int(anom_by_nick.get(a_it["nick"], 0))
    any_anom_busy = bool(anom_scan.get("running")) or any(x.get("job_status") == "working" for x in anomalies)

    workers_snap = _build_workers_snapshot() if role == "leader" else None

    return {
        "ok": True,
        "board_ver": board_version(),
        "role": role,
        "user_name": user_name,
        "tools": user_tools,
        "day_iso": day_iso,
        "md": md,
        "now": bj_now().strftime("%H:%M:%S"),
        "any_checking": bool(checking_map) or any_anom_busy,
        "any_running": bool(running),
        "rings": rings if role == "leader" else [],
        "copy_text": copy_text if role == "leader" else "",
        "notices": unread_notices,
        "anomalies": anomalies,
        "anomaly_scan": anom_scan,
        "workers": workers_snap,
        "accounts": accounts_out,
        "counts": {
            "all": len(accounts_out),
            "submitted": sum(1 for a in accounts_out if a["state"] == "submitted"),
            "issues": sum(1 for a in accounts_out if a["state"] == "issues"),
            "waiting": sum(1 for a in accounts_out if a["state"] in ("waiting", "ready", "checking", "submitted")),
            "running": sum(1 for a in accounts_out if a["state"] == "running"),
            "done": sum(1 for a in accounts_out if a["state"] == "done"),
            "anomalies": len(anomalies),
        },
    }


def _build_workers_snapshot() -> dict[str, Any]:
    """读取局域网算力子端实时只读快照，供组长端「算力蜂巢」视图展示。"""
    items: list[dict[str, Any]] = []
    online_n = cap_n = busy_n = done_n = 0
    try:
        whub = worker_hub.active_hub()
        raw = whub.list_workers() if whub is not None else []
    except Exception:
        raw = []
    now_ts = time.time()
    kind_cn = {
        "vertical": "横屏转竖屏",
        "audio": "无声检测",
        "outro": "片尾检查",
        "extract_frames": "抽片尾帧",
        "cut_outro": "剪片尾",
        "trim": "自由剪辑",
        "transcode": "转码处理",
    }
    for w in raw:
        online = bool(w.get("online"))
        paused = bool(w.get("paused"))
        max_slots = max(1, int(w.get("max_vert") or 0) + int(w.get("max_check") or 0))
        bt_raw = list(w.get("busy_tasks") or [])
        bt_out = []
        for t in bt_raw[:4]:
            k = str(t.get("kind") or "")
            bt_out.append({
                "kind": kind_cn.get(k, k or "处理中"),
                "account": str(t.get("account") or ""),
                "title": str(t.get("title") or ""),
                "elapsed": max(0, int(now_ts - float(t.get("started_at") or now_ts))),
            })
        st_d = w.get("stats") or {}
        ok_c = int(st_d.get("ok") or 0)
        fail_c = int(st_d.get("fail") or 0)
        if online:
            online_n += 1
            if not paused:
                cap_n += max_slots
        busy_n += len(bt_raw)
        done_n += ok_c
        items.append({
            "id": str(w.get("worker_id") or w.get("name") or ""),
            "name": str(w.get("alias") or w.get("name") or "未命名节点"),
            "ip": str(w.get("ip") or ""),
            "gpu": str(w.get("gpu") or "标准加速"),
            "online": online,
            "paused": paused,
            "state": str(w.get("state") or ("离线" if not online else "空闲")),
            "max_slots": max_slots,
            "busy_count": len(bt_raw),
            "busy_tasks": bt_out,
            "done": ok_c,
            "fail": fail_c,
            "last_error": str(w.get("last_error") or "")[:64],
        })
    return {
        "online": online_n,
        "total": len(items),
        "capacity": cap_n,
        "busy": busy_n,
        "done_total": done_n,
        "items": items,
    }


def invalidate_cache():
    with _LOCK:
        _SCAN_CACHE["ts"] = 0.0
        _SCAN_CACHE["data"] = None


# ---------------- 组长操作执行（全部写入留痕日志） ----------------

def _auth_check_nick(auth: dict[str, Any] | None, nick: str, need_tool: str = "") -> str:
    """校验当前身份是否有权操作指定账号及工具，返回空串表示允许，否则返回中文拒绝原因。"""
    if not auth or auth.get("role") == "leader":
        return ""
    allowed = set(auth.get("accounts") or [])
    if nick not in allowed:
        return f"当前口令无权操作「{nick}」"
    if need_tool:
        tools = set(auth.get("tools") or [])
        if "all" not in tools and need_tool not in tools:
            return "当前口令未开放此项操作"
    return ""


def handle_action(st, rec, body: dict, auth: dict[str, Any] | None = None) -> dict[str, Any]:
    global _NOTICE_SEQ
    action = str(body.get("action") or "").strip()
    day_iso, md = _today_iso_and_md(str(body.get("day_iso") or ""))
    role = (auth or {}).get("role") or "leader"
    actor = str((auth or {}).get("name") or ("组长" if role == "leader" else "成员"))

    # 仅组长可执行的操作（严禁普通成员绕过前端直调）
    if role != "leader" and action in ("approve_item", "trash_item", "check_account", "release_account", "stop_release", "dismiss_notice"):
        return {"ok": False, "err": "此操作仅组长口令可用，请先提交给组长复核"}

    if action == "stop_release":
        nick = str(body.get("nick") or "").strip()
        return stop_release(nick, day_iso=day_iso, actor=actor)

    if action == "dismiss_notice":
        nid = int(body.get("id") or 0)
        with _LOCK:
            for it in _BOARD_NOTICES:
                if nid == 0 or int(it.get("id") or 0) == nid:
                    it["read"] = True
        return {"ok": True, "msg": "已标为已读"}

    if action == "scan_anomalies":
        with _LOCK:
            if _ANOMALY_SCAN.get("running"):
                return {"ok": True, "already_scanning": True, "msg": "正在查询后台异常，请稍候…"}
            last_ts = float(_ANOMALY_SCAN.get("last_ts") or 0.0)
            force_anom = bool(body.get("force"))
            if not force_anom and last_ts and (time.monotonic() - last_ts) < _ANOMALY_SCAN_COOLDOWN and _ANOMALY_SCAN.get("last_day") == day_iso:
                wait_s = int(_ANOMALY_SCAN_COOLDOWN - (time.monotonic() - last_ts)) + 1
                return {"ok": True, "cached": True, "msg": f"刚刚查过后台异常，{wait_s} 秒后可再次刷新"}
        if role == "member":
            nicks = [str(x).strip() for x in ((auth or {}).get("accounts") or []) if str(x).strip()]
        else:
            nicks = [a["nick"] for a in remote_manage.all_accounts(st, rec)]
        if not nicks:
            return {"ok": False, "err": "当前没有可查询的账号"}
        aplog.write("成员看板" if role != "leader" else "组长看板", f"「{actor}」发起后台异常查询（{len(nicks)} 个号）", level="INFO", day_iso=day_iso)
        _spawn_anomaly_scan(st, rec, nicks, day_iso, include_covers=bool(body.get("include_covers", True)))
        return {"ok": True, "msg": f"正在查询 {len(nicks)} 个账号的后台异常（黑/模糊封面与超 2 小时加工/审核中）…"}

    if action == "notify_anomaly":
        anom_id = str(body.get("id") or "").strip()
        if not anom_id:
            return {"ok": False, "err": "缺少异常记录编号"}
        with _LOCK:
            anom = dict(_ANOMALY_MAP.get(anom_id) or {})
        if not anom:
            # 缓存冷启动时重新构建一次映射
            allowed_s = set((auth or {}).get("accounts") or []) if role == "member" else None
            _build_anomalies(st, rec, day_iso, allowed_s)
            with _LOCK:
                anom = dict(_ANOMALY_MAP.get(anom_id) or {})
        if not anom:
            return {"ok": False, "err": "这条异常已处理或不存在，请刷新查看"}
        nick = str(anom.get("nick") or "")
        if role != "leader" and nick not in set((auth or {}).get("accounts") or []):
            return {"ok": False, "err": f"当前口令无权操作「{nick}」"}
        with _LOCK:
            cur_job = _ANOMALY_JOB.get(anom_id) or {}
            if cur_job.get("status") == "working":
                return {"ok": True, "already_working": True, "msg": "已通知发布人员处理，正在执行中…"}
            _ANOMALY_JOB[anom_id] = {
                "status": "working", "label": "已通知处理", "err": "", "ts": time.time(), "actor": actor,
            }
        aplog.write(
            "成员看板" if role != "leader" else "组长看板",
            f"「{actor}」点击通知发布处理后台异常：[{nick}] {anom.get('badge')}《{anom.get('title','')[:30]}》",
            level="INFO", account=nick, day_iso=day_iso,
        )
        _spawn_fix_anomaly(st, rec, anom, day_iso, md, actor)
        return {"ok": True, "msg": f"已通知发布处理《{anom.get('title','')[:22]}》"}

    if action == "notify_leader":
        nick = str(body.get("nick") or "").strip()
        note = str(body.get("note") or "").strip()[:80]
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick)
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，无需重复通知"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在处理中，请等几秒处理完再通知组长"}
        _is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
        cnt = len(sc.get("videos") or [])
        if cnt <= 0:
            return {"ok": False, "err": f"「{nick}」文件夹里还没有视频"}
        now_hm = bj_now().strftime("%H:%M")
        with _LOCK:
            _NOTICE_SEQ += 1
            nid = _NOTICE_SEQ
            _BOARD_SUBMISSIONS[nick] = {
                "member": actor, "note": note, "count": cnt, "time": now_hm, "day_iso": day_iso, "notice_id": nid,
            }
            _BOARD_NOTICES.append({
                "id": nid, "member": actor, "nick": nick, "note": note, "count": cnt,
                "time": now_hm, "day_iso": day_iso, "read": False,
            })
            if len(_BOARD_NOTICES) > 40:
                del _BOARD_NOTICES[:-40]
        aplog.write("成员看板", f"成员「{actor}」已完成预处理并通知组长检查「{nick}」（{cnt} 条）" + (f"：{note}" if note else ""), level="INFO", account=nick, day_iso=day_iso)
        invalidate_cache()
        return {"ok": True, "notice_id": nid, "msg": f"已通知组长检查「{nick}」（{cnt} 条）"}

    if action == "convert_vertical":
        nick = str(body.get("nick") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick, "vertical")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能转竖屏"}
        if _is_checking(nick):
            return {"ok": True, "already_checking": True, "msg": f"「{nick}」正在处理中…"}
        _is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
        vids = sc.get("videos") or []
        if not vids:
            return {"ok": False, "err": f"「{nick}」文件夹里还没有未发视频"}
        aplog.write("成员看板" if role != "leader" else "组长看板", f"「{actor}」发起一键转竖屏：「{nick}」（扫 {len(vids)} 条）", level="INFO", account=nick, day_iso=day_iso)
        _spawn_vertical_job(st, nick, vids, day_iso)
        return {"ok": True, "msg": f"已开始为「{nick}」转竖屏（共 {len(vids)} 条）"}

    if action == "check_outro":
        nick = str(body.get("nick") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick, "outro")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能检查片尾"}
        if _is_checking(nick):
            return {"ok": True, "already_checking": True, "msg": f"「{nick}」正在处理中…"}
        _is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
        vids = sc.get("videos") or []
        if not vids:
            return {"ok": False, "err": f"「{nick}」文件夹里还没有未发视频"}
        aplog.write("成员看板" if role != "leader" else "组长看板", f"「{actor}」发起片尾求关注检查：「{nick}」（{len(vids)} 条）", level="INFO", account=nick, day_iso=day_iso)
        _spawn_outro_check_job(st, nick, vids, day_iso)
        return {"ok": True, "msg": f"已开始检查「{nick}」片尾（共 {len(vids)} 条）"}

    if action == "cut_outro":
        vid_id = str(body.get("id") or "").strip()
        nick = str(body.get("nick") or "").strip()
        targets: list[dict[str, Any]] = []
        if vid_id:
            ent = get_media_entry(vid_id)
            if not ent or not os.path.isfile(ent["path"]):
                return {"ok": False, "err": "找不到这条视频，请刷新重试"}
            nick = ent["account"]
            deny = _auth_check_nick(auth, nick, "outro")
            if deny:
                return {"ok": False, "err": deny}
            ou = wmstore.OUTRO.get(ent["path"])
            h_ou = outrocheck.hit_info(ou) or {}
            start_s = float(h_ou.get("start") or 0.0)
            if start_s <= 0.5:
                return {"ok": False, "err": "这条视频未识别到可剪片尾时间点"}
            targets.append({"path": ent["path"], "title": ent["title"], "start": start_s, "dur": float(ent.get("dur") or 0.0)})
        else:
            if not nick:
                return {"ok": False, "err": "缺少账号名"}
            deny = _auth_check_nick(auth, nick, "outro")
            if deny:
                return {"ok": False, "err": deny}
            _is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
            for v in (sc.get("videos") or []):
                ou = wmstore.OUTRO.get(v.path)
                if not wmstore.blocks(ou):
                    continue
                h_ou = outrocheck.hit_info(ou) or {}
                start_s = float(h_ou.get("start") or 0.0)
                if start_s > 0.5:
                    targets.append({"path": v.path, "title": v.title, "start": start_s, "dur": float(dimcache.get_dur(v.path) or 0.0)})
        if not targets:
            return {"ok": False, "err": f"「{nick}」目前没有需要剪片尾的视频"}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能剪片尾"}
        if _is_checking(nick):
            return {"ok": True, "already_checking": True, "msg": f"「{nick}」正在处理中…"}
        aplog.write("成员看板" if role != "leader" else "组长看板", f"「{actor}」发起一键剪片尾：「{nick}」（{len(targets)} 条）", level="INFO", account=nick, day_iso=day_iso)
        _spawn_outro_cut_job(st, nick, targets, day_iso)
        return {"ok": True, "msg": f"已开始剪片尾（{len(targets)} 条，原片自动备份留底）"}

    if action == "trim_video":
        vid_id = str(body.get("id") or "").strip()
        ent = get_media_entry(vid_id)
        if not ent or not os.path.isfile(ent["path"]):
            return {"ok": False, "err": "找不到这条视频，请刷新重试"}
        nick = ent["account"]
        deny = _auth_check_nick(auth, nick, "outro")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能剪辑"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在处理中，请等几秒完成再剪辑"}
        try:
            start_s = max(0.0, float(body.get("start") or 0.0))
            end_s = float(body.get("end") or 0.0)
        except (TypeError, ValueError):
            return {"ok": False, "err": "起止时间格式不对"}
        if end_s <= start_s + 0.8:
            return {"ok": False, "err": "保留片段太短（至少保留 1 秒），请重新调起止时间"}
        aplog.write(
            "成员看板" if role != "leader" else "组长看板",
            f"「{actor}」自由剪辑：《{ent['title']}》（保留 {start_s:.1f}s ~ {end_s:.1f}s）",
            level="INFO", account=nick, day_iso=day_iso,
        )
        _spawn_trim_job(st, nick, ent["path"], ent["title"], start_s, end_s, day_iso)
        return {"ok": True, "msg": f"已开始剪辑《{ent['title'][:20]}》（保留 {start_s:.1f}s ~ {end_s:.1f}s，原片自动留底）"}

    if action == "get_cover_info":
        vid_id = str(body.get("id") or "").strip()
        ent = get_media_entry(vid_id)
        if not ent:
            return {"ok": False, "err": "找不到这条视频，请刷新重试"}
        nick = ent["account"]
        if role != "leader" and nick not in set((auth or {}).get("accounts") or []):
            return {"ok": False, "err": f"当前口令无权查看「{nick}」的封面"}
        return get_cover_info(vid_id)

    if action == "get_dup_compare":
        vid_id = str(body.get("id") or "").strip()
        ent = get_media_entry(vid_id)
        if not ent:
            return {"ok": False, "err": "找不到这条视频，请刷新重试"}
        nick = ent["account"]
        if role != "leader" and nick not in set((auth or {}).get("accounts") or []):
            return {"ok": False, "err": f"当前口令无权查看「{nick}」的重复对比"}
        return get_dup_compare(st, rec, vid_id)

    if action == "save_cover_box":
        vid_id = str(body.get("id") or "").strip()
        ent = get_media_entry(vid_id)
        if not ent:
            return {"ok": False, "err": "找不到这条视频，请刷新重试"}
        nick = ent["account"]
        if role != "leader" and nick not in set((auth or {}).get("accounts") or []):
            return {"ok": False, "err": f"当前口令无权调整「{nick}」的封面"}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能调封面"}
        res = save_cover_box(vid_id, body.get("boxes") or {}, reset=bool(body.get("reset")))
        if res.get("ok"):
            aplog.write(
                "成员看板" if role != "leader" else "组长看板",
                f"「{actor}」{'重置' if body.get('reset') else '调整'}了封面裁框（9:16 / 2.35:1）：《{ent['title']}》",
                level="INFO", account=nick, day_iso=day_iso,
            )
            invalidate_cache()
            _notify_mutated()
        return res

    if action == "approve_item":
        vid_id = str(body.get("id") or "").strip()
        ent = get_media_entry(vid_id)
        if not ent or not os.path.isfile(ent["path"]):
            return {"ok": False, "err": "找不到这条视频（可能已发或已移走），请刷新看板"}
        if ent.get("kind") == "corrupt":
            return {"ok": False, "err": "损坏的视频不能放行，请让剪辑重新导出"}
        path, nick, title = ent["path"], ent["account"], ent["title"]
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能操作"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在检查中，请等几秒查完再操作"}
        allow_dup = bool(body.get("force_dup"))
        # 写入对应放行标记（与本机完全共用同一套 store）
        try:
            longcheck.store().set(nick, title, True)
        except Exception:
            pass
        try:
            if titledate.problem(nick, title):
                titledate.store().set(nick, title, True)
        except Exception:
            pass
        try:
            if titleclean.ad_problem(nick, title):
                titleclean.store().set(nick, title, True)
        except Exception:
            pass
        try:
            if gamecheck.alien(nick, title):
                gamecheck.store().set(nick, title, True)
        except Exception:
            pass
        for s_store in (audiocheck.STORE, wmstore.OUTRO):
            try:
                if s_store.get(path) is not None:
                    s_store.set_ok(path, True)
            except Exception:
                pass
        if allow_dup:
            try:
                dupok.release(nick, title, True)
            except Exception:
                pass
        with _LOCK:
            _BOARD_LAST_RESULT.pop(nick, None)
        aplog.write("组长看板", f"组长确认没问题并放行：《{title}》" + ("（原名放行重名）" if allow_dup else ""), level="INFO", account=nick, day_iso=day_iso)
        invalidate_cache()
        _notify_mutated()
        return {"ok": True, "msg": f"已放行《{title[:24]}》"}

    if action == "rename_item":
        vid_id = str(body.get("id") or "").strip()
        new_title = topic.sanitize(str(body.get("new_title") or "").strip())
        ent = get_media_entry(vid_id)
        if not ent or not os.path.isfile(ent["path"]):
            return {"ok": False, "err": "找不到这条视频（可能已发或已移走），请刷新看板"}
        if not new_title or len(new_title) < 2:
            return {"ok": False, "err": "新标题太短，请重新输入"}
        path, nick, old_title = ent["path"], ent["account"], ent["title"]
        deny = _auth_check_nick(auth, nick, "title")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能改名"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在检查中，请等几秒查完再改名"}
        if new_title == old_title:
            return {"ok": False, "err": "新标题和原标题一样，请修改几个字"}
        try:
            moves = topic.rename_with_sidecars(path, new_title)
        except OSError as e:
            return {"ok": False, "err": f"改名失败：{e}"}
        if moves:
            _migrate_path_caches(moves[0][0], moves[0][1])
            _board_ledger_add(nick, f"单条改名《{old_title[:14]}》", [moves])
        aplog.write("成员看板" if role != "leader" else "组长看板", f"「{actor}」改名：《{old_title}》→《{new_title}》", level="INFO", account=nick, day_iso=day_iso)
        invalidate_cache()
        _notify_mutated()
        return {"ok": True, "msg": f"已改名为《{new_title[:24]}》"}

    if action == "preview_clean_titles":
        nick = str(body.get("nick") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick, "title")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能整理标题"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在处理中，请等几秒完成再整理标题"}
        return preview_clean_titles(st, rec, nick, md, day_iso)

    if action == "apply_title_renames":
        nick = str(body.get("nick") or "").strip()
        items_in = body.get("items") or []
        label = str(body.get("label") or "一键整理标题").strip()[:30]
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick, "title")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能改名"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在处理中，请等几秒完成再改名"}
        return apply_title_renames(st, rec, nick, items_in, label, actor, day_iso)

    if action == "batch_set_topic":
        nick = str(body.get("nick") or "").strip()
        tag = str(body.get("tag") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick, "title")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能换话题"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在处理中，请等几秒完成再换话题"}
        return batch_set_topic(st, rec, nick, tag, md, day_iso, actor)

    if action == "undo_title_rename":
        nick = str(body.get("nick") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        deny = _auth_check_nick(auth, nick, "title")
        if deny:
            return {"ok": False, "err": deny}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能撤销改名"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在处理中，请等几秒完成再撤销"}
        return undo_title_rename(st, rec, nick, day_iso, actor)

    if action == "trash_item":
        vid_id = str(body.get("id") or "").strip()
        ent = get_media_entry(vid_id)
        if not ent or not os.path.isfile(ent["path"]):
            return {"ok": False, "err": "找不到这条视频（可能已移走），请刷新看板"}
        path, nick, title = ent["path"], ent["account"], ent["title"]
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能移走"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在检查中，请等几秒查完再移走"}
        from . import autopilot as AP
        res = AP.trash_issue_items([{"account": nick, "title": title, "path": path}], day=day_iso)
        if not res.get("moved"):
            return {"ok": False, "err": res.get("summary") or "移走失败"}
        aplog.write("组长看板", f"组长将问题视频安全移入「重复删除」：《{title}》", level="INFO", account=nick, day_iso=day_iso)
        invalidate_cache()
        _notify_mutated()
        return {"ok": True, "msg": f"已移入「重复删除」文件夹（可随时找回）"}

    if action == "check_account":
        nick = str(body.get("nick") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能检查"}
        with _LOCK:
            if nick in _BOARD_CHECKING:
                return {"ok": True, "already_checking": True, "msg": f"「{nick}」正在检查中…"}
        _is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
        vids = sc["videos"]
        if not vids:
            return {"ok": False, "err": f"「{nick}」今天文件夹里还没有未发视频"}
        dup_hits = sum(1 for it in (sc.get("issues") or []) if "dup" in (it.get("kinds") or [it.get("kind")]))
        aplog.write("组长看板", f"组长发起质检：「{nick}」（共 {len(vids)} 条，主机+在线子端并行核查 5 项硬伤）", level="INFO", account=nick, day_iso=day_iso)
        _spawn_cluster_check(st, nick, vids, day_iso, dup_hits=dup_hits)
        return {"ok": True, "msg": f"已开始检查「{nick}」（共 {len(vids)} 条）"}

    if action == "release_account":
        nick = str(body.get("nick") or "").strip()
        if not nick:
            return {"ok": False, "err": "缺少账号名"}
        # 原子占位防并发连点：在扫描与算封面（可能耗时几秒）之前先锁住该号，绝不允许同一个号同时起多条发布线程！
        if nick in _all_running(st):
            return {"ok": True, "already_running": True, "msg": f"「{nick}」已在发布中"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在检查中，请等几秒查完再点可发"}
        with _LOCK:
            if nick in _BOARD_RUNNING or nick in _BOARD_CHECKING:
                return {"ok": True, "already_running": True, "msg": f"「{nick}」已在发布或处理中"}
            _BOARD_RUNNING[nick] = {"stage": "准备发布", "detail": "正在核对素材与封面…", "started_at": time.time()}
        handed_off = False
        try:
            is_api_acc, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
            ready_vs = sc["ready_videos"]
            if not ready_vs:
                return {"ok": False, "err": f"「{nick}」目前没有可发的无问题视频（有问题的请先放行或等剪辑修改）"}

            if not is_api_acc:
                # 教育号：防呆护栏 —— 还没调完封面禁止自动发出去，避免发一堆没调框的封面！
                cov_cnt = int(sc.get("cover_count") or 0)
                cov_adj = int(sc.get("cover_adjusted_count") or 0)
                if cov_cnt > 0 and cov_adj < cov_cnt and not bool(body.get("force_unadjusted_cover")):
                    miss_adj = cov_cnt - cov_adj
                    return {
                        "ok": False,
                        "err": f"「{nick}」还有 {miss_adj}/{cov_cnt} 条视频没有调封面，已拦下不发！请先点「看/调封面」调完再放行",
                    }
                left_n = plan.left_today(rec, st, nick, day=day_iso)
                if left_n is not None and left_n <= 0:
                    return {"ok": False, "err": f"「{nick}」今天规定条数已发满，不再继续发"}
                if left_n is not None and left_n > 0:
                    ready_vs = ready_vs[:left_n]
                edu_vs, no_cov_n = _prepare_edu_release_videos(st, nick, ready_vs, md)
                if not edu_vs:
                    return {"ok": False, "err": f"「{nick}」当前待发视频缺少无字封面(.png)，暂不能自动发布（请先补齐封面）"}

                with _LOCK:
                    _BOARD_SUBMISSIONS.pop(nick, None)
                    for it in _BOARD_NOTICES:
                        if it.get("nick") == nick:
                            it["read"] = True
                aplog.write(
                    "组长看板",
                    f"组长点「已检查，可发」：立即自动发布教育号「{nick}」（{len(edu_vs)} 条"
                    + (f"，另有 {no_cov_n} 条缺封面暂不发" if no_cov_n else "") + "）",
                    level="INFO", account=nick, day_iso=day_iso,
                )
                with _LOCK:
                    trig = _RUNTIME_HOOKS.get("trigger_publish")
                if trig is not None:
                    with _LOCK:
                        _BOARD_RUNNING.pop(nick, None)
                    handed_off = True
                    ok, msg = trig(nick, edu_vs, day_iso)
                    invalidate_cache()
                    return {"ok": bool(ok), "msg": msg}
                _spawn_edu_release(st, rec, nick, edu_vs, day_iso)
                handed_off = True
                invalidate_cache()
                _notify_mutated()
                extra = f"（另有 {no_cov_n} 条缺无字封面已跳过）" if no_cov_n else ""
                return {"ok": True, "msg": f"已启动自动发布教育号「{nick}」（{len(edu_vs)} 条）{extra}"}

            # API 接口号：消掉成员提交与未读通知
            with _LOCK:
                _BOARD_SUBMISSIONS.pop(nick, None)
                for it in _BOARD_NOTICES:
                    if it.get("nick") == nick:
                        it["read"] = True
            aplog.write("组长看板", f"组长点「已检查，可发」：立即触发发布「{nick}」（{len(ready_vs)} 条无硬伤视频）", level="INFO", account=nick, day_iso=day_iso)

            with _LOCK:
                trig = _RUNTIME_HOOKS.get("trigger_publish")
            if trig is not None:
                with _LOCK:
                    _BOARD_RUNNING.pop(nick, None)
                handed_off = True
                ok, msg = trig(nick, ready_vs, day_iso)
                invalidate_cache()
                return {"ok": bool(ok), "msg": msg}

            # 兜底：无主窗口回调时直接后台线程调用 autopilot.run
            _spawn_direct_release(st, rec, nick, ready_vs, day_iso)
            handed_off = True
            invalidate_cache()
            return {"ok": True, "msg": f"已启动发布「{nick}」（{len(ready_vs)} 条）"}
        finally:
            if not handed_off:
                with _LOCK:
                    _BOARD_RUNNING.pop(nick, None)

    return {"ok": False, "err": f"不支持的操作：{action}"}


def _spawn_vertical_job(st, nick: str, vids: list[apisrc.ApiVideo], day_iso: str, deps: dict | None = None):
    """并行转竖屏（主机最多 2 路 + 全部在线子端并行），已竖屏自动跳过，实时更新进度条。"""
    deps = deps or {}
    total = len(vids)
    init_steps = [{"key": "vert", "label": "横屏转竖屏", "done": 0, "total": total, "hits": 0}]
    with _LOCK:
        _BOARD_CHECKING[nick] = {
            "label": "转竖屏中", "done": 0, "total": total,
            "detail": f"正在逐条检测画幅并转竖屏（0/{total}）…",
            "current": "正在准备开始转竖屏…",
            "steps": init_steps, "started_at": time.time(),
        }

    def _run():
        ff = str(deps.get("ffmpeg_path") or vertical.ffmpeg_path() or "")
        whub = deps.get("worker_hub") or worker_hub.active_hub()
        rem_cap = whub.remote_check_capacity() if whub is not None else 0
        max_w = min(max(2, rem_cap + 2), 12, max(1, total))
        vert_fn = deps.get("vertical_fn", vertical.to_vertical)
        cq = vertical.clamp_cq(st.get("vertical_cq", vertical.DEFAULT_CQ)) if st is not None else vertical.DEFAULT_CQ
        done_n = [0]
        conv_n = [0]
        dlock = threading.Lock()

        def _one(v: apisrc.ApiVideo):
            converted = False
            short_t = (v.title or "")[:20]
            try:
                if nick in _all_running(st) or not os.path.isfile(v.path):
                    return
                with _LOCK:
                    if nick in _BOARD_CHECKING:
                        _BOARD_CHECKING[nick]["current"] = f"正在检查/转竖屏：《{short_t}》"
                wh = dimcache.get(v.path)
                dur = dimcache.get_dur(v.path)
                if (wh is None or dur is None) and ff:
                    with _LOCAL_FF_SEM:
                        info = vertical.probe(v.path, ff)
                    if info.get("w"):
                        wh = (int(info["w"]), int(info["h"]))
                        dur = float(info.get("dur") or 0.0)
                        dimcache.put(v.path, *wh, dur=dur)
                if not wh:
                    return
                if not (vertical.is_landscape({"w": wh[0], "h": wh[1]}) or vertical.is_squarish({"w": wh[0], "h": wh[1]})):
                    return
                # 优先派给在线子端显卡转竖屏，掉线回退本机限流 2 路
                new_p = ""
                if vert_fn is vertical.to_vertical and whub is not None:
                    wid = whub.pick_worker(nick, "vertical", st)
                    if wid:
                        try:
                            new_p, _orig = whub.run_vertical(
                                st, v.path, account=nick, title=v.title,
                                keep_orig=False, cq=cq, worker_id=wid,
                            )
                        except Exception:
                            new_p = ""
                if not new_p:
                    if vert_fn is vertical.to_vertical:
                        with _LOCAL_FF_SEM:
                            new_p, _orig = vert_fn(v.path, ff, keep_orig=False, cq=cq)
                    else:
                        new_p, _orig = vert_fn(v.path, ff, keep_orig=False, cq=cq)
                if new_p and os.path.isfile(new_p):
                    dimcache.put(new_p, 1080, 1920, dur=float(dur or 0.0))
                    converted = True
            except Exception:
                pass
            finally:
                with dlock:
                    done_n[0] += 1
                    if converted:
                        conv_n[0] += 1
                    dn, cn = done_n[0], conv_n[0]
                with _LOCK:
                    ent_c = _BOARD_CHECKING.get(nick)
                    if ent_c:
                        ent_c["done"] = dn
                        ent_c["detail"] = f"正在转竖屏（已处理 {dn}/{total} 条，已转 {cn} 条）…"
                        if ent_c.get("steps"):
                            ent_c["steps"][0]["done"] = dn

        try:
            with ThreadPoolExecutor(max_workers=max_w) as ex:
                list(ex.map(_one, vids))
            dimcache.save()
            aplog.write("成员看板", f"「{nick}」转竖屏完成（扫描 {total} 条，新转 {conv_n[0]} 条）", level="OK", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                _BOARD_CHECKING.pop(nick, None)
            invalidate_cache()
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_vert_{nick}")
    t.start()
    return t


def _spawn_outro_check_job(st, nick: str, vids: list[apisrc.ApiVideo], day_iso: str, deps: dict | None = None):
    """成员端专用：仅检查片尾求关注（主机 + 在线子端并行抽尾帧），不跑其他多余项。"""
    deps = deps or {}
    total = len(vids)
    init_steps = [{"key": "outro", "label": "片尾求关注检查", "done": 0, "total": total, "hits": 0}]
    with _LOCK:
        _BOARD_CHECKING[nick] = {
            "label": "查片尾中", "done": 0, "total": total,
            "detail": f"正在逐条检查片尾求关注（0/{total}）…",
            "current": "正在准备检查片尾…",
            "steps": init_steps, "started_at": time.time(),
        }

    def _run():
        ff = str(deps.get("ffmpeg_path") or vertical.ffmpeg_path() or "")
        whub = deps.get("worker_hub") or worker_hub.active_hub()
        rem_cap = whub.remote_check_capacity() if whub is not None else 0
        max_w = min(max(3, rem_cap + 2), 16, max(1, total))
        vis_ai = aiconf.vision(st)
        ou_fn = deps.get("outro_check_fn", outrocheck.check)
        done_n = [0]
        hit_n = [0]
        dlock = threading.Lock()

        def _one(v: apisrc.ApiVideo):
            is_hit = False
            short_t = (v.title or "")[:20]
            try:
                if nick in _all_running(st) or not os.path.isfile(v.path):
                    return
                with _LOCK:
                    if nick in _BOARD_CHECKING:
                        _BOARD_CHECKING[nick]["current"] = f"正在查片尾求关注：《{short_t}》"
                dur = dimcache.get_dur(v.path)
                if dur is None and ff:
                    with _LOCAL_FF_SEM:
                        info = vertical.probe(v.path, ff)
                    if info.get("w"):
                        dur = float(info.get("dur") or 0.0)
                        dimcache.put(v.path, int(info["w"]), int(info["h"]), dur=dur)
                dur_f = float(dur or 1.0)
                ou_res = wmstore.OUTRO.get(v.path)
                if ou_res is None:
                    pre_o = None
                    if ou_fn is outrocheck.check and whub is not None:
                        wid = whub.pick_worker(nick, "extract_frames", st)
                        if wid:
                            try:
                                _d_o, pre_o = whub.run_extract_frames(
                                    st, v.path, mode="outro", dur=dur_f,
                                    account=nick, title=v.title, worker_id=wid,
                                )
                            except Exception:
                                pre_o = None
                    if ou_fn is outrocheck.check and pre_o is not None:
                        ou_res = outrocheck.check(v.path, ff, dur_f, vis_ai, pre_frames=pre_o)
                    elif ou_fn is outrocheck.check and ff:
                        with _LOCAL_FF_SEM:
                            ou_res = ou_fn(v.path, ff, dur_f, vis_ai)
                    elif ou_fn is not outrocheck.check:
                        ou_res = ou_fn(v.path, ff, dur_f, vis_ai)
                    if ou_res is not None:
                        wmstore.OUTRO.put(v.path, ou_res)
                is_hit = bool(ou_res and wmstore.blocks(ou_res))
            except Exception:
                pass
            finally:
                with dlock:
                    done_n[0] += 1
                    if is_hit:
                        hit_n[0] += 1
                    dn, hn = done_n[0], hit_n[0]
                with _LOCK:
                    ent_c = _BOARD_CHECKING.get(nick)
                    if ent_c:
                        ent_c["done"] = dn
                        ent_c["detail"] = f"正在检查片尾求关注（{dn}/{total}，发现 {hn} 条）…"
                        if ent_c.get("steps"):
                            ent_c["steps"][0]["done"] = dn
                            ent_c["steps"][0]["hits"] = hn

        try:
            with ThreadPoolExecutor(max_workers=max_w) as ex:
                list(ex.map(_one, vids))
            dimcache.save()
            aplog.write("成员看板", f"「{nick}」片尾检查完成（共 {total} 条，发现 {hit_n[0]} 条待剪）", level="OK", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                _BOARD_CHECKING.pop(nick, None)
            invalidate_cache()
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_ouchk_{nick}")
    t.start()
    return t


def _spawn_outro_cut_job(st, nick: str, targets: list[dict[str, Any]], day_iso: str, deps: dict | None = None):
    """并行剪掉片尾求关注（原片自动备份进 结尾原片/，剪完立即更新缓存变绿）。"""
    deps = deps or {}
    total = len(targets)
    init_steps = [{"key": "cut", "label": "剪掉片尾", "done": 0, "total": total, "hits": 0}]
    with _LOCK:
        _BOARD_CHECKING[nick] = {
            "label": "剪片尾中", "done": 0, "total": total,
            "detail": f"正在剪掉片尾（0/{total}，原片自动备份）…",
            "current": "正在准备剪片尾…",
            "steps": init_steps, "started_at": time.time(),
        }

    def _run():
        ff = str(deps.get("ffmpeg_path") or vertical.ffmpeg_path() or "")
        whub = deps.get("worker_hub") or worker_hub.active_hub()
        cut_fn = deps.get("cut_outro_fn", outrocheck.cut)
        done_n = [0]
        ok_n = [0]
        dlock = threading.Lock()

        def _one(t_it: dict[str, Any]):
            ok_cut = False
            path = str(t_it.get("path") or "")
            title = str(t_it.get("title") or "")[:20]
            start_s = float(t_it.get("start") or 0.0)
            try:
                if nick in _all_running(st) or not os.path.isfile(path) or start_s <= 0.5:
                    return
                with _LOCK:
                    if nick in _BOARD_CHECKING:
                        _BOARD_CHECKING[nick]["current"] = f"正在剪片尾：《{title}》"
                new_p = ""
                new_dur = start_s
                if cut_fn is outrocheck.cut and whub is not None:
                    wid = whub.pick_worker(nick, "cut_outro", st)
                    if wid:
                        try:
                            new_p, _bk, new_dur = whub.run_cut_outro(
                                st, path, start=start_s, account=nick, title=title, worker_id=wid,
                            )
                        except Exception:
                            new_p = ""
                if not new_p:
                    if cut_fn is outrocheck.cut:
                        with _LOCAL_FF_SEM:
                            new_p, _bk, new_dur = cut_fn(path, start_s, ff)
                    else:
                        new_p, _bk, new_dur = cut_fn(path, start_s, ff)
                if new_p and os.path.isfile(new_p):
                    wmstore.OUTRO.put(new_p, {"hits": [], "cut_from": start_s})
                    wh = dimcache.get(path)
                    if wh:
                        dimcache.put(new_p, wh[0], wh[1], dur=float(new_dur or start_s))
                    ok_cut = True
            except Exception:
                pass
            finally:
                with dlock:
                    done_n[0] += 1
                    if ok_cut:
                        ok_n[0] += 1
                    dn, on = done_n[0], ok_n[0]
                with _LOCK:
                    ent_c = _BOARD_CHECKING.get(nick)
                    if ent_c:
                        ent_c["done"] = dn
                        ent_c["detail"] = f"正在剪片尾（已完成 {dn}/{total}，成功 {on} 条）…"
                        if ent_c.get("steps"):
                            ent_c["steps"][0]["done"] = dn

        try:
            with ThreadPoolExecutor(max_workers=min(4, max(1, total))) as ex:
                list(ex.map(_one, targets))
            dimcache.save()
            aplog.write("成员看板", f"「{nick}」剪片尾完成（成功 {ok_n[0]}/{total} 条，原片已留底）", level="OK", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                _BOARD_CHECKING.pop(nick, None)
            invalidate_cache()
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_oucut_{nick}")
    t.start()
    return t


def _spawn_trim_job(st, nick: str, path: str, title: str, start_s: float, end_s: float, day_iso: str, deps: dict | None = None):
    """按用户自由指定的 [start_s, end_s] 剪辑视频（原片自动备份到 结尾原片/，剪完刷新时长与缓存）。"""
    deps = deps or {}
    init_steps = [{"key": "trim", "label": "视频区间剪辑", "done": 0, "total": 1, "hits": 0}]
    with _LOCK:
        _BOARD_CHECKING[nick] = {
            "label": "剪辑中", "done": 0, "total": 1,
            "detail": f"正在剪辑《{title[:20]}》（保留 {start_s:.1f}s ~ {end_s:.1f}s，原片自动留底）…",
            "current": f"正在剪辑：《{title[:20]}》",
            "steps": init_steps, "started_at": time.time(),
        }

    def _run():
        ff = str(deps.get("ffmpeg_path") or vertical.ffmpeg_path() or "")
        trim_fn = deps.get("trim_range_fn", outrocheck.trim_range)
        try:
            if trim_fn is outrocheck.trim_range:
                with _LOCAL_FF_SEM:
                    new_p, _bk, keep_dur = trim_fn(path, start_s, end_s, ff)
            else:
                new_p, _bk, keep_dur = trim_fn(path, start_s, end_s, ff)
            if new_p and os.path.isfile(new_p):
                wmstore.OUTRO.put(new_p, {"hits": [], "trimmed": [round(start_s, 2), round(end_s, 2)]})
                wh = dimcache.get(path)
                if wh:
                    dimcache.put(new_p, wh[0], wh[1], dur=float(keep_dur))
                dimcache.save()
                # 清除内存 MP4 时长缓存，确保立刻读到剪后新时长
                _DUR_CACHE.clear()
                aplog.write("成员看板", f"「{nick}」自由剪辑成功：《{title}》（保留 {keep_dur:.1f}s，原片已备份）", level="OK", account=nick, day_iso=day_iso)
        except Exception as e:
            aplog.write("成员看板", f"「{nick}」自由剪辑失败：《{title}》—— {e}", level="ERROR", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                _BOARD_CHECKING.pop(nick, None)
            invalidate_cache()
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_trim_{nick}")
    t.start()
    return t


# ---------------- 教育号封面 9:16 与 2.35:1 预览与调框（直接落盘 封面调整.json 与桌面端共享） ----------------

_COVER_RATIOS = (
    ("9:16", 9 / 16),
    ("2.35:1", 2.35),
)


def _resolve_cover_for_entry(ent: dict) -> tuple[Any, Any]:
    """根据 _MEDIA_MAP 条目构建 folders.Video 并计算 cover.decide + 合并已保存的手动调框。"""
    from . import cover as COV
    from .adjust import Adjustments
    adj = Adjustments()
    vp = str(ent.get("path") or "")
    title = str(ent.get("title") or "")
    own = adj.own_cover(vp)
    png = own if (own and os.path.isfile(own)) else str(ent.get("png") or "")
    vpng = "" if (own and os.path.isfile(own)) else str(ent.get("vpng") or "")
    fv = folders.Video(
        path=vp, title=title, account=str(ent.get("account") or ""),
        employee="", date="", png=png, vpng=vpng, jpg=str(ent.get("jpg") or ""),
    )
    COV.decide(fv)
    return fv, adj


def get_cover_info(vid_id: str) -> dict[str, Any]:
    """返回该教育视频的 9:16 与 2.35:1 封面裁剪信息（尺寸、当前框坐标、是否已手动调整）。"""
    from . import cover as COV
    ent = get_media_entry(vid_id)
    if not ent:
        return {"ok": False, "err": "找不到该视频"}
    fv, adj = _resolve_cover_for_entry(ent)
    if not fv.cover or not os.path.isfile(fv.cover):
        return {
            "ok": False,
            "err": fv.cover_why or "这条视频还没有无字封面（.png），请先放入无字封面图",
        }
    with _LOCK:
        if vid_id in _MEDIA_MAP:
            _MEDIA_MAP[vid_id]["cover_file"] = fv.cover
            _MEDIA_MAP[vid_id]["vcover_file"] = fv.vcover or ""

    man_main = adj.manual(fv.path, fv.cover, fv.title)
    plan_main = dict(fv.plan or {})
    if man_main:
        plan_main["manual"] = man_main
    iw, ih = COV.image_size(fv.cover)

    has_vcov = bool(fv.vcover and os.path.isfile(fv.vcover))
    if has_vcov:
        viw, vih = COV.image_size(fv.vcover)
        man_v = adj.manual(fv.path, fv.vcover, fv.title)
        plan_v = dict(fv.vplan or {})
        if man_v:
            plan_v["manual"] = man_v
    else:
        viw, vih, man_v, plan_v = iw, ih, man_main, plan_main

    specs = []
    for label, ratio in _COVER_RATIOS:
        rk = COV.rkey(ratio)
        use_v = bool(has_vcov and ratio < 1.0)
        w0, h0 = (viw, vih) if use_v else (iw, ih)
        pl = plan_v if use_v else plan_main
        man = man_v if use_v else man_main
        tx, ty, bw, bh = COV.crop_rect(w0, h0, ratio, pl)
        cx = round((tx + bw / 2) / w0, 4) if w0 else 0.5
        cy = round((ty + bh / 2) / h0, 4) if h0 else 0.5
        specs.append({
            "label": label,
            "rkey": rk,
            "ratio": round(ratio, 4),
            "use_vcover": use_v,
            "img_w": int(w0),
            "img_h": int(h0),
            "box": [round(tx, 1), round(ty, 1), round(bw, 1), round(bh, 1)],
            "cx": cx,
            "cy": cy,
            "is_manual": rk in (man or {}),
        })

    return {
        "ok": True,
        "id": vid_id,
        "account": fv.account,
        "title": fv.title,
        "why": fv.cover_why or "",
        "adjusted": bool(man_main or (has_vcov and man_v)),
        "specs": specs,
    }


def get_cover_bytes(vid_id: str, vertical_cov: bool = False) -> tuple[bytes | None, str]:
    """返回教育视频封面图片字节与 Content-Type（自动按需运行 deborder 与 decide）。"""
    ent = get_media_entry(vid_id)
    if not ent:
        return None, "image/jpeg"
    key = "vcover_file" if vertical_cov else "cover_file"
    fp = str(ent.get(key) or "")
    if not fp or not os.path.isfile(fp):
        info = get_cover_info(vid_id)
        if not info.get("ok"):
            return None, "image/jpeg"
        ent = get_media_entry(vid_id) or {}
        fp = str(ent.get(key) or ent.get("cover_file") or "")
    if not fp or not os.path.isfile(fp):
        return None, "image/jpeg"
    try:
        ext = os.path.splitext(fp)[1].lower()
        ctype = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
        return open(fp, "rb").read(), ctype
    except OSError:
        return None, "image/jpeg"


def save_cover_box(vid_id: str, boxes: dict, *, reset: bool = False) -> dict[str, Any]:
    """保存成员/组长拖好的 9:16 / 2.35:1 封面裁剪框到 封面调整.json（桌面端发布直接生效）。
    成员只看得到 9:16 和 2.35:1，但保存 9:16 时自动把软件里另外两个比例（3:4 与 1:1）同步调到同一中心位置。"""
    from . import cover as COV
    ent = get_media_entry(vid_id)
    if not ent:
        return {"ok": False, "err": "找不到该视频"}
    fv, adj = _resolve_cover_for_entry(ent)
    if not fv.cover or not os.path.isfile(fv.cover):
        return {"ok": False, "err": "找不到无字封面文件"}
    has_vcov = bool(fv.vcover and os.path.isfile(fv.vcover))
    allowed_rkeys = {COV.rkey(r): (r < 1.0 and has_vcov) for _l, r in _COVER_RATIOS}

    if reset:
        # 清掉该视频的手动调框，恢复自动人脸/主体居中
        k_vid = adj._vkey(fv.path, fv.title)
        if k_vid in adj.d and isinstance(adj.d[k_vid], dict):
            adj.d[k_vid].pop("manual", None)
            adj._save()
        return {"ok": True, "msg": "已恢复默认自动居中位置"}

    if not isinstance(boxes, dict) or not boxes:
        return {"ok": False, "err": "没有收到要保存的裁剪位置"}

    rk_916 = COV.rkey(9 / 16)
    rk_34 = COV.rkey(3 / 4)
    rk_11 = COV.rkey(1.0)

    saved_n = 0
    synced_hidden = False
    for rk, xy in boxes.items():
        if rk not in allowed_rkeys or not isinstance(xy, (list, tuple)) or len(xy) != 2:
            continue
        try:
            cx = min(max(float(xy[0]), 0.0), 1.0)
            cy = min(max(float(xy[1]), 0.0), 1.0)
        except (TypeError, ValueError):
            continue
        cov_path = fv.vcover if allowed_rkeys[rk] else fv.cover
        adj.set_box(fv.path, cov_path, rk, cx, cy, title=fv.title)
        saved_n += 1
        # 调了 9:16 时，同步把看不见的 3:4（竖屏图/主图）和 1:1（主图）也联动调到同一中心
        if rk == rk_916:
            cov_34 = fv.vcover if has_vcov else fv.cover
            adj.set_box(fv.path, cov_34, rk_34, cx, cy, title=fv.title)
            adj.set_box(fv.path, fv.cover, rk_11, cx, cy, title=fv.title)
            synced_hidden = True

    if not saved_n:
        return {"ok": False, "err": "裁剪坐标无效"}
    return {
        "ok": True,
        "saved": saved_n,
        "synced_hidden": synced_hidden,
        "msg": "已保存封面位置（其余比例已自动联动对齐，发布时直接生效）",
    }


def _notify_mutated():
    with _LOCK:
        cb = _RUNTIME_HOOKS.get("on_mutated")
    if cb is not None:
        try:
            cb()
        except Exception:
            pass


def _spawn_cluster_check(st, nick: str, vids: list[apisrc.ApiVideo], day_iso: str, deps: dict | None = None, dup_hits: int = 0):
    """主机 + 全部在线子端并行跑完单号 5 项硬伤检查（损坏 / 重名 / 超长 / 无声 / 片尾求关注），
    结果直接写进各共享缓存（dimcache / audiocheck.STORE / wmstore.OUTRO），本机发视频时秒命中不重复跑。"""
    deps = deps or {}
    total = len(vids)
    vis_ai = aiconf.vision(st)
    want_long = bool(st.get("long_check", True))
    want_audio = bool(st.get("audio_check", True))
    want_outro = bool(st.get("outro_check", True)) and (bool(vis_ai.key) or deps.get("outro_check_fn") is not None)

    init_steps: list[dict[str, Any]] = [
        {"key": "dup", "label": "重名核对", "done": total, "total": total, "hits": int(dup_hits)},
        {"key": "corrupt", "label": "文件损坏", "done": 0, "total": total, "hits": 0},
    ]
    if want_long:
        init_steps.append({"key": "long", "label": "时长超长", "done": 0, "total": total, "hits": 0})
    if want_audio:
        init_steps.append({"key": "audio", "label": "无声检测", "done": 0, "total": total, "hits": 0})
    if want_outro:
        init_steps.append({"key": "outro", "label": "片尾求关注", "done": 0, "total": total, "hits": 0})

    with _LOCK:
        _BOARD_CHECKING[nick] = {
            "done": 0,
            "total": total,
            "detail": f"正在检查这 {len(init_steps)} 项（已完成 0/{total} 条）…",
            "current": "正在准备开始逐条检查…",
            "steps": init_steps,
            "started_at": time.time(),
        }

    def _run():
        ff = str(deps.get("ffmpeg_path") or vertical.ffmpeg_path() or "")
        whub = deps.get("worker_hub") or worker_hub.active_hub()
        rem_cap = whub.remote_check_capacity() if whub is not None else 0
        # 本机最多 2 路 + 所有在线子端并发（最多 16 路），40 条视频几秒扫完且绝不卡主机
        max_w = min(max(3, rem_cap + 2), 16, max(1, total))
        au_fn = deps.get("audio_check_fn", audiocheck.check)
        ou_fn = deps.get("outro_check_fn", outrocheck.check)
        done_n = [0]
        dlock = threading.Lock()

        def _set_cur(msg: str):
            with _LOCK:
                if nick in _BOARD_CHECKING:
                    _BOARD_CHECKING[nick]["current"] = msg

        def _bump_step(key: str, hit: bool = False):
            with _LOCK:
                ent_c = _BOARD_CHECKING.get(nick)
                if not ent_c:
                    return
                for s_it in ent_c.get("steps") or []:
                    if s_it.get("key") == key:
                        s_it["done"] = min(total, int(s_it.get("done") or 0) + 1)
                        if hit:
                            s_it["hits"] = int(s_it.get("hits") or 0) + 1
                        break

        def _one(v: apisrc.ApiVideo):
            did_corrupt = did_long = did_audio = did_outro = False
            short_t = (v.title or "")[:20]
            try:
                if nick in _all_running(st):
                    return
                _set_cur(f"正在查文件损坏与时长：《{short_t}》")
                if not os.path.isfile(v.path) or os.path.getsize(v.path) < 1024:
                    _bump_step("corrupt", hit=True)
                    did_corrupt = True
                    return
                # 1) 基础探针（分辨率 / 时长 / 有无音轨）
                wh = dimcache.get(v.path)
                dur = dimcache.get_dur(v.path)
                has_audio = None
                if (wh is None or dur is None) and ff:
                    with _LOCAL_FF_SEM:
                        info = vertical.probe(v.path, ff)
                    if info.get("w"):
                        wh = (int(info["w"]), int(info["h"]))
                        dur = float(info.get("dur") or 0.0)
                        has_audio = info.get("has_audio")
                        dimcache.put(v.path, *wh, dur=dur)
                        if has_audio is False and audiocheck.STORE.get(v.path) is None:
                            audiocheck.STORE.put(v.path, {"hits": [{"kind": "none"}]})
                    else:
                        _bump_step("corrupt", hit=True)
                        did_corrupt = True
                        return
                _bump_step("corrupt", hit=False)
                did_corrupt = True
                dur_f = float(dur or 0.0)
                if want_long:
                    is_long = dur_f > 600.0 and not longcheck.store().ok(nick, v.title)
                    _bump_step("long", hit=is_long)
                    did_long = True

                # 2) 无声检查（优先派给在线子端并行跑，无空闲子端则本机限流 2 路跑）
                if want_audio:
                    _set_cur(f"正在查无声检测：《{short_t}》")
                    au_res = audiocheck.STORE.get(v.path)
                    if au_res is None:
                        rem_au = None
                        if au_fn is audiocheck.check and whub is not None and has_audio is not False:
                            wid = whub.pick_worker(nick, "audio_check", st)
                            if wid:
                                try:
                                    rem_au = whub.run_audio_check(
                                        st, v.path, dur=dur_f, has_audio=has_audio,
                                        account=nick, title=v.title, worker_id=wid,
                                    )
                                except Exception:
                                    rem_au = None
                        if rem_au is not None:
                            au_res = rem_au
                            audiocheck.STORE.put(v.path, au_res)
                        elif au_fn is audiocheck.check and ff:
                            with _LOCAL_FF_SEM:
                                au_res = au_fn(v.path, ff, has_audio=has_audio, dur=dur_f)
                            audiocheck.STORE.put(v.path, au_res)
                        elif au_fn is not audiocheck.check:
                            au_res = au_fn(v.path, ff, has_audio=has_audio, dur=dur_f)
                            audiocheck.STORE.put(v.path, au_res)
                    _bump_step("audio", hit=bool(au_res and audiocheck.flagged(au_res)))
                    did_audio = True

                # 3) 片尾求关注检查（优先派给在线子端抽尾帧，主机只做轻判断；无空闲子端则本机限流 2 路跑）
                if want_outro:
                    _set_cur(f"正在查片尾求关注：《{short_t}》")
                    ou_res = wmstore.OUTRO.get(v.path)
                    if ou_res is None:
                        pre_o = None
                        if ou_fn is outrocheck.check and whub is not None:
                            wid = whub.pick_worker(nick, "extract_frames", st)
                            if wid:
                                try:
                                    _d_o, pre_o = whub.run_extract_frames(
                                        st, v.path, mode="outro", dur=dur_f,
                                        account=nick, title=v.title, worker_id=wid,
                                    )
                                except Exception:
                                    pre_o = None
                        if ou_fn is outrocheck.check and pre_o is not None:
                            ou_res = outrocheck.check(v.path, ff, dur_f or 1.0, vis_ai, pre_frames=pre_o)
                            wmstore.OUTRO.put(v.path, ou_res)
                        elif ou_fn is outrocheck.check and ff:
                            with _LOCAL_FF_SEM:
                                ou_res = ou_fn(v.path, ff, dur_f or 1.0, vis_ai)
                            wmstore.OUTRO.put(v.path, ou_res)
                        elif ou_fn is not outrocheck.check:
                            ou_res = ou_fn(v.path, ff, dur_f or 1.0, vis_ai)
                            wmstore.OUTRO.put(v.path, ou_res)
                    _bump_step("outro", hit=bool(ou_res and wmstore.blocks(ou_res)))
                    did_outro = True
            except Exception:
                pass
            finally:
                if not did_corrupt:
                    _bump_step("corrupt", hit=False)
                if want_long and not did_long:
                    _bump_step("long", hit=False)
                if want_audio and not did_audio:
                    _bump_step("audio", hit=False)
                if want_outro and not did_outro:
                    _bump_step("outro", hit=False)
                with dlock:
                    done_n[0] += 1
                    dn = done_n[0]
                with _LOCK:
                    if nick in _BOARD_CHECKING:
                        _BOARD_CHECKING[nick]["done"] = dn
                        _BOARD_CHECKING[nick]["detail"] = f"正在逐项检查（已完成 {dn}/{total} 条），查完自动显示全部结果…"

        try:
            with ThreadPoolExecutor(max_workers=max_w) as ex:
                list(ex.map(_one, vids))
            dimcache.save()
            aplog.write("组长看板", f"「{nick}」质检完成（共 {total} 条）", level="OK", account=nick, day_iso=day_iso)
        except Exception as e:
            aplog.write("组长看板", f"「{nick}」质检异常：{e}", level="ERROR", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                _BOARD_CHECKING.pop(nick, None)
            invalidate_cache()
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_chk_{nick}")
    t.start()
    return t


def _prepare_edu_release_videos(st, nick: str, ready_vs: list, md: str) -> tuple[list, int]:
    """把看板扫描到的教育号待发路径还原成带封面方案（含封面调整.json）的 folders.Video 列表。
    返回 (可自动发的 Video 列表, 缺无字封面被跳过的条数)。"""
    from . import cover as C
    from .adjust import Adjustments
    mr = str((st.get("material_root") if st is not None else "") or "").strip()
    want_order = [os.path.normcase(os.path.normpath(str(getattr(v, "path", "") or ""))) for v in ready_vs]
    want_set = set(want_order)
    found: dict[str, Any] = {}
    dates_try = [str(getattr(v, "date", "") or md) for v in ready_vs] + [md]
    seen_d: set[str] = set()
    if mr and os.path.isdir(mr):
        for d in dates_try:
            if not d or d in seen_d:
                continue
            seen_d.add(d)
            for ad in (folders.account_dirs(mr, d, st).get(nick) or []):
                try:
                    fvs = folders.scan_account(ad, nick, d)
                except Exception:
                    fvs = []
                for fv in fvs:
                    pk = os.path.normcase(os.path.normpath(fv.path))
                    if pk in want_set and pk not in found:
                        found[pk] = fv
    adj = Adjustments()
    out: list[Any] = []
    no_cov = 0
    for pk in want_order:
        fv = found.get(pk)
        if fv is None:
            continue
        try:
            C.decide(fv)
            adj.apply_to(fv)
        except Exception:
            pass
        if getattr(fv, "cover", "") and os.path.isfile(fv.cover):
            out.append(fv)
        else:
            no_cov += 1
    return out, no_cov


def stop_release(nick: str = "", *, day_iso: str = "", actor: str = "主机") -> dict[str, Any]:
    """紧急叫停看板触发的后台发布（指定账号或全部正在发的看板任务），当前条做完立即停，绝不继续发下一条。"""
    stopped: list[str] = []
    with _LOCK:
        targets = [nick] if nick else list(_BOARD_STOP_EVENTS.keys())
        for nk in targets:
            ev = _BOARD_STOP_EVENTS.get(nk)
            if ev is not None:
                ev.set()
                stopped.append(nk)
                if nk in _BOARD_RUNNING:
                    _BOARD_RUNNING[nk]["stage"] = "正在停止"
                    _BOARD_RUNNING[nk]["detail"] = "已收到急停指令，当前条结束后立即停止…"
    if stopped:
        for nk in stopped:
            aplog.write("组长看板", f"「{actor}」紧急停止了「{nk}」的自动发布", level="WARN", account=nk, day_iso=day_iso or bj_now().strftime("%Y-%m-%d"))
        invalidate_cache()
        _notify_mutated()
        return {"ok": True, "stopped": stopped, "msg": f"已通知停止发布：{'、'.join(stopped)}（当前条收尾后立即停止）"}
    return {"ok": False, "stopped": [], "err": f"「{nick}」当前没有在看板后台运行中的发布任务" if nick else "当前没有运行中的看板发布任务"}


def _spawn_edu_release(st, rec, nick: str, edu_vs: list, day_iso: str, *, deps: dict | None = None):
    """后台线程自动发布组长放行的教育号视频（走 edu_direct.run_batch，自动补齐漏做的转竖屏/剪片尾/标题整理/封面调框）。"""
    from . import edu_direct, wecom_sheet
    total = len(edu_vs)
    stop_ev = threading.Event()
    with _LOCK:
        _EDU_RELEASED.pop(nick, None)
        _BOARD_LAST_RESULT.pop(nick, None)
        _BOARD_STOP_EVENTS[nick] = stop_ev
        _BOARD_RUNNING[nick] = {
            "stage": "发布中",
            "detail": f"组长放行，正在自动发布教育号 {total} 条…",
            "started_at": time.time(),
        }
    _emit_release_event("start", nick, {"count": total, "day_iso": day_iso})

    def _run():
        ok_n = 0
        fail_n = 0
        first_err = ""
        err_s = ""
        try:
            def _log(msg: str):
                s = str(msg or "").strip()
                if not s:
                    return
                with _LOCK:
                    if nick in _BOARD_RUNNING:
                        _BOARD_RUNNING[nick]["detail"] = s[:64]

            def _on_one(v, ok: bool, aid_or_err: str, vid: str):
                nonlocal ok_n, fail_n, first_err
                if ok:
                    ok_n += 1
                    note = f"极速直发 article_id={aid_or_err} vid={vid}(组长看板放行)"
                    try:
                        rec.manual_published(v, note=note)
                    except Exception:
                        pass
                    aplog.write("组长看板", f"教育号发布成功：《{v.title[:30]}》({aid_or_err})", level="OK", account=nick, day_iso=day_iso)
                    with _LOCK:
                        if nick in _BOARD_RUNNING and not stop_ev.is_set():
                            _BOARD_RUNNING[nick]["detail"] = f"已发布 {ok_n}/{total} 条…"
                    invalidate_cache()
                    _notify_mutated()
                else:
                    fail_n += 1
                    if not first_err:
                        first_err = str(aid_or_err or "")
                    aplog.write("组长看板", f"教育号发布失败：《{v.title[:30]}》—— {aid_or_err}", level="WARN", account=nick, day_iso=day_iso)

            run_fn = (deps or {}).get("run_batch_fn") or edu_direct.run_batch
            run_fn(
                nick,
                edu_vs,
                mode="publish",
                max_workers=2,
                on_one=_on_one,
                log=_log,
                stopped=stop_ev.is_set,
                st=st,
            )
            if stop_ev.is_set():
                err_s = f"已手动停止（已发 {ok_n} 条，其余未发）"
            elif ok_n == 0 and first_err:
                err_s = first_err
            aplog.write(
                "组长看板",
                (f"教育号「{nick}」已手动停止：已发 {ok_n} 条" if stop_ev.is_set()
                 else f"教育号「{nick}」本批自动发布结束：成功 {ok_n} 条" + (f"，失败 {fail_n} 条（{first_err[:60]}）" if fail_n else "")),
                level=("OK" if ok_n > 0 and fail_n == 0 and not stop_ev.is_set() else "WARN"),
                account=nick,
                day_iso=day_iso,
            )
            if ok_n > 0 and not stop_ev.is_set():
                try:
                    wecom_sheet.schedule_auto_fill(st, rec, day_iso)
                except Exception:
                    pass
        except Exception as e:
            err_s = str(e)
            aplog.write("组长看板", f"教育号「{nick}」自动发布异常：{e}", level="ERROR", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                if _BOARD_STOP_EVENTS.get(nick) is stop_ev:
                    _BOARD_STOP_EVENTS.pop(nick, None)
                _BOARD_RUNNING.pop(nick, None)
                if stop_ev.is_set():
                    _BOARD_LAST_RESULT[nick] = {
                        "day_iso": day_iso, "time": bj_now().strftime("%H:%M"),
                        "note": f"已手动急停（已发 {ok_n} 条）", "tone": "warn",
                    }
            invalidate_cache()
            rep = {
                "published_count": ok_n,
                "failed_count": fail_n,
                "blocked_count": 0,
                "skipped_count": 0,
                "issues": [],
            }
            _emit_release_event("done", nick, {"report": rep, "error": err_s, "day_iso": day_iso})
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_edu_pub_{nick}")
    t.start()
    return t


def _spawn_direct_release(st, rec, nick: str, ready_vs: list, day_iso: str):
    from . import autopilot as AP
    stop_ev = threading.Event()
    with _LOCK:
        _BOARD_LAST_RESULT.pop(nick, None)
        _BOARD_STOP_EVENTS[nick] = stop_ev
        _BOARD_RUNNING[nick] = {"stage": "发布中", "detail": f"组长放行，正在发布 {len(ready_vs)} 条…", "started_at": time.time()}
    _emit_release_event("start", nick, {"count": len(ready_vs), "day_iso": day_iso})

    def _run():
        rep = None
        err_s = ""
        try:
            def _on_prog(msg: str):
                with _LOCK:
                    if nick in _BOARD_RUNNING and not stop_ev.is_set():
                        _BOARD_RUNNING[nick]["detail"] = str(msg or "")[:60]

            rep = AP.run(
                st, rec,
                day=day_iso,
                accounts=[nick],
                explicit_videos=ready_vs,
                on_progress=_on_prog,
                stopped=stop_ev.is_set,
            )
        except Exception as e:
            err_s = str(e)
            aplog.write("组长看板", f"「{nick}」后台发布异常：{e}", level="ERROR", account=nick, day_iso=day_iso)
        finally:
            note_s = ""
            note_tone = "warn"
            if stop_ev.is_set():
                pub_c = int((rep or {}).get("published_count") or 0) if isinstance(rep, dict) else 0
                note_s = f"已手动急停（已发 {pub_c} 条）"
            elif err_s:
                note_s = f"上次放行出错：{err_s[:80]}"
                note_tone = "bad"
            elif isinstance(rep, dict) and int(rep.get("published_count") or 0) == 0:
                reasons: list[str] = []
                for it in (rep.get("skipped_items") or []):
                    if it.get("account") == nick or not it.get("account"):
                        rs = it.get("reasons") or ([it.get("reason")] if it.get("reason") else [])
                        if rs:
                            reasons.append("；".join(str(x) for x in rs[:2]))
                for it in (rep.get("failed_items") or []):
                    if it.get("account") == nick or not it.get("account"):
                        if it.get("error"):
                            reasons.append(str(it["error"]))
                for it in (rep.get("batch_game_blocks") or []):
                    if it.get("account") == nick:
                        reasons.append(str(it.get("reason") or "整批疑似串游戏被拦截"))
                for it in (rep.get("key_errors") or []):
                    if it.get("account") == nick:
                        reasons.append("账号密钥失效，请在主软件重新登录")
                if reasons:
                    uniq = list(dict.fromkeys(reasons))
                    note_s = "上次放行未发出：" + " / ".join(uniq[:2])[:90]
            with _LOCK:
                if _BOARD_STOP_EVENTS.get(nick) is stop_ev:
                    _BOARD_STOP_EVENTS.pop(nick, None)
                _BOARD_RUNNING.pop(nick, None)
                if note_s:
                    _BOARD_LAST_RESULT[nick] = {
                        "day_iso": day_iso, "time": bj_now().strftime("%H:%M"),
                        "note": note_s, "tone": note_tone,
                    }
                else:
                    _BOARD_LAST_RESULT.pop(nick, None)
            invalidate_cache()
            _emit_release_event("done", nick, {"report": rep, "error": err_s, "day_iso": day_iso})
            _notify_mutated()

    threading.Thread(target=_run, daemon=True, name=f"board_pub_{nick}").start()


# ---------------- 后台异常：黑封面 / 模糊封面 + 发布超 2 小时的加工中 / 审核中 ----------------

def parse_pub_age_sec(time_str: str, now_dt: datetime | None = None) -> float | None:
    """把企鹅号发布时间（YYYY-MM-DD HH:MM[:SS]，北京时间）换算成距今秒数；解析不出返回 None。"""
    s = str(time_str or "").strip()
    if len(s) < 16:
        return None
    now = now_dt or bj_now()
    for fmt, cut in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            dt = datetime.strptime(s[:cut], fmt).replace(tzinfo=BJ)
            return max(0.0, (now - dt).total_seconds())
        except ValueError:
            continue
    return None


def format_stale_age(age_sec: float) -> str:
    mins = max(0, int(age_sec // 60))
    h, m = divmod(mins, 60)
    return f"{h} 小时 {m:02d} 分" if h else f"{m} 分钟"


def _anomaly_store_path():
    return data_dir() / "看板后台异常.json"


def load_pending_anomalies(day_iso: str) -> list[dict[str, Any]]:
    """读取当日缓存的超 2 小时加工中 / 审核中异常列表。"""
    try:
        d = json.loads(_anomaly_store_path().read_text("utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(d, dict) and d.get("day") == day_iso:
        return [dict(x) for x in (d.get("items") or []) if isinstance(x, dict)]
    return []


def save_pending_anomalies(day_iso: str, items: list[dict[str, Any]]) -> None:
    p = _anomaly_store_path()
    tmp = p.with_suffix(".tmp")
    payload = {"day": day_iso, "ts": time.time(), "items": items}
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
        tmp.replace(p)
    except OSError:
        pass


def remove_pending_anomaly(day_iso: str, *, aid: str = "", nick: str = "", title: str = "") -> bool:
    from .folders import norm_name
    cur = load_pending_anomalies(day_iso)
    if not cur:
        return False
    aid_s = str(aid or "").strip()
    nt_want = norm_name(title or "")
    keep = []
    removed = False
    for it in cur:
        it_aid = str(it.get("aid") or "").strip()
        same_aid = bool(aid_s and it_aid and it_aid == aid_s)
        same_nt = bool(
            nick and it.get("nick") == nick
            and ((title and it.get("title") == title) or (nt_want and norm_name(it.get("title") or "") == nt_want))
        )
        if same_aid or same_nt:
            removed = True
            continue
        keep.append(it)
    if removed:
        save_pending_anomalies(day_iso, keep)
    return removed


def clear_deleted_anomaly(day_iso: str = "", *, aid: str = "", nick: str = "", title: str = "") -> bool:
    """在企鹅号后台删掉某条视频后，立即从看板缓存（加工中/审核中 + 黑/模糊封面）里移除，
    防止组长端继续显示已删视频的「加工中」/封面异常提示。"""
    from . import blackcover
    from .folders import norm_name
    aid_s = str(aid or "").strip()
    nick_s = str(nick or "").strip()
    title_s = str(title or "").strip()
    nt_want = norm_name(title_s)
    today_iso = bj_now().strftime("%Y-%m-%d")
    days: list[str] = []
    for d in (str(day_iso or "").strip()[:10], today_iso):
        if d and d not in days:
            days.append(d)
    removed = False
    for d in days:
        try:
            if remove_pending_anomaly(d, aid=aid_s, nick=nick_s, title=title_s):
                removed = True
        except Exception:
            pass
        try:
            if blackcover.remove_item(d, aid=aid_s, nick=nick_s, title=title_s):
                removed = True
            elif nick_s and title_s and blackcover.remove_item(d, aid="", nick=nick_s, title=title_s):
                removed = True
        except Exception:
            pass
    with _LOCK:
        drop_ids: list[str] = []
        for k, it in list(_ANOMALY_MAP.items()):
            it_aid = str(it.get("aid") or "").strip()
            same_aid = bool(aid_s and it_aid and it_aid == aid_s)
            same_nt = bool(
                nick_s and it.get("nick") == nick_s
                and ((title_s and it.get("title") == title_s) or (nt_want and norm_name(it.get("title") or "") == nt_want))
            )
            if same_aid or same_nt:
                drop_ids.append(k)
        for k in drop_ids:
            _ANOMALY_MAP.pop(k, None)
            _ANOMALY_JOB.pop(k, None)
            removed = True
    return removed


def _anom_id(prefix: str, nick: str, aid: str, title: str) -> str:
    raw = f"{nick}|{aid}|{title}".encode("utf-8", errors="ignore")
    return f"{prefix}_" + hashlib.sha256(raw).hexdigest()[:14]


def _sanitize_web_err(msg: str) -> str:
    """把后端技术报错翻译成大白话，不暴露罐头 / OpenAPI / CDP / Edge 等内部实现。"""
    s = str(msg or "").strip()
    if not s:
        return "暂时处理失败，请稍后重试或联系发布人员"
    if "过期" in s or "10403" in s or "401" in s:
        return "发布端该账号登录已过期，请联系发布人员重新登录后重试"
    if "没找到" in s and ("页面" in s or "罐头" in s or "网页" in s):
        return "发布端暂未打开该账号后台，请提醒发布人员打开后重试"
    if "不允许修改" in s or "上限" in s:
        return "平台当前暂不允许修改这条视频封面，请联系发布人员核查"
    if "找不到" in s and ("原视频" in s or "封面" in s):
        return "暂未找到对应的本地原片或清晰封面，请联系发布人员处理"
    if "罐头" in s or "CDP" in s or "Edge" in s or "网页" in s or "article_id" in s or "vid" in s or "OpenAPI" in s or "接口" in s:
        return "发布端暂未就绪，请稍后重试或提醒发布人员检查"
    return s[:64]


def _build_anomalies(st, rec, day_iso: str, allowed_set: set[str] | None, now_dt: datetime | None = None) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, Any]]:
    """汇总当前可见的 4 类后台异常：黑封面 / 模糊封面 + 发布超过 2 小时的加工中 / 审核中。"""
    now = now_dt or bj_now()
    out: list[dict[str, Any]] = []
    by_nick: dict[str, int] = {}
    new_map: dict[str, dict[str, Any]] = {}

    with _LOCK:
        jobs = {k: dict(v) for k, v in _ANOMALY_JOB.items()}
        scan_st = {
            "running": bool(_ANOMALY_SCAN.get("running")),
            "done": int(_ANOMALY_SCAN.get("done") or 0),
            "total": int(_ANOMALY_SCAN.get("total") or 0),
            "detail": str(_ANOMALY_SCAN.get("detail") or ""),
            "has_scanned": bool(_ANOMALY_SCAN.get("last_day") == day_iso and _ANOMALY_SCAN.get("last_ts")),
            "last_time": str(_ANOMALY_SCAN.get("last_time") or "") if _ANOMALY_SCAN.get("last_day") == day_iso else "",
            "next_time": str(_ANOMALY_SCAN.get("next_time") or ""),
            "auto_hours": int(_ANOMALY_SCAN.get("auto_hours") or 2),
        }

    # 1) 黑封面 / 模糊封面（实时读 黑封面.json，自动巡检或手动查完秒同步）
    out_dir = str((st.get("bad_cover_dir") if st is not None else "") or r"E:\图片\企鹅号").strip()
    for it in (blackcover.load(day_iso) or []):
        nick = str(it.get("nick") or "").strip()
        if not nick:
            continue
        if allowed_set is not None and nick not in allowed_set:
            continue
        title = str(it.get("title") or "").strip()
        aid = str(it.get("aid") or "").strip()
        raw_kind = str(it.get("kind") or "黑封面").strip()
        kind = "black" if raw_kind == "黑封面" else "blur"
        aid_id = _anom_id("cov", nick, aid, title)
        cf = str(it.get("cover_file") or "").strip()
        if (not cf or not os.path.isfile(cf)) and out_dir:
            cand_cf = blackcover.safe_cover_path(out_dir, title, aid)
            if os.path.isfile(cand_cf):
                cf = cand_cf
        img_url = str(it.get("img") or "").strip()
        jinfo = jobs.get(aid_id) or {}
        t_str = str(it.get("time") or "").strip()
        t_short = t_str[5:16] if len(t_str) >= 16 else t_str
        entry = {
            "id": aid_id,
            "nick": nick,
            "aid": aid,
            "title": title,
            "kind": kind,
            "badge": "黑封面" if kind == "black" else "模糊封面",
            "tone": "bad" if kind == "black" else "warn",
            "time": t_short,
            "age_text": "",
            "desc": "平台当前封面偏黑，点右侧「通知发布」自动更换清晰封面" if kind == "black" else "平台当前封面较模糊，点右侧「通知发布」自动更换清晰封面",
            "has_bad_img": bool(img_url),
            "has_new_img": bool(cf and os.path.isfile(cf)),
            "job_status": str(jinfo.get("status") or ""),
            "job_label": str(jinfo.get("label") or ""),
            "job_err": str(jinfo.get("err") or ""),
        }
        out.append(entry)
        by_nick[nick] = by_nick.get(nick, 0) + 1
        new_map[aid_id] = {
            "id": aid_id, "nick": nick, "aid": aid, "title": title, "kind": kind,
            "badge": entry["badge"], "day_iso": day_iso,
            "cover_file": cf, "img": img_url, "raw": dict(it, cover_file=cf),
        }

    # 2) 加工中 / 审核中（严格只显示发布已超过 2 小时的）
    for it in (load_pending_anomalies(day_iso) or []):
        nick = str(it.get("nick") or "").strip()
        if not nick:
            continue
        if allowed_set is not None and nick not in allowed_set:
            continue
        t_str = str(it.get("time") or "").strip()
        age_sec = parse_pub_age_sec(t_str, now)
        if age_sec is None or age_sec < PENDING_STALE_SEC:
            continue
        title = str(it.get("title") or "").strip()
        aid = str(it.get("aid") or "").strip()
        grp = str(it.get("status_group") or "")
        if grp not in ("processing", "auditing"):
            grp, _lbl = remote_manage.normalize_status(str(it.get("flag") or ""))
        if grp not in ("processing", "auditing"):
            continue
        kind = grp
        aid_id = _anom_id("pnd", nick, aid, title)
        jinfo = jobs.get(aid_id) or {}
        t_short = t_str[5:16] if len(t_str) >= 16 else t_str
        age_txt = format_stale_age(age_sec)
        lbl_cn = "加工中" if kind == "processing" else "审核中"
        entry = {
            "id": aid_id,
            "nick": nick,
            "aid": aid,
            "title": title,
            "kind": kind,
            "badge": f"{lbl_cn} · 超2小时",
            "tone": "warn",
            "time": t_short,
            "age_text": f"已卡 {age_txt}",
            "desc": f"发布于 {t_short}，已超过 2 小时仍处于「{lbl_cn}」，点右侧「通知发布」自动重新处理",
            "has_bad_img": False,
            "has_new_img": False,
            "job_status": str(jinfo.get("status") or ""),
            "job_label": str(jinfo.get("label") or ""),
            "job_err": str(jinfo.get("err") or ""),
        }
        out.append(entry)
        by_nick[nick] = by_nick.get(nick, 0) + 1
        new_map[aid_id] = {
            "id": aid_id, "nick": nick, "aid": aid, "vid": str(it.get("vid") or ""),
            "title": title, "kind": kind, "badge": entry["badge"], "day_iso": day_iso,
            "flag": str(it.get("flag") or lbl_cn),
            "source": int(it.get("source") or 0), "sub_source": int(it.get("sub_source") or 0),
            "time": t_str, "raw": dict(it),
        }

    with _LOCK:
        _ANOMALY_MAP.update(new_map)

    kind_rank = {"black": 0, "blur": 1, "processing": 2, "auditing": 3}
    out.sort(key=lambda x: (kind_rank.get(x["kind"], 9), x["nick"], x["time"]))
    return out, by_nick, scan_st


def can_access_anomaly(auth: dict[str, Any] | None, anom_id: str) -> bool:
    """校验当前身份是否有权查看指定后台异常的封面图（成员严格隔离）。"""
    if not auth or auth.get("role") == "leader":
        return True
    with _LOCK:
        ent = _ANOMALY_MAP.get(str(anom_id or "").strip())
    if not ent:
        return False
    return ent.get("nick") in set(auth.get("accounts") or [])


def get_anomaly_img_bytes(anom_id: str, which: str = "bad") -> tuple[bytes | None, str]:
    """返回异常封面的预览图字节（which='new' 返回备好的清晰封面，which='bad' 返回平台当前异常封面）。"""
    with _LOCK:
        ent = dict(_ANOMALY_MAP.get(str(anom_id or "").strip()) or {})
    if not ent:
        return None, "image/jpeg"
    cf = str(ent.get("cover_file") or "")
    img_url = str(ent.get("img") or "")
    if which == "new" and cf and os.path.isfile(cf):
        try:
            ext = os.path.splitext(cf)[1].lower()
            ctype = "image/png" if ext == ".png" else "image/jpeg"
            return open(cf, "rb").read(), ctype
        except OSError:
            pass
    if which == "bad" and img_url:
        ck = f"bad:{anom_id}"
        with _LOCK:
            hit = _ANOMALY_IMG_CACHE.get(ck)
            if hit and (time.monotonic() - hit[0]) < 300.0:
                return hit[1], "image/jpeg"
        try:
            raw = blackcover._fetch(img_url)
            if raw:
                with _LOCK:
                    if len(_ANOMALY_IMG_CACHE) > 64:
                        _ANOMALY_IMG_CACHE.clear()
                    _ANOMALY_IMG_CACHE[ck] = (time.monotonic(), raw)
                return raw, "image/jpeg"
        except Exception:
            pass
    if cf and os.path.isfile(cf):
        try:
            return open(cf, "rb").read(), "image/jpeg"
        except OSError:
            pass
    return None, "image/jpeg"


def scan_anomalies_sync(
    st,
    rec,
    nicks: list[str],
    day_iso: str,
    *,
    include_covers: bool = True,
    now_dt: datetime | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """同步扫描指定账号当日后台异常：超 2 小时加工中/审核中 + 黑/模糊封面，并合并写盘。"""
    deps = deps or {}
    now = now_dt or bj_now()
    nick_set = set(nicks)

    # 1) 查超 2 小时加工中 / 审核中（只读）
    fetch_fn = deps.get("fetch_batch") or remote_manage.fetch_batch
    batch = fetch_fn(
        st, rec, nicks, day_iso, day_iso,
        pending_only=True, open_web=False, deps=deps.get("remote_deps"),
    ) or {}
    stale_new: list[dict[str, Any]] = []
    for it in (batch.get("items") or []):
        grp = str(it.get("status_group") or "")
        if grp not in ("processing", "auditing"):
            continue
        t_str = str(it.get("time") or "").strip()
        age_sec = parse_pub_age_sec(t_str, now)
        if age_sec is None or age_sec < PENDING_STALE_SEC:
            continue
        stale_new.append({
            "nick": str(it.get("nick") or ""),
            "aid": str(it.get("aid") or ""),
            "vid": str(it.get("vid") or ""),
            "title": str(it.get("title") or ""),
            "flag": str(it.get("flag") or ""),
            "status_group": grp,
            "time": t_str,
            "source": int(it.get("source") or 0),
            "sub_source": int(it.get("sub_source") or 0),
        })
    # 合并：保留未被本次扫描覆盖的其他账号缓存，更新本次扫描的账号
    old_pending = [x for x in load_pending_anomalies(day_iso) if x.get("nick") not in nick_set]
    merged_pending = old_pending + stale_new
    save_pending_anomalies(day_iso, merged_pending)

    # 2) 可选刷新黑封面 / 模糊封面（只扫本次范围内当日已有发文记录的号，避免空号白跑）
    cov_new_n = 0
    if include_covers:
        cov_accs = [a for a in (deps.get("cover_accounts") or blackcover.accounts()) if a.get("nick") in nick_set]
        if cov_accs:
            scan_one_fn = deps.get("scan_cover_one") or blackcover.scan_one
            found_cov: list[dict[str, Any]] = []
            scanned_cov_nicks: set[str] = set()
            for a in cov_accs:
                an = str(a.get("nick") or "")
                try:
                    hits, _bad = scan_one_fn(a, day_iso, day_iso)
                    scanned_cov_nicks.add(an)
                    found_cov.extend(hits or [])
                except Exception:
                    continue
            if found_cov and not deps.get("skip_export_covers"):
                try:
                    blackcover.export_covers(found_cov, st, rec, ffmpeg=vertical.ffmpeg_path())
                except Exception:
                    pass
            if scanned_cov_nicks:
                old_cov = [x for x in blackcover.load(day_iso) if x.get("nick") not in scanned_cov_nicks]
                blackcover.save(day_iso, old_cov + found_cov)
                cov_new_n = len(found_cov)

    return {"pending_stale": len(stale_new), "bad_covers": cov_new_n}


def _spawn_anomaly_scan(st, rec, nicks: list[str], day_iso: str, *, include_covers: bool = True, deps: dict | None = None):
    total = len(nicks)
    with _LOCK:
        _ANOMALY_SCAN.update({
            "running": True, "done": 0, "total": total,
            "detail": f"正在查询 {total} 个账号的后台异常…",
        })

    def _run():
        try:
            res = scan_anomalies_sync(st, rec, nicks, day_iso, include_covers=include_covers, deps=deps)
            now_bj = bj_now()
            nxt_bj = now_bj + timedelta(seconds=ANOMALY_AUTO_INTERVAL_SEC)
            with _LOCK:
                _ANOMALY_SCAN["last_ts"] = time.monotonic()
                _ANOMALY_SCAN["last_day"] = day_iso
                _ANOMALY_SCAN["last_time"] = now_bj.strftime("%H:%M")
                _ANOMALY_SCAN["next_time"] = nxt_bj.strftime("%H:%M")
                _ANOMALY_SCAN["detail"] = f"已查完：超 2 小时加工/审核中 {res['pending_stale']} 条"
            aplog.write(
                "看板异常查询",
                f"查完 {total} 个号：超 2 小时卡住 {res['pending_stale']} 条，黑/模糊封面 {res['bad_covers']} 条",
                level="OK", day_iso=day_iso,
            )
        except Exception as e:
            aplog.write("看板异常查询", f"查询后台异常出错：{e}", level="WARN", day_iso=day_iso)
        finally:
            with _LOCK:
                _ANOMALY_SCAN["running"] = False
            _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name="board_anom_scan")
    t.start()
    return t


def start_anomaly_scheduler(
    st,
    rec,
    *,
    interval_sec: float = ANOMALY_AUTO_INTERVAL_SEC,
    initial_delay: float = 20.0,
    force_in_test: bool = False,
    deps: dict | None = None,
):
    """每 2 小时自动静默巡检一次后台异常（黑/模糊封面 + 发布超 2 小时加工/审核中），结果自动同步组长端与成员端。"""
    global _ANOMALY_SCHED_THREAD
    if os.environ.get("QE_NO_WINFIX") == "1" and not force_in_test:
        return None
    stop_anomaly_scheduler()
    _ANOMALY_SCHED_STOP.clear()
    iv = max(0.05, float(interval_sec))

    def _tick_once() -> bool:
        day_iso = bj_now().strftime("%Y-%m-%d")
        with _LOCK:
            if _ANOMALY_SCAN.get("running"):
                return False
            last_ts = float(_ANOMALY_SCAN.get("last_ts") or 0.0)
            last_day = str(_ANOMALY_SCAN.get("last_day") or "")
            if last_day == day_iso and last_ts and (time.monotonic() - last_ts) < (iv - 2.0):
                return False
        # 只查今天有发文记录的账号（没发过视频的早晨不空转接口）
        if deps and deps.get("nicks") is not None:
            nicks = list(deps["nicks"])
        else:
            try:
                s = plan.summary(rec, st, day_iso)
                nicks = [nick for _cat, nick, _q, sent in (s.get("accounts") or []) if int(sent or 0) > 0]
            except Exception:
                nicks = []
            if not nicks:
                # 兜底：若今天有已发记录或缓存的后台异常仍需复查，也补扫
                if load_pending_anomalies(day_iso) or blackcover.load(day_iso):
                    nicks = [a["nick"] for a in remote_manage.all_accounts(st, rec)]
        if not nicks:
            nxt = (bj_now() + timedelta(seconds=iv)).strftime("%H:%M")
            with _LOCK:
                _ANOMALY_SCAN["next_time"] = nxt
            return False

        with _LOCK:
            _ANOMALY_SCAN.update({
                "running": True, "done": 0, "total": len(nicks),
                "detail": f"每 2 小时自动巡检中（{len(nicks)} 个已发文账号）…",
            })
        try:
            res = scan_anomalies_sync(st, rec, nicks, day_iso, include_covers=True, deps=deps)
            now_bj = bj_now()
            nxt_bj = now_bj + timedelta(seconds=iv)
            with _LOCK:
                _ANOMALY_SCAN["last_ts"] = time.monotonic()
                _ANOMALY_SCAN["last_day"] = day_iso
                _ANOMALY_SCAN["last_time"] = now_bj.strftime("%H:%M")
                _ANOMALY_SCAN["next_time"] = nxt_bj.strftime("%H:%M")
                _ANOMALY_SCAN["detail"] = f"自动巡检完成：超 2 小时卡住 {res['pending_stale']} 条"
            aplog.write(
                "定时巡检后台异常",
                f"每 2 小时自动巡检完成（查 {len(nicks)} 个号）：超 2 小时卡住 {res['pending_stale']} 条，黑/模糊封面 {res['bad_covers']} 条",
                level="OK", day_iso=day_iso,
            )
            return True
        except Exception as e:
            aplog.write("定时巡检后台异常", f"自动巡检异常：{e}", level="WARN", day_iso=day_iso)
            return False
        finally:
            with _LOCK:
                _ANOMALY_SCAN["running"] = False
            _notify_mutated()

    def _loop():
        if initial_delay > 0 and _ANOMALY_SCHED_STOP.wait(initial_delay):
            return
        while not _ANOMALY_SCHED_STOP.is_set():
            _tick_once()
            # 正常 2 小时周期按 60 秒步进等待，便于跨天或退出时及时响应
            step_s = min(60.0, iv)
            deadline = time.monotonic() + iv
            while not _ANOMALY_SCHED_STOP.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                _ANOMALY_SCHED_STOP.wait(min(step_s, rem))

    t = threading.Thread(target=_loop, daemon=True, name="board_anom_auto")
    _ANOMALY_SCHED_THREAD = t
    t.start()
    return t


def stop_anomaly_scheduler():
    global _ANOMALY_SCHED_THREAD
    _ANOMALY_SCHED_STOP.set()
    _ANOMALY_SCHED_THREAD = None


def fix_anomaly_sync(
    st,
    rec,
    anom: dict[str, Any],
    day_iso: str,
    md: str,
    actor: str = "组长",
    *,
    deps: dict | None = None,
) -> tuple[bool, str]:
    """同步执行单条后台异常修复（供后台线程和单元测试共用）：
    - 黑封面 / 模糊封面：直接原地编辑修改封面（绝不删稿重发）；
    - 加工中 / 审核中（>2小时）：先删后台（失败立即中止），成功后再挪回本地并自动重发。"""
    deps = deps or {}
    nick = str(anom.get("nick") or "").strip()
    aid = str(anom.get("aid") or "").strip()
    title = str(anom.get("title") or "").strip()
    kind = str(anom.get("kind") or "").strip()

    if kind in ("black", "blur"):
        rep_fn = deps.get("replace_cover_fn") or blackcover.replace_cover_in_place
        raw_item = dict(anom.get("raw") or {"nick": nick, "aid": aid, "title": title, "cover_file": anom.get("cover_file") or ""})
        ok, msg = rep_fn(st, rec, raw_item, day=day_iso, deps=deps.get("cover_deps"))
        return bool(ok), str(msg or "")

    if kind in ("processing", "auditing"):
        # 1) 安全红线：必须先删除企鹅号后台这条卡住的视频，删除失败绝不动本地文件与记录
        del_fn = deps.get("delete_pending_fn") or remote_manage.delete_pending_row
        del_row = {
            "account": nick,
            "nick": nick,
            "title": title,
            "remote_aid": aid,
            "remote_vid": str(anom.get("vid") or ""),
            "remote_source": int(anom.get("source") or 0),
            "remote_sub_source": int(anom.get("sub_source") or 0),
            "flag": str(anom.get("flag") or ("加工中" if kind == "processing" else "审核中")),
        }
        del_ok, del_msg = del_fn(st, del_row, deps=deps.get("remote_deps"))
        if not del_ok:
            return False, str(del_msg or "后台删除失败，未动本地文件")

        # 2) 从看板异常缓存中移除该条
        remove_pending_anomaly(day_iso, aid=aid, nick=nick, title=title)

        # 3) 找到本地记录并从归档挪回今日文件夹重发
        lrow = None
        if rec is not None:
            lidx = remote_manage._index_local_rows(rec, nick)
            lrow = remote_manage.match_local_row(lidx, aid, title, str(anom.get("time") or ""))
        if lrow is None:
            aplog.write("自动重发", f"[{nick}] 已删后台卡住视频《{title[:32]}》，但本地未找到归档记录", level="WARN", account=nick, day_iso=day_iso)
            return True, "已清理后台异常视频（本地未找到可挪回的原片）"

        pull_fn = deps.get("pull_back_fn") or redo.pull_back
        new_path, why = pull_fn(st, rec, lrow, md)
        if not new_path:
            # 挪不回原片时至少释放本地已发记录额度
            if rec is not None and lrow.get("id"):
                try:
                    rec.void_sent_by_id(lrow["id"], "(看板自动处理:已删后台卡住视频)")
                except Exception:
                    pass
            return False, f"已删后台，但挪回原片失败：{why}"

        # 4) 挪回成功后自动重发（接口号直接触发 autopilot 重发；教育号通知主机发布端）
        enabled_api = {a["nick"]: a for a in (apiacc.load() or []) if a.get("enabled", True)}
        is_api_acc = nick in enabled_api
        v_obj = apisrc.ApiVideo(
            path=new_path,
            title=os.path.splitext(os.path.basename(new_path))[0] or title,
            account=nick,
            date=md,
            folder=os.path.dirname(new_path),
        )
        if is_api_acc:
            repub_fn = deps.get("republish_fn")
            if repub_fn is not None:
                ok_p, msg_p = repub_fn(nick, [v_obj], day_iso)
                return bool(ok_p), str(msg_p or "已自动重发")
            with _LOCK:
                trig = _RUNTIME_HOOKS.get("trigger_publish")
            if trig is not None:
                ok_p, msg_p = trig(nick, [v_obj], day_iso)
                return bool(ok_p), str(msg_p or "已删后台挪回并启动自动重发")
            _spawn_direct_release(st, rec, nick, [v_obj], day_iso)
            return True, "已删后台挪回并启动自动重发"
        else:
            aplog.write("自动重发", f"[{nick}] 教育号已删后台并挪回原片《{title[:32]}》，已通知发布端重发", level="OK", account=nick, day_iso=day_iso)
            _emit_release_event("edu_ready", nick, {"count": 1, "day_iso": day_iso})
            return True, "已删后台并挪回今日文件夹，已通知发布端重发"

    return False, f"不支持的异常类型：{kind}"


def _spawn_fix_anomaly(st, rec, anom: dict[str, Any], day_iso: str, md: str, actor: str, *, deps: dict | None = None):
    anom_id = str(anom.get("id") or "")

    def _run():
        try:
            ok, msg = fix_anomaly_sync(st, rec, anom, day_iso, md, actor, deps=deps)
        except Exception as e:
            ok, msg = False, str(e)
        with _LOCK:
            if ok:
                _ANOMALY_JOB[anom_id] = {
                    "status": "done", "label": "已处理完成 ✓", "err": "", "ts": time.time(), "actor": actor,
                }
            else:
                _ANOMALY_JOB[anom_id] = {
                    "status": "failed", "label": "处理失败，可重试", "err": _sanitize_web_err(msg), "ts": time.time(), "actor": actor,
                }
        invalidate_cache()
        _notify_mutated()

    t = threading.Thread(target=_run, daemon=True, name=f"board_anom_fix_{anom_id[:8]}")
    t.start()
    return t


# ---------------- 标题处理：一键整理预览 / 批量改名 / 批量换话题 / 按号撤销 ----------------

def _title_needs_clean(title: str, pwords=None, *, is_edu: bool = False) -> tuple[bool, list[str]]:
    """判断一条标题是否需要整理，返回 (需要与否, 中文原因列表)。教育号额外要求：不能带 #话题、长度 ≤ 44 字。"""
    s0 = str(title or "")
    if is_edu:
        reasons = titleclean.edu_title_problems(s0, pwords)
        return bool(reasons), reasons
    reasons: list[str] = []
    c1 = titleclean.clean(s0)
    s1 = c1 if c1 is not None else s0
    if s1 != s0:
        reasons.append("清乱码/@/备注/引流")
    s2, rm_tags = titleclean.strip_platform_tags(s1, pwords)
    if rm_tags:
        reasons.append("删外站话题")
    if titleclean.body_platform_hits(s2, pwords):
        reasons.append("去正文平台词")
    tags = topic.split_topics(s2)["tags"]
    if len(tags) > 1:
        reasons.append(f"多话题留1个({len(tags)}→1)")
    elif topic.bad_format(s2):
        reasons.append("规范话题格式")
    return bool(reasons), reasons


def _board_ledger_path():
    return data_dir() / "看板改名记录.json"


def _board_ledger_load() -> dict[str, list[dict[str, Any]]]:
    try:
        d = json.loads(_board_ledger_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _board_ledger_save(data: dict[str, list[dict[str, Any]]]) -> None:
    p = _board_ledger_path()
    tmp = p.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _board_ledger_last(nick: str) -> dict[str, Any] | None:
    with _LOCK:
        arr = _board_ledger_load().get(str(nick or "")) or []
        return dict(arr[-1]) if arr else None


def _board_ledger_add(nick: str, label: str, groups: list[list[tuple[str, str]]]) -> None:
    if not nick or not groups:
        return
    with _LOCK:
        data = _board_ledger_load()
        arr = list(data.get(nick) or [])
        arr.append({
            "at": bj_now().strftime("%m-%d %H:%M"),
            "label": str(label or "整理标题"),
            "groups": [[[a, b] for a, b in g] for g in groups if g],
        })
        data[nick] = arr[-20:]
        _board_ledger_save(data)


def _migrate_path_caches(old_path: str, new_path: str) -> None:
    """视频改名后同步迁移分辨率/时长、声音、片尾缓存，避免刚查完的视频改完名又变未查。"""
    if not old_path or not new_path or old_path == new_path:
        return
    try:
        wh = dimcache.get(old_path)
        dur = dimcache.get_dur(old_path)
        if wh:
            dimcache.put(new_path, wh[0], wh[1], dur=float(dur or 0.0))
    except Exception:
        pass
    for store in (audiocheck.STORE, wmstore.OUTRO):
        try:
            val = store.get(old_path)
            if val is not None:
                store.put(new_path, val)
        except Exception:
            pass


def preview_clean_titles(
    st,
    rec,
    nick: str,
    md: str,
    day_iso: str,
    *,
    deps: dict | None = None,
) -> dict[str, Any]:
    """为指定账号生成「整理标题」改前→改后预览清单（只计算不落盘，支持确认后再改）。"""
    deps = deps or {}
    is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
    is_edu = not is_api
    vids = sc.get("videos") or []
    with _LOCK:
        _MEDIA_MAP.update(sc.get("media") or {})
    if not vids:
        return {"ok": True, "nick": nick, "is_edu": is_edu, "max_len": (titleclean.EDU_TITLE_MAX_LEN if is_edu else 0),
                "items": [], "total": 0, "skipped_no_key": 0, "msg": f"「{nick}」暂无待处理的视频"}

    pwords = st.get("api_platform_words") if st is not None else None
    model = str((st.get("topic_model") if st is not None else "") or "qwen-plus")
    ai_key = deps.get("ai_key") or aiconf.text(st, model)
    has_key = bool(getattr(ai_key, "key", ""))
    rewrite_fn = deps.get("rewrite_platform_fn") or titleclean.ai_rewrite_platform_body
    ask_topic_fn = deps.get("ask_topic_fn") or (lambda b, t: topic.ask_ai(b, t, ai_key, model))

    def _compute_one(v: apisrc.ApiVideo) -> dict[str, Any] | None:
        old = v.title
        vid_id = _vid_id(v.path)
        ads = titleclean.ad_words(old)
        if is_edu:
            final, reasons = titleclean.clean_edu_title(
                old,
                ai=ai_key,
                words=pwords,
                rewrite_fn=deps.get("rewrite_platform_fn"),
                shorten_fn=deps.get("shorten_fn"),
            )
            if not final or final == old:
                if ads:
                    return {"id": vid_id, "old": old, "new": old, "changed": False, "reason": "含疑似广告词（请核对视频）", "ad_words": ads[:3], "skipped_key": False}
                return None
            return {
                "id": vid_id,
                "old": old,
                "new": final,
                "changed": True,
                "reason": " · ".join(dict.fromkeys(reasons)) or "规范教育标题",
                "ad_words": ads[:3],
                "skipped_key": False,
            }

        s0 = titleclean.clean(old) or old
        s0, rm_tags = titleclean.strip_platform_tags(s0, pwords)
        reasons: list[str] = []
        if s0 != old:
            if rm_tags:
                reasons.append("删外站话题")
            if (titleclean.clean(old) or old) != old:
                reasons.append("清乱码/@/备注/引流")

        skipped_key = False
        body_hits = titleclean.body_platform_hits(s0, pwords)
        if body_hits:
            if "rewrite_platform_fn" in deps:
                try:
                    rew, _h = rewrite_fn(s0, ai_key, words=pwords)
                    if rew and rew != s0:
                        s0 = rew
                        reasons.append("去正文平台词")
                except Exception:
                    pass
            else:
                res_p, _ph, kept_np = titleclean.resolve_platform_title(s0, ai_key, words=pwords)
                if not kept_np and res_p and res_p != s0:
                    s0 = res_p
                    reasons.append("去正文平台词")

        tags = topic.split_topics(s0)["tags"]
        new_t: str | None = None
        if len(tags) > 1:
            if has_key or ("ask_topic_fn" in deps):
                try:
                    new_t = topic.new_name(s0, ask_topic_fn, platform_words=pwords)
                    if new_t:
                        reasons.append(f"多话题留1个")
                except Exception:
                    new_t = None
            else:
                skipped_key = True
        else:
            td = topic.tidy(s0)
            if td:
                new_t = td
                reasons.append("规范话题格式")

        final = topic.sanitize(new_t or s0)
        if not final or final == old:
            if ads:
                return {"id": vid_id, "old": old, "new": old, "changed": False, "reason": "含疑似广告词（请核对视频）", "ad_words": ads[:3], "skipped_key": skipped_key}
            if skipped_key:
                return {"id": vid_id, "old": old, "new": old, "changed": False, "reason": "", "ad_words": [], "skipped_key": True}
            return None
        return {
            "id": vid_id,
            "old": old,
            "new": final,
            "changed": True,
            "reason": " · ".join(dict.fromkeys(reasons)) or "规范标题",
            "ad_words": ads[:3],
            "skipped_key": False,
        }

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(vids)))) as ex:
        raw_res = list(ex.map(_compute_one, vids))

    items = [r for r in raw_res if r and (r.get("changed") or r.get("ad_words"))]
    skipped_no_key = sum(1 for r in raw_res if r and r.get("skipped_key") and not r.get("changed"))
    changed_n = sum(1 for r in items if r.get("changed"))
    return {
        "ok": True,
        "nick": nick,
        "is_edu": is_edu,
        "max_len": (titleclean.EDU_TITLE_MAX_LEN if is_edu else 0),
        "total": len(vids),
        "changed_count": changed_n,
        "skipped_no_key": skipped_no_key,
        "items": items,
        "msg": (f"找出 {changed_n} 条可整理的标题" if changed_n else "全部标题都很规范，无需整理"),
    }


def apply_title_renames(
    st,
    rec,
    nick: str,
    items_in: list[dict[str, Any]],
    label: str,
    actor: str,
    day_iso: str,
) -> dict[str, Any]:
    """按确认清单批量执行改名（同步改视频、同名封面图、教育封面夹与竖屏配对件），并记入按号撤销台账。"""
    if not isinstance(items_in, list) or not items_in:
        return {"ok": False, "err": "没有要改名的视频"}
    groups: list[list[tuple[str, str]]] = []
    ok_n = 0
    fail_n = 0
    for it in items_in:
        if not isinstance(it, dict):
            continue
        vid_id = str(it.get("id") or "").strip()
        new_title = topic.sanitize(str(it.get("new_title") or it.get("new") or "").strip())
        if not vid_id or not new_title or len(new_title) < 2:
            continue
        ent = get_media_entry(vid_id)
        if not ent or ent.get("account") != nick:
            fail_n += 1
            continue
        path = str(ent.get("path") or "")
        old_title = str(ent.get("title") or "")
        if not path or not os.path.isfile(path) or new_title == old_title:
            continue
        try:
            moves = topic.rename_with_sidecars(path, new_title)
            if moves:
                _migrate_path_caches(moves[0][0], moves[0][1])
                groups.append(moves)
                ok_n += 1
        except OSError:
            fail_n += 1
    if groups:
        dimcache.save()
        _board_ledger_add(nick, f"{label} ({ok_n}条)", groups)
        aplog.write("看板标题处理", f"「{actor}」{label}：「{nick}」改名 {ok_n} 条" + (f"（失败 {fail_n} 条）" if fail_n else ""), level="OK", account=nick, day_iso=day_iso)
        invalidate_cache()
        _notify_mutated()
    if not ok_n:
        return {"ok": False, "err": "没有成功改名（标题未变或文件被占用）"}
    return {"ok": True, "renamed": ok_n, "failed": fail_n, "msg": f"已改好 {ok_n} 条标题（同名封面已同步改名，可随时撤销）"}


def batch_set_topic(
    st,
    rec,
    nick: str,
    tag: str,
    md: str,
    day_iso: str,
    actor: str,
) -> dict[str, Any]:
    """把指定账号当前待处理视频的结尾话题统一换成 #tag（连同名封面与封面夹一起改，支持撤销）。教育号不能带话题。"""
    is_api, sc = _scan_any_account(st, rec, nick, md, day_iso, vertical.ffmpeg_path(), allow_probe=False)
    if not is_api:
        return {"ok": False, "err": "教育号标题规范要求不能带 #话题，请直接使用「整理标题」自动去话题并控字数"}
    clean_t = topic.clean_tag(tag)
    if not clean_t:
        return {"ok": False, "err": "请输入有效的话题词（不要只输 # 或空格）"}
    vids = sc.get("videos") or []
    if not vids:
        return {"ok": False, "err": f"「{nick}」当前没有可换话题的视频"}
    groups: list[list[tuple[str, str]]] = []
    ok_n = 0
    for v in vids:
        if not os.path.isfile(v.path):
            continue
        nt = topic.with_topic(v.title, clean_t)
        if not nt or nt == v.title:
            continue
        try:
            moves = topic.rename_with_sidecars(v.path, nt)
            if moves:
                _migrate_path_caches(moves[0][0], moves[0][1])
                groups.append(moves)
                ok_n += 1
        except OSError:
            pass
    if not ok_n:
        return {"ok": True, "renamed": 0, "msg": f"「{nick}」的视频已经都是 #{clean_t} 了，无需修改"}
    dimcache.save()
    _board_ledger_add(nick, f"统一换成 #{clean_t} ({ok_n}条)", groups)
    aplog.write("看板标题处理", f"「{actor}」批量换话题：「{nick}」{ok_n} 条统一换成 #{clean_t}", level="OK", account=nick, day_iso=day_iso)
    invalidate_cache()
    _notify_mutated()
    return {"ok": True, "renamed": ok_n, "msg": f"已将 {ok_n} 条视频统一换成 #{clean_t}（可随时撤销）"}


def undo_title_rename(st, rec, nick: str, day_iso: str, actor: str) -> dict[str, Any]:
    """撤销该账号最近一次看板改名（已发布的视频自动跳过，防止重发重复）。"""
    with _LOCK:
        data = _board_ledger_load()
        arr = list(data.get(nick) or [])
        if not arr:
            return {"ok": False, "err": f"「{nick}」没有可撤销的改名记录"}
        batch = arr.pop()
        ok_f = bad_f = skip_v = 0
        left_groups = []
        for g in reversed(batch.get("groups") or []):
            if not g:
                continue
            vold, vnew = g[0][0], g[0][1]
            if rec is not None and rec.blocked(vnew):
                skip_v += 1
                continue
            try:
                if not os.path.exists(vnew) or os.path.exists(vold):
                    raise OSError("文件不在了或原名被占")
                os.rename(vnew, vold)
                _migrate_path_caches(vnew, vold)
                ok_f += 1
            except OSError:
                bad_f += 1
                left_groups.append(g)
                continue
            for old_s, new_s in g[1:]:
                try:
                    if os.path.exists(new_s) and not os.path.exists(old_s):
                        os.rename(new_s, old_s)
                        ok_f += 1
                    else:
                        bad_f += 1
                except OSError:
                    bad_f += 1
        if left_groups:
            arr.append({"at": batch.get("at", ""), "label": batch.get("label", ""), "groups": list(reversed(left_groups))})
        if arr:
            data[nick] = arr
        else:
            data.pop(nick, None)
        _board_ledger_save(data)
    dimcache.save()
    aplog.write("看板标题处理", f"「{actor}」撤销改名「{batch.get('label','')}」：改回 {ok_f} 个文件" + (f"，跳过已发 {skip_v} 条" if skip_v else ""), level="OK", account=nick, day_iso=day_iso)
    invalidate_cache()
    _notify_mutated()
    extra = f"（已发布的 {skip_v} 条保持不变）" if skip_v else ""
    return {"ok": True, "restored": ok_f, "failed": bad_f, "skipped": skip_v, "msg": f"已撤销「{batch.get('label','上次改名')}」，恢复 {ok_f} 个文件/封面{extra}"}


# ---------------- 重名视频左右对比与归档原片定位 ----------------

def _fmt_size(n: int) -> str:
    if n <= 0:
        return ""
    if n >= 1024 * 1024 * 1024:
        return f"{n / (1024 ** 3):.2f} GB"
    if n >= 1024 * 1024:
        return f"{n / (1024 ** 2):.1f} MB"
    return f"{max(1, n // 1024)} KB"


def _quick_file_fp(path: str) -> str:
    """毫秒级抽头尾 256KB + 文件大小算指纹，精确判断两条视频是不是完全同一个文件。"""
    try:
        sz = os.path.getsize(path)
        if sz <= 0:
            return ""
        h = hashlib.sha256()
        h.update(str(sz).encode("ascii"))
        with open(path, "rb") as f:
            h.update(f.read(256 * 1024))
            if sz > 256 * 1024:
                f.seek(max(0, sz - 256 * 1024))
                h.update(f.read(256 * 1024))
        return h.hexdigest()[:24]
    except OSError:
        return ""


def _read_video_meta(path: str, fallback_dur: float = 0.0) -> tuple[bool, int, float]:
    exists = bool(path and os.path.isfile(path))
    if not exists:
        return False, 0, float(fallback_dur or 0.0)
    try:
        sz = int(os.path.getsize(path))
    except OSError:
        sz = 0
    dur = dimcache.get_dur(path)
    if dur is None or float(dur or 0.0) <= 0.0:
        fd = _fast_mp4_dur(path)
        if fd is not None and fd > 0:
            dur = fd
    return True, sz, round(float(dur or fallback_dur or 0.0), 1)


def get_dup_compare(st, rec, vid_id: str) -> dict[str, Any]:
    """定位重名视频对应的「之前发过的那条」或「同批另一条」，返回左右对比所需的播放 ID、时长、大小、路径与判定提示。"""
    ent = get_media_entry(vid_id)
    if not ent:
        return {"ok": False, "err": "找不到这条视频，请刷新看板重试"}
    nick = str(ent.get("account") or "")
    cur_path = str(ent.get("path") or "")
    cur_title = str(ent.get("title") or "")
    cur_ok, cur_sz, cur_dur = _read_video_meta(cur_path, float(ent.get("dur") or 0.0))

    dup_kind = ""
    old_path = ""
    old_title = ""
    old_time = ""
    old_date = ""

    # 1) 先查历史已发记录里同账号同规范标题的最近一条
    nk_t = folders.norm_name(cur_title)
    best_row = None
    if rec is not None and nk_t:
        try:
            cands = [
                r for r in (rec.rows(account=nick) or [])
                if r.get("status") == "已发" and folders.norm_name(str(r.get("title") or "")) == nk_t
            ]
            if cands:
                cands.sort(key=lambda r: (str(r.get("published_at") or ""), int(r.get("id") or 0)), reverse=True)
                best_row = cands[0]
        except Exception:
            best_row = None

    if best_row is not None:
        dup_kind = "sent"
        old_title = str(best_row.get("title") or cur_title)
        old_time = str(best_row.get("published_at") or "")[:16]
        old_date = str(best_row.get("date") or "")
        try:
            loc = redo.locate(st, best_row)
        except Exception:
            loc = ""
        if loc and os.path.isfile(loc):
            old_path = loc
        else:
            raw_p = str(best_row.get("path") or "")
            if raw_p and os.path.isfile(raw_p) and os.path.normcase(raw_p) != os.path.normcase(cur_path):
                old_path = raw_p
            else:
                old_path = str(loc or best_row.get("moved_pkey") or raw_p or "")
    else:
        # 2) 同批重名：今天文件夹里的另一条同名视频
        peer_p = str(ent.get("dup_peer_path") or "")
        if peer_p and os.path.normcase(peer_p) != os.path.normcase(cur_path):
            dup_kind = "batch"
            old_path = peer_p
            old_title = os.path.splitext(os.path.basename(peer_p))[0]
            old_time = "今天同批另一条"

    old_ok, old_sz, old_dur = _read_video_meta(old_path)
    old_id = ""
    if old_ok:
        old_id = _vid_id(old_path)
        with _LOCK:
            _MEDIA_MAP[old_id] = {
                "path": old_path, "account": nick, "title": old_title, "dur": old_dur,
                "shot": "", "kind": "dup_ref", "day_iso": str(ent.get("day_iso") or ""),
            }

    # 计算两者的快速内容判定提示
    verdict = "check"
    tone = "warn"
    hint = "请左右播放或看截帧对比画面，确认到底是不是同一条视频"
    if not dup_kind:
        verdict = "not_found"
        tone = ""
        hint = "暂未找到对应的重复历史记录，建议刷新看板后再看"
    elif not old_ok:
        verdict = "missing_old"
        tone = ""
        hint = f"已找到之前发过的记录（{old_time or old_date}），但归档原片已不在盘里，无法直接播放对比"
    else:
        fp_cur = _quick_file_fp(cur_path) if cur_ok else ""
        fp_old = _quick_file_fp(old_path) if old_ok else ""
        if fp_cur and fp_old and fp_cur == fp_old:
            verdict = "same"
            tone = "bad"
            hint = "文件内容完全一模一样，确认就是同一条重复视频，建议直接点「移走不发」"
        elif cur_dur > 0 and old_dur > 0 and abs(cur_dur - old_dur) >= 2.0:
            diff_s = abs(cur_dur - old_dur)
            verdict = "likely_diff"
            tone = "ok"
            hint = f"两条视频时长相差 {diff_s:.1f} 秒，大概率只是撞了标题、内容不同，看一眼确认后可点「改个标题发」"
        elif cur_dur > 0 and old_dur > 0 and abs(cur_dur - old_dur) <= 1.0:
            verdict = "likely_same"
            tone = "warn"
            hint = "两条视频时长几乎一致，很可能是同一条（或重新转过竖屏），请点「同步播放对比」确认画面"

    return {
        "ok": True,
        "account": nick,
        "dup_kind": dup_kind,
        "verdict": verdict,
        "tone": tone,
        "hint": hint,
        "current": {
            "id": vid_id,
            "title": cur_title,
            "path": cur_path,
            "folder": os.path.dirname(cur_path) if cur_path else "",
            "exists": cur_ok,
            "dur": cur_dur,
            "size": _fmt_size(cur_sz),
        },
        "matched": {
            "id": old_id,
            "title": old_title,
            "path": old_path,
            "folder": os.path.dirname(old_path) if old_path else "",
            "exists": old_ok,
            "dur": old_dur,
            "size": _fmt_size(old_sz),
            "time": old_time,
            "date": old_date,
        },
    }


# ---------------- 截帧与 MP4 预览流 ----------------

def get_shot_bytes(vid_id: str) -> bytes | None:
    """返回该视频的截帧 JPEG 字节（优先复用已有片尾截帧，没有则用 ffmpeg 现场抽一张并缓存）。"""
    ent = get_media_entry(vid_id)
    if not ent:
        return None
    sp = str(ent.get("shot") or "")
    if sp and os.path.isfile(sp):
        try:
            return open(sp, "rb").read()
        except OSError:
            pass
    vp = str(ent.get("path") or "")
    if not vp or not os.path.isfile(vp):
        return None
    cache_dir = data_dir() / "看板截帧"
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_jpg = cache_dir / f"{vid_id}.jpg"
    if out_jpg.is_file() and out_jpg.stat().st_size > 500:
        try:
            return out_jpg.read_bytes()
        except OSError:
            pass
    ff = vertical.ffmpeg_path()
    if not ff:
        return None
    dur = float(ent.get("dur") or 0.0)
    seek = max(0.0, dur - 2.5) if ent.get("kind") == "outro" and dur > 3.0 else min(2.0, dur * 0.25 if dur > 0 else 0.5)
    try:
        subprocess.run(
            [ff, "-y", "-ss", f"{seek:.2f}", "-i", vp, "-frames:v", "1", "-q:v", "3", "-vf", "scale='min(960,iw)':-2", str(out_jpg)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NOWIN, timeout=12,
        )
        if out_jpg.is_file() and out_jpg.stat().st_size > 200:
            return out_jpg.read_bytes()
    except Exception:
        pass
    return None


def serve_video_range(handler, vid_id: str):
    """支持 HTTP Range (206 Partial Content) 流式播放视频，浏览器可直接拖进度条看片尾。"""
    ent = get_media_entry(vid_id)
    vp = str(ent.get("path") or "") if ent else ""
    if not vp or not os.path.isfile(vp):
        handler.send_response(404)
        handler.end_headers()
        return
    size = os.path.getsize(vp)
    rng = str(handler.headers.get("Range") or "").strip()
    start, end = 0, size - 1
    status = 200
    if rng.startswith("bytes="):
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m:
            s_s, e_s = m.group(1), m.group(2)
            if s_s:
                start = int(s_s)
                end = int(e_s) if e_s else size - 1
            elif e_s:
                start = max(0, size - int(e_s))
                end = size - 1
            start = max(0, min(start, size - 1))
            end = max(start, min(end, size - 1))
            status = 206
    length = end - start + 1
    handler.send_response(status)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if status == 206:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        with open(vp, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                left -= len(chunk)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


# ---------------- 驾驶舱风单页网页（零外部依赖，局域网离线秒开） ----------------

BOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>今日发布进度看板</title>
<style>
:root{
  --bg:#ede9df;--head:#fbf8ed;--panel:#fffef7;--card:#ffffff;--card2:#f7f4ea;--line:rgba(78,58,40,.16);
  --tx:#24231f;--mu:#6d6659;--dim:#8b8375;--acc:#c64e33;--acc-bg:rgba(198,78,51,.12);--acc-btn:#c64e33;
  --ok:#247852;--ok-bg:rgba(36,120,82,.12);--warn:#b55b14;--warn-bg:rgba(217,119,6,.14);
  --bad:#c83226;--bad-bg:rgba(200,50,38,.12);--track:#e5e0d4;--shadow:0 8px 24px rgba(58,38,16,.10);
}
body[data-view="a"]{
  --bg:#f6f5f0;--head:#faf9f5;--panel:#ffffff;--card:#ffffff;--card2:#f3f1ea;--line:rgba(23,23,14,.12);
  --tx:#20201e;--mu:#6b6a63;--dim:#8f8d84;--acc:#d7462b;--acc-bg:rgba(215,70,43,.11);--acc-btn:#d7462b;
  --ok:#247852;--ok-bg:rgba(36,120,82,.12);--warn:#b54520;--warn-bg:rgba(181,69,32,.13);
  --bad:#c83226;--bad-bg:rgba(200,50,38,.12);--track:#e4e1d8;--shadow:0 8px 26px rgba(33,21,7,.08);
}
body[data-view="c"]{
  --bg:#0a121d;--head:#0e1825;--panel:#101f2f;--card:#101f2f;--card2:#0d1826;--line:rgba(175,222,255,.15);
  --tx:#e5f1fc;--mu:#93abbe;--dim:#6f8aa0;--acc:#54ebc7;--acc-bg:rgba(84,235,199,.14);--acc-btn:#54ebc7;
  --ok:#54ebc7;--ok-bg:rgba(84,235,199,.14);--warn:#ffc264;--warn-bg:rgba(255,194,100,.16);
  --bad:#ff7b72;--bad-bg:rgba(255,123,114,.16);--track:#1b2e42;--shadow:0 12px 32px rgba(0,0,0,.38);
}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--tx);font:13.5px/1.5 "Microsoft YaHei UI","PingFang SC",-apple-system,sans-serif;min-height:100vh;font-variant-numeric:tabular-nums;transition:background .25s ease,color .2s ease}
button,input{font:inherit;color:inherit}
button{cursor:pointer;border:none;outline:none;background:none;transition:all .18s cubic-bezier(.2,.7,.2,1)}
button:disabled{opacity:.45;cursor:not-allowed}
button:not(:disabled):active{transform:scale(.97)}

/* 顶部通栏 */
.head{position:sticky;top:0;z-index:30;min-height:60px;background:color-mix(in srgb,var(--head) 90%,transparent);backdrop-filter:blur(18px) saturate(150%);-webkit-backdrop-filter:blur(18px) saturate(150%);border-bottom:1px solid var(--line);padding:8px 24px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px;font-size:16px;font-weight:800;letter-spacing:-.2px}
.b-ic{width:32px;height:32px;border-radius:10px;background:var(--acc);color:#fff;display:flex;align-items:center;justify-content:center;font-size:15px;font-weight:900;flex-shrink:0}
body[data-view="c"] .b-ic{color:#072a27}
.vtabs{position:relative;display:inline-flex;align-items:center;background:rgba(128,128,128,.10);border:1px solid var(--line);padding:4px;border-radius:12px;gap:3px;margin:0 auto}
.vtab{position:relative;z-index:1;padding:6px 15px;border-radius:9px;font-size:13px;font-weight:700;color:var(--mu);display:inline-flex;align-items:center;gap:6px}
.vtab small{font:700 11px Consolas,monospace;opacity:.75}
.vtab:hover:not(.on){color:var(--tx)}
.vtab.on{background:var(--acc);color:#fff;box-shadow:0 3px 10px rgba(0,0,0,.18)}
body[data-view="c"] .vtab.on{color:#072a27}
.sync-dot{font-size:12px;font-weight:700;color:var(--ok);display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.spacer{flex:1}

/* 按钮体系 */
.btn{padding:7px 13px;border-radius:9px;background:var(--panel);color:var(--tx);border:1px solid var(--line);font-size:12px;font-weight:700;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.btn:hover:not(:disabled){border-color:var(--acc);color:var(--acc)}
.btn-primary{padding:7px 15px;border-radius:9px;background:var(--acc-btn);color:#fff;font-weight:800;font-size:12px;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
body[data-view="c"] .btn-primary{color:#072a27}
.btn-primary:hover:not(:disabled){filter:brightness(1.08)}
.btn-dark{padding:7px 14px;border-radius:9px;background:#24231f;color:#fff;font-weight:800;font-size:12px;display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
body[data-view="c"] .btn-dark{background:#182c42;border:1px solid var(--line)}
.btn-ok{padding:6px 12px;border-radius:9px;background:var(--ok);color:#fff;font-size:12px;font-weight:800;display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
body[data-view="c"] .btn-ok{color:#072a27}
.btn-ok:hover:not(:disabled){filter:brightness(1.08)}
.btn-warn{padding:6px 12px;border-radius:9px;background:var(--warn-bg);color:var(--warn);border:1px solid color-mix(in srgb,var(--warn) 38%,transparent);font-size:12px;font-weight:700;display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.btn-danger{padding:7px 15px;border-radius:9px;background:var(--bad);color:#fff;font-weight:800;font-size:12px;white-space:nowrap}
.btn-sm{padding:4px 9px;border-radius:7px;background:var(--card2);color:var(--tx);border:1px solid var(--line);font-size:11.5px;font-weight:700;display:inline-flex;align-items:center;gap:4px;white-space:nowrap}
.btn-sm:hover:not(:disabled){border-color:var(--acc);color:var(--acc)}
.btn-link{color:var(--acc);padding:3px 6px;font-size:12px;font-weight:700}
.btn-link:hover{text-decoration:underline}

.pill{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:800;background:var(--card2);color:var(--mu);white-space:nowrap}
.pill.acc{background:var(--acc-bg);color:var(--acc)}.pill.ok{background:var(--ok-bg);color:var(--ok)}
.pill.warn{background:var(--warn-bg);color:var(--warn)}.pill.bad{background:var(--bad-bg);color:var(--bad)}
.search{padding:6px 12px;border-radius:9px;border:1px solid var(--line);background:var(--panel);color:var(--tx);font-size:12.5px;min-width:190px}
.search:focus{border-color:var(--acc);outline:none}

/* 主画布 */
.stage{max-width:1440px;margin:0 auto;padding:16px 24px 96px}
.subhead{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px}
.h1{font-size:24px;font-weight:900;letter-spacing:-.5px;margin:0}
.kpi-strip{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap;background:var(--panel);border:1px solid var(--line);border-radius:999px;padding:5px 14px;font-size:12px;font-weight:700;box-shadow:0 2px 8px rgba(0,0,0,.04)}
.kpi-strip .sep{opacity:.25}
.kpi-strip .ok{color:var(--ok)}
.anom-trigger{margin-left:auto;display:inline-flex;align-items:center;gap:7px;background:var(--warn-bg);border:1.5px solid color-mix(in srgb,var(--warn) 42%,transparent);color:var(--warn);padding:6px 14px;border-radius:999px;font-size:12px;font-weight:800}
.anom-trigger.clear{background:var(--ok-bg);border-color:color-mix(in srgb,var(--ok) 35%,transparent);color:var(--ok)}

/* ================= 视图 B：软木板看板 ================= */
.cork{border-radius:20px;padding:18px;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px;min-height:66vh;
  background:
    radial-gradient(rgba(120,82,42,.18) 1px, transparent 0) 0 0/7px 7px,
    radial-gradient(rgba(166,118,68,.20) 1px, transparent 0) 3px 4px/9px 9px,
    linear-gradient(180deg,#d7bd99,#cab08a);
  border:4px solid #b59368;
  box-shadow:inset 0 4px 18px rgba(74,48,22,.22),0 10px 30px rgba(74,48,22,.12)}
@media(max-width:1120px){.cork{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:640px){.cork{grid-template-columns:1fr}}
.cork-col{display:flex;flex-direction:column;gap:12px;min-width:0}
.col-hdr{background:#fbf5e4;border:1px solid rgba(78,58,40,.18);border-radius:8px;padding:9px 12px;display:flex;align-items:center;gap:8px;font-weight:800;font-size:13px;color:#29251e;box-shadow:0 2px 6px rgba(60,40,18,.12)}
.col-dot{width:9px;height:9px;border-radius:50%;flex-shrink:0}
.col-cnt{margin-left:auto;font:800 12px Consolas,monospace;color:#6e6354}
.note{background:#fffdf7;color:#24231f;border-radius:9px;padding:16px 13px 12px;position:relative;box-shadow:0 6px 16px rgba(58,38,16,.20),0 1px 2px rgba(0,0,0,.08);display:flex;flex-direction:column;gap:8px;transition:transform .18s ease,box-shadow .18s ease}
.note:hover{transform:translateY(-2px);box-shadow:0 10px 22px rgba(58,38,16,.26)}
.note.draggable{cursor:grab}
.note.draggable:active{cursor:grabbing;opacity:.85;transform:scale(1.02) rotate(-1deg)}
.note.compact{padding:12px 13px;opacity:.92}
.note.sub-hi{border:2px solid #247852}
.pin{position:absolute;top:-6px;left:50%;transform:translateX(-50%);width:14px;height:14px;border-radius:50%;box-shadow:0 3px 5px rgba(0,0,0,.35),inset -2px -2px 3px rgba(0,0,0,.25),inset 2px 2px 3px rgba(255,255,255,.65);pointer-events:none}
.pin.red{background:#d94832}.pin.grn{background:#2c8a5b}.pin.blu{background:#2d6cdf}.pin.gry{background:#7d8590}
.n-top{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.n-acc{font-size:14px;font-weight:900;color:#1f1e1a}
.n-title{font-size:12.5px;font-weight:700;word-break:break-all;line-height:1.4;color:#24231f}
.n-desc{font-size:11.5px;color:#5c564c;line-height:1.45}
.n-err{font-size:11px;color:#c83226;font-weight:700}
.n-prog{height:5px;border-radius:99px;background:#e6e0d2;overflow:hidden}
.n-prog i{display:block;height:100%;border-radius:99px;background:#2d6cdf;transition:width .35s}
.n-prog i.ok{background:#247852}.n-prog i.warn{background:#d97706}
.n-foot{display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding-top:7px;border-top:1px dashed rgba(78,58,40,.18)}
.dropzone{border:2px dashed rgba(78,58,40,.38);border-radius:12px;background:rgba(255,253,247,.34);padding:24px 14px;text-align:center;color:#4f3d29;display:flex;flex-direction:column;align-items:center;gap:6px;font-weight:800;transition:all .18s ease}
.dropzone.over{border-color:#247852;background:rgba(36,120,82,.16);color:#14532d;transform:scale(1.02)}
.cork-empty{text-align:center;font-size:12px;font-weight:700;color:rgba(79,61,41,.72);padding:16px 8px}

/* ================= 视图 A：35mm 胶片审片 ================= */
.fbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.fpill{padding:5px 12px;border-radius:999px;font-size:12px;font-weight:700;color:var(--mu);background:transparent}
.fpill:hover:not(.on){color:var(--tx);background:rgba(0,0,0,.04)}
.fpill.on{background:#20201e;color:#fff}
.anom-drawer{background:#fff8f5;border:1.5px solid rgba(215,70,43,.32);border-radius:14px;padding:14px 16px;margin-bottom:16px;display:flex;flex-direction:column;gap:9px;box-shadow:var(--shadow)}
.anom-row{background:#fff;border:1px solid rgba(23,23,14,.10);border-radius:10px;padding:10px 12px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.roll-list{display:flex;flex-direction:column;gap:18px}
.roll{display:grid;grid-template-columns:210px minmax(0,1fr);gap:16px;align-items:stretch}
@media(max-width:860px){.roll{grid-template-columns:1fr}}
.r-meta{display:flex;flex-direction:column;justify-content:center;gap:6px;padding:10px 12px;border-radius:14px;background:var(--panel);border:1.5px solid var(--line);cursor:pointer;transition:border-color .18s,box-shadow .18s}
.r-meta:hover{border-color:var(--acc)}
.r-meta.sel{border-color:var(--acc);box-shadow:0 0 0 2px var(--acc-bg),var(--shadow)}
.r-code{font:800 11px/1 Consolas,monospace;color:var(--acc);letter-spacing:.9px}
.r-name{font-size:17px;font-weight:900;letter-spacing:-.2px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.r-sub{font-size:11.5px;color:var(--mu);line-height:1.45}
.r-prog{height:5px;background:var(--track);border-radius:99px;overflow:hidden}
.r-prog i{display:block;height:100%;background:var(--acc);border-radius:99px}
.r-prog i.ok{background:var(--ok)}
.r-acts{display:flex;flex-wrap:wrap;gap:6px;margin-top:4px}
.film{background:#181816;border-radius:14px;padding:18px 14px;position:relative;box-shadow:0 10px 26px rgba(24,20,12,.15);display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:11px;align-content:start}
@media(max-width:1120px){.film{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:600px){.film{grid-template-columns:1fr}}
.film::before,.film::after{content:'';position:absolute;left:12px;right:12px;height:7px;background:repeating-linear-gradient(90deg,#f6f5f0 0 11px,transparent 11px 22px);opacity:.9;border-radius:2px;pointer-events:none}
.film::before{top:6px}.film::after{bottom:6px}
.frame{background:#232320;border-radius:8px;overflow:hidden;border:1.5px solid rgba(255,255,255,.11);display:flex;flex-direction:column;min-width:0}
.frame.err{border-color:#ff6b4a;box-shadow:0 0 0 1px rgba(255,107,74,.45)}
.frame.ok-hi{border-color:rgba(110,231,183,.38)}
.thumb{height:118px;position:relative;background:linear-gradient(135deg,#273449,#1d2636);display:flex;align-items:center;justify-content:center;cursor:pointer;overflow:hidden}
.thumb img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .25s ease}
.thumb:hover img{transform:scale(1.04)}
.thumb-fb{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;color:rgba(255,255,255,.85);font-size:11px;font-weight:700;padding:10px;text-align:center}
.th-dur{position:absolute;right:6px;bottom:6px;padding:2px 6px;border-radius:5px;background:rgba(0,0,0,.76);font:700 11px Consolas,monospace;color:#fff}
.th-dur.warn{background:#b54520}
.th-tag{position:absolute;left:6px;top:6px;padding:2px 7px;border-radius:5px;font-size:10.5px;font-weight:800;background:rgba(0,0,0,.72);color:#fff}
.th-tag.err{background:#d7462b}.th-tag.ok{background:#247852}.th-tag.warn{background:#c26d13}
.th-play{position:absolute;width:32px;height:32px;border-radius:50%;background:rgba(0,0,0,.48);border:1.5px solid rgba(255,255,255,.7);color:#fff;display:flex;align-items:center;justify-content:center;font-size:12px;pointer-events:none}
.f-info{padding:8px 9px 6px;color:#eceae2;display:flex;flex-direction:column;gap:5px}
.f-t{font-size:12px;font-weight:700;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.f-desc{font-size:11px;color:#b4b1a6;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.f-acts{display:flex;align-items:center;gap:5px;flex-wrap:wrap}
.f-btn{padding:3px 7px;border-radius:5px;background:rgba(255,255,255,.10);color:#f3f1ea;font-size:11px;font-weight:700}
.f-btn:hover{background:rgba(255,255,255,.22)}
.f-btn.cta{background:#d7462b;color:#fff}
.f-btn.ok{background:#247852;color:#fff}
.f-btn.warn{background:#b55b14;color:#fff}
.f-more{min-height:168px;background:repeating-linear-gradient(-45deg,#20201d,#20201d 10px,#252521 10px,#252521 20px);border:1.5px dashed rgba(255,255,255,.22);border-radius:8px;display:flex;flex-direction:column;align-items:center;justify-content:center;color:#d0cdc2;gap:5px;font-weight:800;cursor:pointer;padding:14px;text-align:center}
.f-more:hover{border-color:#d7462b;color:#fff}
.film-msg{grid-column:1/-1;min-height:110px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;color:#d0cdc2;padding:14px;text-align:center}
.chk-steps{display:flex;flex-wrap:wrap;gap:6px;justify-content:center}
.chk-pill{font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;background:rgba(255,255,255,.08);color:#d0cdc2}
.chk-pill.doing{background:rgba(59,130,246,.28);color:#93c5fd}.chk-pill.ok{background:rgba(36,120,82,.35);color:#6ee7b7}.chk-pill.warn{background:rgba(215,70,43,.35);color:#fca5a5}
.done-bar{margin-top:16px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:11px 16px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px}

/* ================= 视图 C：算力蜂巢 ================= */
.hive-grid{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:18px;align-items:stretch}
@media(max-width:1040px){.hive-grid{grid-template-columns:1fr}}
.hive-box{background:radial-gradient(rgba(130,189,249,.12) 1px, transparent 0) 0 0/22px 22px, #0d1826;border:1px solid var(--line);border-radius:18px;padding:18px 20px;display:flex;flex-direction:column;gap:14px;min-height:580px}
.hive-stage{flex:1;position:relative;min-height:420px;display:flex;align-items:center;justify-content:center}
.hex{position:absolute;width:146px;height:128px;clip-path:polygon(25% 0%,75% 0%,100% 50%,75% 100%,25% 100%,0% 50%);display:flex;align-items:center;justify-content:center;cursor:pointer;transition:transform .2s ease,filter .2s ease}
.hex:hover{transform:scale(1.06)!important;z-index:6}
.hex-in{position:absolute;inset:2px;clip-path:polygon(25% 0%,75% 0%,100% 50%,75% 100%,25% 100%,0% 50%);background:#112031;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;padding:10px;text-align:center}
.hex.hub{background:rgba(130,189,249,.6);cursor:default}.hex.hub .hex-in{background:#162a42}
.hex.busy{background:rgba(84,235,199,.9);filter:drop-shadow(0 0 12px rgba(84,235,199,.3))}.hex.busy .hex-in{background:#0f2b30}
.hex.sel{background:#54ebc7;z-index:5;filter:drop-shadow(0 0 20px rgba(84,235,199,.5))}
.hex.idle{background:rgba(130,189,249,.35)}
.hex.paused{background:rgba(255,194,100,.65)}
.hex.off{background:rgba(148,163,184,.25);opacity:.55}
.hex b{font-size:14px;color:#e5f1fc;max-width:104px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hex small{font-size:10.5px;color:#93abbe;max-width:108px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hive-stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.hst{background:#101f2f;border:1px solid var(--line);border-radius:12px;padding:11px 14px;text-align:center}
.hst small{font-size:11.5px;color:#8fa8bd}
.hst div{font-size:22px;font-weight:900;margin-top:2px;color:#e5f1fc}
.insp{background:#0e1a28;border:1px solid rgba(84,235,199,.28);border-radius:18px;padding:20px;display:flex;flex-direction:column;gap:12px}
.insp-task{background:#09111b;border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:4px}

/* 底部悬浮操作岛 */
.dock{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:25;background:rgba(28,28,26,.93);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);color:#f6f5f0;border-radius:999px;padding:7px 9px 7px 18px;display:flex;align-items:center;gap:12px;box-shadow:0 16px 40px rgba(0,0,0,.32),inset 0 1px 0 rgba(255,255,255,.15);border:1px solid rgba(255,255,255,.12);max-width:calc(100vw - 24px)}
body[data-view="b"] .dock{background:rgba(255,254,247,.95);color:#24231f;border-color:rgba(78,58,40,.22);box-shadow:0 14px 36px rgba(58,38,16,.24)}
.dock-sep{width:1px;height:18px;background:rgba(128,128,128,.28)}
.dock-cta{padding:8px 18px;border-radius:999px;background:var(--acc);color:#fff;font-weight:800;font-size:12.5px;display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.dock-cta:hover:not(:disabled){filter:brightness(1.08)}

/* 组长右下角实时通知卡片 */
.notice-stack{position:fixed;right:20px;bottom:20px;z-index:95;display:flex;flex-direction:column;gap:10px;width:348px;max-width:calc(100vw - 28px)}
.notice-card{background:#fffef7;color:#24231f;border:2px solid #247852;border-radius:14px;padding:13px 15px;box-shadow:0 12px 32px rgba(0,0,0,.28);display:flex;flex-direction:column;gap:8px;animation:slideUp .25s cubic-bezier(.2,.8,.2,1)}
@keyframes slideUp{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:translateY(0)}}
.notice-top{display:flex;align-items:center;gap:8px}
.notice-dot{width:9px;height:9px;border-radius:50%;background:#247852;box-shadow:0 0 0 4px rgba(36,120,82,.16);flex-shrink:0}
.notice-title{font-size:14px;font-weight:800;flex:1}
.notice-time{font-size:11px;color:#706f68}
.notice-body{font-size:12px;color:#57534e;line-height:1.5}
.notice-acts{display:flex;justify-content:flex-end;gap:8px}

/* 登录屏 */
.login-mask{position:fixed;inset:0;background:#ede9df;display:flex;align-items:center;justify-content:center;z-index:50;padding:20px}
.login-card{background:#fffef7;color:#24231f;border:1px solid rgba(78,58,40,.18);border-radius:18px;padding:30px 26px;width:100%;max-width:360px;box-shadow:0 18px 48px rgba(58,38,16,.14);text-align:center}
.login-card h2{margin:0 0 6px;font-size:20px;font-weight:900}
.login-card p{margin:0 0 18px;font-size:13px;color:#6d6659}
.pin-in{width:100%;padding:11px 14px;border-radius:11px;border:1.5px solid rgba(78,58,40,.22);background:#f7f4ea;color:#24231f;font-size:20px;text-align:center;letter-spacing:6px;margin-bottom:12px}
.pin-in:focus{border-color:#c64e33;outline:none}
.err-txt{color:#c83226;font-size:12px;min-height:18px;margin-bottom:8px;font-weight:700}

/* 弹窗 & 液态玻璃滑动确认 */
dialog{border:1px solid rgba(148,163,184,.28);border-radius:18px;background:rgba(255,254,250,.95);backdrop-filter:blur(22px) saturate(160%);-webkit-backdrop-filter:blur(22px) saturate(160%);color:#20201e;padding:20px 22px;max-width:94vw;box-shadow:0 24px 64px rgba(15,23,42,.26),inset 0 1px 0 rgba(255,255,255,.9)}
body[data-view="c"] dialog{background:rgba(16,31,47,.94);color:#e5f1fc;border-color:rgba(175,222,255,.22)}
dialog::backdrop{background:rgba(12,14,18,.58);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px)}
.dlg-confirm{width:440px}
.dlg-head{color:#c83226;font-weight:800;margin:6px 0 8px;font-size:13px}
.dlg-row{display:flex;justify-content:flex-end;gap:8px;margin-top:16px;flex-wrap:wrap}
.lg-slide-wrap{margin-top:16px;display:flex;flex-direction:column;gap:8px}
.lg-slide{position:relative;height:52px;border-radius:999px;user-select:none;touch-action:none;overflow:hidden;background:linear-gradient(180deg,rgba(120,113,108,.16),rgba(120,113,108,.07));border:1px solid rgba(120,113,108,.32);box-shadow:inset 0 2px 6px rgba(15,23,42,.12),inset 0 1px 0 rgba(255,255,255,.35)}
.lg-slide-fill{position:absolute;inset:0 auto 0 0;width:50px;border-radius:999px;background:linear-gradient(90deg,rgba(215,70,43,.28),rgba(215,70,43,.52));pointer-events:none}
.lg-slide.danger .lg-slide-fill{background:linear-gradient(90deg,rgba(200,50,38,.3),rgba(220,38,38,.58))}
.lg-slide.ok .lg-slide-fill{background:linear-gradient(90deg,rgba(36,120,82,.28),rgba(36,120,82,.56))}
.lg-slide.done .lg-slide-fill{width:100%!important;transition:width .24s ease}
.lg-slide-label{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;padding:0 54px;font-size:13px;font-weight:800;letter-spacing:.3px;pointer-events:none;color:inherit;transition:opacity .15s}
.lg-slide-shimmer{background:linear-gradient(110deg,#20201e 25%,#d7462b 48%,#20201e 72%);background-size:220% 100%;-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent;animation:lgShimmer 2.4s linear infinite}
.lg-slide.ok .lg-slide-shimmer{background:linear-gradient(110deg,#20201e 25%,#247852 48%,#20201e 72%);background-size:220% 100%;-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.lg-slide.danger .lg-slide-shimmer{background:linear-gradient(110deg,#20201e 25%,#dc2626 48%,#20201e 72%);background-size:220% 100%;-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
@keyframes lgShimmer{0%{background-position:120% 0}100%{background-position:-100% 0}}
.lg-slide-thumb{position:absolute;top:4px;left:4px;width:44px;height:44px;border-radius:999px;cursor:grab;display:flex;align-items:center;justify-content:center;font-size:18px;font-weight:900;color:#fff;background:linear-gradient(145deg,#e56347,#c64e33);border:1px solid rgba(255,255,255,.55);box-shadow:0 6px 18px rgba(198,78,51,.42),inset 0 2px 3px rgba(255,255,255,.65);transition:transform .16s ease}
.lg-slide.danger .lg-slide-thumb{background:linear-gradient(145deg,#f87171,#dc2626);box-shadow:0 6px 18px rgba(220,38,38,.45),inset 0 2px 3px rgba(255,255,255,.6)}
.lg-slide.ok .lg-slide-thumb{background:linear-gradient(145deg,#3ea374,#247852);box-shadow:0 6px 18px rgba(36,120,82,.45),inset 0 2px 3px rgba(255,255,255,.6)}
.lg-slide-thumb.dragging{cursor:grabbing;transform:scale(1.07)}
.lg-slide-thumb.spring{transition:left .42s cubic-bezier(.22,1.35,.36,1),transform .18s ease}
.lg-slide-fill.spring{transition:width .42s cubic-bezier(.22,1.35,.36,1)}
.lg-slide-hint{display:flex;align-items:center;justify-content:space-between;font-size:11px;color:#6d6659}

/* 预览 / 剪辑 / 封面 / 标题 / 重名对比弹窗 */
.dlg-prev{width:760px}
.prev-tabs{display:flex;gap:8px;margin:10px 0}
.prev-media{background:#000;border-radius:10px;overflow:hidden;display:flex;align-items:center;justify-content:center;min-height:300px;max-height:60vh}
.prev-media video,.prev-media img{max-width:100%;max-height:60vh;display:block}
.dlg-trim{width:760px}
.trim-bar{position:relative;height:14px;border-radius:99px;background:#e4e1d8;margin:10px 0 8px;overflow:hidden}
.trim-keep{position:absolute;top:0;bottom:0;background:#247852;opacity:.82;border-radius:99px}
.trim-playhead{position:absolute;top:0;bottom:0;width:2px;background:#fff;box-shadow:0 0 4px rgba(0,0,0,.7)}
.trim-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:8px}
@media(max-width:640px){.trim-grid{grid-template-columns:1fr}}
.trim-card{background:#f5f2ea;border:1px solid rgba(78,58,40,.14);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:7px}
.trim-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.trim-in{width:92px;padding:5px 8px;border-radius:8px;border:1px solid rgba(78,58,40,.2);background:#fff;font-variant-numeric:tabular-nums;font-weight:700;text-align:center}
.dlg-cov{width:920px}
.cov-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:10px 0}
@media(max-width:740px){.cov-grid{grid-template-columns:1fr}}
.cov-card{background:#f5f2ea;border:1px solid rgba(78,58,40,.14);border-radius:12px;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.cov-stage{position:relative;background:#111318;border-radius:9px;overflow:hidden;display:flex;align-items:center;justify-content:center;min-height:240px;user-select:none;touch-action:none}
.cov-stage canvas{display:block;max-width:100%;max-height:360px;cursor:grab}
.anom-cmp{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:10px 0}
@media(max-width:640px){.anom-cmp{grid-template-columns:1fr}}
.anom-imgbox{background:#f5f2ea;border:1px solid rgba(78,58,40,.14);border-radius:10px;padding:10px;display:flex;flex-direction:column;gap:8px;align-items:center}
.anom-imgbox img{max-width:100%;max-height:320px;border-radius:8px;background:#000}
.dlg-title{width:840px}
.title-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:9px 11px;background:#f5f2ea;border:1px solid rgba(78,58,40,.14);border-radius:10px;margin:8px 0}
.title-list{display:flex;flex-direction:column;gap:8px;max-height:48vh;overflow:auto;margin:8px 0}
.title-row{background:#f5f2ea;border:1px solid rgba(78,58,40,.14);border-radius:10px;padding:9px 11px;display:flex;flex-direction:column;gap:6px}
.title-old{font-size:12px;color:#6d6659;text-decoration:line-through;word-break:break-all}
.title-in{width:100%;padding:6px 10px;border-radius:8px;border:1px solid rgba(78,58,40,.22);background:#fff;color:#20201e;font-size:13px;font-weight:700}
.title-in:focus{border-color:#c64e33;outline:none}
.dlg-dup{width:960px}
.dup-verdict{padding:9px 12px;border-radius:10px;font-size:13px;font-weight:700;margin:8px 0;background:#f5f2ea;border:1px solid rgba(78,58,40,.15)}
.dup-verdict.bad{background:#fee2e2;border-color:#dc2626;color:#991b1b}
.dup-verdict.warn{background:#fef3c7;border-color:#d97706;color:#92400e}
.dup-verdict.ok{background:#dcfce7;border-color:#16a34a;color:#166534}
.dup-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:8px 0}
@media(max-width:740px){.dup-grid{grid-template-columns:1fr}}
.dup-col{background:#f5f2ea;border:1px solid rgba(78,58,40,.15);border-radius:12px;padding:10px 12px;display:flex;flex-direction:column;gap:8px;min-width:0}
.dup-head{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.dup-media{background:#000;border-radius:9px;overflow:hidden;display:flex;align-items:center;justify-content:center;min-height:220px;max-height:42vh}
.dup-media video,.dup-media img{max-width:100%;max-height:42vh;display:block}
.dup-path{font-size:11px;color:#57534e;background:#fff;border:1px solid rgba(78,58,40,.16);border-radius:7px;padding:5px 8px;word-break:break-all;display:flex;align-items:center;gap:6px}
.toast{position:fixed;bottom:82px;left:50%;transform:translateX(-50%);background:#20201e;color:#fff;padding:9px 18px;border-radius:999px;font-size:13px;font-weight:700;box-shadow:0 8px 24px rgba(0,0,0,.35);z-index:99;opacity:0;pointer-events:none;transition:opacity .25s}
.toast.show{opacity:1}
</style>
</head>
<body data-view="b">

<div class="login-mask" id="loginMask" hidden>
  <div class="login-card">
    <h2>今日发布进度看板</h2>
    <p>请输入访问口令（本浏览器输一次自动记住）</p>
    <input class="pin-in" id="pinInput" type="password" inputmode="numeric" maxlength="12" placeholder="••••" autocomplete="off">
    <div class="err-txt" id="loginErr"></div>
    <button class="btn-primary" id="btnLogin" style="width:100%;justify-content:center;padding:10px">进入看板</button>
  </div>
</div>

<div id="app" hidden>
  <header class="head">
    <div class="brand">
      <div class="b-ic">企</div>
      <span id="pageTitle">今日发布进度看板</span>
      <span class="pill acc" id="dayBadge">今天</span>
      <span class="pill" id="roleBadge" hidden></span>
    </div>
    <nav class="vtabs" id="viewTabs">
      <button class="vtab on" data-v="b"><small>1</small>软木板看板</button>
      <button class="vtab" data-v="a"><small>2</small>胶片审片</button>
      <button class="vtab" data-v="c" id="tabHive"><small>3</small>算力蜂巢</button>
    </nav>
    <span class="sync-dot" id="syncMeta">● 连接中…</span>
    <button class="btn" id="btnScanAnom">查后台异常</button>
    <button class="btn" id="btnRefresh">↻ 刷新</button>
    <button class="btn-dark" id="btnCopySum">复制今日汇总</button>
    <button class="btn" id="btnLogout">切换口令</button>
  </header>

  <main class="stage">
    <div class="subhead" id="subhead">
      <h1 class="h1" id="viewHeading">发布看板</h1>
      <div class="kpi-strip" id="kpiStrip" hidden></div>
      <button class="anom-trigger" id="btnAnomDrawer" hidden></button>
    </div>

    <!-- 视图 B：软木板 4 列流转看板 -->
    <section id="viewB" hidden>
      <div class="fbar" style="margin-bottom:12px">
        <span style="font-size:12.5px;color:var(--mu);font-weight:600">把「已查完 · 可放行」账号卡片直接拖到第 3 列「已通知发布」，松手后滑动确认立即发出去</span>
        <input class="search" id="searchB" placeholder="🔍 搜账号或标题…" style="margin-left:auto">
      </div>
      <div class="cork" id="corkBoard"></div>
    </section>

    <!-- 视图 A：35mm 胶片审片（组长可切换 + 成员默认主界面） -->
    <section id="viewA" hidden>
      <div class="anom-drawer" id="anomDrawer" hidden></div>
      <div class="fbar" id="filmFilterBar">
        <button class="fpill on" data-f="active">待处理 / 待放行</button>
        <button class="fpill" data-f="all">全部账号</button>
        <button class="fpill" data-f="anomalies" id="fpAnom" hidden>后台异常</button>
        <button class="fpill" data-f="running">已通知发布</button>
        <button class="fpill" data-f="done">已发满</button>
        <input class="search" id="searchA" placeholder="🔍 搜账号或视频标题…" style="margin-left:auto">
      </div>
      <div class="roll-list" id="rollList"></div>
      <div class="done-bar" id="doneBar" hidden></div>
    </section>

    <!-- 视图 C：算力蜂巢（组长实时看局域网子端） -->
    <section id="viewC" hidden>
      <div class="hive-grid" id="hiveGrid"></div>
    </section>
  </main>
</div>

<div class="dock" id="floatDock" hidden></div>
<div class="notice-stack" id="noticeStack"></div>

<dialog id="prevDlg" class="dlg-prev">
  <div style="display:flex;align-items:center;gap:8px">
    <strong id="prevTitle" style="font-size:15px;flex:1;word-break:break-all"></strong>
    <span class="pill warn" id="prevBadge"></span>
  </div>
  <div id="prevDesc" style="font-size:12px;color:#6d6659;margin-top:4px"></div>
  <div class="prev-tabs">
    <button class="btn-sm" id="tabVid">▶ 视频预览</button>
    <button class="btn-sm" id="tabShot">🖼 截帧大图</button>
    <button class="btn-link" id="btnSeekEnd" hidden>跳到最后 8 秒</button>
  </div>
  <div class="prev-media" id="prevMedia"></div>
  <div class="dlg-row" id="prevActs"></div>
</dialog>

<dialog id="trimDlg" class="dlg-trim">
  <div style="display:flex;align-items:center;gap:8px">
    <strong id="trimTitle" style="font-size:15px;flex:1;word-break:break-all"></strong>
    <span class="pill acc" id="trimNow">00:00.0 / 00:00.0</span>
  </div>
  <div style="font-size:12px;color:#6d6659;margin:4px 0 8px">播放或拖动进度条到想要的画面，点「设为起点 / 设为终点」即可精准设定保留区间（原片自动备份到「结尾原片」文件夹）</div>
  <div class="prev-media" style="min-height:240px;max-height:46vh" id="trimMedia"></div>
  <div class="trim-bar"><div class="trim-keep" id="trimKeep"></div><div class="trim-playhead" id="trimHead"></div></div>
  <div class="trim-grid">
    <div class="trim-card">
      <div style="font-size:12px;font-weight:800">起点（从哪开始保留）</div>
      <div class="trim-row">
        <input class="trim-in" id="trimStart" value="00:00.0">
        <button class="btn-sm" onclick="nudgeTrim('start',-0.5)">-0.5秒</button>
        <button class="btn-sm" onclick="nudgeTrim('start',0.5)">+0.5秒</button>
        <button class="btn-sm" onclick="setTrimFromCur('start')">📌 设为当前位置</button>
        <button class="btn-link" onclick="seekTrim('start')">试播起点</button>
      </div>
    </div>
    <div class="trim-card">
      <div style="font-size:12px;font-weight:800">终点（剪到哪一秒停）</div>
      <div class="trim-row">
        <input class="trim-in" id="trimEnd" value="00:00.0">
        <button class="btn-sm" onclick="nudgeTrim('end',-0.5)">-0.5秒</button>
        <button class="btn-sm" onclick="nudgeTrim('end',0.5)">+0.5秒</button>
        <button class="btn-sm" onclick="setTrimFromCur('end')">📌 设为当前位置</button>
        <button class="btn-link" onclick="seekTrim('end')">试播最后3秒</button>
      </div>
    </div>
  </div>
  <div id="trimSum" style="font-size:12px;color:#247852;margin-top:8px;font-weight:700"></div>
  <div class="dlg-row">
    <button class="btn-sm" onclick="resetTrim()">重置全片</button>
    <div class="spacer"></div>
    <button class="btn" onclick="closeTrim()">先不</button>
    <button class="btn-primary" id="btnDoTrim" onclick="submitTrim()">✂ 确认剪辑</button>
  </div>
</dialog>

<dialog id="covDlg" class="dlg-cov">
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
    <strong id="covTitle" style="font-size:15px;flex:1;word-break:break-all"></strong>
    <span class="pill" id="covPos">1 / 1</span>
    <button class="btn-sm" id="btnCovPrev" onclick="stepCover(-1)">‹ 上一条</button>
    <button class="btn-sm" id="btnCovNext" onclick="stepCover(1)">下一条 ›</button>
  </div>
  <div id="covWhy" style="font-size:12px;color:#6d6659;margin-top:4px"></div>
  <div class="cov-grid" id="covGrid"></div>
  <div style="font-size:12px;color:#6d6659">按住白框拖动即可调整构图（只调 9:16 和 2.35:1；其余比例自动联动对齐，发布时直接生效）</div>
  <div class="dlg-row">
    <button class="btn-sm" onclick="resetCoverBox()">恢复自动居中</button>
    <div class="spacer"></div>
    <button class="btn" onclick="closeCover()">关闭</button>
    <button class="btn" id="btnCovSave" onclick="saveCover(false)">保存本条</button>
    <button class="btn-primary" id="btnCovSaveNext" onclick="saveCover(true)">保存并看下一条</button>
  </div>
</dialog>

<dialog id="anomImgDlg" class="dlg-prev">
  <div style="display:flex;align-items:center;gap:8px">
    <strong id="anomImgTitle" style="font-size:15px;flex:1;word-break:break-all"></strong>
    <span class="pill warn" id="anomImgBadge"></span>
  </div>
  <div class="anom-cmp" id="anomImgGrid"></div>
  <div class="dlg-row" id="anomImgActs"></div>
</dialog>

<dialog id="titleDlg" class="dlg-title">
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
    <strong id="titleDlgHdr" style="font-size:15px;flex:1">整理标题</strong>
    <button class="btn-sm" id="btnTitleUndo" hidden onclick="undoTitleFromDlg()">↶ 撤销上次改名</button>
  </div>
  <div id="titleDlgSub" style="font-size:12px;color:#6d6659;margin-top:4px"></div>
  <div class="title-bar" id="batchTopicBar">
    <span style="font-size:12px;font-weight:700;color:#6d6659">批量统一换话题：</span>
    <input class="search" id="batchTagIn" placeholder="输入话题名（不用打 #，如 家庭教育）" style="flex:1;min-width:180px">
    <button class="btn-sm" onclick="doBatchSetTopic()">全号统一换此话题</button>
  </div>
  <div class="title-list" id="titleList"></div>
  <div class="dlg-row">
    <span id="titleSelTip" style="font-size:12px;color:#6d6659;margin-right:auto"></span>
    <button class="btn" onclick="$('titleDlg').close()">先不改</button>
    <button class="btn-primary" id="btnApplyTitles" onclick="applyTitles()">确认改名</button>
  </div>
</dialog>

<dialog id="dupCmpDlg" class="dlg-dup">
  <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
    <strong id="dupCmpTitle" style="font-size:15px;flex:1">重名视频对比</strong>
    <button class="btn-sm" id="btnDupSyncPlay" hidden onclick="syncPlayDup()">▶ 同步播放对比</button>
    <button class="btn-sm" id="btnDupMode" onclick="toggleDupMediaMode()">切换看截帧</button>
  </div>
  <div class="dup-verdict" id="dupVerdict">正在定位并比对重复视频…</div>
  <div class="dup-grid" id="dupGrid"></div>
  <div class="dlg-row" id="dupActs"></div>
</dialog>

<div class="toast" id="toast"></div>

<script>
const $ = id => document.getElementById(id);
const PAGE_VER = '__BOARD_VER__';
let STATE = null, VIEW = localStorage.getItem('lb_view') || 'b', FLT_A = 'active', QUERY = '';
let SEL_ROLL = '', SEL_WORKER = '', ANOM_OPEN = false, SHOW_DONE_A = false, DRAG_NICK = '';
let TOKEN = localStorage.getItem('lb_tok') || '', POLL_TIMER = null, PENDING_RELOAD = false;
const OPEN_VLIST = new Set();
const SEEN_NOTICES = new Set();

function playChime(){
  try{
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if(!Ctx) return;
    const ctx = new Ctx();
    [660, 880].forEach((freq, i)=>{
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.type = 'sine'; o.frequency.value = freq;
      g.gain.setValueAtTime(0.001, ctx.currentTime + i*0.12);
      g.gain.exponentialRampToValueAtTime(0.12, ctx.currentTime + i*0.12 + 0.02);
      g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + i*0.12 + 0.22);
      o.connect(g); g.connect(ctx.destination);
      o.start(ctx.currentTime + i*0.12); o.stop(ctx.currentTime + i*0.12 + 0.24);
    });
  }catch(e){}
}
function toast(msg){
  const el = $('toast'); el.textContent = msg; el.classList.add('show');
  clearTimeout(el._t); el._t = setTimeout(()=>el.classList.remove('show'), 2600);
}
function esc(s){return String(s||'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));}
function fmtDur(sec){
  const s = Math.round(Number(sec)||0);
  if(s <= 0) return '';
  const h = Math.floor(s/3600), m = Math.floor((s%3600)/60), r = s%60;
  const p2 = n => String(n).padStart(2,'0');
  return h > 0 ? `${h}:${p2(m)}:${p2(r)}` : `${p2(m)}:${p2(r)}`;
}
function copyText(txt, tip){
  if(navigator.clipboard && window.isSecureContext){
    navigator.clipboard.writeText(txt).then(()=>toast(tip||'已复制')).catch(()=>fallbackCopy(txt,tip));
  } else fallbackCopy(txt,tip);
}
function fallbackCopy(txt, tip){
  const ta=document.createElement('textarea'); ta.value=txt; ta.style.position='fixed'; ta.style.opacity='0';
  document.body.appendChild(ta); ta.select();
  try{document.execCommand('copy'); toast(tip||'已复制');}catch(e){toast('复制失败，请手动选中');}
  ta.remove();
}
function ask({title, head, text, yes, no='先不', danger=false, slide=false, tone=''}){
  return new Promise(ok=>{
    const d=document.createElement('dialog'); d.className='dlg-confirm';
    const done = val => { if(!d.isConnected) return; d.close(); d.remove(); ok(val); };
    if(slide){
      const cls = danger ? 'danger' : (tone === 'ok' ? 'ok' : '');
      d.innerHTML=`<h3 style="margin:0 0 6px;font-size:16px">${esc(title)}</h3>`
        + (head?`<div class="dlg-head">${esc(head)}</div>`:'')
        + `<div style="white-space:pre-line;font-size:13px;color:#57534e">${esc(text)}</div>`
        + `<div class="lg-slide-wrap">`
        +   `<div class="lg-slide ${cls}" id="_lgTrack" role="slider" tabindex="0" aria-label="${esc(yes)}">`
        +     `<div class="lg-slide-fill" id="_lgFill"></div>`
        +     `<div class="lg-slide-label"><span class="lg-slide-shimmer" id="_lgLbl">向右滑动，${esc(yes)} ››</span></div>`
        +     `<div class="lg-slide-thumb" id="_lgThumb">›</div>`
        +   `</div>`
        +   `<div class="lg-slide-hint"><span>拖到底立即执行，中途松手自动弹回防误触</span><button class="btn-sm" data-v="0">${esc(no)}</button></div>`
        + `</div>`;
      document.body.appendChild(d);
      const track = d.querySelector('#_lgTrack');
      const thumb = d.querySelector('#_lgThumb');
      const fill = d.querySelector('#_lgFill');
      const lbl = d.querySelector('#_lgLbl');
      d.querySelector('[data-v="0"]').onclick = () => done(false);
      let dragging = false, startX = 0, curX = 0, maxX = 1, locked = false;
      const setPos = (x, spring=false) => {
        thumb.classList.toggle('spring', spring);
        fill.classList.toggle('spring', spring);
        curX = Math.max(0, Math.min(maxX, x));
        thumb.style.left = (4 + curX) + 'px';
        fill.style.width = (48 + curX) + 'px';
        const pct = maxX > 0 ? curX / maxX : 0;
        lbl.style.opacity = String(Math.max(0.18, 1 - pct * 1.15));
      };
      const finishSlide = () => {
        if(locked) return;
        locked = true;
        setPos(maxX, true);
        track.classList.add('done');
        thumb.textContent = '✓';
        lbl.style.opacity = '1';
        lbl.classList.remove('lg-slide-shimmer');
        lbl.textContent = '已确认 ✓';
        setTimeout(()=>done(true), 240);
      };
      thumb.addEventListener('pointerdown', e=>{
        if(locked) return;
        e.preventDefault();
        dragging = true;
        maxX = Math.max(10, track.clientWidth - 52);
        startX = e.clientX - curX;
        thumb.classList.remove('spring');
        fill.classList.remove('spring');
        thumb.classList.add('dragging');
        try{ thumb.setPointerCapture(e.pointerId); }catch(err){}
      });
      thumb.addEventListener('pointermove', e=>{
        if(!dragging || locked) return;
        setPos(e.clientX - startX, false);
        if(curX >= maxX * 0.90) finishSlide();
      });
      const onUp = () => {
        if(!dragging || locked) return;
        dragging = false;
        thumb.classList.remove('dragging');
        if(curX >= maxX * 0.84) finishSlide();
        else setPos(0, true);
      };
      thumb.addEventListener('pointerup', onUp);
      thumb.addEventListener('pointercancel', onUp);
      d.addEventListener('cancel', ()=>{ d.remove(); ok(false); });
      d.showModal();
      return;
    }
    d.innerHTML=`<h3 style="margin:0 0 6px;font-size:16px">${esc(title)}</h3>`
      + (head?`<div class="dlg-head">${esc(head)}</div>`:'')
      + `<div style="white-space:pre-line;font-size:13px;color:#57534e">${esc(text)}</div>`
      + `<div class="dlg-row"><button class="btn" data-v="0">${esc(no)}</button>`
      + `<button class="${danger?'btn-danger':'btn-primary'}" data-v="1">${esc(yes)}</button></div>`;
    document.body.appendChild(d);
    d.querySelector('[data-v="0"]').autofocus=true;
    d.addEventListener('click',e=>{const v=e.target.dataset?.v; if(v) done(v==='1');});
    d.addEventListener('cancel',()=>{d.remove(); ok(false);});
    d.showModal();
  });
}
function askInput({title, text, val, yes='确定改名', no='先不'}){
  return new Promise(ok=>{
    const d=document.createElement('dialog'); d.className='dlg-confirm';
    d.innerHTML=`<h3 style="margin:0 0 6px;font-size:16px">${esc(title)}</h3>`
      + `<div style="font-size:12px;color:#57534e;margin-bottom:10px">${esc(text)}</div>`
      + `<input class="search" style="width:100%" id="_inp" value="${esc(val||'')}">`
      + `<div class="dlg-row"><button class="btn" data-v="0">${esc(no)}</button>`
      + `<button class="btn-primary" data-v="1">${esc(yes)}</button></div>`;
    document.body.appendChild(d);
    const inp=d.querySelector('#_inp'); inp.focus(); inp.select();
    d.addEventListener('click',e=>{const v=e.target.dataset?.v; if(v){const out=v==='1'?inp.value.trim():null; d.close(); d.remove(); ok(out);}});
    d.addEventListener('cancel',()=>{d.remove(); ok(null);});
    d.showModal();
  });
}

async function api(path, opts={}){
  const headers = Object.assign({'Content-Type':'application/json'}, opts.headers||{});
  if(TOKEN) headers['X-Board-Token'] = TOKEN;
  const r = await fetch(path, Object.assign({}, opts, {headers, credentials:'include'}));
  if(r.status === 401){
    TOKEN = ''; localStorage.removeItem('lb_tok');
    showLogin(); throw new Error('need_login');
  }
  return await r.json();
}
function showLogin(msg=''){
  $('app').hidden = true; $('floatDock').hidden = true; $('loginMask').hidden = false;
  $('loginErr').textContent = msg; $('pinInput').focus();
  clearInterval(POLL_TIMER);
}
async function doLogin(){
  const pin = $('pinInput').value.trim();
  if(!pin){$('loginErr').textContent='请输入口令'; return;}
  $('btnLogin').disabled = true; $('loginErr').textContent = '';
  try{
    const res = await fetch('/board/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pin}),credentials:'include'});
    const j = await res.json();
    if(!j.ok){$('loginErr').textContent = j.err || '口令不对'; return;}
    TOKEN = j.token || '';
    if(TOKEN) localStorage.setItem('lb_tok', TOKEN);
    $('loginMask').hidden = true; $('app').hidden = false;
    await loadState(false);
    startPoll();
  }catch(e){$('loginErr').textContent='暂时连不上，请确认发布端已打开';}
  finally{$('btnLogin').disabled = false;}
}
function anyModalOpen(){
  return !!($('prevDlg')?.open || $('trimDlg')?.open || $('covDlg')?.open || $('anomImgDlg')?.open || $('titleDlg')?.open || $('dupCmpDlg')?.open);
}
function maybeAutoReload(){
  if(!PENDING_RELOAD || anyModalOpen()) return;
  PENDING_RELOAD = false;
  toast('看板已更新，正在自动刷新…');
  setTimeout(()=>location.reload(), 300);
}
function startPoll(){
  clearInterval(POLL_TIMER);
  const ms = (STATE && (STATE.any_checking || STATE.any_running)) ? 1500 : 3000;
  POLL_TIMER = setInterval(()=>loadState(false).catch(()=>{}), ms);
}
async function loadState(force=false){
  const j = await api('/board/api/state' + (force?'?force=1':''));
  if(!j.ok) return;
  if(j.board_ver && PAGE_VER && j.board_ver !== PAGE_VER){
    PENDING_RELOAD = true;
    maybeAutoReload();
    return;
  }
  const prevFast = !!(STATE && (STATE.any_checking || STATE.any_running));
  STATE = j;
  const nowFast = !!(STATE.any_checking || STATE.any_running);
  render();
  if(prevFast !== nowFast) startPoll();
}

function setView(v){
  const isMember = STATE?.role === 'member';
  const target = isMember ? 'a' : (['a','b','c'].includes(v) ? v : 'b');
  VIEW = target;
  if(!isMember) localStorage.setItem('lb_view', VIEW);
  document.body.dataset.view = VIEW;
  render();
}
function openAccountInFilm(nick){
  SEL_ROLL = nick;
  FLT_A = 'all';
  OPEN_VLIST.add(nick);
  setView('a');
  setTimeout(()=>{
    const el = document.querySelector(`.roll[data-nick="${CSS.escape(nick)}"]`);
    if(el) el.scrollIntoView({behavior:'smooth', block:'center'});
  }, 60);
}

function renderNotices(){
  const stack = $('noticeStack');
  const notices = (STATE?.role === 'leader') ? (STATE?.notices || []) : [];
  let hasNew = false;
  notices.forEach(n=>{
    if(!SEEN_NOTICES.has(n.id)){ SEEN_NOTICES.add(n.id); hasNew = true; }
  });
  if(hasNew) playChime();
  stack.innerHTML = notices.map(n=>`<div class="notice-card">
    <div class="notice-top">
      <span class="notice-dot"></span>
      <span class="notice-title">${esc(n.member)} 提交了「${esc(n.nick)}」</span>
      <span class="notice-time">${esc(n.time)}</span>
    </div>
    <div class="notice-body">已处理好 <strong>${n.count} 条</strong>视频${n.note ? ' · ' + esc(n.note) : ''}，等你检查放行</div>
    <div class="notice-acts">
      <button class="btn-sm" onclick="dismissNotice(${n.id})">知道了</button>
      <button class="btn-ok" onclick="jumpToNotice(${n.id},'${esc(n.nick)}')">去看看</button>
    </div>
  </div>`).join('');
}

function render(){
  if(!STATE) return;
  const isMember = STATE.role === 'member';
  if(isMember && VIEW !== 'a') VIEW = 'a';
  document.body.dataset.view = VIEW;

  $('pageTitle').textContent = isMember ? `视频预处理工作台 · ${STATE.user_name}` : '今日发布进度看板';
  $('dayBadge').textContent = `${STATE.md} 今天`;
  $('roleBadge').hidden = !isMember;
  $('roleBadge').textContent = isMember ? `${STATE.user_name} · 成员` : '';
  $('syncMeta').textContent = `● 实时同步 ${STATE.now}`;
  $('btnCopySum').hidden = isMember;
  $('viewTabs').hidden = isMember;
  $('viewTabs').querySelectorAll('.vtab').forEach(b=>b.classList.toggle('on', b.dataset.v === VIEW));
  renderNotices();

  // 顶部紧凑一行汇总（不再用占屏大圆环）
  const rings = STATE.rings || [];
  const kpiEl = $('kpiStrip');
  if(!isMember && rings.length){
    kpiEl.hidden = false;
    const tot = rings[rings.length - 1];
    const cats = rings.slice(0, -1);
    const parts = [];
    if(tot){
      const tSent = Number(tot.sent ?? 0), tRule = Number(tot.rule ?? 0), tQ = Number(tot.quota ?? tRule);
      const tLeft = Math.max(0, tQ - tSent);
      const leftTxt = tLeft > 0 ? `（差 ${tLeft}）` : (tRule > 0 ? ' ✓' : '');
      parts.push(`<span>总计 <b>${tSent} / ${tRule}</b>${leftTxt}</span>`);
    }
    cats.forEach(r=>{
      const rSent = Number(r.sent ?? 0), rRule = Number(r.rule ?? 0), rQ = Number(r.quota ?? rRule);
      const done = rRule > 0 && rSent >= rQ;
      parts.push(`<span class="${done?'ok':''}">${esc(r.label)} <b>${rSent}/${rRule}</b>${done?' ✓':''}</span>`);
    });
    kpiEl.innerHTML = parts.join('<span class="sep">|</span>');
  } else {
    kpiEl.hidden = true;
  }

  // 后台异常预警按钮
  const anoms = STATE.anomalies || [];
  const ascan = STATE.anomaly_scan || {};
  $('btnScanAnom').disabled = !!ascan.running;
  $('btnScanAnom').textContent = ascan.running ? '查询异常中…' : (anoms.length ? `查后台异常 (${anoms.length})` : '查后台异常');
  const abtn = $('btnAnomDrawer');
  if(VIEW === 'a'){
    abtn.hidden = false;
    if(anoms.length || ascan.running){
      abtn.className = 'anom-trigger';
      const nCov = anoms.filter(x=>x.kind==='black'||x.kind==='blur').length;
      const nStale = anoms.length - nCov;
      const desc = ascan.running ? '⏳ 正在查询后台异常…' : `⚠ 后台异常 ${anoms.length} 条` + (nCov||nStale ? `（封面 ${nCov} · 超时 ${nStale}）` : '');
      abtn.textContent = desc + (ANOM_OPEN ? ' · 收起 ▴' : ' · 点此处置 ▾');
    } else {
      abtn.className = 'anom-trigger clear';
      abtn.textContent = `✓ 暂无后台异常 · 下次巡检 ${ascan.next_time || '自动'}`;
    }
  } else {
    abtn.hidden = true;
  }

  $('viewHeading').textContent = isMember
    ? '我的视频胶片台'
    : (VIEW === 'b' ? '软木板发布看板' : (VIEW === 'a' ? '今日胶片审片' : '局域网算力蜂巢'));
  $('viewB').hidden = (VIEW !== 'b');
  $('viewA').hidden = (VIEW !== 'a');
  $('viewC').hidden = (VIEW !== 'c');

  if(VIEW === 'b') renderCorkboard();
  else if(VIEW === 'a') renderFilmstrip();
  else renderHive();
}

/* ==================== 视图 B：软木板 4 列流转看板 ==================== */
function renderCorkboard(){
  const kw = ($('searchB').value || QUERY || '').trim().toLowerCase();
  const accs = (STATE.accounts || []).filter(a=>{
    if(!kw) return true;
    const hitA = (a.nick + a.cat).toLowerCase().includes(kw);
    const hitI = (a.issues || []).some(it=>(it.title + it.desc).toLowerCase().includes(kw));
    return hitA || hitI;
  });
  const anoms = (STATE.anomalies || []).filter(it=>{
    if(!kw) return true;
    return (it.nick + it.title + it.badge).toLowerCase().includes(kw);
  });
  const ascan = STATE.anomaly_scan || {};

  // 分 4 列
  const colIssueAccs = accs.filter(a=>a.state === 'issues');
  const colReady = accs.filter(a=>['submitted','ready','waiting','checking'].includes(a.state));
  const colRun = accs.filter(a=>a.state === 'running');
  const colDone = accs.filter(a=>['done','edu','empty'].includes(a.state));

  // 列 1：后台异常 + 待核对硬伤账号
  const c1Cards = [];
  if(ascan.running){
    c1Cards.push(`<div class="note"><span class="pin red"></span><div class="n-desc">⏳ ${esc(ascan.detail || '正在巡检后台异常…')}</div></div>`);
  }
  anoms.forEach(it=>{
    const isCov = (it.kind==='black' || it.kind==='blur');
    const prevBtn = (isCov && (it.has_bad_img || it.has_new_img))
      ? `<button class="btn-sm" onclick="openAnomImg('${it.id}')">🖼 看封面</button>` : '';
    let actBtn = `<button class="btn-primary" style="padding:4px 10px;font-size:11px;margin-left:auto" onclick="notifyAnomaly('${it.id}')">通知发布 →</button>`;
    if(it.job_status === 'working') actBtn = `<span class="pill acc" style="margin-left:auto">⏳ 处理中…</span>`;
    else if(it.job_status === 'done') actBtn = `<span class="pill ok" style="margin-left:auto">✓ 已完成</span>`;
    else if(it.job_status === 'failed') actBtn = `<button class="btn-warn" style="padding:4px 9px;font-size:11px;margin-left:auto" onclick="notifyAnomaly('${it.id}')">重新通知</button>`;
    const errLine = (it.job_status === 'failed' && it.job_err) ? `<div class="n-err">⚠ ${esc(it.job_err)}</div>` : '';
    c1Cards.push(`<div class="note">
      <span class="pin red"></span>
      <div class="n-top"><span class="n-acc">${esc(it.nick)}</span><span class="pill ${esc(it.tone||'warn')}" style="margin-left:auto">${esc(it.badge)}</span></div>
      <div class="n-title">${esc(it.title)}</div>
      <div class="n-desc">${esc([it.time ? '发于 '+it.time : '', it.age_text||''].filter(Boolean).join(' · ') || it.desc)}</div>
      ${errLine}
      <div class="n-foot">${prevBtn}${actBtn}</div>
    </div>`);
  });
  colIssueAccs.forEach(a=>{
    const first = (a.issues || [])[0];
    const hasDup = first && first.can_rename;
    const dupBtn = hasDup ? `<button class="btn-warn" style="padding:4px 8px;font-size:11px" onclick="openDupCompare('${first.id}')">⚖ 对比原片</button>` : '';
    const relBtn = a.can_release ? `<button class="btn-ok" style="padding:4px 9px;font-size:11px" onclick="releaseAccount('${esc(a.nick)}',${a.ready_count},${a.unchecked_count||0})">先发无问题 ${a.ready_count}条</button>` : '';
    c1Cards.push(`<div class="note">
      <span class="pin red"></span>
      <div class="n-top"><span class="n-acc">${esc(a.nick)}</span><span class="pill warn" style="margin-left:auto">待核对 ${a.issue_count} 条</span></div>
      <div class="n-desc">${esc(a.detail)}</div>
      ${first ? `<div class="n-title" style="font-size:12px">• [${esc(first.badge)}] ${esc(first.title)}</div>` : ''}
      <div class="n-foot">
        ${dupBtn}
        <button class="btn-sm" onclick="openAccountInFilm('${esc(a.nick)}')">🎞 胶片核对</button>
        ${relBtn}
      </div>
    </div>`);
  });

  // 列 2：可放行 / 待检查
  const c2Cards = colReady.map(a=>{
    const pct = a.quota ? Math.min(100, Math.round(a.sent*100/a.quota)) : (a.sent?100:0);
    const canDrag = !!a.can_release;
    const dragAttr = canDrag ? `draggable="true" ondragstart="onCorkDragStart(event,'${esc(a.nick)}')" ondragend="onCorkDragEnd()"` : '';
    const subTag = a.state === 'submitted'
      ? `<span class="pill ok" style="margin-left:auto">成员刚提交</span>`
      : `<span class="pill ${esc(a.tone||'ok')}" style="margin-left:auto">${esc(a.badge)}</span>`;
    let bodyExtra = '';
    if(a.state === 'checking' && a.check_progress){
      const cp = a.check_progress;
      bodyExtra = `<div class="n-desc" style="color:#2d6cdf;font-weight:700">⏳ ${esc(cp.current || cp.detail || '检查中…')} (${cp.done}/${cp.total})</div>`;
    } else if(a.title_dirty_count > 0 && a.can_title){
      bodyExtra = `<div class="n-desc" style="color:#b55b14;font-weight:700">✨ 有 ${a.title_dirty_count} 条标题可一键整理</div>`;
    }
    const acts = [];
    acts.push(`<button class="btn-sm" onclick="openAccountInFilm('${esc(a.nick)}')">🎞 胶片抽查${a.local_count?` (${a.local_count})`:''}</button>`);
    if(a.can_title && a.title_dirty_count > 0){
      acts.push(`<button class="btn-sm" onclick="openTitleClean('${esc(a.nick)}')">✨ 整理标题</button>`);
    }
    if(a.can_check){
      acts.push(`<button class="btn-primary" style="padding:4px 9px;font-size:11px" onclick="checkAccount('${esc(a.nick)}',${a.local_count})">开始检查</button>`);
    }
    if(a.can_release){
      acts.push(`<button class="btn-ok" style="padding:4px 10px;font-size:11px;margin-left:auto" onclick="releaseAccount('${esc(a.nick)}',${a.ready_count},${a.unchecked_count||0})">✓ 放行发布 →</button>`);
    }
    return `<div class="note ${canDrag?'draggable':''} ${a.state==='submitted'?'sub-hi':''}" ${dragAttr}>
      <span class="pin grn"></span>
      <div class="n-top"><span class="n-acc">${esc(a.nick)}</span><span style="font-size:11px;color:#7d7668">${esc(a.cat)}</span>${subTag}</div>
      <div class="n-desc">${esc(a.detail)}</div>
      ${bodyExtra}
      <div style="display:flex;align-items:center;gap:8px">
        <div class="n-prog" style="flex:1"><i class="${pct>=100?'ok':''}" style="width:${pct}%"></i></div>
        <span style="font:700 11px Consolas,monospace;color:#5c564c">${a.sent}/${a.rule||'不限'}</span>
      </div>
      <div class="n-foot">${acts.join('')}</div>
    </div>`;
  });

  // 列 3：已通知发布 + 拖放区
  const c3Cards = colRun.map(a=>{
    const pct = a.quota ? Math.min(100, Math.round(a.sent*100/a.quota)) : 50;
    return `<div class="note">
      <span class="pin blu"></span>
      <div class="n-top"><span class="n-acc">${esc(a.nick)}</span><span class="pill acc" style="margin-left:auto">已通知发布</span></div>
      <div class="n-desc">${esc(a.detail)}</div>
      <div style="display:flex;align-items:center;gap:8px">
        <div class="n-prog" style="flex:1"><i style="width:${pct}%"></i></div>
        <span style="font:700 11px Consolas,monospace;color:#2d6cdf">${a.sent}/${a.rule||'不限'}</span>
      </div>
      <div class="n-foot"><button class="btn-sm btn-danger" onclick="stopRelease('${esc(a.nick)}')">⏹ 紧急停止</button></div>
    </div>`;
  });
  c3Cards.push(`<div class="dropzone" id="corkDrop" ondragover="onCorkDragOver(event)" ondragleave="onCorkDragLeave(event)" ondrop="onCorkDrop(event)">
    <div style="font-size:24px">✈</div>
    <div>把「可放行」账号卡片拖到这里</div>
    <div style="font-size:11px;opacity:.82">松手后弹出液态玻璃滑动确认，彻底防误发</div>
  </div>`);

  // 列 4：今日已发满 / 暂无素材
  const c4Cards = colDone.map(a=>{
    const isDone = a.state === 'done';
    const anomTag = a.anomaly_count > 0 ? `<span class="pill warn">异常 ${a.anomaly_count}</span>` : '';
    return `<div class="note compact" style="cursor:pointer" onclick="openAccountInFilm('${esc(a.nick)}')">
      <span class="pin gry"></span>
      <div class="n-top">
        <span class="n-acc" style="font-size:13px">${esc(a.nick)}</span>
        ${anomTag}
        <span class="pill ${isDone?'ok':''}" style="margin-left:auto">${a.sent}/${a.rule||'不限'}${isDone?' ✓':''}</span>
      </div>
      <div class="n-desc" style="font-size:11px">${esc(a.cat)} · ${esc(a.detail)}</div>
    </div>`;
  });

  const c1Count = anoms.length + colIssueAccs.length;
  $('corkBoard').innerHTML = `
    <div class="cork-col">
      <div class="col-hdr">
        <span class="col-dot" style="background:#d94832"></span>需处理 / 后台异常
        <button class="btn-sm" style="margin-left:4px;padding:2px 7px;font-size:10.5px" ${ascan.running?'disabled':''} onclick="scanAnomalies(true)">重查</button>
        <span class="col-cnt">${c1Count}</span>
      </div>
      ${c1Cards.length ? c1Cards.join('') : '<div class="cork-empty">✓ 暂无待核对问题或后台异常</div>'}
    </div>
    <div class="cork-col">
      <div class="col-hdr"><span class="col-dot" style="background:#2c8a5b"></span>已查完 · 可放行<span class="col-cnt">${colReady.length}</span></div>
      ${c2Cards.length ? c2Cards.join('') : '<div class="cork-empty">暂无待检查或待放行的账号</div>'}
    </div>
    <div class="cork-col">
      <div class="col-hdr"><span class="col-dot" style="background:#2d6cdf"></span>已通知发布<span class="col-cnt">${colRun.length}</span></div>
      ${c3Cards.join('')}
    </div>
    <div class="cork-col">
      <div class="col-hdr"><span class="col-dot" style="background:#7d8590"></span>今日已发满 / 其余<span class="col-cnt">${colDone.length}</span></div>
      ${c4Cards.length ? c4Cards.join('') : '<div class="cork-empty">暂无</div>'}
    </div>`;

  // 底部悬浮操作岛
  const releasable = colReady.filter(a=>a.can_release);
  const totReadyV = releasable.reduce((s,a)=>s+(a.ready_count||0), 0);
  const dock = $('floatDock');
  if(releasable.length || anoms.length){
    dock.hidden = false;
    const first = releasable[0];
    dock.innerHTML = `<span style="font-size:12px;font-weight:700">待放行 <b>${releasable.length} 个号（${totReadyV} 条）</b> · 后台异常 <b>${anoms.length} 条</b></span>`
      + (first ? `<div class="dock-sep"></div><button class="dock-cta" onclick="openAccountInFilm('${esc(first.nick)}')">🎞 胶片抽查「${esc(first.nick)}」</button>` : '');
  } else {
    dock.hidden = true;
  }
}

function onCorkDragStart(e, nick){
  DRAG_NICK = nick;
  try{ e.dataTransfer.setData('text/plain', nick); e.dataTransfer.effectAllowed = 'move'; }catch(err){}
}
function onCorkDragEnd(){ DRAG_NICK = ''; $('corkDrop')?.classList.remove('over'); }
function onCorkDragOver(e){ e.preventDefault(); $('corkDrop')?.classList.add('over'); }
function onCorkDragLeave(){ $('corkDrop')?.classList.remove('over'); }
function onCorkDrop(e){
  e.preventDefault();
  $('corkDrop')?.classList.remove('over');
  const nick = DRAG_NICK || (e.dataTransfer && e.dataTransfer.getData('text/plain')) || '';
  DRAG_NICK = '';
  const a = (STATE?.accounts || []).find(x=>x.nick === nick);
  if(a && a.can_release){
    releaseAccount(a.nick, a.ready_count, a.unchecked_count || 0);
  }
}

/* ==================== 视图 A：35mm 胶片审片 ==================== */
function renderAnomDrawer(){
  const box = $('anomDrawer');
  const anoms = STATE.anomalies || [];
  const ascan = STATE.anomaly_scan || {};
  const show = ANOM_OPEN && (anoms.length > 0 || !!ascan.running || FLT_A === 'anomalies');
  box.hidden = !show;
  if(!show) return;
  const autoMeta = ascan.last_time
    ? `每 ${ascan.auto_hours||2} 小时自动查 · 上次 ${ascan.last_time}` + (ascan.next_time ? ` · 下次 ${ascan.next_time}` : '')
    : `每 ${ascan.auto_hours||2} 小时自动查一次`;
  let body = '';
  if(ascan.running){
    body = `<div style="font-size:12px;color:var(--mu)">⏳ ${esc(ascan.detail || '正在查询后台异常…')}</div>`;
  } else if(!anoms.length){
    body = `<div style="font-size:12px;color:var(--ok);font-weight:700">✓ 暂未发现黑/模糊封面或发布超 2 小时仍卡住的视频</div>`;
  } else {
    body = anoms.map(it=>{
      const isCov = (it.kind==='black' || it.kind==='blur');
      const prevBtn = (isCov && (it.has_bad_img || it.has_new_img))
        ? `<button class="btn-sm" onclick="openAnomImg('${it.id}')">🖼 看封面</button>` : '';
      let actBtn = `<button class="btn-primary" onclick="notifyAnomaly('${it.id}')">通知发布</button>`;
      if(it.job_status === 'working') actBtn = `<span class="pill acc">⏳ 已通知处理…</span>`;
      else if(it.job_status === 'done') actBtn = `<span class="pill ok">✓ 已处理完成</span>`;
      else if(it.job_status === 'failed') actBtn = `<button class="btn-warn" onclick="notifyAnomaly('${it.id}')">重新通知发布</button>`;
      const errLine = (it.job_status === 'failed' && it.job_err) ? `<div class="n-err">⚠ ${esc(it.job_err)}</div>` : '';
      return `<div class="anom-row">
        <span class="pill acc">${esc(it.nick)}</span>
        <span class="pill ${esc(it.tone||'warn')}">${esc(it.badge)}</span>
        <div style="flex:1;min-width:200px"><strong style="font-size:13px">${esc(it.title)}</strong><div style="font-size:11.5px;color:var(--mu)">${esc([it.time?'发于 '+it.time:'', it.age_text||''].filter(Boolean).join(' · ')||it.desc)}</div>${errLine}</div>
        ${prevBtn}${actBtn}
      </div>`;
    }).join('');
  }
  box.innerHTML = `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
    <strong style="font-size:14px">⚠ 后台异常处置队列（${anoms.length} 条）</strong>
    <span class="pill">${esc(autoMeta)}</span>
    <div class="spacer"></div>
    <button class="btn-sm" ${ascan.running?'disabled':''} onclick="scanAnomalies(true)">立即重查</button>
    <button class="btn-sm" onclick="ANOM_OPEN=false;render()">收起 ▴</button>
  </div>${body}`;
}

function renderFilmstrip(){
  const isMember = STATE.role === 'member';
  renderAnomDrawer();
  $('filmFilterBar').hidden = isMember;

  const c = STATE.counts || {};
  $('fpAnom').hidden = !(c.anomalies > 0);
  const activeCnt = (STATE.accounts || []).filter(a=>!['done','empty','edu'].includes(a.state) || (a.local_count||0) > 0).length;
  const fMap = {active:`待处理 / 待放行 ${activeCnt}`, all:`全部账号 ${c.all||0}`, anomalies:`后台异常 ${c.anomalies||0}`, running:`已通知发布 ${c.running||0}`, done:`已发满 ${c.done||0}`};
  $('filmFilterBar').querySelectorAll('.fpill').forEach(b=>{
    const k = b.dataset.f;
    b.textContent = fMap[k] || k;
    b.classList.toggle('on', FLT_A === k);
  });

  const kw = ($('searchA').value || QUERY || '').trim().toLowerCase();
  const allAccs = STATE.accounts || [];
  const doneAccs = allAccs.filter(a=>a.state === 'done');

  const list = allAccs.filter(a=>{
    if(!isMember){
      if(FLT_A === 'active' && ['done','empty'].includes(a.state) && !(a.local_count > 0) && !(a.anomaly_count > 0)) return false;
      if(FLT_A === 'anomalies' && !(a.anomaly_count > 0)) return false;
      if(FLT_A === 'running' && a.state !== 'running') return false;
      if(FLT_A === 'done' && a.state !== 'done') return false;
    }
    if(kw){
      const hitA = (a.nick + a.cat).toLowerCase().includes(kw);
      const hitV = (a.videos||[]).some(v=>(v.title||'').toLowerCase().includes(kw));
      const hitI = (a.issues||[]).some(it=>(it.title+it.desc).toLowerCase().includes(kw));
      if(!hitA && !hitV && !hitI) return false;
    }
    return true;
  });

  if(!SEL_ROLL || !list.some(a=>a.nick === SEL_ROLL)){
    const pref = list.find(a=>a.can_release || a.can_notify || a.issue_count > 0) || list[0];
    SEL_ROLL = pref ? pref.nick : '';
  }

  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';

  if(!list.length){
    $('rollList').innerHTML = `<div style="text-align:center;padding:48px;color:var(--mu);font-weight:700">${isMember ? '当前还没给你分配账号，或今天文件夹里暂无视频' : '当前筛选下没有账号'}</div>`;
  } else {
    $('rollList').innerHTML = list.map((a, rIdx)=>{
      const isSel = (a.nick === SEL_ROLL);
      const pct = a.quota ? Math.min(100, Math.round(a.sent*100/a.quota)) : (a.sent?100:0);
      const rollNo = String(rIdx + 1).padStart(2, '0');

      const metaActs = [];
      if(a.can_vertical){
        const vTxt = a.landscape_count > 0 ? `转竖屏 (${a.landscape_count})` : `检测转竖屏`;
        metaActs.push(`<button class="btn-primary" style="padding:4px 9px;font-size:11px" onclick="event.stopPropagation();convertVertical('${esc(a.nick)}',${a.local_count})">${vTxt}</button>`);
      }
      if(a.can_outro_check){
        const oTxt = a.outro_unchecked_count > 0 ? `查片尾 (${a.outro_unchecked_count})` : `重查片尾`;
        metaActs.push(`<button class="btn-sm" onclick="event.stopPropagation();checkOutro('${esc(a.nick)}',${a.local_count})">${oTxt}</button>`);
      }
      if(a.can_outro_cut){
        metaActs.push(`<button class="btn-warn" style="padding:4px 8px;font-size:11px" onclick="event.stopPropagation();cutOutroAll('${esc(a.nick)}',${(a.outro_items||[]).length})">✂ 剪片尾 (${(a.outro_items||[]).length})</button>`);
      }
      if(a.can_cover){
        metaActs.push(`<button class="btn-sm" onclick="event.stopPropagation();openAccountCovers('${esc(a.nick)}')">🖼 调封面 (${a.cover_adjusted_count||0}/${a.cover_count||0})</button>`);
      }
      if(a.can_title){
        const tCls = a.title_dirty_count > 0 ? 'btn-warn' : 'btn-sm';
        metaActs.push(`<button class="${tCls}" style="padding:4px 8px;font-size:11px" onclick="event.stopPropagation();openTitleClean('${esc(a.nick)}')">✨ 整理标题${a.title_dirty_count>0?` (${a.title_dirty_count})`:''}</button>`);
      }
      if(a.can_undo_title){
        metaActs.push(`<button class="btn-sm" onclick="event.stopPropagation();undoTitleRename('${esc(a.nick)}','${esc(a.undo_title_label||'')}')">↶ 撤销改名</button>`);
      }
      if(a.can_check){
        metaActs.push(`<button class="btn-primary" style="padding:4px 9px;font-size:11px" onclick="event.stopPropagation();checkAccount('${esc(a.nick)}',${a.local_count})">开始检查</button>`);
      }
      if(a.can_notify){
        metaActs.push(`<button class="btn-ok" style="padding:4px 9px;font-size:11px" onclick="event.stopPropagation();notifyLeader('${esc(a.nick)}',${a.local_count})">${a.submitted?'再次通知组长':'✓ 通知组长'}</button>`);
      }
      if(a.can_release){
        metaActs.push(`<button class="btn-ok" style="padding:4px 9px;font-size:11px" onclick="event.stopPropagation();releaseAccount('${esc(a.nick)}',${a.ready_count},${a.unchecked_count||0})">✓ 放行可发</button>`);
      }

      // 构建胶片格内容
      let filmInner = '';
      if(a.state === 'running'){
        const stopBtn = !isMember ? `<button class="btn-sm btn-danger" style="margin-top:6px" onclick="stopRelease('${esc(a.nick)}')">⏹ 紧急停止发布</button>` : '';
        filmInner = `<div class="film-msg"><strong style="color:#93c5fd;font-size:14px">✈ ${esc(a.badge)}</strong><span>${esc(a.detail)}</span>${stopBtn}</div>`;
      } else if(a.state === 'checking' && a.check_progress){
        const cp = a.check_progress;
        const pills = (cp.steps||[]).map(s=>{
          const d = s.done||0, t = Math.max(1, s.total||1), h = s.hits||0;
          const fin = d >= t;
          const cls = h > 0 ? 'warn' : (fin ? 'ok' : (d > 0 ? 'doing' : ''));
          return `<span class="chk-pill ${cls}">${esc(s.label)} ${fin?(h>0?`发现${h}`:'✓'):`${d}/${t}`}</span>`;
        }).join('');
        filmInner = `<div class="film-msg"><strong style="color:#93c5fd">${esc(cp.label||'处理中')} (${cp.done}/${cp.total})</strong><div class="chk-steps">${pills}</div><span style="font-size:11.5px;opacity:.8">${esc(cp.current||'')}</span></div>`;
      } else {
        // 合并问题视频 + 成员片尾命中 + 正常视频，问题格排最前面
        const issueById = new Map();
        (a.issues || []).forEach(it=>issueById.set(it.id, it));
        const outroById = new Map();
        (a.outro_items || []).forEach(it=>outroById.set(it.id, it));

        const framesData = [];
        const usedIds = new Set();
        (a.issues || []).forEach(it=>{ framesData.push({type:'issue', it}); usedIds.add(it.id); });
        if(isMember){
          (a.outro_items || []).forEach(it=>{ if(!usedIds.has(it.id)){ framesData.push({type:'outro', it}); usedIds.add(it.id); } });
        }
        (a.videos || []).forEach(v=>{ if(!usedIds.has(v.id)){ framesData.push({type:'vid', v}); usedIds.add(v.id); } });

        if(!framesData.length){
          filmInner = `<div class="film-msg"><span style="font-size:13px">${esc(a.detail)}</span></div>`;
        } else {
          const isExp = OPEN_VLIST.has(a.nick);
          const maxShow = isExp ? framesData.length : (framesData.length > 4 ? 3 : framesData.length);
          const slice = framesData.slice(0, maxShow);
          const htmlFrames = slice.map((entry, idx)=>{
            const num = String(idx + 1).padStart(2, '0');
            if(entry.type === 'issue'){
              const it = entry.it;
              const dTxt = fmtDur(it.dur);
              const imgUrl = `/board/api/shot?id=${it.id}${tokQ}`;
              const acts = [];
              if(it.can_rename) acts.push(`<button class="f-btn warn" onclick="openDupCompare('${it.id}')">⚖ 对比</button>`);
              if(it.seek_end) acts.push(`<button class="f-btn warn" onclick="cutOutroOne('${it.id}','${esc(it.title)}')">✂ 剪尾</button>`);
              if(it.can_approve && !it.can_rename) acts.push(`<button class="f-btn ok" onclick="approveItem('${it.id}',false)">放行</button>`);
              if(it.can_rename) acts.push(`<button class="f-btn cta" onclick="renameItem('${it.id}')">改标题</button>`);
              if(it.can_trash) acts.push(`<button class="f-btn" onclick="trashItem('${it.id}')">移走</button>`);
              return `<div class="frame err">
                <div class="thumb" onclick="${it.can_rename?`openDupCompare('${it.id}')`:`openPreview('${it.id}','vid')`}">
                  <img loading="lazy" src="${imgUrl}" alt="" onerror="this.style.display='none'">
                  <div class="th-play">${it.can_rename?'⚖':'▶'}</div>
                  <span class="th-tag err">! ${esc(it.badge)}</span>
                  ${dTxt?`<span class="th-dur ${it.dur>600?'warn':''}">${dTxt}</span>`:''}
                </div>
                <div class="f-info">
                  <div class="f-t" title="${esc(it.title)}">${num} ${esc(it.title)}</div>
                  <div class="f-desc" title="${esc(it.desc)}">${esc(it.desc)}</div>
                  <div class="f-acts">${acts.join('')}</div>
                </div>
              </div>`;
            }
            if(entry.type === 'outro'){
              const it = entry.it;
              const dTxt = fmtDur(it.dur);
              const imgUrl = `/board/api/shot?id=${it.id}${tokQ}`;
              return `<div class="frame err">
                <div class="thumb" onclick="openOutroPreview('${it.id}','vid')">
                  <img loading="lazy" src="${imgUrl}" alt="" onerror="this.style.display='none'">
                  <div class="th-play">▶</div>
                  <span class="th-tag warn">片尾求关注</span>
                  ${dTxt?`<span class="th-dur">${dTxt}</span>`:''}
                </div>
                <div class="f-info">
                  <div class="f-t" title="${esc(it.title)}">${num} ${esc(it.title)}</div>
                  <div class="f-desc">从 ${it.start}s 剪掉片尾</div>
                  <div class="f-acts">
                    <button class="f-btn cta" onclick="cutOutroOne('${it.id}','${esc(it.title)}')">✂ 剪尾</button>
                    <button class="f-btn" onclick="openTrim('${it.id}',0,${it.start||0})">自选剪辑</button>
                  </div>
                </div>
              </div>`;
            }
            const v = entry.v;
            const dTxt = fmtDur(v.dur);
            const imgUrl = `/board/api/shot?id=${v.id}${tokQ}`;
            const tagCls = isMember
              ? ((v.needs_vertical || v.outro_hit) ? 'warn' : 'ok')
              : (v.badge ? 'warn' : (v.checked ? 'ok' : ''));
            const tagTxt = isMember
              ? (v.needs_vertical ? `横屏 ${v.res}` : (v.outro_hit ? '有片尾' : (v.res || '已就绪')))
              : (v.badge || (v.checked ? '✓ 无硬伤' : '未查'));
            const acts = [];
            if(a.is_edu && v.has_cover) acts.push(`<button class="f-btn ${v.cover_adjusted?'ok':''}" onclick="openCoverById('${esc(a.nick)}','${v.id}')">${v.cover_adjusted?'🖼 已调':'🖼 调封面'}</button>`);
            if(a.can_title) acts.push(`<button class="f-btn" onclick="renameVideo('${v.id}')">✏ 改名</button>`);
            if(a.can_trim && v.can_preview) acts.push(`<button class="f-btn" onclick="openTrim('${v.id}',0,0)">✂ 剪辑</button>`);
            if(!acts.length && v.can_preview) acts.push(`<button class="f-btn" onclick="openAnyPreview('${v.id}')">▶ 预览</button>`);
            return `<div class="frame ${tagCls==='ok'?'ok-hi':''}">
              <div class="thumb" onclick="openAnyPreview('${v.id}')">
                <img loading="lazy" src="${imgUrl}" alt="" onerror="this.style.display='none'">
                <div class="th-play">▶</div>
                <span class="th-tag ${tagCls}">${esc(tagTxt)}</span>
                ${dTxt?`<span class="th-dur ${v.dur>600?'warn':''}">${dTxt}</span>`:''}
              </div>
              <div class="f-info">
                <div class="f-t" title="${esc(v.title)}">${num} ${esc(v.title)}</div>
                <div class="f-acts">${acts.join('')}</div>
              </div>
            </div>`;
          });
          if(!isExp && framesData.length > 4){
            const rem = framesData.length - 3;
            htmlFrames.push(`<div class="f-more" onclick="toggleVList('${esc(a.nick)}')"><span style="font-size:22px">+${rem}</span><span>展开全部 ${framesData.length} 条截帧 →</span></div>`);
          } else if(isExp && framesData.length > 4){
            htmlFrames.push(`<div class="f-more" onclick="toggleVList('${esc(a.nick)}')"><span>收起多余截帧 ▴</span></div>`);
          }
          filmInner = htmlFrames.join('');
        }
      }

      const anomPill = a.anomaly_count > 0 ? `<span class="pill bad">异常 ${a.anomaly_count}</span>` : '';
      return `<div class="roll" data-nick="${esc(a.nick)}">
        <div class="r-meta ${isSel?'sel':''}" onclick="SEL_ROLL='${esc(a.nick)}';renderFilmstrip()">
          <div class="r-code">ROLL ${rollNo} · ${esc(a.cat)}</div>
          <div class="r-name">${esc(a.nick)} ${anomPill}</div>
          <div class="r-sub">${esc(a.detail)}</div>
          <div style="display:flex;align-items:center;gap:8px;margin-top:2px">
            <div class="r-prog" style="flex:1"><i class="${pct>=100?'ok':''}" style="width:${pct}%"></i></div>
            <span style="font:700 11px Consolas,monospace;color:var(--mu)">${isMember?`共${a.local_count||0}条`:`${a.sent}/${a.rule||'不限'}`}</span>
          </div>
          ${metaActs.length?`<div class="r-acts">${metaActs.join('')}</div>`:''}
        </div>
        <div class="film">${filmInner}</div>
      </div>`;
    }).join('');
  }

  // 折叠已发满提示条（仅组长在 active 筛选时显示）
  const dbar = $('doneBar');
  if(!isMember && FLT_A === 'active' && doneAccs.length){
    dbar.hidden = false;
    const previewNames = doneAccs.slice(0, 5).map(a=>`${a.nick} ${a.sent}/${a.rule}`).join(' · ');
    dbar.innerHTML = `<strong style="color:var(--ok)">✓ 已发满 ${doneAccs.length} 个账号已自动收纳</strong>
      <span style="color:var(--mu);flex:1">${esc(previewNames)}${doneAccs.length>5?' …':''}</span>
      <button class="btn-sm" onclick="FLT_A='done';renderFilmstrip()">查看已发满 ▸</button>`;
  } else {
    dbar.hidden = true;
  }

  // 底部悬浮操作岛
  const selA = list.find(a=>a.nick === SEL_ROLL);
  const dock = $('floatDock');
  if(selA){
    dock.hidden = false;
    const parts = [`<span style="font-size:12px">已选 <b>${esc(selA.nick)}</b> · ${esc(selA.badge)}</span>`];
    if(selA.can_title){
      parts.push(`<div class="dock-sep"></div><button style="font-size:12px;color:#fbbf24;font-weight:800" onclick="openTitleClean('${esc(selA.nick)}')">✨ 整理标题${selA.title_dirty_count>0?` (${selA.title_dirty_count})`:''}</button>`);
    }
    if(selA.can_release){
      parts.push(`<div class="dock-sep"></div><button class="dock-cta" onclick="releaseAccount('${esc(selA.nick)}',${selA.ready_count},${selA.unchecked_count||0})">▶ 滑动放行 ${selA.ready_count} 条 ››</button>`);
    } else if(selA.can_notify){
      parts.push(`<div class="dock-sep"></div><button class="dock-cta" style="background:#247852" onclick="notifyLeader('${esc(selA.nick)}',${selA.local_count})">✓ 弄好了，通知组长</button>`);
    } else if(selA.can_check){
      parts.push(`<div class="dock-sep"></div><button class="dock-cta" onclick="checkAccount('${esc(selA.nick)}',${selA.local_count})">开始检查 (${selA.local_count}条)</button>`);
    }
    dock.innerHTML = parts.join('');
  } else {
    dock.hidden = true;
  }
}

/* ==================== 视图 C：算力蜂巢 ==================== */
function renderHive(){
  $('floatDock').hidden = true;
  const w = STATE.workers || {online:0, total:0, capacity:0, busy:0, done_total:0, items:[]};
  const items = w.items || [];
  if(!SEL_WORKER || !items.some(x=>x.id === SEL_WORKER)){
    const pref = items.find(x=>x.busy_count > 0) || items.find(x=>x.online) || items[0];
    SEL_WORKER = pref ? pref.id : '';
  }

  // 计算围绕中心主机的六边形坐标
  const cx = 50, cy = 50;
  const hexes = [];
  hexes.push(`<div class="hex hub" style="left:${cx}%;top:${cy}%;transform:translate(-50%,-50%)">
    <div class="hex-in"><small style="color:#82bdf9">HOST</small><b>发布主机</b><small>${w.online} / ${w.total} 在线</small></div>
  </div>`);
  const n = items.length;
  items.slice(0, 10).forEach((it, idx)=>{
    const ring = idx < 6 ? 1 : 2;
    const countInRing = ring === 1 ? Math.min(6, n) : Math.min(4, n - 6);
    const posInRing = ring === 1 ? idx : (idx - 6);
    const ang = -Math.PI / 2 + (posInRing * 2 * Math.PI / Math.max(1, countInRing)) + (ring === 2 ? Math.PI / 4 : 0);
    const rx = ring === 1 ? 185 : 300;
    const ry = ring === 1 ? 152 : 210;
    const dx = Math.round(Math.cos(ang) * rx);
    const dy = Math.round(Math.sin(ang) * ry);
    const stCls = !it.online ? 'off' : (it.paused ? 'paused' : (it.busy_count > 0 ? 'busy' : 'idle'));
    const isSel = it.id === SEL_WORKER;
    const subTxt = !it.online ? '离线' : (it.busy_count > 0 ? `处理中 (${it.busy_count})` : (it.paused ? '已暂停' : `空闲 · ${it.max_slots}路`));
    const colTxt = stCls === 'busy' ? '#54ebc7' : (stCls === 'paused' ? '#ffc264' : (stCls === 'idle' ? '#82bdf9' : '#93abbe'));
    hexes.push(`<div class="hex ${stCls} ${isSel?'sel':''}" style="left:calc(50% + ${dx}px);top:calc(50% + ${dy}px);transform:translate(-50%,-50%)" onclick="SEL_WORKER='${esc(it.id)}';renderHive()">
      <div class="hex-in">
        <small style="color:${colTxt}">● ${esc(subTxt)}</small>
        <b title="${esc(it.name)}">${esc(it.name)}</b>
        <small title="${esc(it.gpu)}">${esc(it.gpu)}</small>
      </div>
    </div>`);
  });

  const sel = items.find(x=>x.id === SEL_WORKER);
  let inspHtml = `<div style="text-align:center;padding:48px 16px;color:#93abbe">当前暂无已连接的局域网辅助子端<br><span style="font-size:12px;opacity:.75">主机本机仍在正常独立运行处理任务</span></div>`;
  if(sel){
    const badgeCls = !sel.online ? '' : (sel.busy_count > 0 ? 'ok' : (sel.paused ? 'warn' : 'acc'));
    const tasksHtml = (sel.busy_tasks && sel.busy_tasks.length)
      ? sel.busy_tasks.map(t=>`<div class="insp-task">
          <div style="display:flex;justify-content:space-between;font-size:12px"><strong style="color:#54ebc7">${esc(t.kind)}</strong><span style="color:#93abbe">${t.elapsed}s</span></div>
          <div style="font-size:12.5px;font-weight:700">${t.account?`[${esc(t.account)}] `:''}${esc(t.title||'视频处理中')}</div>
        </div>`).join('')
      : `<div class="insp-task" style="color:#93abbe;text-align:center;padding:18px">${sel.online ? '当前空闲待命，有新任务会自动接单' : '节点当前未在线'}</div>`;
    inspHtml = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
        <div><small style="font-family:Consolas;color:#54ebc7">${esc(sel.gpu)}</small><div style="font-size:21px;font-weight:900;margin-top:2px">${esc(sel.name)}</div></div>
        <span class="pill ${badgeCls}">● ${esc(sel.state)}</span>
      </div>
      <div style="font-size:12px;color:#93abbe">地址：${esc(sel.ip || '局域网')} · 并发路数：<b>${sel.max_slots}</b> · 今日已完成 <b style="color:#54ebc7">${sel.done}</b> 条</div>
      <div style="font-size:12px;font-weight:800;color:#e5f1fc;margin-top:4px">当前运行任务（${sel.busy_count}）</div>
      ${tasksHtml}
      ${sel.last_error ? `<div class="insp-task" style="border-color:rgba(255,123,114,.4);color:#ff7b72;font-size:12px">⚠ 最近提示：${esc(sel.last_error)}</div>` : ''}
    `;
  }

  $('hiveGrid').innerHTML = `
    <div class="hive-box">
      <div style="display:flex;align-items:center;justify-content:space-between;font-size:12px;color:#93abbe;flex-wrap:wrap;gap:8px">
        <span style="font-family:Consolas;color:#54ebc7">● LAN CLUSTER · 实时分工雷达</span>
        <div style="display:flex;gap:12px"><span><b style="color:#54ebc7">●</b> 运行中</span><span><b style="color:#82bdf9">●</b> 空闲</span><span><b style="color:#ffc264">●</b> 暂停</span><span><b style="color:#64748b">●</b> 离线</span></div>
      </div>
      <div class="hive-stage">${hexes.join('')}</div>
      <div class="hive-stats">
        <div class="hst"><small>在线节点</small><div style="color:#54ebc7">${w.online} / ${w.total}</div></div>
        <div class="hst"><small>可用并发路数</small><div>${w.capacity} 路</div></div>
        <div class="hst"><small>正在处理</small><div style="color:#82bdf9">${w.busy} 条</div></div>
        <div class="hst"><small>集群已完成</small><div>${w.done_total} 条</div></div>
      </div>
    </div>
    <div class="insp">${inspHtml}</div>`;
}

/* ==================== 业务操作与 6 个弹窗（完整保留全部功能） ==================== */
function toggleVList(nick){
  if(OPEN_VLIST.has(nick)) OPEN_VLIST.delete(nick); else OPEN_VLIST.add(nick);
  render();
}
function findItem(id){
  for(const a of (STATE?.accounts||[])) for(const it of (a.issues||[])) if(it.id===id) return it;
  return null;
}
function findVideo(id){
  for(const a of (STATE?.accounts||[])) for(const v of (a.videos||[])) if(v.id===id) return v;
  return null;
}
function findOutroItem(id){
  for(const a of (STATE?.accounts||[])) for(const it of (a.outro_items||[])) if(it.id===id) return it;
  return null;
}
function findAnomaly(id){ return (STATE?.anomalies||[]).find(x=>x.id===id) || null; }

async function checkAccount(nick){
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'check_account',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'启动检查失败'); return;}
  toast(j.msg||`已开始检查「${nick}」`); await loadState(false);
}
async function convertVertical(nick){
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'convert_vertical',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'启动转竖屏失败'); return;}
  toast(j.msg||`已开始转竖屏「${nick}」`); await loadState(false);
}
async function checkOutro(nick){
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'check_outro',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'启动查片尾失败'); return;}
  toast(j.msg||`已开始查片尾「${nick}」`); await loadState(false);
}
async function cutOutroAll(nick, cnt){
  const ok = await ask({title:'一键剪片尾', text:`将自动剪掉「${nick}」这 ${cnt} 条视频结尾的求关注片段（原片自动备份到「结尾原片」文件夹）？`, yes:`开始剪片尾 (${cnt}条)`});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'cut_outro',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'剪片尾失败'); return;}
  toast(j.msg||'已开始剪片尾'); await loadState(false);
}
async function cutOutroOne(id, title){
  const ok = await ask({title:'剪掉这条片尾', text:`将剪掉《${title}》结尾的求关注片段（原片自动备份留底）？`, yes:'剪掉片尾'});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'cut_outro',id,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'剪片尾失败'); return;}
  toast(j.msg||'已开始剪片尾'); if($('prevDlg').open) closePreview(); await loadState(false);
}
async function notifyLeader(nick, cnt){
  const note = await askInput({title:`通知组长检查 · ${nick}`, text:`已处理好这 ${cnt} 条视频？可以附一句简短说明（可留空直接通知）：`, val:'', yes:'发送通知给组长', no:'先不发'});
  if(note === null) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'notify_leader',nick,note,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'通知失败'); return;}
  toast(j.msg||'已通知组长'); await loadState(false);
}
async function dismissNotice(id){
  await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'dismiss_notice',id,day_iso:STATE?.day_iso})});
  await loadState(false);
}
async function jumpToNotice(id, nick){
  await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'dismiss_notice',id,day_iso:STATE?.day_iso})});
  await loadState(false);
  openAccountInFilm(nick);
}
async function approveItem(id, forceDup){
  const it = findItem(id); if(!it) return;
  if(forceDup){
    const ok = await ask({title:'确认按原名放行', head:'这条视频与已发作品重名，强行按原名发可能会重复', text:`《${it.title}》\n\n确定不是同一条视频、仍按原名放行吗？`, yes:'按原名放行', danger:true, slide:true});
    if(!ok) return;
  }
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'approve_item',id,force_dup:!!forceDup,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'放行失败'); return;}
  toast(j.msg||'已放行'); if($('prevDlg').open) closePreview(); await loadState(false);
}
async function renameItem(id){
  const it = findItem(id) || findVideo(id); if(!it) return;
  const nt = await askInput({title:'修改视频标题', text:'修改下面标题（建议保留结尾 #话题），确认后自动连同名封面一起改名：', val:it.title});
  if(!nt || nt===it.title) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'rename_item',id,new_title:nt,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'改名失败'); return;}
  toast(j.msg||'改名成功'); if($('prevDlg').open) closePreview(); await loadState(false);
}
function renameVideo(id){ return renameItem(id); }

async function trashItem(id){
  const it = findItem(id); if(!it) return;
  const ok = await ask({title:'移走不发', text:`将《${it.title}》移入旁边的「重复删除」文件夹（不真删原片，可随时找回）？`, yes:'移入重复删除', danger:true, slide:true});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'trash_item',id,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'移走失败'); return;}
  toast(j.msg||'已移走'); if($('prevDlg').open) closePreview(); await loadState(false);
}
async function releaseAccount(nick, cnt, unchecked){
  const tipUn = unchecked > 0 ? `\n注意：还有 ${unchecked} 条未跑声音/片尾检查，放行后软件会在发布前顺手把关。` : '';
  const ok = await ask({
    title:`放行发布 · ${nick}`,
    head:`确认「${nick}」已检查完毕，现在马上发布这 ${cnt} 条无问题视频？`,
    text:`滑动确认后这边马上安排发布，几秒内就能在本页看到进度。还没处理完的问题视频不会发出。${tipUn}`,
    yes:`开始发布 (${cnt} 条)`, no:'先不发', slide:true, tone:'ok'
  });
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'release_account',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'启动失败'); return;}
  toast(j.msg||'已开始发布'); await loadState(false);
}
async function stopRelease(nick){
  const ok = await ask({
    title:`紧急停止 · ${nick}`,
    head:`立刻停止「${nick}」的自动发布？`,
    text:`当前正在上传的这一条收尾后会马上停下，后面还没发的视频不再发出。`,
    yes:'立刻停止', no:'继续发', danger:true
  });
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'stop_release',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'停止失败'); return;}
  toast(j.msg||'已发送急停指令'); await loadState(false);
}

/* 预览弹窗 */
let PREV_ITEM = null;
function openPreview(id, tab){
  const it = findItem(id); if(!it) return;
  PREV_ITEM = it;
  $('prevTitle').textContent = `[${it.account}] ${it.title}`;
  $('prevBadge').textContent = it.badge;
  $('prevDesc').textContent = it.desc;
  $('btnSeekEnd').hidden = !(it.can_preview && it.dur > 8);
  showPrevTab(tab==='shot' && it.has_shot ? 'shot' : (it.can_preview ? 'vid' : 'shot'));
  const acts = [];
  if(it.can_approve && !it.can_rename) acts.push(`<button class="btn-ok" onclick="approveItem('${it.id}',false)">没问题，放行</button>`);
  if(it.can_rename) acts.push(`<button class="btn-primary" onclick="renameItem('${it.id}')">改个标题发</button>`);
  if(it.can_trash) acts.push(`<button class="btn-sm" onclick="trashItem('${it.id}')">移走不发</button>`);
  acts.push(`<button class="btn" onclick="closePreview()">关闭</button>`);
  $('prevActs').innerHTML = acts.join('');
  $('prevDlg').showModal();
}
function openOutroPreview(id, tab){
  const it = findOutroItem(id); if(!it) return;
  PREV_ITEM = {id:it.id, account:it.account, title:it.title, badge:'片尾求关注', desc:`${it.label}（建议从 ${it.start}s 处剪掉）`, dur:it.dur||0, can_preview:true, has_shot:it.has_shot, seek_end:true};
  $('prevTitle').textContent = `[${it.account}] ${it.title}`;
  $('prevBadge').textContent = '片尾求关注';
  $('prevDesc').textContent = PREV_ITEM.desc;
  $('btnSeekEnd').hidden = !(it.dur > 8);
  showPrevTab(tab==='shot' ? 'shot' : 'vid');
  $('prevActs').innerHTML = `<button class="btn-primary" onclick="cutOutroOne('${it.id}','${esc(it.title)}')">✂ 剪掉片尾</button><button class="btn" onclick="closePreview()">关闭</button>`;
  $('prevDlg').showModal();
}
function openAnyPreview(id){
  const it = findItem(id); if(it){ openPreview(id, 'vid'); return; }
  const v = findVideo(id); if(!v) return;
  PREV_ITEM = {id:v.id, account:v.account, title:v.title, badge:v.checked?'无硬伤':'待检查', desc:v.dur?`时长 ${fmtDur(v.dur)}`:'视频抽查预览', dur:v.dur||0, can_preview:v.can_preview, has_shot:v.has_shot, seek_end:false};
  $('prevTitle').textContent = `[${v.account}] ${v.title}`;
  $('prevBadge').textContent = PREV_ITEM.badge;
  $('prevDesc').textContent = PREV_ITEM.desc;
  $('btnSeekEnd').hidden = !(v.can_preview && v.dur > 8);
  showPrevTab('vid');
  $('prevActs').innerHTML = `<button class="btn" onclick="closePreview()">关闭</button>`;
  $('prevDlg').showModal();
}
function showPrevTab(mode){
  const it = PREV_ITEM; if(!it) return;
  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';
  if(mode==='vid' && it.can_preview){
    $('prevMedia').innerHTML = `<video id="prevVid" controls autoplay playsinline src="/board/api/media?id=${it.id}${tokQ}"></video>`;
    const v = $('prevVid');
    if(it.seek_end && it.dur > 8) v.addEventListener('loadedmetadata', ()=>{ try{ v.currentTime = Math.max(0, v.duration - 8); }catch(e){} }, {once:true});
  } else {
    $('prevMedia').innerHTML = `<img src="/board/api/shot?id=${it.id}${tokQ}" alt="截帧预览">`;
  }
}
function closePreview(){ $('prevMedia').innerHTML = ''; $('prevDlg').close(); }

/* 整理标题 / 换话题 / 撤销 */
let TITLE_CTX = null;
async function openTitleClean(nick){
  const a = (STATE?.accounts||[]).find(x=>x.nick===nick);
  const isEdu = !!(a && a.is_edu);
  TITLE_CTX = {nick, is_edu: isEdu, max_len: isEdu ? 44 : 0, items:[]};
  $('titleDlgHdr').textContent = `✨ 整理标题 · ${nick}`;
  $('titleDlgSub').textContent = isEdu ? '正在按教育号规范扫描标题（去 #话题、控 44 字以内）…' : '正在扫描标题（清乱码/@/外站词/规范话题）…';
  $('batchTagIn').value = '';
  $('batchTopicBar').hidden = isEdu;
  $('btnTitleUndo').hidden = !(a && a.can_undo_title);
  $('titleList').innerHTML = '<div style="padding:26px;text-align:center;color:#6d6659">⏳ 正在分析本号所有标题…</div>';
  $('btnApplyTitles').disabled = true; $('titleSelTip').textContent = '';
  $('titleDlg').showModal();
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'preview_clean_titles',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){ $('titleDlgSub').textContent = '⚠ ' + (j.err||'扫描失败'); $('titleList').innerHTML = ''; return; }
  TITLE_CTX.is_edu = !!j.is_edu; TITLE_CTX.max_len = Number(j.max_len||0); TITLE_CTX.items = j.items || [];
  $('batchTopicBar').hidden = TITLE_CTX.is_edu;
  const chN = j.changed_count || 0;
  $('titleDlgSub').textContent = TITLE_CTX.is_edu
    ? (chN > 0 ? `教育号规范（无 #话题 · ≤44 字）：找到 ${chN} 条可整理，下方可逐条微调` : '✓ 教育号全部标题均已合规')
    : (chN > 0 ? `共找到 ${chN} 条可整理标题（同名封面自动同步改名，支持随时撤销）` : '✓ 当前所有标题都很规范，也可以在上方批量统一换话题');
  renderTitleList();
}
function renderTitleList(){
  const items = TITLE_CTX?.items || [], maxLen = TITLE_CTX?.max_len || 0;
  if(!items.length){ $('titleList').innerHTML = '<div style="padding:22px;text-align:center;color:#247852">✓ 暂无需要整理的标题</div>'; $('btnApplyTitles').disabled = true; $('titleSelTip').textContent = ''; return; }
  $('titleList').innerHTML = items.map((it, idx)=>{
    const chk = it.changed ? 'checked' : '';
    const adPill = (it.ad_words && it.ad_words.length) ? `<span class="pill bad">含广告词：${esc(it.ad_words.join('、'))}</span>` : '';
    const curLen = (it.new||'').trim().length;
    const lenPill = maxLen ? `<span class="pill ${curLen>maxLen?'bad':'ok'}" id="tLen_${idx}">${curLen}/${maxLen}字</span>` : '';
    return `<div class="title-row">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:700;cursor:pointer"><input type="checkbox" class="t-chk" data-idx="${idx}" ${chk} onchange="syncTitleCount()"> 勾选改名</label>
        <span class="pill acc">${esc(it.reason||'整理')}</span>${lenPill}${adPill}
      </div>
      <div class="title-old">原：${esc(it.old)}</div>
      <input class="title-in" data-idx="${idx}" value="${esc(it.new)}" oninput="onTitleEdit(${idx},this.value)">
    </div>`;
  }).join('');
  syncTitleCount();
}
function onTitleEdit(idx, val){
  if(!TITLE_CTX || !TITLE_CTX.items[idx]) return;
  TITLE_CTX.items[idx].new = val;
  const maxLen = TITLE_CTX.max_len || 0, lp = $('tLen_' + idx);
  if(lp && maxLen){ const n = val.trim().length; lp.textContent = `${n}/${maxLen}字`; lp.className = 'pill ' + (n>maxLen?'bad':'ok'); }
  const cb = document.querySelector(`.t-chk[data-idx="${idx}"]`);
  if(cb && val.trim() && val.trim() !== TITLE_CTX.items[idx].old) cb.checked = true;
  syncTitleCount();
}
function syncTitleCount(){
  const items = TITLE_CTX?.items || []; let n = 0;
  document.querySelectorAll('.t-chk').forEach(cb=>{
    const it = items[Number(cb.dataset.idx)];
    if(cb.checked && it && (it.new||'').trim() && (it.new||'').trim() !== it.old) n++;
  });
  $('btnApplyTitles').disabled = (n === 0);
  $('btnApplyTitles').textContent = n > 0 ? `确认改名 (${n} 条)` : '确认改名';
  $('titleSelTip').textContent = n > 0 ? `已选 ${n} 条，改完同名封面同步更新` : '未勾选需要修改的条目';
}
async function applyTitles(){
  if(!TITLE_CTX) return;
  const send = [];
  document.querySelectorAll('.t-chk').forEach(cb=>{
    const it = TITLE_CTX.items[Number(cb.dataset.idx)];
    if(cb.checked && it && (it.new||'').trim() && (it.new||'').trim() !== it.old) send.push({id:it.id, new_title:it.new.trim()});
  });
  if(!send.length) return;
  $('btnApplyTitles').disabled = true;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'apply_title_renames',nick:TITLE_CTX.nick,items:send,label:'一键整理标题',day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'改名失败'); $('btnApplyTitles').disabled=false; return;}
  toast(j.msg||'已整理好标题'); $('titleDlg').close(); await loadState(false);
}
async function doBatchSetTopic(){
  if(!TITLE_CTX) return;
  const tag = ($('batchTagIn').value||'').trim().replace(/^[#＃]+/,'');
  if(!tag){toast('请先输入话题词'); $('batchTagIn').focus(); return;}
  const ok = await ask({title:`批量换话题 · ${TITLE_CTX.nick}`, text:`把「${TITLE_CTX.nick}」所有未发视频话题统一换成 #${tag} 吗？（同名封面同步改，可随时撤销）`, yes:`全部换成 #${tag}`});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'batch_set_topic',nick:TITLE_CTX.nick,tag,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'换话题失败'); return;}
  toast(j.msg||'换话题完成'); $('titleDlg').close(); await loadState(false);
}
async function undoTitleRename(nick, lbl){
  const ok = await ask({title:`撤销改名 · ${nick}`, text:`确认撤销「${lbl||'上次改名'}」，恢复视频和封面原名吗？`, yes:'确认撤销'});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'undo_title_rename',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'撤销失败'); return;}
  toast(j.msg||'已撤销改名'); if($('titleDlg').open) $('titleDlg').close(); await loadState(false);
}
function undoTitleFromDlg(){
  if(!TITLE_CTX) return;
  const a = (STATE?.accounts||[]).find(x=>x.nick===TITLE_CTX.nick);
  undoTitleRename(TITLE_CTX.nick, a?.undo_title_label||'');
}

/* 重名左右对比 */
let DUP_CTX = null, DUP_MODE = 'vid';
async function openDupCompare(id){
  DUP_CTX = {id, data: null}; DUP_MODE = 'vid';
  $('dupCmpTitle').textContent = '⚖ 重名视频对比';
  $('dupVerdict').className = 'dup-verdict';
  $('dupVerdict').textContent = '⏳ 正在定位历史/同批重复视频并比对时长与内容…';
  $('btnDupSyncPlay').hidden = true; $('btnDupMode').textContent = '切换看截帧';
  $('dupGrid').innerHTML = ''; $('dupActs').innerHTML = `<button class="btn" onclick="closeDupCompare()">关闭</button>`;
  $('dupCmpDlg').showModal();
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'get_dup_compare',id,day_iso:STATE?.day_iso})});
  if(!j.ok){ $('dupVerdict').className = 'dup-verdict bad'; $('dupVerdict').textContent = '⚠ ' + (j.err||'定位失败'); return; }
  DUP_CTX.data = j;
  $('dupCmpTitle').textContent = `⚖ 重名对比 · ${j.account}`;
  $('dupVerdict').className = 'dup-verdict ' + (j.tone||'');
  $('dupVerdict').textContent = j.hint || '';
  renderDupGrid();
  $('dupActs').innerHTML = `
    <button class="btn-danger" onclick="dupDoTrash('${id}')">确认重复 · 移走不发</button>
    <button class="btn-primary" onclick="dupDoRename('${id}')">不是同一条 · 改个标题发</button>
    <button class="btn-link" onclick="dupDoForce('${id}')">仍按原名放行</button>
    <div class="spacer"></div>
    <button class="btn" onclick="closeDupCompare()">关闭</button>`;
}
function renderDupGrid(){
  const j = DUP_CTX?.data; if(!j) return;
  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';
  $('btnDupSyncPlay').hidden = !(j.current?.exists && j.matched?.exists && DUP_MODE === 'vid');
  $('btnDupMode').textContent = DUP_MODE === 'vid' ? '切换看截帧' : '切换看视频';
  const makeCol = (side, label, pillCls, info) => {
    const durTxt = fmtDur(info?.dur);
    const meta = [durTxt ? `时长 ${durTxt}` : '', info?.size || '', info?.time ? `发于 ${info.time}` : ''].filter(Boolean).join(' · ');
    let media = `<div style="color:#b4b1a6;font-size:12px;padding:24px;text-align:center">原片文件不在盘里，无法直接播放</div>`;
    if(info?.exists && info?.id){
      media = DUP_MODE === 'vid'
        ? `<video id="dupVid_${side}" controls playsinline src="/board/api/media?id=${info.id}${tokQ}"></video>`
        : `<img src="/board/api/shot?id=${info.id}${tokQ}" alt="截帧">`;
    }
    const pTxt = info?.path || '';
    const pathBar = pTxt ? `<div class="dup-path"><span style="flex:1">${esc(pTxt)}</span><button class="btn-sm" onclick="copyDupPath('${side}')">📍 复制位置</button></div>` : '';
    return `<div class="dup-col"><div class="dup-head"><span class="pill ${pillCls}">${label}</span><span style="font-size:12px;color:#6d6659">${esc(meta)}</span></div><div style="font-size:13px;font-weight:700;word-break:break-all">${esc(info?.title||'')}</div><div class="dup-media">${media}</div>${pathBar}</div>`;
  };
  $('dupGrid').innerHTML = makeCol('L', '今天待发视频', 'acc', j.current) + makeCol('R', j.dup_kind==='batch'?'同批另一条视频':'之前发过的原视频', 'warn', j.matched);
}
function copyDupPath(side){
  const j = DUP_CTX?.data; if(!j) return;
  const info = side === 'L' ? j.current : j.matched;
  const p = (info && (info.folder || info.path)) || '';
  if(p) copyText(p, '已复制所在文件夹路径，粘贴进资源管理器地址栏即可定位');
}
function toggleDupMediaMode(){ DUP_MODE = DUP_MODE==='vid'?'shot':'vid'; renderDupGrid(); }
function syncPlayDup(){
  const vl = $('dupVid_L'), vr = $('dupVid_R'); if(!vl || !vr) return;
  try{ vl.currentTime=0; vr.currentTime=0; vl.play(); vr.play(); }catch(e){}
}
function closeDupCompare(){ $('dupGrid').innerHTML=''; DUP_CTX=null; $('dupCmpDlg').close(); }
async function dupDoTrash(id){ closeDupCompare(); await trashItem(id); }
async function dupDoRename(id){ closeDupCompare(); await renameItem(id); }
async function dupDoForce(id){ closeDupCompare(); await approveItem(id, true); }

/* 自由区间剪辑 */
let TRIM_CTX = null;
function fmtTimeDec(sec){
  const s = Math.max(0, Number(sec)||0), m = Math.floor(s/60), r = (s%60).toFixed(1).padStart(4,'0');
  return `${String(m).padStart(2,'0')}:${r}`;
}
function parseTimeDec(txt, fallback=0){
  const s = String(txt||'').trim().replace(/：/g,':'); if(!s) return fallback;
  if(s.includes(':')){ const ps = s.split(':').map(Number); if(ps.some(isNaN)) return fallback; if(ps.length===2) return ps[0]*60+ps[1]; if(ps.length===3) return ps[0]*3600+ps[1]*60+ps[2]; }
  const n = Number(s); return isNaN(n) ? fallback : n;
}
function updateTrimUI(){
  if(!TRIM_CTX) return;
  const dur = Math.max(0.1, TRIM_CTX.dur||0.1);
  TRIM_CTX.start = Number(Math.max(0, Math.min(TRIM_CTX.start, dur)).toFixed(1));
  TRIM_CTX.end = Number(Math.max(0, Math.min(TRIM_CTX.end, dur)).toFixed(1));
  $('trimStart').value = fmtTimeDec(TRIM_CTX.start);
  $('trimEnd').value = fmtTimeDec(TRIM_CTX.end);
  const lp = Math.max(0, Math.min(100, (TRIM_CTX.start/dur)*100));
  const rp = Math.max(lp, Math.min(100, (TRIM_CTX.end/dur)*100));
  $('trimKeep').style.left = lp + '%'; $('trimKeep').style.width = Math.max(0.5, rp - lp) + '%';
  const keep = TRIM_CTX.end - TRIM_CTX.start, cut = Math.max(0, dur - keep);
  if(keep < 1.0){ $('trimSum').style.color='#c83226'; $('trimSum').textContent='⚠ 保留时长不足 1 秒'; $('btnDoTrim').disabled=true; }
  else if(cut < 0.1){ $('trimSum').style.color='#6d6659'; $('trimSum').textContent=`当前覆盖全片（${keep.toFixed(1)} 秒），请调整起点或终点`; $('btnDoTrim').disabled=true; }
  else { $('trimSum').style.color='#247852'; $('trimSum').textContent=`保留 ${fmtTimeDec(TRIM_CTX.start)} ～ ${fmtTimeDec(TRIM_CTX.end)}（留 ${keep.toFixed(1)}s，剪 ${cut.toFixed(1)}s · 原片自动备份）`; $('btnDoTrim').disabled=false; }
}
function openTrim(id, initStart=0, initEnd=0){
  const v = findVideo(id) || findItem(id) || findOutroItem(id); if(!v) return;
  const dur = Number(v.dur||0);
  TRIM_CTX = {id:v.id, account:v.account, title:v.title, dur, start:Math.max(0, Number(initStart)||0), end:(Number(initEnd)>0?Number(initEnd):dur)};
  $('trimTitle').textContent = `✂ 剪辑：[${v.account}] ${v.title}`;
  $('trimNow').textContent = `00:00.0 / ${fmtTimeDec(dur)}`;
  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';
  $('trimMedia').innerHTML = `<video id="trimVid" controls playsinline src="/board/api/media?id=${v.id}${tokQ}"></video>`;
  const vid = $('trimVid');
  vid.addEventListener('loadedmetadata', ()=>{
    if(vid.duration && isFinite(vid.duration)){
      TRIM_CTX.dur = vid.duration;
      if(TRIM_CTX.end<=0 || TRIM_CTX.end>vid.duration) TRIM_CTX.end = vid.duration;
      if(Number(initEnd)>0 && Number(initEnd)<vid.duration) try{ vid.currentTime = Math.max(0, Number(initEnd)-3); }catch(e){}
      updateTrimUI();
    }
  });
  vid.addEventListener('timeupdate', ()=>{
    const d = vid.duration || TRIM_CTX.dur || 1;
    $('trimNow').textContent = `${fmtTimeDec(vid.currentTime)} / ${fmtTimeDec(d)}`;
    $('trimHead').style.left = Math.max(0, Math.min(100, (vid.currentTime/d)*100)) + '%';
  });
  updateTrimUI(); $('trimDlg').showModal();
}
function closeTrim(){ $('trimMedia').innerHTML=''; TRIM_CTX=null; $('trimDlg').close(); }
function nudgeTrim(which, delta){ if(!TRIM_CTX) return; TRIM_CTX[which]=Math.max(0, Math.min(TRIM_CTX.dur||9999, (TRIM_CTX[which]||0)+delta)); updateTrimUI(); const v=$('trimVid'); if(v) try{ v.currentTime = which==='end'?Math.max(0,TRIM_CTX.end-1.5):TRIM_CTX.start; }catch(e){} }
function setTrimFromCur(which){ const v=$('trimVid'); if(!TRIM_CTX||!v) return; TRIM_CTX[which]=Number((v.currentTime||0).toFixed(1)); updateTrimUI(); }
function seekTrim(which){ const v=$('trimVid'); if(!TRIM_CTX||!v) return; try{ v.currentTime = which==='end'?Math.max(TRIM_CTX.start,TRIM_CTX.end-3):TRIM_CTX.start; v.play(); }catch(e){} }
function resetTrim(){ if(!TRIM_CTX) return; TRIM_CTX.start=0; TRIM_CTX.end=TRIM_CTX.dur||0; updateTrimUI(); }
async function submitTrim(){
  if(!TRIM_CTX) return;
  const {id, title, start, end} = TRIM_CTX;
  const ok = await ask({title:'确认剪辑视频', text:`保留《${title}》的 ${fmtTimeDec(start)} ～ ${fmtTimeDec(end)}（原片自动备份到「结尾原片」文件夹）？`, yes:'开始剪辑'});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'trim_video',id,start,end,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'剪辑失败'); return;}
  toast(j.msg||'已开始剪辑'); closeTrim(); await loadState(false);
}

/* 教育封面 9:16 & 2.35:1 调框 */
let COV_LIST = [], COV_IDX = 0, COV_DATA = null, COV_EDITORS = [];
function openAccountCovers(nick){
  const a = (STATE?.accounts||[]).find(x=>x.nick===nick); if(!a) return;
  const vs = (a.videos||[]).filter(v=>v.has_cover);
  if(!vs.length){toast('当前还没有配好无字封面(.png)的视频'); return;}
  COV_LIST = vs; const u = vs.findIndex(v=>!v.cover_adjusted); COV_IDX = u>=0?u:0;
  loadCoverAt(COV_IDX); $('covDlg').showModal();
}
function openCoverById(nick, id){
  const a = (STATE?.accounts||[]).find(x=>x.nick===nick); if(!a) return;
  const vs = (a.videos||[]).filter(v=>v.has_cover);
  if(!vs.length){toast('该视频暂无无字封面(.png)'); return;}
  COV_LIST = vs; const i = vs.findIndex(v=>v.id===id); COV_IDX = i>=0?i:0;
  loadCoverAt(COV_IDX); $('covDlg').showModal();
}
function stepCover(delta){ const ni = COV_IDX + delta; if(ni<0 || ni>=COV_LIST.length) return; COV_IDX = ni; loadCoverAt(COV_IDX); }
function closeCover(){ COV_EDITORS=[]; COV_DATA=null; $('covDlg').close(); }
async function loadCoverAt(idx){
  const v = COV_LIST[idx]; if(!v) return;
  $('covTitle').textContent = `[${v.account}] ${v.title}`;
  $('covPos').textContent = `${idx+1} / ${COV_LIST.length}`;
  $('btnCovPrev').disabled = idx <= 0; $('btnCovNext').disabled = idx >= COV_LIST.length - 1;
  $('btnCovSaveNext').textContent = idx >= COV_LIST.length - 1 ? '保存并关闭' : '保存并看下一条';
  $('covWhy').textContent = '正在加载封面和裁框位置…'; $('covGrid').innerHTML = ''; COV_EDITORS = [];
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'get_cover_info',id:v.id,day_iso:STATE?.day_iso})});
  if(!j.ok){ $('covWhy').textContent = '⚠ ' + (j.err||'封面加载失败'); return; }
  COV_DATA = j;
  $('covWhy').textContent = (j.adjusted ? '✓ 已手动调过 · ' : '自动居中 · ') + (j.why || '按住白框拖动调整 9:16 和 2.35:1 裁框');
  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';
  $('covGrid').innerHTML = (j.specs||[]).map((sp, i)=>`<div class="cov-card"><div style="display:flex;align-items:center;justify-content:space-between"><strong style="font-size:13px">${esc(sp.label)} ${sp.label==='9:16'?'竖屏封面':'横幅封面'}</strong><span class="pill ${sp.is_manual?'ok':''}" id="covTag_${i}">${sp.is_manual?'已手动调过':'默认居中'}</span></div><div class="cov-stage"><canvas id="covCv_${i}"></canvas></div></div>`).join('');
  (j.specs||[]).forEach((sp, i)=>{
    const cv = $('covCv_' + i), img = new Image(); img.crossOrigin = 'anonymous';
    const ed = {spec:sp, cv, img, tx:sp.box[0], ty:sp.box[1], bw:sp.box[2], bh:sp.box[3], scale:1, dirty:false, drag:null};
    COV_EDITORS.push(ed);
    const draw = ()=>{
      const ctx = cv.getContext('2d'), W = cv.width, H = cv.height, s = ed.scale;
      ctx.clearRect(0,0,W,H); ctx.drawImage(img,0,0,W,H);
      ctx.fillStyle = 'rgba(0,0,0,0.58)';
      const x = ed.tx*s, y = ed.ty*s, w = ed.bw*s, h = ed.bh*s;
      ctx.fillRect(0,0,W,y); ctx.fillRect(0,y+h,W,H-(y+h)); ctx.fillRect(0,y,x,h); ctx.fillRect(x+w,y,W-(x+w),h);
      if(sp.ratio >= 2){ ctx.save(); ctx.strokeStyle='rgba(245,158,11,0.8)'; ctx.setLineDash([5,4]); ctx.lineWidth=1.5; ctx.beginPath(); ctx.moveTo(x,y+h*0.72); ctx.lineTo(x+w,y+h*0.72); ctx.stroke(); ctx.restore(); }
      ctx.strokeStyle = ed.dirty ? '#247852' : '#ffffff'; ctx.lineWidth = 2.5; ctx.strokeRect(x+1,y+1,Math.max(1,w-2),Math.max(1,h-2));
    };
    img.onload = ()=>{ const sc = Math.min(410/sp.img_w, 340/sp.img_h, 1); ed.scale=sc; cv.width=Math.max(120,Math.round(sp.img_w*sc)); cv.height=Math.max(100,Math.round(sp.img_h*sc)); draw(); };
    img.src = `/board/api/cover?id=${v.id}&v=${sp.use_vcover?1:0}${tokQ}&_t=${Date.now()}`;
    const ptOf = e => { const r=cv.getBoundingClientRect(), c=e.touches?e.touches[0]:e; return {x:(c.clientX-r.left)*(cv.width/r.width), y:(c.clientY-r.top)*(cv.height/r.height)}; };
    const onDown = e => { e.preventDefault(); const p=ptOf(e); ed.drag={px:p.x,py:p.y,tx0:ed.tx,ty0:ed.ty}; };
    const onMove = e => { if(!ed.drag) return; e.preventDefault(); const p=ptOf(e); ed.tx=Math.max(0,Math.min(sp.img_w-ed.bw,ed.drag.tx0+(p.x-ed.drag.px)/ed.scale)); ed.ty=Math.max(0,Math.min(sp.img_h-ed.bh,ed.drag.ty0+(p.y-ed.drag.py)/ed.scale)); ed.dirty=true; const tag=$('covTag_'+i); if(tag){tag.textContent='已拖动（待保存）';tag.className='pill warn';} draw(); };
    const onUp = () => { ed.drag = null; };
    cv.addEventListener('mousedown', onDown); window.addEventListener('mousemove', onMove); window.addEventListener('mouseup', onUp);
    cv.addEventListener('touchstart', onDown, {passive:false}); cv.addEventListener('touchmove', onMove, {passive:false}); cv.addEventListener('touchend', onUp);
  });
}
async function saveCover(goNext){
  if(!COV_DATA || !COV_EDITORS.length) return;
  const boxes = {};
  COV_EDITORS.forEach(ed=>{ boxes[ed.spec.rkey] = [Number(((ed.tx+ed.bw/2)/ed.spec.img_w).toFixed(4)), Number(((ed.ty+ed.bh/2)/ed.spec.img_h).toFixed(4))]; });
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'save_cover_box',id:COV_DATA.id,boxes,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'保存失败'); return;}
  toast(j.msg||'已保存封面位置');
  if(COV_LIST[COV_IDX]) COV_LIST[COV_IDX].cover_adjusted = true;
  await loadState(false);
  if(goNext){ if(COV_IDX < COV_LIST.length - 1){ COV_IDX++; await loadCoverAt(COV_IDX); } else closeCover(); } else await loadCoverAt(COV_IDX);
}
async function resetCoverBox(){
  if(!COV_DATA) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'save_cover_box',id:COV_DATA.id,reset:true,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'恢复失败'); return;}
  toast(j.msg||'已恢复默认自动居中');
  if(COV_LIST[COV_IDX]) COV_LIST[COV_IDX].cover_adjusted = false;
  await loadState(false); await loadCoverAt(COV_IDX);
}

/* 后台异常 */
async function scanAnomalies(force=false){
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'scan_anomalies',force:!!force,include_covers:true,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'查询后台异常失败'); return;}
  toast(j.msg||'正在查询后台异常…'); await loadState(false);
}
async function notifyAnomaly(id){
  const it = findAnomaly(id); if(!it) return;
  const isCov = (it.kind==='black' || it.kind==='blur');
  const ok = await ask({
    title: isCov ? `通知处理异常封面 · ${it.nick}` : `通知处理卡住视频 · ${it.nick}`,
    head: isCov ? `《${it.title}》` : `《${it.title}》（${it.badge}）`,
    text: isCov ? '确认通知发布人员为这条视频更换清晰封面吗？' : '这条视频发布已超过 2 小时仍未完成，确认通知发布人员处理吗？',
    yes: '通知发布处理', no: '先不', slide: true, tone: isCov ? '' : 'ok'
  });
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'notify_anomaly',id,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'通知失败'); return;}
  toast(j.msg||'已通知发布处理'); if($('anomImgDlg').open) $('anomImgDlg').close(); await loadState(false);
}
function openAnomImg(id){
  const it = findAnomaly(id); if(!it) return;
  $('anomImgTitle').textContent = `[${it.nick}] ${it.title}`;
  $('anomImgBadge').textContent = it.badge; $('anomImgBadge').className = 'pill ' + (it.tone||'warn');
  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';
  const cards = [];
  if(it.has_bad_img) cards.push(`<div class="anom-imgbox"><strong style="font-size:12px;color:#c83226">当前异常封面</strong><img src="/board/api/anomaly_img?id=${it.id}&which=bad${tokQ}&_t=${Date.now()}" alt="当前封面"></div>`);
  if(it.has_new_img) cards.push(`<div class="anom-imgbox"><strong style="font-size:12px;color:#247852">准备替换的清晰封面</strong><img src="/board/api/anomaly_img?id=${it.id}&which=new${tokQ}&_t=${Date.now()}" alt="清晰封面"></div>`);
  $('anomImgGrid').innerHTML = cards.join('') || '<div style="color:#6d6659;padding:20px">暂无封面预览图</div>';
  const actBtn = it.job_status === 'working' ? `<span class="pill acc">⏳ 已通知处理…</span>` : `<button class="btn-primary" onclick="notifyAnomaly('${it.id}')">通知发布</button>`;
  $('anomImgActs').innerHTML = `${actBtn}<button class="btn" onclick="$('anomImgDlg').close()">关闭</button>`;
  $('anomImgDlg').showModal();
}

/* 事件绑定 */
$('btnLogin').onclick = doLogin;
$('pinInput').addEventListener('keydown', e=>{ if(e.key==='Enter') doLogin(); });
$('btnScanAnom').onclick = ()=>scanAnomalies(false);
$('btnRefresh').onclick = ()=>{ toast('正在刷新…'); loadState(true); };
$('btnCopySum').onclick = ()=>{ if(STATE?.copy_text) copyText(STATE.copy_text, '已复制今日汇总'); };
$('btnLogout').onclick = ()=>{
  TOKEN = ''; localStorage.removeItem('lb_tok');
  document.cookie = 'lb_tok=; Path=/board; Max-Age=0';
  $('pinInput').value = ''; showLogin('请输入其他角色访问口令');
};
$('viewTabs').onclick = e=>{ const b = e.target.closest('.vtab'); if(b && b.dataset.v) setView(b.dataset.v); };
$('btnAnomDrawer').onclick = ()=>{ ANOM_OPEN = !ANOM_OPEN; render(); };
$('filmFilterBar').onclick = e=>{ const b = e.target.closest('.fpill'); if(b && b.dataset.f){ FLT_A = b.dataset.f; if(FLT_A==='anomalies') ANOM_OPEN=true; renderFilmstrip(); } };
$('searchB').oninput = e=>{ QUERY = e.target.value; $('searchA').value = QUERY; renderCorkboard(); };
$('searchA').oninput = e=>{ QUERY = e.target.value; $('searchB').value = QUERY; renderFilmstrip(); };
$('tabVid').onclick = ()=>showPrevTab('vid');
$('tabShot').onclick = ()=>showPrevTab('shot');
$('btnSeekEnd').onclick = ()=>{ const v=$('prevVid'); if(v && v.duration>8) v.currentTime=Math.max(0,v.duration-8); };
$('prevDlg').addEventListener('cancel', ()=>{$('prevMedia').innerHTML='';});
$('trimDlg').addEventListener('cancel', ()=>{$('trimMedia').innerHTML=''; TRIM_CTX=null;});
$('dupCmpDlg').addEventListener('cancel', ()=>{$('dupGrid').innerHTML=''; DUP_CTX=null;});
['prevDlg','trimDlg','covDlg','anomImgDlg','titleDlg','dupCmpDlg'].forEach(id=>{
  $(id)?.addEventListener('close', ()=>setTimeout(maybeAutoReload, 150));
});
$('trimStart').addEventListener('change', ()=>{ if(TRIM_CTX){ TRIM_CTX.start=parseTimeDec($('trimStart').value, TRIM_CTX.start); updateTrimUI(); } });
$('trimEnd').addEventListener('change', ()=>{ if(TRIM_CTX){ TRIM_CTX.end=parseTimeDec($('trimEnd').value, TRIM_CTX.end); updateTrimUI(); } });
window.addEventListener('keydown', e=>{
  if(e.target && ['INPUT','TEXTAREA'].includes(e.target.tagName)) return;
  if(anyModalOpen() || STATE?.role !== 'leader') return;
  if(e.key === '1') setView('b');
  else if(e.key === '2') setView('a');
  else if(e.key === '3') setView('c');
});

(async()=>{
  if(!TOKEN){ showLogin(); return; }
  try{
    await loadState(false);
    $('app').hidden = false;
    startPoll();
  }catch(e){ showLogin(); }
})();
</script>
</body>
</html>
"""


def board_version() -> str:
    """返回当前看板网页内容指纹，服务端更新重启后浏览器轮询到版本号变化会自动无感刷新。"""
    return hashlib.sha256(BOARD_HTML.encode("utf-8")).hexdigest()[:12]


def rendered_board_html() -> str:
    """注入当前页面版本号，供 /board 响应输出。"""
    return BOARD_HTML.replace("__BOARD_VER__", board_version(), 1)
