"""横屏视频 → 竖屏(1080×1920):原画面缩到 1080 宽放中间,上下补纯黑(用户 2026-10-24 从糊底改成黑边)。

快的办法(2026-10-15 在这台电脑上试过:53 秒 1080p 一条 8.7 秒,3 条一起 19 秒):
- 用显卡编码 h264_nvenc,声音直接拷不重编;显卡不行就退回 libx264 veryfast。
- 用百家号发布助手2 带的 ffmpeg 4.2.2(ainame 带的 ffmpeg 8 要新显卡驱动,这台用不了)。

原片:keep_orig=True 挪到同一个文件夹里的「横屏原片」里;keep_orig=False(16 个号页,用户 2026-10-20:「处理完原视频就不需要了
直接删了就行」)转好以后直接删掉。转好的竖屏都用原来的名字放回原处;转失败的什么都不动。
"""
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

ORIG_DIR = "横屏原片"
# 用户 2026-10-24:「改成竖屏时原本横屏的视频头和脚会模糊,改成黑边」→ 原画面缩到 1080 宽放中间,上下补纯黑
FILTER = ("[0:v]scale=1080:-2:flags=bicubic,"
          "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
_NOWIN = 0x08000000 if os.name == "nt" else 0


def ffmpeg_path() -> str:
    from .config import app_dir
    for p in (os.environ.get("QE_FFMPEG", ""),
              str(app_dir() / "ffmpeg.exe"),
              str(app_dir().parent / "百家号发布软件" / "百家号发布助手2" / "ffmpeg.exe"),
              r"E:\软件\百家号发布软件\百家号发布软件\百家号发布助手2\ffmpeg.exe"):
        if p and os.path.isfile(p):
            return p
    return shutil.which("ffmpeg") or ""


def probe(path: str, ffmpeg: str = "") -> dict:
    """{"w", "h", "rot", "dur"};读不出来 w=h=0。转过 90 度的(手机竖着拍、存成横的)按转过以后算。"""
    ff = ffmpeg or ffmpeg_path()
    try:
        p = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True, timeout=30, creationflags=_NOWIN)
        txt = (p.stderr or b"").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        txt = ""
    w = h = rot = 0
    dur = 0.0
    m = re.search(r"Stream #\S+.*?Video:.*?(\d{2,5})x(\d{2,5})", txt)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    m = re.search(r"rotate\s*:\s*(-?\d+)", txt) or re.search(r"rotation of (-?[\d.]+) degrees", txt)
    if m:
        rot = int(abs(float(m.group(1)))) % 180
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", txt)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    if rot == 90:
        w, h = h, w
    has_aud = bool(re.search(r"Stream #\S+.*?Audio:", txt))
    return {"w": w, "h": h, "rot": rot, "dur": dur, "has_audio": has_aud if (w or has_aud) else None}


def is_landscape(info: dict) -> bool:
    return info.get("w", 0) > info.get("h", 0) > 0


# 标准竖屏 9:16 = 0.5625;宽 / 高超过 0.6 就算「不够竖」(3:4 = 0.75、正方形 = 1),
# 用户 2026-10-15:「偏正方形的视频 尽量处理成标准竖屏」—— 和横屏一样一键转成 1080×1920(上下黑边,中间原画面)。
VERTICAL_MAX = 0.6


def is_squarish(info: dict) -> bool:
    """竖着但不够竖(3:4、正方形这种);横屏不算在这里。"""
    w, h = info.get("w", 0), info.get("h", 0)
    return w > 0 and h > 0 and w <= h and w / h > VERTICAL_MAX


def _cmd(ff: str, src: str, dst: str, nvenc: bool, progress: bool = False) -> list[str]:
    enc = (["-c:v", "h264_nvenc", "-preset", "fast", "-b:v", "6M"] if nvenc
           else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"])
    prog = ["-progress", "pipe:1", "-nostats"] if progress else []
    return [ff, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-filter_complex", FILTER,
            *enc, "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", *prog, dst]


def parse_ffmpeg_progress_line(line: str) -> float | None:
    """解析 ffmpeg -progress pipe:1 输出的已编码秒数（支持 out_time_us / out_time_ms / out_time）。"""
    s = (line or "").strip()
    if s.startswith("out_time_us=") or s.startswith("out_time_ms="):
        raw = s.split("=", 1)[1].strip()
        try:
            v = int(raw)
            if v >= 0:
                return v / 1_000_000.0
        except ValueError:
            return None
    elif s.startswith("out_time="):
        raw = s.split("=", 1)[1].strip()
        parts = raw.split(":")
        if len(parts) == 3:
            try:
                return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            except ValueError:
                return None
    return None


def to_vertical(path: str, ffmpeg: str = "", stop=None, keep_orig: bool = True,
                on_progress=None, total_dur: float = 0.0) -> tuple[str, str]:
    """转成竖屏,原片挪进「横屏原片」(keep_orig=False:原片删掉)。返回 (竖屏的位置, 原片的新位置;删了就是 "")。
    on_progress(done_sec, total_sec):可选实时编码时长回调。
    出错一律抛 RuntimeError,原片放回原处、临时文件删掉(2026-10-15 审查:OSError 时会留下 _处理中_ 文件)。"""
    ff = ffmpeg or ffmpeg_path()
    if not ff:
        raise RuntimeError("找不到 ffmpeg.exe")
    src = Path(path)
    # 临时文件名只带进程号和随机串(不拼原文件名:NAS Linux 单文件名上限 255 字节,长中文标题再加前缀会报 WinError 123)
    tmp = src.with_name(f"_处理中_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4")
    try:
        return _convert(src, tmp, ff, stop, keep_orig, on_progress=on_progress, total_dur=total_dur)
    except RuntimeError:
        raise
    except OSError as e:
        raise RuntimeError(f"转竖屏失败(文件挪不动:{e.strerror or e})")
    finally:
        tmp.unlink(missing_ok=True)


def _convert(src: Path, tmp: Path, ff: str, stop, keep_orig: bool = True,
             on_progress=None, total_dur: float = 0.0) -> tuple[str, str]:
    import threading
    import time
    err = ""
    use_prog = on_progress is not None
    dur_val = float(total_dur or 0.0)
    if use_prog and dur_val <= 0:
        try:
            dur_val = float(probe(str(src), ff).get("dur") or 0.0)
        except Exception:
            dur_val = 0.0
    for nvenc in (True, False):
        reader_th = None
        try:
            if use_prog:
                try:
                    on_progress(0.0, dur_val)
                except Exception:
                    pass
            p = subprocess.Popen(
                _cmd(ff, str(src), str(tmp), nvenc, progress=use_prog),
                stdout=(subprocess.PIPE if use_prog else subprocess.DEVNULL),
                stderr=subprocess.PIPE,
                creationflags=_NOWIN,
            )
            if use_prog and p.stdout is not None:
                def _drain_prog(stream):
                    last_t = 0.0
                    try:
                        for raw in stream:
                            sec = parse_ffmpeg_progress_line(raw.decode("utf-8", "replace"))
                            if sec is None:
                                continue
                            now = time.monotonic()
                            if now - last_t >= 0.35:
                                last_t = now
                                try:
                                    on_progress(min(sec, dur_val) if dur_val > 0 else sec, dur_val)
                                except Exception:
                                    pass
                    except Exception:
                        pass
                reader_th = threading.Thread(target=_drain_prog, args=(p.stdout,), daemon=True)
                reader_th.start()
            while p.poll() is None:
                try:
                    p.wait(0.5)
                except subprocess.TimeoutExpired:
                    pass
                if stop and stop():
                    p.kill()
                    p.wait()
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError("停下了")
            if reader_th is not None:
                reader_th.join(timeout=1.5)
            err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
            if p.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 1024:
                if use_prog and dur_val > 0:
                    try:
                        on_progress(dur_val, dur_val)
                    except Exception:
                        pass
                break
        except OSError as e:
            err = str(e)
        tmp.unlink(missing_ok=True)
    else:
        raise RuntimeError(f"转竖屏失败:{err[-200:] or '不知道为什么'}")
    if not keep_orig:
        return _replace_orig(src, tmp)
    odir = src.parent / ORIG_DIR
    if odir.exists() and not odir.is_dir():
        raise RuntimeError(f"转竖屏失败:文件夹里有个叫「{ORIG_DIR}」的文件挡着,原片没地方放")
    odir.mkdir(exist_ok=True)
    orig = odir / src.name
    k = 2
    while orig.exists():
        orig = odir / f"{src.stem} ({k}){src.suffix}"
        k += 1
    # 转好的放回原名(.mp4);a.mov 转出来的 a.mp4 撞上同文件夹里另一条 a.mp4 → 加 (2),不覆盖
    out = src.with_suffix(".mp4")
    k = 2
    while out.exists() and os.path.normcase(str(out)) != os.path.normcase(str(src)):
        from .topic import _numbered
        out = src.with_name(f"{_numbered(src.stem, k)}.mp4")
        k += 1
    _retry_fs(os.replace, src, orig)
    try:
        for _k in range(20):
            try:
                _retry_fs(os.rename, tmp, out)          # 不用 replace:另一条同时转完放了同名的也不会被盖掉
                break
            except FileExistsError:
                from .topic import _numbered
                k += 1
                out = src.with_name(f"{_numbered(src.stem, k)}.mp4")
        else:
            raise OSError("同名的太多,放不回去")
    except OSError:
        try:
            _retry_fs(os.replace, orig, src)            # 新的放不回去:把原片挪回来,当没转过
        except OSError:
            pass
        raise
    return str(out), str(orig)


def _retry_fs(fn, *args, retries: int = 5, base_wait: float = 0.3):
    """NAS/共享盘上刚关闭的 ffmpeg 或杀软/缩略图可能短暂锁住文件(WinError 32/5)，短退避重试几次即可避开。"""
    import time
    last = None
    for i in range(max(1, retries)):
        try:
            return fn(*args)
        except OSError as e:
            last = e
            winerr = getattr(e, "winerror", None)
            if not (isinstance(e, PermissionError) or winerr in (5, 32, 33)):
                raise
            if i + 1 >= retries:
                raise
            time.sleep(base_wait * (i + 1))
    if last is not None:
        raise last


def _replace_orig(src: Path, tmp: Path) -> tuple[str, str]:
    """转好的放回原名,原片删掉(转好的已经确认过不是空文件)。a.mp4:直接盖掉原来的;a.mov:放成 a.mp4(撞名加 (2)),再删 a.mov。"""
    from .topic import _numbered
    out = src.with_suffix(".mp4")
    if os.path.normcase(str(out)) == os.path.normcase(str(src)):
        _retry_fs(os.replace, tmp, src)                 # 一步换掉:遇到短暂占用自动退避重试
        return str(src), ""
    k = 2
    while out.exists():
        out = src.with_name(f"{_numbered(src.stem, k)}.mp4")
        k += 1
    _retry_fs(os.rename, tmp, out)
    try:
        _retry_fs(src.unlink)
    except FileNotFoundError:
        pass
    except OSError:
        pass
    return str(out), ""
