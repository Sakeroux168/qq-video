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
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from typing import Any, Callable

from . import (
    aiconf,
    apiacc,
    apisrc,
    aplog,
    audiocheck,
    dimcache,
    dupok,
    folder_intent as FI,
    folders,
    longcheck,
    outrocheck,
    plan,
    sharedsync,
    topic,
    vertical,
    wmstore,
    worker_hub,
)
from .config import bj_now, data_dir
from .records import pkey

_NOWIN = 0x08000000 if os.name == "nt" else 0
_LOCK = threading.RLock()
_LOCAL_FF_SEM = threading.Semaphore(2)              # 本机 FFmpeg 最多 2 路，其余全部自动分流给在线子端并行跑
_MEDIA_MAP: dict[str, dict[str, Any]] = {}          # vid_id -> {path, account, title, dur, shot, kind, day_iso}
_SCAN_CACHE: dict[str, Any] = {"ts": 0.0, "day": "", "data": None}
_SCAN_COOLDOWN = 12.0                               # 组长手动刷新冷却秒数，防狂点打满磁盘/CPU
_BOARD_RUNNING: dict[str, dict[str, Any]] = {}      # 本模块正在后台发布的账号 -> {stage, detail, started_at}
_BOARD_CHECKING: dict[str, dict[str, Any]] = {}     # 本模块正在后台质检的账号 -> {done, total, detail, started_at}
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


def verify_pin(st, pin: str) -> bool:
    want = ensure_pin(st)
    got = str(pin or "").strip()
    return bool(want and got and hmac.compare_digest(want, got))


def verify_token(st, token: str) -> bool:
    want = make_token(ensure_pin(st))
    got = str(token or "").strip()
    return bool(want and got and hmac.compare_digest(want, got))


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
    new_media: dict[str, dict[str, Any]] = {}
    unchecked_cnt = 0
    has_vision_key = bool(aiconf.vision(st).key)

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

        if not v_checked:
            unchecked_cnt += 1

        primary = v_issues[0] if v_issues else None
        new_media[vid] = {
            "path": v.path, "account": nick, "title": v.title, "dur": dur_f,
            "shot": (primary["shot"] if primary else ""), "kind": (primary["kind"] if primary else ""),
            "day_iso": day_iso,
        }
        badge_str = " / ".join(dict.fromkeys(x["badge"] for x in v_issues)) if v_issues else ""
        all_videos_out.append({
            "id": vid,
            "account": nick,
            "title": v.title,
            "dur": round(dur_f, 1),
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
                "can_approve": ("corrupt" not in all_kinds),
                "can_rename": ("dup" in all_kinds),
                "can_trash": True,
                "seek_end": ("outro" in all_kinds),
            })
        else:
            ready_vs.append(v)

    return {
        "videos": videos,
        "ready_videos": ready_vs,
        "all_videos": all_videos_out,
        "issues": issues,
        "unchecked_count": unchecked_cnt,
        "has_wait_dir": has_wait_dir,
        "wait_labels": wait_labels,
        "media": new_media,
    }


def get_state(st, rec, day_iso: str = "", force_scan: bool = False) -> dict[str, Any]:
    """构建组长看板完整 JSON 状态（含 5 个圆环 + 各账号实时状态与 5 类硬伤清单）。"""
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
    roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
    ff = vertical.ffmpeg_path()

    if cached_scan is None:
        folder_map = apisrc.account_folder_list(roots, set(enabled_api.keys()) or None)
        scanned: dict[str, dict[str, Any]] = {}
        merged_media: dict[str, dict[str, Any]] = {}
        for nick in enabled_api:
            # 正在发布中的账号跳过扫描，减轻磁盘占用
            if nick in running:
                scanned[nick] = {"videos": [], "ready_videos": [], "issues": [], "has_wait_dir": False, "wait_labels": [], "media": {}}
                continue
            sc = _scan_account_videos(st, rec, nick, md, day_iso, roots, folder_map.get(nick) or [], ff, allow_probe=force_scan)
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
    accounts_out: list[dict[str, Any]] = []

    for cat, nick, quota, sent in s.get("accounts") or []:
        is_api_acc = nick in enabled_api
        rq = int(rule_map.get(nick, max(0, quota - int(ex_map.get(nick, 0)))))
        is_free = nick in free_set
        run_info = running.get(nick)
        chk_info = checking_map.get(nick)
        sc = cached_scan.get(nick) or {}
        issues = list(sc.get("issues") or []) if is_api_acc else []
        all_vids = list(sc.get("all_videos") or []) if is_api_acc else []
        ready_cnt = len(sc.get("ready_videos") or []) if is_api_acc else 0
        total_local = len(sc.get("videos") or []) if is_api_acc else 0
        unchecked_cnt = int(sc.get("unchecked_count") or 0) if is_api_acc else 0
        has_wait = bool(sc.get("has_wait_dir"))
        can_check = False
        chk_prog = None

        if run_info:
            state = "running"
            badge = "正在发布中"
            tone = "acc"
            detail = "发布人员正在发布这个号的视频，暂时不能检查和修改"
            can_release = False
            can_check = False
            issues = []                               # 正在发的彻底锁死，不露操作按钮也不予检查
            all_vids = []
        elif chk_info:
            state = "checking"
            c_done = int(chk_info.get("done") or 0)
            c_tot = max(1, int(chk_info.get("total") or 1))
            badge = f"检查中 {c_done}/{c_tot}"
            tone = "acc"
            detail = str(chk_info.get("detail") or f"正在逐条检查（已完成 {c_done}/{c_tot} 条），查完自动显示结果…")
            can_release = False
            can_check = False
            issues = []                               # 检查未完先锁住修改按钮，查完自动弹出完整问题清单
            all_vids = []
            chk_prog = {
                "done": c_done,
                "total": c_tot,
                "current": str(chk_info.get("current") or ""),
                "steps": [dict(x) for x in (chk_info.get("steps") or [])],
            }
        elif quota > 0 and sent >= quota and not is_free:
            state = "done"
            badge = "已发满 ✓"
            tone = "ok"
            detail = f"今日已完成 {sent}/{rq} 条"
            can_release = False
        elif not is_api_acc:
            state = "edu"
            badge = "已发满 ✓" if (quota > 0 and sent >= quota) else f"今日 {sent}/{rq or '-'}"
            tone = "ok" if (quota > 0 and sent >= quota) else ""
            detail = "教育号（发布人员统一发布）"
            can_release = False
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
            if unchecked_cnt > 0:
                badge = f"待检查 {total_local} 条"
                tone = "acc"
                detail = f"今日素材共 {total_local} 条，点「开始检查」核查：损坏、重名、超长、无声、片尾求关注"
                can_check = True
            else:
                badge = f"已查完 · {ready_cnt} 条"
                tone = "ok"
                detail = f"✓ {ready_cnt} 条已查完无问题，点右侧「已检查，可发」立即安排发布"
            can_release = True
        else:
            state = "empty"
            badge = "素材未到位"
            tone = ""
            detail = "今天文件夹还没放新视频"
            can_release = False

        accounts_out.append({
            "cat": cat,
            "nick": nick,
            "is_api": is_api_acc,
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
            "issue_count": len(issues),
            "issues": issues,
            "videos": all_vids,
            "can_check": can_check,
            "can_release": can_release,
            "check_progress": chk_prog,
        })

    # 排序：有硬伤的 → 检查中 → 发布中 → 待审核/待发 → 素材未到位 → 已发满沉底
    st_rank = {"issues": 0, "checking": 1, "running": 2, "waiting": 3, "ready": 4, "edu": 5, "empty": 6, "done": 7}
    accounts_out.sort(key=lambda x: (st_rank.get(x["state"], 9), x["cat"], x["nick"]))

    return {
        "ok": True,
        "day_iso": day_iso,
        "md": md,
        "now": bj_now().strftime("%H:%M:%S"),
        "any_checking": bool(checking_map),
        "any_running": bool(running),
        "rings": rings,
        "copy_text": copy_text,
        "accounts": accounts_out,
        "counts": {
            "all": len(accounts_out),
            "issues": sum(1 for a in accounts_out if a["state"] == "issues"),
            "waiting": sum(1 for a in accounts_out if a["state"] in ("waiting", "ready", "checking")),
            "running": sum(1 for a in accounts_out if a["state"] == "running"),
            "done": sum(1 for a in accounts_out if a["state"] == "done"),
        },
    }


def invalidate_cache():
    with _LOCK:
        _SCAN_CACHE["ts"] = 0.0
        _SCAN_CACHE["data"] = None


# ---------------- 组长操作执行（全部写入留痕日志） ----------------

def handle_action(st, rec, body: dict) -> dict[str, Any]:
    action = str(body.get("action") or "").strip()
    day_iso, md = _today_iso_and_md(str(body.get("day_iso") or ""))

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
        if nick in _all_running(st):
            return {"ok": False, "err": f"「{nick}」发布人员正在发布中，暂时不能改名"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在检查中，请等几秒查完再改名"}
        if new_title == old_title:
            return {"ok": False, "err": "新标题和原标题一样，请修改几个字"}
        from . import autopilot as AP
        new_path, err = AP._safe_rename_video_and_sidecars(path, new_title)
        if not new_path:
            return {"ok": False, "err": f"改名失败：{err or '文件被占用或重名'}"}
        aplog.write("组长看板", f"组长改名：《{old_title}》→《{new_title}》", level="INFO", account=nick, day_iso=day_iso)
        invalidate_cache()
        _notify_mutated()
        return {"ok": True, "msg": f"已改名为《{new_title[:24]}》"}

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
        enabled_api = {a["nick"]: a for a in (apiacc.load() or []) if a.get("enabled", True)}
        if nick not in enabled_api:
            return {"ok": False, "err": f"「{nick}」暂不支持看板在线检查"}
        roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
        fmap = apisrc.account_folder_list(roots, {nick})
        sc = _scan_account_videos(st, rec, nick, md, day_iso, roots, fmap.get(nick) or [], vertical.ffmpeg_path(), allow_probe=False)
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
        if nick in _all_running(st):
            return {"ok": True, "already_running": True, "msg": f"「{nick}」已在发布中"}
        if _is_checking(nick):
            return {"ok": False, "err": f"「{nick}」正在检查中，请等几秒查完再点可发"}
        # 重新快速扫描该号今日无硬伤视频（含待审核目录）
        enabled_api = {a["nick"]: a for a in (apiacc.load() or []) if a.get("enabled", True)}
        if nick not in enabled_api:
            return {"ok": False, "err": f"「{nick}」暂不支持看板直接发布"}
        roots = list(st.get("api_roots") or apisrc.DEFAULT_ROOTS)
        fmap = apisrc.account_folder_list(roots, {nick})
        sc = _scan_account_videos(st, rec, nick, md, day_iso, roots, fmap.get(nick) or [], vertical.ffmpeg_path(), allow_probe=False)
        ready_vs = sc["ready_videos"]
        if not ready_vs:
            return {"ok": False, "err": f"「{nick}」目前没有可发的无问题视频（有问题的请先放行或等剪辑修改）"}

        aplog.write("组长看板", f"组长点「已检查，可发」：立即触发发布「{nick}」（{len(ready_vs)} 条无硬伤视频）", level="INFO", account=nick, day_iso=day_iso)

        with _LOCK:
            trig = _RUNTIME_HOOKS.get("trigger_publish")
        if trig is not None:
            ok, msg = trig(nick, ready_vs, day_iso)
            invalidate_cache()
            return {"ok": bool(ok), "msg": msg}

        # 兜底：无主窗口回调时直接后台线程调用 autopilot.run
        _spawn_direct_release(st, rec, nick, ready_vs, day_iso)
        invalidate_cache()
        return {"ok": True, "msg": f"已启动发布「{nick}」（{len(ready_vs)} 条）"}

    return {"ok": False, "err": f"不支持的操作：{action}"}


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


def _spawn_direct_release(st, rec, nick: str, ready_vs: list, day_iso: str):
    from . import autopilot as AP
    with _LOCK:
        _BOARD_RUNNING[nick] = {"stage": "发布中", "detail": f"组长放行，正在发布 {len(ready_vs)} 条…", "started_at": time.time()}
    _emit_release_event("start", nick, {"count": len(ready_vs), "day_iso": day_iso})

    def _run():
        rep = None
        err_s = ""
        try:
            def _on_prog(msg: str):
                with _LOCK:
                    if nick in _BOARD_RUNNING:
                        _BOARD_RUNNING[nick]["detail"] = str(msg or "")[:60]

            rep = AP.run(
                st, rec,
                day=day_iso,
                accounts=[nick],
                explicit_videos=ready_vs,
                on_progress=_on_prog,
            )
        except Exception as e:
            err_s = str(e)
            aplog.write("组长看板", f"「{nick}」后台发布异常：{e}", level="ERROR", account=nick, day_iso=day_iso)
        finally:
            with _LOCK:
                _BOARD_RUNNING.pop(nick, None)
            invalidate_cache()
            _emit_release_event("done", nick, {"report": rep, "error": err_s, "day_iso": day_iso})
            _notify_mutated()

    threading.Thread(target=_run, daemon=True, name=f"board_pub_{nick}").start()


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
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>今日发布进度看板</title>
<style>
:root{
  --bg:#f4f6fa;--card:#ffffff;--card2:#f8fafc;--line:#e2e8f0;--tx:#111318;--mu:#4b5260;--dim:#64748b;
  --acc:#2563eb;--acc-bg:#eff6ff;--acc-btn:#2563eb;--ok:#16a34a;--ok-bg:#f0fdf4;
  --warn:#d97706;--warn-bg:#fffbeb;--bad:#dc2626;--bad-bg:#fef2f2;--track:#e2e8f0;--shadow:0 4px 16px rgba(15,23,42,.06);
}
[data-theme="dark"]{
  --bg:#0d1321;--card:#131b2e;--card2:#182238;--line:#24314d;--tx:#f1f5f9;--mu:#9fb0cc;--dim:#7c90b2;
  --acc:#3b82f6;--acc-bg:rgba(59,130,246,.16);--acc-btn:#2563eb;--ok:#22c55e;--ok-bg:rgba(34,197,94,.14);
  --warn:#f59e0b;--warn-bg:rgba(245,158,11,.15);--bad:#ef4444;--bad-bg:rgba(239,68,68,.15);--track:#23304c;--shadow:0 6px 24px rgba(0,0,0,.35);
}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Microsoft YaHei","PingFang SC",sans-serif;min-height:100vh}
button{font:inherit;cursor:pointer;border:none;outline:none;transition:all .18s cubic-bezier(.2,.7,.2,1)}
button:disabled{opacity:.45;cursor:not-allowed}
.wrap{max-width:1240px;margin:0 auto;padding:18px 20px 40px}
.topbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:16px}
.title{font-size:20px;font-weight:700;letter-spacing:.2px}
.meta{font-size:12px;color:var(--mu)}
.spacer{flex:1}
.btn{padding:7px 14px;border-radius:999px;background:var(--card);color:var(--tx);border:1px solid var(--line);font-size:13px}
.btn:hover:not(:disabled){border-color:var(--acc);color:var(--acc)}
.btn-primary{padding:8px 16px;border-radius:999px;background:var(--acc-btn);color:#fff;font-weight:600;font-size:13px}
.btn-primary:hover:not(:disabled){filter:brightness(1.1)}
.btn-ok{padding:6px 12px;border-radius:999px;background:var(--ok-bg);color:var(--ok);border:1px solid var(--ok);font-size:12px;font-weight:600}
.btn-ok:hover:not(:disabled){background:var(--ok);color:#fff}
.btn-warn{padding:6px 12px;border-radius:999px;background:var(--warn-bg);color:var(--warn);border:1px solid var(--warn);font-size:12px;font-weight:600}
.btn-danger{padding:8px 16px;border-radius:999px;background:var(--bad);color:#fff;font-weight:600;font-size:13px}
.btn-sm{padding:5px 10px;border-radius:8px;background:var(--card2);color:var(--tx);border:1px solid var(--line);font-size:12px}
.btn-sm:hover:not(:disabled){border-color:var(--acc);color:var(--acc)}
.btn-link{background:none;color:var(--acc);padding:4px 6px;font-size:12px}
.btn-link:hover{text-decoration:underline}

/* 5 个圆环卡片 */
.rings{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:16px}
@media(max-width:960px){.rings{grid-template-columns:repeat(2,1fr)}}
.ring-card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;display:flex;align-items:center;gap:14px;box-shadow:var(--shadow)}
.ring-card svg{flex-shrink:0}
.ring-lbl{font-size:13px;color:var(--mu);margin-bottom:2px}
.ring-val{font-size:24px;font-weight:700;line-height:1.15;letter-spacing:-.3px}
.ring-val.ok{color:var(--ok)}.ring-val.warn{color:var(--warn)}
.ring-sub{font-size:12px;color:var(--mu);margin-top:3px}

/* 筛选条 */
.toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.seg{display:inline-flex;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:3px;gap:2px}
.seg button{padding:5px 12px;border-radius:7px;background:transparent;color:var(--mu);font-size:12px;font-weight:600}
.seg button.on{background:var(--acc-btn);color:#fff}
.search{padding:7px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--tx);font-size:13px;min-width:190px}
.search:focus{border-color:var(--acc);outline:none}
.pill{display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:600;background:var(--card2);color:var(--mu)}
.pill.acc{background:var(--acc-bg);color:var(--acc)}.pill.ok{background:var(--ok-bg);color:var(--ok)}
.pill.warn{background:var(--warn-bg);color:var(--warn)}.pill.bad{background:var(--bad-bg);color:var(--bad)}

/* 账号卡片网格 */
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
@media(max-width:860px){.grid{grid-template-columns:1fr}}
.acc-card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;display:flex;flex-direction:column;gap:10px;box-shadow:var(--shadow)}
.acc-card.done{opacity:.72}
.acc-card.issues{border-color:var(--warn)}
.acc-card.running,.acc-card.checking{border-color:var(--acc)}
.chk-box{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.chk-hdr{display:flex;align-items:center;justify-content:space-between;font-size:12px;color:var(--acc);font-weight:600}
.chk-steps{display:flex;flex-wrap:wrap;gap:6px}
.chk-pill{font-size:11px;font-weight:600;padding:3px 9px;border-radius:999px;background:var(--card);border:1px solid var(--line);color:var(--mu)}
.chk-pill.doing{background:var(--acc-bg);border-color:var(--acc);color:var(--acc)}
.chk-pill.ok{background:var(--ok-bg);border-color:transparent;color:var(--ok)}
.chk-pill.warn{background:var(--warn-bg);border-color:transparent;color:var(--warn)}
.chk-cur{font-size:11px;color:var(--mu);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.vlist{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:8px 10px;display:flex;flex-direction:column;gap:6px;max-height:280px;overflow:auto}
.vrow{display:flex;align-items:center;gap:8px;font-size:12px;padding:5px 7px;border-radius:7px;background:var(--card);border:1px solid var(--line)}
.vrow-t{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.acc-head{display:flex;align-items:center;gap:10px}
.avatar{width:34px;height:34px;border-radius:50%;background:var(--acc-bg);color:var(--acc);display:flex;align-items:center;justify-content:center;font-weight:700;font-size:14px;flex-shrink:0}
.acc-name{font-size:15px;font-weight:700}
.acc-cat{font-size:11px;color:var(--dim);margin-left:6px}
.acc-detail{font-size:12px;color:var(--mu);margin-top:2px}
.prog-row{display:flex;align-items:center;gap:10px}
.prog-track{flex:1;height:7px;border-radius:99px;background:var(--track);overflow:hidden}
.prog-fill{height:100%;border-radius:99px;background:var(--acc);transition:width .4s}
.prog-fill.ok{background:var(--ok)}.prog-fill.warn{background:var(--warn)}
.prog-num{font-size:12px;color:var(--mu);font-weight:600;min-width:56px;text-align:right}

/* 问题视频明细 */
.issue-box{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.issue-hdr{display:flex;align-items:center;justify-content:space-between;font-size:12px;color:var(--warn);font-weight:600}
.issue-item{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:9px 11px;display:flex;flex-direction:column;gap:6px}
.issue-top{display:flex;align-items:flex-start;gap:7px}
.issue-title{font-size:13px;font-weight:600;word-break:break-all;flex:1}
.issue-desc{font-size:12px;color:var(--mu)}
.issue-acts{display:flex;align-items:center;gap:6px;flex-wrap:wrap}

/* 登录屏 */
.login-mask{position:fixed;inset:0;background:var(--bg);display:flex;align-items:center;justify-content:center;z-index:50;padding:20px}
.login-card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:28px 26px;width:100%;max-width:360px;box-shadow:var(--shadow);text-align:center}
.login-card h2{margin:0 0 6px;font-size:19px}
.login-card p{margin:0 0 18px;font-size:13px;color:var(--mu)}
.pin-in{width:100%;padding:11px 14px;border-radius:10px;border:1px solid var(--line);background:var(--card2);color:var(--tx);font-size:18px;text-align:center;letter-spacing:6px;margin-bottom:12px}
.pin-in:focus{border-color:var(--acc);outline:none}
.err-txt{color:var(--bad);font-size:12px;min-height:18px;margin-bottom:8px}

/* 弹窗 & 预览 */
dialog{border:1px solid var(--line);border-radius:14px;background:var(--card);color:var(--tx);padding:18px 20px;max-width:92vw;box-shadow:var(--shadow)}
dialog::backdrop{background:rgba(0,0,0,.6)}
.dlg-confirm{width:420px}
.dlg-head{color:var(--bad);font-weight:700;margin:6px 0 8px;font-size:13px}
.dlg-row{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}
.dlg-prev{width:760px}
.prev-tabs{display:flex;gap:8px;margin:10px 0}
.prev-media{background:#000;border-radius:10px;overflow:hidden;display:flex;align-items:center;justify-content:center;min-height:320px;max-height:62vh}
.prev-media video,.prev-media img{max-width:100%;max-height:62vh;display:block}
.toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);background:#111827;color:#fff;padding:9px 18px;border-radius:999px;font-size:13px;box-shadow:0 8px 24px rgba(0,0,0,.35);z-index:99;opacity:0;pointer-events:none;transition:opacity .25s}
.toast.show{opacity:1}
</style>
</head>
<body>

<div class="login-mask" id="loginMask" hidden>
  <div class="login-card">
    <h2>今日发布进度看板</h2>
    <p>请输入访问口令（本浏览器输一次自动记住）</p>
    <input class="pin-in" id="pinInput" type="password" inputmode="numeric" maxlength="12" placeholder="••••" autocomplete="off">
    <div class="err-txt" id="loginErr"></div>
    <button class="btn-primary" id="btnLogin" style="width:100%">进入看板</button>
  </div>
</div>

<div class="wrap" id="app" hidden>
  <div class="topbar">
    <div>
      <div class="title">今日发布进度看板 <span class="pill acc" id="dayBadge">今天</span></div>
      <div class="meta" id="syncMeta">连接中…</div>
    </div>
    <div class="spacer"></div>
    <button class="btn" id="btnRefresh">刷新检查</button>
    <button class="btn-primary" id="btnCopySum">复制今日汇总</button>
    <button class="btn" id="btnTheme">浅色 / 深色</button>
  </div>

  <div class="rings" id="rings"></div>

  <div class="toolbar">
    <div class="seg" id="segBar">
      <button class="on" data-f="all">全部</button>
      <button data-f="issues">待核对问题</button>
      <button data-f="waiting">待放行</button>
      <button data-f="running">发布中</button>
      <button data-f="done">已发满</button>
    </div>
    <label style="display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--mu);cursor:pointer">
      <input type="checkbox" id="chkUndone"> 只看未发满
    </label>
    <input class="search" id="searchBox" placeholder="搜账号或标题…" style="margin-left:auto">
  </div>

  <div class="grid" id="accGrid"></div>
</div>

<dialog id="prevDlg" class="dlg-prev">
  <div style="display:flex;align-items:center;gap:8px">
    <strong id="prevTitle" style="font-size:15px;flex:1;word-break:break-all"></strong>
    <span class="pill warn" id="prevBadge"></span>
  </div>
  <div id="prevDesc" style="font-size:12px;color:var(--mu);margin-top:4px"></div>
  <div class="prev-tabs">
    <button class="btn-sm" id="tabVid">▶ 视频预览</button>
    <button class="btn-sm" id="tabShot">🖼 截帧大图</button>
    <button class="btn-link" id="btnSeekEnd" hidden>跳到最后 8 秒</button>
  </div>
  <div class="prev-media" id="prevMedia"></div>
  <div class="dlg-row" id="prevActs"></div>
</dialog>

<div class="toast" id="toast"></div>

<script>
const $ = id => document.getElementById(id);
let STATE = null, FLT = 'all', TOKEN = localStorage.getItem('lb_tok') || '', POLL_TIMER = null;
const OPEN_VLIST = new Set();
const savedTheme = localStorage.getItem('lb_theme') || 'dark';
document.documentElement.dataset.theme = savedTheme;

function toast(msg){
  const el = $('toast'); el.textContent = msg; el.classList.add('show');
  clearTimeout(el._t); el._t = setTimeout(()=>el.classList.remove('show'), 2600);
}
function esc(s){return String(s||'').replace(/[&<>"']/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));}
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
function ask({title, head, text, yes, no='先不', danger=false}){
  return new Promise(ok=>{
    const d=document.createElement('dialog'); d.className='dlg-confirm';
    d.innerHTML=`<h3 style="margin:0 0 6px;font-size:16px">${esc(title)}</h3>`
      + (head?`<div class="dlg-head">${esc(head)}</div>`:'')
      + `<div style="white-space:pre-line;font-size:13px;color:var(--mu)">${esc(text)}</div>`
      + `<div class="dlg-row"><button class="btn" data-v="0">${esc(no)}</button>`
      + `<button class="${danger?'btn-danger':'btn-primary'}" data-v="1">${esc(yes)}</button></div>`;
    document.body.appendChild(d);
    d.querySelector('[data-v="0"]').autofocus=true;
    d.addEventListener('click',e=>{const v=e.target.dataset?.v; if(v){d.close(); d.remove(); ok(v==='1');}});
    d.addEventListener('cancel',()=>{d.remove(); ok(false);});
    d.showModal();
  });
}
function askInput({title, text, val, yes='确定改名', no='先不'}){
  return new Promise(ok=>{
    const d=document.createElement('dialog'); d.className='dlg-confirm';
    d.innerHTML=`<h3 style="margin:0 0 6px;font-size:16px">${esc(title)}</h3>`
      + `<div style="font-size:12px;color:var(--mu);margin-bottom:10px">${esc(text)}</div>`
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
  $('app').hidden = true; $('loginMask').hidden = false;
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

function startPoll(){
  clearInterval(POLL_TIMER);
  const ms = (STATE?.any_checking || STATE?.any_running) ? 2500 : 6000;
  POLL_TIMER = setInterval(()=>{ if(!$('prevDlg').open) loadState(false); }, ms);
}

async function loadState(force=false){
  try{
    const wasFast = !!(STATE?.any_checking || STATE?.any_running);
    const j = await api('/board/api/state' + (force ? '?force=1' : ''));
    if(!j.ok){toast(j.err||'加载失败'); return;}
    STATE = j;
    render();
    if(wasFast !== !!(STATE.any_checking || STATE.any_running)) startPoll();
  }catch(e){
    if(e.message !== 'need_login') $('syncMeta').textContent = '⚠ 暂时连不上，自动重试中…';
  }
}

function render(){
  if(!STATE) return;
  $('dayBadge').textContent = STATE.md + ' 今天';
  $('syncMeta').textContent = `实时同步 · 更新于 ${STATE.now} · 每 6 秒自动刷新`;
  // 圆环
  $('rings').innerHTML = (STATE.rings||[]).map(r=>{
    const col = r.color==='ok'?'var(--ok)':(r.color==='warn'?'var(--warn)':'var(--acc)');
    const off = (163.4 * (1 - Math.max(0, Math.min(1, r.pct||0)))).toFixed(1);
    return `<div class="ring-card">
      <svg width="60" height="60" viewBox="0 0 60 60">
        <circle cx="30" cy="30" r="26" fill="none" stroke="var(--track)" stroke-width="6"/>
        <circle cx="30" cy="30" r="26" fill="none" stroke="${col}" stroke-width="6" stroke-linecap="round"
                stroke-dasharray="163.4" stroke-dashoffset="${off}" transform="rotate(-90 30 30)"/>
      </svg>
      <div>
        <div class="ring-lbl">${esc(r.label)}</div>
        <div class="ring-val ${esc(r.tone)}">${r.sent} / ${r.rule}</div>
        <div class="ring-sub">${esc(r.sub)}</div>
      </div>
    </div>`;
  }).join('');

  // 分段计数
  const c = STATE.counts || {};
  const mapLbl = {all:`全部 ${c.all||0}`, issues:`待核对 ${c.issues||0}`, waiting:`待放行 ${c.waiting||0}`, running:`发布中 ${c.running||0}`, done:`已发满 ${c.done||0}`};
  $('segBar').querySelectorAll('button').forEach(b=>{
    const k=b.dataset.f; b.textContent=mapLbl[k]||k; b.classList.toggle('on', FLT===k);
  });

  const kw = ($('searchBox').value||'').trim().toLowerCase();
  const undoneOnly = $('chkUndone').checked;
  const list = (STATE.accounts||[]).filter(a=>{
    if(undoneOnly && a.state==='done') return false;
    if(FLT==='issues' && a.state!=='issues') return false;
    if(FLT==='waiting' && a.state!=='waiting' && a.state!=='ready' && a.state!=='checking') return false;
    if(FLT==='running' && a.state!=='running') return false;
    if(FLT==='done' && a.state!=='done') return false;
    if(kw){
      const hitAcc = (a.nick+a.cat).toLowerCase().includes(kw);
      const hitIt = (a.issues||[]).some(it=>(it.title+it.desc).toLowerCase().includes(kw));
      if(!hitAcc && !hitIt) return false;
    }
    return true;
  });

  if(!list.length){
    $('accGrid').innerHTML = `<div style="grid-column:1/-1;text-align:center;padding:42px;color:var(--mu)">当前筛选下没有账号</div>`;
    return;
  }

  $('accGrid').innerHTML = list.map(a=>{
    const chkProg = a.check_progress;
    const pct = chkProg
      ? Math.min(100, Math.round((chkProg.done||0)*100/Math.max(1,chkProg.total||1)))
      : (a.quota ? Math.min(100, Math.round(a.sent*100/a.quota)) : (a.sent?100:0));
    const progTxt = chkProg ? `${chkProg.done} / ${chkProg.total}` : `${a.sent} / ${a.rule || '不限'}`;
    const fillCls = a.state==='done'?'ok':(a.state==='issues'?'warn':'');
    const chkBtn = a.can_check
      ? `<button class="btn-primary" style="padding:6px 12px;font-size:12px" onclick="checkAccount('${esc(a.nick)}',${a.local_count})">开始检查 (${a.unchecked_count}条)</button>`
      : '';
    const relBtn = a.can_release
      ? `<button class="btn-ok" onclick="releaseAccount('${esc(a.nick)}',${a.ready_count},${a.unchecked_count||0})">✓ 已检查，可发</button>`
      : '';
    let chkHtml = '';
    if(a.state==='checking' && chkProg && chkProg.steps && chkProg.steps.length){
      const pills = chkProg.steps.map(s=>{
        const d = s.done||0, t = Math.max(1, s.total||1), h = s.hits||0;
        const finished = d >= t;
        const cls = h > 0 ? 'warn' : (finished ? 'ok' : (d > 0 ? 'doing' : ''));
        const ico = h > 0 ? '⚠ ' : (finished ? '✓ ' : (d > 0 ? '⏳ ' : '○ '));
        const tail = finished ? (h > 0 ? ` · 发现 ${h} 条` : '') : ` ${d}/${t}` + (h > 0 ? ` · 发现 ${h} 条` : '');
        return `<span class="chk-pill ${cls}">${ico}${esc(s.label)}${tail}</span>`;
      }).join('');
      const curLine = chkProg.current ? `<div class="chk-cur">${esc(chkProg.current)}</div>` : '';
      chkHtml = `<div class="chk-box">
        <div class="chk-hdr"><span>检查项目进度（共 ${chkProg.steps.length} 项）</span><span>${chkProg.done} / ${chkProg.total} 条</span></div>
        <div class="chk-steps">${pills}</div>
        ${curLine}
      </div>`;
    }
    let issueHtml = '';
    if(a.issues && a.issues.length){
      const rows = a.issues.map(it=>{
        const bPrev = it.can_preview ? `<button class="btn-sm" onclick="openPreview('${it.id}','vid')">▶ 看预览</button>` : '';
        const bShot = it.has_shot ? `<button class="btn-sm" onclick="openPreview('${it.id}','shot')">🖼 截帧</button>` : '';
        const bOk = (it.can_approve && !it.can_rename)
          ? `<button class="btn-ok" onclick="approveItem('${it.id}',false)">没问题，放行</button>`
          : (it.can_rename ? `<button class="btn-primary" style="padding:5px 11px;font-size:12px" onclick="renameItem('${it.id}')">改个标题发</button>` : '');
        const bForceDup = it.can_rename
          ? `<button class="btn-link" onclick="approveItem('${it.id}',true)">仍按原名放行</button>` : '';
        const bTrash = it.can_trash
          ? `<button class="btn-sm" onclick="trashItem('${it.id}')">移走不发</button>` : '';
        return `<div class="issue-item">
          <div class="issue-top">
            <span class="pill ${esc(it.tone)}">${esc(it.badge)}</span>
            <div class="issue-title">${esc(it.title)}</div>
          </div>
          <div class="issue-desc">${esc(it.desc)}</div>
          <div class="issue-acts">${bPrev}${bShot}${bOk}${bTrash}${bForceDup}</div>
        </div>`;
      }).join('');
      issueHtml = `<div class="issue-box">
        <div class="issue-hdr">
          <span>待核对问题（${a.issues.length} 条）</span>
          <button class="btn-link" onclick="copyIssues('${esc(a.nick)}')">复制发给剪辑</button>
        </div>
        ${rows}
      </div>`;
    }
    let vidsHtml = '';
    if(a.videos && a.videos.length){
      const isOpen = OPEN_VLIST.has(a.nick);
      const toggleBtn = `<button class="btn-link" style="align-self:flex-start;padding:0" onclick="toggleVList('${esc(a.nick)}')">${isOpen ? '收起视频明细 ▴' : `展开抽查全部 ${a.videos.length} 条视频 ▾`}</button>`;
      let listBox = '';
      if(isOpen){
        listBox = `<div class="vlist">` + a.videos.map((v, idx)=>{
          const tag = v.badge ? `<span class="pill ${esc(v.tone)}">${esc(v.badge)}</span>`
            : (v.checked ? `<span class="pill ok">无硬伤</span>` : `<span class="pill">未查</span>`);
          const pb = v.can_preview ? `<button class="btn-sm" onclick="openAnyPreview('${v.id}')">▶ 预览</button>` : '';
          return `<div class="vrow"><span style="color:var(--dim);min-width:22px">${idx+1}.</span>${tag}<span class="vrow-t" title="${esc(v.title)}">${esc(v.title)}</span>${pb}</div>`;
        }).join('') + `</div>`;
      }
      vidsHtml = toggleBtn + listBox;
    }
    return `<div class="acc-card ${esc(a.state)}">
      <div class="acc-head">
        <div class="avatar">${esc((a.nick||'?')[0])}</div>
        <div style="flex:1;min-width:0">
          <div><span class="acc-name">${esc(a.nick)}</span><span class="acc-cat">${esc(a.cat)}</span></div>
          <div class="acc-detail">${esc(a.detail)}</div>
        </div>
        <span class="pill ${esc(a.tone)}">${esc(a.badge)}</span>
      </div>
      ${(chkBtn || relBtn) ? `<div style="display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap">${chkBtn}${relBtn}</div>` : ''}
      <div class="prog-row">
        <div class="prog-track"><div class="prog-fill ${fillCls}" style="width:${pct}%"></div></div>
        <div class="prog-num">${progTxt}</div>
      </div>
      ${chkHtml}
      ${issueHtml}
      ${vidsHtml}
    </div>`;
  }).join('');
}

function toggleVList(nick){
  if(OPEN_VLIST.has(nick)) OPEN_VLIST.delete(nick); else OPEN_VLIST.add(nick);
  render();
}

function findItem(id){
  for(const a of (STATE?.accounts||[])){
    for(const it of (a.issues||[])) if(it.id===id) return it;
  }
  return null;
}
function findVideo(id){
  for(const a of (STATE?.accounts||[])){
    for(const v of (a.videos||[])) if(v.id===id) return v;
  }
  return null;
}

async function checkAccount(nick, cnt){
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'check_account',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'启动检查失败'); return;}
  toast(j.msg||`已开始检查「${nick}」`);
  await loadState(false);
}

function openAnyPreview(id){
  const it = findItem(id);
  if(it){ openPreview(id, 'vid'); return; }
  const v = findVideo(id); if(!v) return;
  PREV_ITEM = {
    id: v.id, account: v.account, title: v.title, badge: v.checked ? '无硬伤' : '待检查',
    desc: v.dur ? `时长 ${Math.floor(v.dur/60)} 分 ${String(Math.floor(v.dur%60)).padStart(2,'0')} 秒` : '视频抽查预览',
    dur: v.dur||0, can_preview: v.can_preview, has_shot: v.has_shot, seek_end: false
  };
  $('prevTitle').textContent = `[${v.account}] ${v.title}`;
  $('prevBadge').textContent = PREV_ITEM.badge;
  $('prevDesc').textContent = PREV_ITEM.desc;
  $('btnSeekEnd').hidden = !(v.can_preview && v.dur > 8);
  showPrevTab('vid');
  $('prevActs').innerHTML = `<button class="btn" onclick="closePreview()">关闭</button>`;
  $('prevDlg').showModal();
}

function copyIssues(nick){
  const a = (STATE?.accounts||[]).find(x=>x.nick===nick);
  if(!a || !a.issues.length) return;
  const lines = [`【${nick}】有 ${a.issues.length} 条视频需处理：`];
  a.issues.forEach((it,i)=>lines.push(`${i+1}. 《${it.title}》—— ${it.badge}：${it.desc}`));
  copyText(lines.join('\n'), `已复制「${nick}」的问题清单`);
}

async function approveItem(id, forceDup){
  const it = findItem(id); if(!it) return;
  if(forceDup){
    const ok = await ask({title:'确认按原名放行', head:'这条视频与已发作品重名，强行按原名发可能会重复', text:`《${it.title}》\n\n确定不是同一条视频、仍按原名放行吗？`, yes:'仍按原名放行', danger:true});
    if(!ok) return;
  }
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'approve_item',id,force_dup:!!forceDup,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'放行失败'); return;}
  toast(j.msg||'已放行');
  if($('prevDlg').open) closePreview();
  await loadState(false);
}

async function renameItem(id){
  const it = findItem(id); if(!it) return;
  const nt = await askInput({title:'改个标题发', text:'修改下面标题（建议保留结尾 #话题），确认后自动连封面一起改名：', val:it.title});
  if(!nt || nt===it.title) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'rename_item',id,new_title:nt,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'改名失败'); return;}
  toast(j.msg||'改名成功');
  if($('prevDlg').open) closePreview();
  await loadState(false);
}

async function trashItem(id){
  const it = findItem(id); if(!it) return;
  const ok = await ask({title:'移走不发', text:`将《${it.title}》移入旁边的「重复删除」文件夹（不真删原片，可随时找回）？`, yes:'移走不发'});
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'trash_item',id,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'移走失败'); return;}
  toast(j.msg||'已移走');
  if($('prevDlg').open) closePreview();
  await loadState(false);
}

async function releaseAccount(nick, cnt, unchecked){
  const tipUn = unchecked > 0 ? `\n注意：还有 ${unchecked} 条未跑声音/片尾检查，点继续发布后软件会在发布前顺手把关。` : '';
  const ok = await ask({
    title:`放行发布 · ${nick}`,
    head:`确认「${nick}」已检查完毕，现在马上发布这 ${cnt} 条无问题视频？`,
    text:`确认后这边马上安排发布，几秒内就能在本页看到进度。还没处理完的问题视频不会发出。${tipUn}`,
    yes:`开始发布 (${cnt} 条)`, no:'先不发'
  });
  if(!ok) return;
  const j = await api('/board/api/action',{method:'POST',body:JSON.stringify({action:'release_account',nick,day_iso:STATE?.day_iso})});
  if(!j.ok){toast(j.err||'启动失败'); return;}
  toast(j.msg||'已开始发布');
  await loadState(false);
}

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
function showPrevTab(mode){
  const it = PREV_ITEM; if(!it) return;
  const tokQ = TOKEN ? '&tok=' + encodeURIComponent(TOKEN) : '';
  if(mode==='vid' && it.can_preview){
    $('prevMedia').innerHTML = `<video id="prevVid" controls autoplay playsinline src="/board/api/media?id=${it.id}${tokQ}"></video>`;
    const v = $('prevVid');
    if(it.seek_end && it.dur > 8){
      v.addEventListener('loadedmetadata', ()=>{ try{ v.currentTime = Math.max(0, v.duration - 8); }catch(e){} }, {once:true});
    }
  } else {
    $('prevMedia').innerHTML = `<img src="/board/api/shot?id=${it.id}${tokQ}" alt="截帧预览">`;
  }
}
function closePreview(){
  $('prevMedia').innerHTML = '';
  $('prevDlg').close();
}

$('btnLogin').onclick = doLogin;
$('pinInput').addEventListener('keydown', e=>{if(e.key==='Enter') doLogin();});
$('btnRefresh').onclick = ()=>{toast('正在刷新检查…'); loadState(true);};
$('btnCopySum').onclick = ()=>{if(STATE?.copy_text) copyText(STATE.copy_text, '已复制今日汇总');};
$('btnTheme').onclick = ()=>{
  const nxt = document.documentElement.dataset.theme==='dark'?'light':'dark';
  document.documentElement.dataset.theme = nxt; localStorage.setItem('lb_theme', nxt);
};
$('segBar').onclick = e=>{const f=e.target.dataset?.f; if(f){FLT=f; render();}};
$('chkUndone').onchange = render;
$('searchBox').oninput = render;
$('tabVid').onclick = ()=>showPrevTab('vid');
$('tabShot').onclick = ()=>showPrevTab('shot');
$('btnSeekEnd').onclick = ()=>{const v=$('prevVid'); if(v && v.duration>8) v.currentTime=Math.max(0,v.duration-8);};
$('prevDlg').addEventListener('cancel', ()=>{$('prevMedia').innerHTML='';});

(async()=>{
  if(!TOKEN){showLogin(); return;}
  try{
    await loadState(false);
    $('app').hidden = false;
    startPoll();
  }catch(e){showLogin();}
})();
</script>
</body>
</html>
"""
