"""全自动与手动操作留痕日志（用户 2026-11-27，2026-12-22 升级结构化视频账本）：

按北京时间日期落盘到 `<数据目录>/全自动留痕/`：
  - `YYYY-MM-DD.log`   ：原始可读时间线（供 AI 助手 `read_autopilot_log` 与「原始时间线」视图使用）；
  - `YYYY-MM-DD.jsonl` ：结构化视频事件账本（按账号 + 视频合并成「一条视频一行完整档案」，
                         精准区分「大幅压缩 / 保真转竖屏 / 原片直发(未压)」、前后体积、分辨率/码率/CQ、
                         改名、剪片尾、本机/子端分工、耗时、全自动/手动来源与归档路径）。
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

from .config import bj_now, data_dir

_LOCK = threading.Lock()
_LISTENERS: list = []
_KEEP_DAYS = 30
_ERR_LEVELS = frozenset({"WARN", "ERROR", "SKIP", "FAIL"})
_LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s+\[([^\]]+)\]\s+\[([^\]]+)\]\s*(.*)$")
_ACC_PREFIX_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$")
_TITLE_RE = re.compile(r"《([^》]+)》")
_WORKER_BRACKET_RE = re.compile(r"^\[([^\]]+)\]\s*")
_CUT_SEC_RE = re.compile(r"剪掉末尾\s*([\d.]+)\s*秒")
_AID_RE = re.compile(r"article_id=([A-Za-z0-9_\-]+)")


def fmt_mb(n_bytes: int | float) -> str:
    b = float(n_bytes or 0)
    if b <= 0:
        return ""
    if b >= 1024 * 1024 * 1024:
        return f"{b / (1024 * 1024 * 1024):.2f}GB"
    if b >= 1024 * 1024:
        return f"{b / (1024 * 1024):.1f}MB"
    return f"{b / 1024:.0f}KB"


def parse_line(ln: str) -> dict[str, Any]:
    """把单行留痕解析成结构化字典，供彩色时间线表格展示与统计。"""
    m = _LINE_RE.match(ln or "")
    if not m:
        return {"time": "", "stage": "日志", "level": "INFO", "account": "", "message": str(ln or ""), "is_empty_tick": False}
    ts, stg, lvl, rest = m.group(1), m.group(2).strip(), m.group(3).strip().upper(), m.group(4).strip()
    acc = ""
    am = _ACC_PREFIX_RE.match(rest)
    if am:
        acc, rest = am.group(1).strip(), am.group(2).strip()
    is_empty = (stg == "值守巡检" and "无新落稳视频" in rest)
    return {"time": ts, "stage": stg, "level": lvl, "account": acc, "message": rest, "is_empty_tick": is_empty}


def summarize_and_fold(lines: list[str], *, fold_empty: bool = True) -> dict[str, Any]:
    """统计整日关键指标，并按需把连续「无新落稳视频」空巡检折叠成清爽一行。"""
    parsed = [parse_line(ln) for ln in lines if (ln or "").strip()]
    stats = {"published": 0, "processed": 0, "skipped": 0, "errors": 0}
    for r in parsed:
        lvl, stg, msg = r["level"], r["stage"], r["message"]
        if lvl == "OK" and "发布成功" in msg:
            stats["published"] += 1
        elif lvl == "OK" and ("转竖屏成功" in msg or "剪片尾成功" in msg or stg == "③改标题"):
            stats["processed"] += 1
        elif lvl == "SKIP":
            stats["skipped"] += 1
        elif lvl in ("ERROR", "FAIL", "WARN"):
            stats["errors"] += 1

    if not fold_empty:
        return {"stats": stats, "rows": parsed, "folded_count": 0}

    rows: list[dict[str, Any]] = []
    folded_total = 0
    i = 0
    n = len(parsed)
    while i < n:
        r = parsed[i]
        if not r["is_empty_tick"]:
            rows.append(r)
            i += 1
            continue
        j = i + 1
        while j < n and parsed[j]["is_empty_tick"]:
            j += 1
        cnt = j - i
        if cnt == 1:
            rows.append(r)
        else:
            t1 = parsed[i]["time"][:5] or parsed[i]["time"]
            t2 = parsed[j - 1]["time"][:5] or parsed[j - 1]["time"]
            folded_total += cnt - 1
            rows.append({
                "time": f"{t1}~{t2}" if t1 != t2 else parsed[i]["time"],
                "stage": "值守巡检",
                "level": "FOLD",
                "account": "",
                "message": f"静默巡检 {cnt} 轮（均无新落稳视频）",
                "is_empty_tick": True,
                "folded": cnt,
            })
        i = j
    return {"stats": stats, "rows": rows, "folded_count": folded_total}


def add_listener(fn) -> None:
    """注册实时日志监听函数 fn(line, stage, level, account, message)，用于前端动态卡片即时滚动。"""
    with _LOCK:
        if fn not in _LISTENERS:
            _LISTENERS.append(fn)


def remove_listener(fn) -> None:
    with _LOCK:
        if fn in _LISTENERS:
            _LISTENERS.remove(fn)


def log_dir() -> Path:
    d = data_dir() / "全自动留痕"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_day(day_iso: str = "") -> str:
    d = (day_iso or "").strip() or bj_now().strftime("%Y-%m-%d")
    return re.sub(r"[^0-9\-]", "", d) or bj_now().strftime("%Y-%m-%d")


def log_path(day_iso: str = "") -> Path:
    return log_dir() / f"{_safe_day(day_iso)}.log"


def events_path(day_iso: str = "") -> Path:
    return log_dir() / f"{_safe_day(day_iso)}.jsonl"


def prune_old(keep_days: int = _KEEP_DAYS) -> int:
    """清理超过 keep_days 天的旧留痕文件（.log 与 .jsonl），返回删了几个。"""
    cutoff = (bj_now() - timedelta(days=max(1, int(keep_days)))).strftime("%Y-%m-%d")
    removed = 0
    try:
        for pat in ("*.log", "*.jsonl"):
            for p in log_dir().glob(pat):
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem) and p.stem < cutoff:
                    try:
                        p.unlink()
                        removed += 1
                    except OSError:
                        pass
    except OSError:
        pass
    return removed


def write(
    stage: str,
    message: str,
    *,
    level: str = "INFO",
    account: str = "",
    day_iso: str = "",
) -> str:
    """追加一条留痕记录并立刻刷盘。返回写入的那一行文本。"""
    ts = bj_now().strftime("%H:%M:%S")
    lvl = (level or "INFO").strip().upper()
    stg = (stage or "系统").strip()
    acc = (account or "").strip()
    msg = str(message or "").replace("\r", " ").replace("\n", " | ").strip()
    line = f"[{ts}] [{stg}] [{lvl}] " + (f"[{acc}] " if acc else "") + msg
    p = log_path(day_iso)
    with _LOCK:
        try:
            with open(p, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
        except OSError:
            pass
        listeners = list(_LISTENERS)
    for fn in listeners:
        try:
            fn(line, stg, lvl, acc, msg)
        except Exception:
            pass
    return line


def record_event(
    account: str,
    title: str,
    kind: str,
    *,
    source: str = "全自动",
    ok: bool = True,
    path: str = "",
    old_title: str = "",
    new_title: str = "",
    orig_bytes: int = 0,
    new_bytes: int = 0,
    orig_res: str = "",
    new_res: str = "",
    orig_kbps: int = 0,
    new_kbps: int = 0,
    cq: int = 0,
    worker: str = "",
    elapsed_sec: float = 0.0,
    cut_sec: float = 0.0,
    reason: str = "",
    article_id: str = "",
    day_iso: str = "",
) -> dict[str, Any]:
    """追加一条结构化视频留痕事件到 YYYY-MM-DD.jsonl，即时刷盘。"""
    ev: dict[str, Any] = {
        "ts": bj_now().strftime("%H:%M:%S"),
        "account": str(account or "").strip() or "未分号",
        "title": str(title or "").strip(),
        "kind": str(kind or "").strip(),
        "source": str(source or "全自动").strip(),
        "ok": bool(ok),
    }
    if path:
        ev["path"] = str(path)
    if old_title:
        ev["old_title"] = str(old_title).strip()
    if new_title:
        ev["new_title"] = str(new_title).strip()
    if orig_bytes:
        ev["orig_bytes"] = int(orig_bytes)
    if new_bytes:
        ev["new_bytes"] = int(new_bytes)
    if orig_res:
        ev["orig_res"] = str(orig_res)
    if new_res:
        ev["new_res"] = str(new_res)
    if orig_kbps:
        ev["orig_kbps"] = int(orig_kbps)
    if new_kbps:
        ev["new_kbps"] = int(new_kbps)
    if cq:
        ev["cq"] = int(cq)
    if worker:
        ev["worker"] = str(worker).strip()
    if elapsed_sec and elapsed_sec > 0:
        ev["elapsed_sec"] = round(float(elapsed_sec), 1)
    if cut_sec and cut_sec > 0:
        ev["cut_sec"] = round(float(cut_sec), 1)
    if reason:
        ev["reason"] = str(reason).replace("\r", " ").replace("\n", " ").strip()[:200]
    if article_id:
        ev["article_id"] = str(article_id).strip()

    p = events_path(day_iso)
    raw_line = json.dumps(ev, ensure_ascii=False)
    with _LOCK:
        try:
            with open(p, "a", encoding="utf-8") as f:
                f.write(raw_line + "\n")
                f.flush()
        except OSError:
            pass
    return ev


def list_days(limit: int = 30) -> list[str]:
    """返回已有留痕文件的日期列表（最新在前），合并 .log 与 .jsonl。"""
    days_set: set[str] = set()
    try:
        for pat in ("*.log", "*.jsonl"):
            for p in log_dir().glob(pat):
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem):
                    days_set.add(p.stem)
    except OSError:
        return []
    return sorted(days_set, reverse=True)[:max(1, int(limit))]


def read(
    day_iso: str = "",
    *,
    errors_only: bool = False,
    account: str = "",
    limit: int = 300,
) -> dict[str, Any]:
    """读取某天留痕日志，支持只看异常/失败/跳过、按账号过滤与末尾截断。"""
    d = _safe_day(day_iso)
    p = log_path(d)
    if not p.is_file():
        return {"day": d, "path": str(p), "total_lines": 0, "matched_lines": 0, "lines": [], "text": ""}
    try:
        raw_lines = p.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        raw_lines = []

    acc_q = (account or "").strip().casefold()
    out: list[str] = []
    for ln in raw_lines:
        if errors_only:
            m = _LINE_RE.match(ln)
            lvl = m.group(3).upper() if m else ""
            if lvl not in _ERR_LEVELS:
                continue
        if acc_q and acc_q not in ln.casefold():
            continue
        out.append(ln)

    lim = max(1, min(int(limit or 300), 2000))
    clipped = out[-lim:]
    return {
        "day": d,
        "path": str(p),
        "total_lines": len(raw_lines),
        "matched_lines": len(out),
        "truncated": len(out) > len(clipped),
        "lines": clipped,
        "text": "\n".join(clipped),
    }


def _new_video_row(account: str, title: str, ts: str = "", source: str = "全自动") -> dict[str, Any]:
    return {
        "account": account,
        "title": title,
        "orig_title": "",
        "rename_note": "",
        "source": source or "全自动",
        "path": "",
        "converted": False,
        "vert_failed": False,
        "orig_bytes": 0,
        "new_bytes": 0,
        "orig_res": "",
        "new_res": "",
        "orig_kbps": 0,
        "new_kbps": 0,
        "cq": 0,
        "vert_worker": "",
        "vert_sec": 0.0,
        "outro_cut_sec": 0.0,
        "pub_worker": "",
        "pub_sec": 0.0,
        "article_id": "",
        "status": "处理中",      # 已发 / 跳过 / 失败 / 结果不明 / 已转竖屏 / 已改名 / 已剪片尾 / 处理中
        "reason": "",
        "first_ts": ts,
        "last_ts": ts,
        "comp_kind": "direct",   # compressed / lossless_vert / direct
        "comp_label": "原片直发(未压)",
        "saved_bytes": 0,
        "pct_change": 0.0,
        "from_legacy": False,
    }


def _finalize_video_row(v: dict[str, Any]) -> dict[str, Any]:
    ob = int(v.get("orig_bytes") or 0)
    nb = int(v.get("new_bytes") or 0)
    if v.get("converted"):
        if ob > 0 and nb > 0:
            saved = ob - nb
            pct = (saved / ob) * 100.0
            v["saved_bytes"] = saved
            v["pct_change"] = round(-pct, 1)  # 负数=缩小，正数=略涨
            if pct >= 15.0:
                v["comp_kind"] = "compressed"
                v["comp_label"] = f"大幅压缩 -{pct:.0f}%"
            else:
                v["comp_kind"] = "lossless_vert"
                if pct >= 1.0:
                    v["comp_label"] = f"保真转竖屏 -{pct:.0f}%"
                elif pct <= -1.0:
                    v["comp_label"] = f"保真转竖屏 +{abs(pct):.0f}%"
                else:
                    v["comp_label"] = "保真转竖屏"
        else:
            v["comp_kind"] = "lossless_vert"
            v["comp_label"] = "已转竖屏"
    else:
        v["comp_kind"] = "direct"
        v["comp_label"] = "原片直发(未压)" if v.get("status") == "已发" else "未转码"
    return v


def _apply_event(
    ev: dict[str, Any],
    items: list[dict[str, Any]],
    index: dict[tuple[str, str], dict[str, Any]],
    *,
    from_legacy: bool = False,
) -> None:
    acc = str(ev.get("account") or "").strip()
    title = str(ev.get("title") or "").strip()
    old_t = str(ev.get("old_title") or "").strip()
    new_t = str(ev.get("new_title") or "").strip()
    if not acc or not (title or old_t or new_t):
        return
    ts = str(ev.get("ts") or "")
    kind = str(ev.get("kind") or "")
    src = str(ev.get("source") or "全自动")

    # 查找已有条目（支持改名前后自动串成同一条视频）
    row = None
    for cand_t in (old_t, title, new_t):
        if cand_t:
            row = index.get((acc, cand_t.casefold()))
            if row is not None:
                break
    if row is None:
        disp_t = new_t or title or old_t
        row = _new_video_row(acc, disp_t, ts=ts, source=src)
        row["from_legacy"] = from_legacy
        items.append(row)
        index[(acc, disp_t.casefold())] = row
    if old_t:
        index[(acc, old_t.casefold())] = row
    if title:
        index[(acc, title.casefold())] = row
    if new_t:
        index[(acc, new_t.casefold())] = row

    if ts:
        if not row["first_ts"]:
            row["first_ts"] = ts
        row["last_ts"] = ts
    if src and not from_legacy:
        row["source"] = src
    if ev.get("path"):
        row["path"] = str(ev["path"])

    ok = bool(ev.get("ok", True))
    if kind == "vertical":
        if ok:
            row["converted"] = True
            row["vert_failed"] = False
            if ev.get("orig_bytes"):
                row["orig_bytes"] = int(ev["orig_bytes"])
            if ev.get("new_bytes"):
                row["new_bytes"] = int(ev["new_bytes"])
            if ev.get("orig_res"):
                row["orig_res"] = str(ev["orig_res"])
            if ev.get("new_res"):
                row["new_res"] = str(ev["new_res"])
            if ev.get("orig_kbps"):
                row["orig_kbps"] = int(ev["orig_kbps"])
            if ev.get("new_kbps"):
                row["new_kbps"] = int(ev["new_kbps"])
            if ev.get("cq"):
                row["cq"] = int(ev["cq"])
            if ev.get("worker"):
                row["vert_worker"] = str(ev["worker"])
            if ev.get("elapsed_sec"):
                row["vert_sec"] = float(ev["elapsed_sec"])
            if row["status"] == "处理中":
                row["status"] = "已转竖屏"
        else:
            row["vert_failed"] = True
            row["status"] = "失败"
            if ev.get("reason"):
                row["reason"] = str(ev["reason"])
    elif kind == "rename":
        if ok and new_t:
            if not row["orig_title"] and old_t and old_t != new_t:
                row["orig_title"] = old_t
            row["title"] = new_t
            if ev.get("reason"):
                row["rename_note"] = str(ev["reason"])
            if row["status"] == "处理中":
                row["status"] = "已改名"
        elif not ok and ev.get("reason") and row["status"] != "已发":
            row["reason"] = str(ev["reason"])
    elif kind == "outro":
        if ok:
            if ev.get("cut_sec"):
                row["outro_cut_sec"] = float(ev["cut_sec"])
            if row["status"] == "处理中":
                row["status"] = "已剪片尾"
        else:
            row["status"] = "失败"
            if ev.get("reason"):
                row["reason"] = str(ev["reason"])
    elif kind == "publish":
        if ok:
            row["status"] = "已发"
            row["reason"] = ""
            if ev.get("worker"):
                row["pub_worker"] = str(ev["worker"])
            if ev.get("elapsed_sec"):
                row["pub_sec"] = float(ev["elapsed_sec"])
            if ev.get("article_id"):
                row["article_id"] = str(ev["article_id"])
            if ev.get("new_bytes") and not row["new_bytes"]:
                row["new_bytes"] = int(ev["new_bytes"])
            if ev.get("orig_bytes") and not row["orig_bytes"]:
                row["orig_bytes"] = int(ev["orig_bytes"])
            if ev.get("orig_res") and not row["orig_res"]:
                row["orig_res"] = str(ev["orig_res"])
            if ev.get("orig_kbps") and not row["orig_kbps"]:
                row["orig_kbps"] = int(ev["orig_kbps"])
        else:
            row["status"] = "失败"
            if ev.get("reason"):
                row["reason"] = str(ev["reason"])
    elif kind == "skip":
        if row["status"] != "已发":
            row["status"] = "跳过"
            if ev.get("reason"):
                row["reason"] = str(ev["reason"])
    elif kind == "unsure":
        if row["status"] != "已发":
            row["status"] = "结果不明"
            if ev.get("reason"):
                row["reason"] = str(ev["reason"])
    elif kind == "fail":
        if row["status"] != "已发":
            row["status"] = "失败"
            if ev.get("reason"):
                row["reason"] = str(ev["reason"])


def _events_from_legacy_log(lines: list[str]) -> list[dict[str, Any]]:
    """兼容旧版 .log 文件：把历史纯文本行反解析成视频事件，供老日期与当天早些时候兜底展示。"""
    out: list[dict[str, Any]] = []
    for ln in lines:
        p = parse_line(ln)
        acc = p["account"]
        if not acc:
            continue
        ts, stg, lvl, msg = p["time"], p["stage"], p["level"], p["message"]
        titles = _TITLE_RE.findall(msg)
        if not titles:
            continue
        if stg in ("③改标题", "②重名自动改") and lvl == "OK" and len(titles) >= 2:
            out.append({"ts": ts, "account": acc, "title": titles[1], "old_title": titles[0], "new_title": titles[1], "kind": "rename", "ok": True, "source": "全自动"})
        elif stg == "③转竖屏" and lvl == "OK" and "转竖屏成功" in msg:
            wm = _WORKER_BRACKET_RE.match(msg)
            wk = wm.group(1) if wm else "本机"
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "vertical", "ok": True, "worker": wk, "source": "全自动"})
        elif stg == "③转竖屏" and lvl in ("ERROR", "FAIL"):
            why = msg.split("——", 1)[1].strip() if "——" in msg else msg
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "vertical", "ok": False, "reason": why, "source": "全自动"})
        elif stg == "③剪结尾" and lvl == "OK" and "剪片尾成功" in msg:
            cm = _CUT_SEC_RE.search(msg)
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "outro", "ok": True, "cut_sec": float(cm.group(1)) if cm else 0.0, "source": "全自动"})
        elif stg == "③剪结尾" and lvl in ("ERROR", "FAIL"):
            why = msg.split("——", 1)[1].strip() if "——" in msg else msg
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "outro", "ok": False, "reason": why, "source": "全自动"})
        elif lvl == "OK" and "发布成功" in msg:
            wm = _WORKER_BRACKET_RE.match(msg)
            wk = wm.group(1) if wm else "本机"
            am = _AID_RE.search(msg)
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "publish", "ok": True, "worker": wk, "article_id": am.group(1) if am else "", "source": "全自动"})
        elif lvl == "SKIP":
            why = msg.split("——", 1)[1].strip() if "——" in msg else msg
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "skip", "ok": False, "reason": why, "source": "全自动"})
        elif stg in ("④发布", "④/⑥") and lvl == "WARN" and "结果不明" in msg:
            why = msg.split("——", 1)[1].strip() if "——" in msg else msg
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "unsure", "ok": False, "reason": why, "source": "全自动"})
        elif stg in ("④发布", "④/⑥") and lvl in ("ERROR", "FAIL"):
            why = msg.split("——", 1)[1].strip() if "——" in msg else msg
            out.append({"ts": ts, "account": acc, "title": titles[0], "kind": "fail", "ok": False, "reason": why, "source": "全自动"})
    return out


def load_video_ledger(day_iso: str = "") -> dict[str, Any]:
    """加载某天的结构化视频账本（自动合并 .jsonl 与历史 .log，按账号分组统计）。"""
    d = _safe_day(day_iso)
    ep = events_path(d)
    lp = log_path(d)

    jsonl_evs: list[dict[str, Any]] = []
    if ep.is_file():
        try:
            for ln in ep.read_text("utf-8", errors="replace").splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                    if isinstance(obj, dict):
                        jsonl_evs.append(obj)
                except ValueError:
                    pass
        except OSError:
            pass

    legacy_evs: list[dict[str, Any]] = []
    if lp.is_file():
        try:
            raw_lines = lp.read_text("utf-8", errors="replace").splitlines()
            legacy_evs = _events_from_legacy_log(raw_lines)
        except OSError:
            pass

    items: list[dict[str, Any]] = []
    index: dict[tuple[str, str], dict[str, Any]] = {}

    # 先灌入旧 .log 中不与 .jsonl 重复的早些时候记录，再用精准的 .jsonl 覆盖/合并
    for ev in legacy_evs:
        _apply_event(ev, items, index, from_legacy=True)
    for ev in jsonl_evs:
        _apply_event(ev, items, index, from_legacy=False)

    for v in items:
        _finalize_video_row(v)

    # 按账号分组汇总
    acc_map: dict[str, dict[str, Any]] = {}
    kpi = {
        "total_videos": len(items),
        "published": 0,
        "compressed": 0,
        "lossless_vert": 0,
        "direct": 0,
        "problems": 0,
        "saved_bytes": 0,
        "local_vert": 0,
        "remote_vert": 0,
        "remote_names": {},
        "manual_count": 0,
        "auto_count": 0,
    }
    for v in items:
        acc = v["account"]
        g = acc_map.get(acc)
        if g is None:
            g = {
                "account": acc,
                "videos": [],
                "total": 0,
                "published": 0,
                "compressed": 0,
                "lossless_vert": 0,
                "direct": 0,
                "problems": 0,
                "saved_bytes": 0,
                "outro_cut": 0,
                "renamed": 0,
                "last_ts": "",
            }
            acc_map[acc] = g
        g["videos"].append(v)
        g["total"] += 1
        if v["last_ts"] > g["last_ts"]:
            g["last_ts"] = v["last_ts"]
        if v["source"] == "手动":
            kpi["manual_count"] += 1
        else:
            kpi["auto_count"] += 1
        if v["status"] == "已发":
            g["published"] += 1
            kpi["published"] += 1
        elif v["status"] in ("跳过", "失败", "结果不明"):
            g["problems"] += 1
            kpi["problems"] += 1
        ck = v["comp_kind"]
        if ck == "compressed":
            g["compressed"] += 1
            kpi["compressed"] += 1
        elif ck == "lossless_vert":
            g["lossless_vert"] += 1
            kpi["lossless_vert"] += 1
        else:
            g["direct"] += 1
            kpi["direct"] += 1
        if v["saved_bytes"] > 0:
            g["saved_bytes"] += v["saved_bytes"]
            kpi["saved_bytes"] += v["saved_bytes"]
        if v["outro_cut_sec"] > 0:
            g["outro_cut"] += 1
        if v["orig_title"]:
            g["renamed"] += 1
        if v["converted"]:
            wk = v["vert_worker"] or "本机"
            if wk == "本机":
                kpi["local_vert"] += 1
            else:
                kpi["remote_vert"] += 1
                kpi["remote_names"][wk] = int(kpi["remote_names"].get(wk) or 0) + 1

    # 账号卡片排序：有异常/跳过的靠前方便排查，其次按最近活跃时间倒序
    groups = sorted(
        acc_map.values(),
        key=lambda g: (0 if g["problems"] > 0 else 1, g["last_ts"]),
        reverse=False,
    )
    # 同组内按最近活跃倒序
    groups.sort(key=lambda g: g["last_ts"], reverse=True)
    groups.sort(key=lambda g: 0 if g["problems"] > 0 else 1)

    return {
        "day": d,
        "events_path": str(ep),
        "log_path": str(lp),
        "kpi": kpi,
        "groups": groups,
        "videos": items,
    }
