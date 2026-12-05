"""本地存储瘦身与缓存维护（用户 2026-12-05）：

解决长期运行后数据目录膨胀到近 10 GB、检查 JSON 越滚越大的问题：
  1. auto_prune()：启动后后台静默执行（安全只读保护核心文件，绝不碰 发布记录.sqlite / 设置.json / 账号钥匙 / 水印库）：
     - 清理 7 天前的临时图文件夹（截图 / 去黑边的封面 / 2.35专用封面 / 自动封面 / 放大的封面）及 14 天前的 结尾截图；
     - 淘汰 60 天前过期检查 JSON 缓存条目（字幕被裁 / 结尾检查 / 音频检查 / 清晰度检查 / 水印检查 / 广告检查），
       并限制无时间戳缓存（视频尺寸 / 封面调整）最多保留最新 2500 条。
  2. cache_stats() / clean_caches()：给「设置」页一键清理缓存用，清楚汇报各类缓存体积，支持按需清理旧截图、旧备份、
     以及可选清理「浏览器登录」缓存（默认不自动清，由用户决定）。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .config import data_dir

# (子目录名, 自动保留天数)
TEMP_IMAGE_DIRS: tuple[tuple[str, int], ...] = (
    ("截图", 7),
    ("去黑边的封面", 7),
    ("2.35专用封面", 7),
    ("自动封面", 7),
    ("放大的封面", 7),
    ("结尾截图", 14),
)

# 带 unix 时间戳 `at` 的检查缓存 JSON
TIMESTAMPED_CACHES: tuple[str, ...] = (
    "字幕被裁.json",
    "结尾检查.json",
    "音频检查.json",
    "清晰度检查.json",
    "水印检查.json",
    "广告检查.json",
)

# 按插入顺序保留最近 N 条的无时间戳缓存 JSON
CAPPED_CACHES: tuple[tuple[str, int], ...] = (
    ("视频尺寸.json", 2500),
    ("封面调整.json", 2500),
)

BROWSER_CACHE_DIR = "浏览器登录"


def _dir_bytes_and_count(p: Path) -> tuple[int, int]:
    if not p.exists():
        return 0, 0
    total = 0
    cnt = 0
    for r, _ds, fs in os.walk(p):
        for f in fs:
            fp = os.path.join(r, f)
            try:
                total += os.path.getsize(fp)
                cnt += 1
            except OSError:
                pass
    return total, cnt


def _old_backup_files(base: Path) -> list[Path]:
    out: list[Path] = []
    try:
        for p in base.iterdir():
            if not p.is_file():
                continue
            n = p.name
            if n.startswith("发布记录.sqlite.备份_") or n.startswith("设置.json.改"):
                out.append(p)
    except OSError:
        pass
    return out


def prune_temp_images(base: Path | None = None, days_override: int | None = None, now: float | None = None) -> dict[str, int]:
    """清理过期的临时截图与临时封面文件，返回 {'removed_files', 'freed_bytes'}。"""
    root = Path(base) if base is not None else data_dir()
    now_ts = time.time() if now is None else float(now)
    removed = 0
    freed = 0
    for sub, default_days in TEMP_IMAGE_DIRS:
        keep_days = default_days if days_override is None else max(0, int(days_override))
        cutoff = now_ts - keep_days * 86400.0
        d = root / sub
        if not d.is_dir():
            continue
        for r, ds, fs in os.walk(d, topdown=False):
            for f in fs:
                fp = os.path.join(r, f)
                try:
                    st = os.stat(fp)
                    if keep_days == 0 or st.st_mtime < cutoff:
                        os.unlink(fp)
                        removed += 1
                        freed += st.st_size
                except OSError:
                    pass
            # 删除已清空的日期子文件夹（不删顶层子目录本身）
            if os.path.normcase(os.path.abspath(r)) != os.path.normcase(os.path.abspath(str(d))):
                try:
                    if not os.listdir(r):
                        os.rmdir(r)
                except OSError:
                    pass
    return {"removed_files": removed, "freed_bytes": freed}


def prune_json_caches(
    base: Path | None = None,
    max_age_days: int = 60,
    now: float | None = None,
) -> dict[str, int]:
    """淘汰大检查 JSON 里的陈旧条目（原子替换，绝不损坏文件），返回 {'removed_entries', 'freed_bytes'}。"""
    root = Path(base) if base is not None else data_dir()
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - max(1, int(max_age_days)) * 86400.0
    removed = 0
    freed = 0

    def _rewrite_dict(p: Path, new_d: dict, old_size: int) -> int:
        tmp = p.with_suffix(f".{os.getpid()}.prune.tmp")
        raw = json.dumps(new_d, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            tmp.write_bytes(raw)
            os.replace(tmp, p)
            return max(0, old_size - len(raw))
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return 0

    for name in TIMESTAMPED_CACHES:
        p = root / name
        if not p.is_file():
            continue
        try:
            old_sz = p.stat().st_size
            data = json.loads(p.read_text("utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data:
            continue
        kept = {}
        drop_n = 0
        for k, v in data.items():
            if isinstance(v, dict) and v.get("at"):
                try:
                    if float(v["at"]) < cutoff:
                        drop_n += 1
                        continue
                except (TypeError, ValueError):
                    pass
            kept[k] = v
        if drop_n > 0:
            freed += _rewrite_dict(p, kept, old_sz)
            removed += drop_n

    for name, cap in CAPPED_CACHES:
        p = root / name
        if not p.is_file():
            continue
        try:
            old_sz = p.stat().st_size
            data = json.loads(p.read_text("utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or len(data) <= cap:
            continue
        items = list(data.items())
        drop_n = len(items) - cap
        kept = dict(items[-cap:])
        freed += _rewrite_dict(p, kept, old_sz)
        removed += drop_n

    return {"removed_entries": removed, "freed_bytes": freed}


def auto_prune(base: Path | None = None, temp_days: int = 7, cache_days: int = 60, now: float | None = None) -> dict[str, int]:
    """启动后后台自动维护：清理过期临时图 + 淘汰 60 天前旧 JSON 缓存（不碰浏览器登录缓存与核心数据库）。"""
    r1 = prune_temp_images(base=base, days_override=None if temp_days == 7 else temp_days, now=now)
    r2 = prune_json_caches(base=base, max_age_days=cache_days, now=now)
    return {
        "removed_files": r1["removed_files"],
        "removed_entries": r2["removed_entries"],
        "freed_bytes": r1["freed_bytes"] + r2["freed_bytes"],
    }


def cache_stats(base: Path | None = None) -> dict[str, Any]:
    """统计本地数据目录各类可清理缓存的大小（字节与文件数）。"""
    root = Path(base) if base is not None else data_dir()
    temp_bytes = temp_files = 0
    for sub, _days in TEMP_IMAGE_DIRS:
        b, c = _dir_bytes_and_count(root / sub)
        temp_bytes += b
        temp_files += c
    browser_bytes, browser_files = _dir_bytes_and_count(root / BROWSER_CACHE_DIR)
    backups = _old_backup_files(root)
    backup_bytes = sum((p.stat().st_size if p.is_file() else 0) for p in backups)
    json_bytes = 0
    for name in TIMESTAMPED_CACHES + tuple(n for n, _ in CAPPED_CACHES):
        p = root / name
        if p.is_file():
            try:
                json_bytes += p.stat().st_size
            except OSError:
                pass
    return {
        "data_dir": str(root),
        "temp_bytes": temp_bytes,
        "temp_files": temp_files,
        "browser_bytes": browser_bytes,
        "browser_files": browser_files,
        "backup_bytes": backup_bytes,
        "backup_files": len(backups),
        "json_bytes": json_bytes,
        "total_cleanable_bytes": temp_bytes + browser_bytes + backup_bytes,
    }


def clean_caches(
    base: Path | None = None,
    *,
    clean_temp_images: bool = True,
    keep_recent_days: int = 1,
    clean_old_backups: bool = True,
    clean_browser_cache: bool = False,
    prune_json: bool = True,
    cache_days: int = 45,
) -> dict[str, Any]:
    """一键清理缓存（供设置页按钮调用）：安全删除临时图 / 旧备份 / 可选浏览器登录缓存，并瘦身检查 JSON。"""
    root = Path(base) if base is not None else data_dir()
    freed = 0
    removed_files = 0
    removed_entries = 0

    if clean_temp_images:
        r1 = prune_temp_images(base=root, days_override=max(0, int(keep_recent_days)))
        freed += r1["freed_bytes"]
        removed_files += r1["removed_files"]

    if clean_old_backups:
        for p in _old_backup_files(root):
            try:
                sz = p.stat().st_size
                p.unlink()
                freed += sz
                removed_files += 1
            except OSError:
                pass

    if clean_browser_cache:
        bd = root / BROWSER_CACHE_DIR
        if bd.is_dir():
            b_sz, b_cnt = _dir_bytes_and_count(bd)
            try:
                shutil.rmtree(bd)
                freed += b_sz
                removed_files += b_cnt
            except OSError:
                # 若个别文件被占着，尽量逐个删掉其余文件
                for r, _ds, fs in os.walk(bd, topdown=False):
                    for f in fs:
                        fp = os.path.join(r, f)
                        try:
                            sz = os.path.getsize(fp)
                            os.unlink(fp)
                            freed += sz
                            removed_files += 1
                        except OSError:
                            pass

    if prune_json:
        r2 = prune_json_caches(base=root, max_age_days=cache_days)
        freed += r2["freed_bytes"]
        removed_entries += r2["removed_entries"]

    return {
        "freed_bytes": freed,
        "freed_mb": round(freed / (1024 * 1024), 1),
        "removed_files": removed_files,
        "removed_entries": removed_entries,
    }


def fmt_size(num_bytes: int) -> str:
    b = max(0, int(num_bytes or 0))
    if b >= 1024 * 1024 * 1024:
        return f"{b / (1024 ** 3):.2f} GB"
    if b >= 1024 * 1024:
        return f"{b / (1024 ** 2):.1f} MB"
    if b >= 1024:
        return f"{b / 1024:.0f} KB"
    return f"{b} B"
