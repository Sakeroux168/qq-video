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
import tempfile
import threading
import uuid
from pathlib import Path

ORIG_DIR = "横屏原片"
VERT_DIR = "竖屏"
CQ_MIN, CQ_MAX, DEFAULT_CQ = 21, 24, 24
CQ_CHOICES = [
    (21, "CQ 21 — 最清晰（最接近原片，体积较大）"),
    (22, "CQ 22 — 高画质（轻度压缩，极稳妥）"),
    (23, "CQ 23 — 均衡（肉眼看不出差，省约 3~4 成）"),
    (24, "CQ 24 — 推荐压缩（肉眼无损，省约 4~5 成体积）"),
]


def clamp_cq(val) -> int:
    try:
        v = int(val)
    except (TypeError, ValueError):
        return DEFAULT_CQ
    return max(CQ_MIN, min(CQ_MAX, v))


def configured_cq(cq: int | None = None) -> int:
    """读取当前生效的转竖屏 CQ 档位（显式传入优先，否则读设置.json 的 vertical_cq，默认 24）。"""
    if cq is not None:
        return clamp_cq(cq)
    try:
        import json
        from .config import data_dir
        p = data_dir() / "设置.json"
        if p.is_file():
            d = json.loads(p.read_text("utf-8-sig"))
            if isinstance(d, dict) and "vertical_cq" in d:
                return clamp_cq(d.get("vertical_cq"))
    except Exception:
        pass
    return DEFAULT_CQ
# 用户 2026-10-24:「改成竖屏时原本横屏的视频头和脚会模糊,改成黑边」→ 原画面缩到 1080 宽放中间,上下补纯黑
FILTER = ("[0:v]scale=1080:-2:flags=bicubic,"
          "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
_NOWIN = 0x08000000 if os.name == "nt" else 0
_LOW_PRIO = (_NOWIN | 0x00004000) if os.name == "nt" else 0
_GPU_MODE_CACHE: dict[str, str] = {}
_GPU_CACHE_LOCK = threading.Lock()


def ffmpeg_path() -> str:
    from .config import app_dir
    for p in (os.environ.get("QE_FFMPEG", ""),
              str(app_dir() / "ffmpeg.exe"),
              str(app_dir() / "_internal" / "ffmpeg.exe"),
              str(app_dir().parent / "百家号发布软件" / "百家号发布助手2" / "ffmpeg.exe"),
              r"E:\软件\百家号发布软件\百家号发布软件\百家号发布助手2\ffmpeg.exe"):
        if p and os.path.isfile(p):
            return p
    return shutil.which("ffmpeg") or ""


def probe(path: str, ffmpeg: str = "") -> dict:
    """{"w", "h", "rot", "dur", "has_audio", "fps", "kbps"};读不出来 w=h=0。转过 90 度的(手机竖着拍、存成横的)按转过以后算。
    2026-12-09:共享盘 X: 并发扫描偶尔瞬间抖动/超时导致读出 w=0，非空真文件自动隔 0.4s 重试 1 次。"""
    ff = ffmpeg or ffmpeg_path()
    txt = ""
    for attempt in range(2):
        try:
            p = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True, timeout=30, creationflags=_LOW_PRIO)
            txt = (p.stderr or b"").decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            txt = ""
        if re.search(r"Stream #\S+.*?Video:.*?(\d{2,5})x(\d{2,5})", txt):
            break
        if attempt == 0:
            try:
                if os.path.isfile(path) and os.path.getsize(path) > 0:
                    import time as _t
                    _t.sleep(0.4)
                    continue
            except OSError:
                pass
        break
    w = h = rot = 0
    dur = 0.0
    fps = 0.0
    kbps = 0
    m = re.search(r"Stream #\S+.*?Video:.*?(\d{2,5})x(\d{2,5})", txt)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    vline = ""
    mv = re.search(r"Stream #\S+.*?Video:[^\r\n]+", txt)
    if mv:
        vline = mv.group(0)
        mf = re.search(r"(\d+(?:\.\d+)?)\s*fps", vline) or re.search(r"(\d+(?:\.\d+)?)\s*tbr", vline)
        if mf:
            try:
                fps = float(mf.group(1))
            except ValueError:
                fps = 0.0
        mb = re.search(r"(\d+)\s*kb/s", vline)
        if mb:
            kbps = int(mb.group(1))
    if not kbps:
        mb2 = re.search(r"bitrate:\s*(\d+)\s*kb/s", txt)
        if mb2:
            kbps = int(mb2.group(1))
    m = re.search(r"rotate\s*:\s*(-?\d+)", txt) or re.search(r"rotation of (-?[\d.]+) degrees", txt)
    if m:
        rot = int(abs(float(m.group(1)))) % 180
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", txt)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    if not kbps and dur > 0.5:
        try:
            kbps = int(os.path.getsize(path) * 8 / dur / 1000)
        except OSError:
            kbps = 0
    if rot == 90:
        w, h = h, w
    has_aud = bool(re.search(r"Stream #\S+.*?Audio:", txt))
    return {"w": w, "h": h, "rot": rot, "dur": dur, "has_audio": has_aud if (w or has_aud) else None,
            "fps": fps, "kbps": kbps}


def _target_max_kbps(info: dict | None, cq: int | None = None) -> int:
    """按原片视频码率、帧率与所选 CQ 档位算 VBR 上限：
    - 低码率原片(如 700~1500k 抖音/B站游戏片)严格跟原片码率封顶(最低仅兜 650k)，杜绝转竖屏体积倒涨 2~5 倍；
    - 高码率原片(如 8000k+)仍按 CQ 档位上限(4500~6500k)稳健压缩，60fps 额外留足余量不发糊。"""
    d = info or {}
    src_k = int(d.get("kbps") or 0)
    fps_hi = float(d.get("fps") or 0) >= 45.0
    cq_v = clamp_cq(DEFAULT_CQ if cq is None else cq)
    # (30fps上限, 60fps上限, 下限, 原片倍率)
    table = {
        21: (6000, 8000, 700, 1.30),
        22: (5500, 6500, 700, 1.22),
        23: (5000, 6000, 650, 1.18),
        24: (4500, 5500, 650, 1.15),
    }
    hi30, hi60, lo, mult = table[cq_v]
    hi = hi60 if fps_hi else hi30
    if src_k <= 0:
        return hi
    if cq_v == 21:
        # CQ 21 允许极高码率原片保留到 8000k，跟旧版高画质策略一致
        return max(lo, min(8000, int(round(src_k * mult))))
    return max(lo, min(hi, int(round(src_k * mult))))


def _gpu_full_mode(ff: str) -> str:
    """探测 ffmpeg + 当前显卡驱动是否支持单流 GPU 加速管线（返回 'pad' / 'scale_pad' / ''），按路径缓存一次。
    2026-12-10 彻底禁用 overlay_cuda（color 黑底 + overlay_cuda 双流 framesync 在实机 30/60fps 视频上会抽帧/跳帧 3%~9%）；
    改用单流直通的 pad_cuda 或 scale_cuda+hwdownload+pad，严格 1:1 保留每一帧与原始 PTS。"""
    key = os.path.normcase(os.path.abspath(ff)) if ff else ""
    if not key:
        return ""
    with _GPU_CACHE_LOCK:
        if key in _GPU_MODE_CACHE:
            return _GPU_MODE_CACHE[key]
    mode = ""
    try:
        pf = subprocess.run([ff, "-hide_banner", "-filters"], capture_output=True, timeout=10, creationflags=_NOWIN)
        ftxt = (pf.stdout or b"").decode("utf-8", "replace")
        has_scale = "scale_cuda" in ftxt
        has_pad = "pad_cuda" in ftxt
        if has_scale:
            cand = "pad" if has_pad else "scale_pad"
            if cand == "pad":
                tcmd = [ff, "-hide_banner", "-loglevel", "error", "-init_hw_device", "cuda=cu:0", "-filter_hw_device", "cu",
                        "-f", "lavfi", "-i", "color=c=black:s=640x360:d=0.1:r=30",
                        "-vf", "format=nv12,hwupload_cuda,scale_cuda=360:-2:interp_algo=bicubic,pad_cuda=360:640:(ow-iw)/2:(oh-ih)/2:black",
                        "-c:v", "h264_nvenc", "-preset", "p3", "-f", "null", "-"]
            else:
                vf = ("format=nv12,hwupload_cuda,scale_cuda=360:-2:interp_algo=bicubic:format=nv12,"
                      "hwdownload,format=nv12,pad=360:640:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
                tcmd = [ff, "-hide_banner", "-loglevel", "error", "-init_hw_device", "cuda=cu:0", "-filter_hw_device", "cu",
                        "-f", "lavfi", "-i", "color=c=black:s=640x360:d=0.1:r=30",
                        "-vf", vf,
                        "-c:v", "h264_nvenc", "-preset", "p3", "-f", "null", "-"]
            pt = subprocess.run(tcmd, capture_output=True, timeout=15, creationflags=_NOWIN)
            if pt.returncode == 0:
                mode = cand
    except (OSError, subprocess.SubprocessError):
        mode = ""
    with _GPU_CACHE_LOCK:
        _GPU_MODE_CACHE[key] = mode
    return mode


def _pick_work_tmp(src: Path, dst_tmp: Path) -> Path:
    """原片在共享盘/异盘且本机临时盘剩余 >= 1GB 时，转码与 +faststart 先落本机 SSD 临时文件，减少一半网络盘 IO。"""
    try:
        tdir = Path(tempfile.gettempdir())
        d_src = os.path.splitdrive(os.path.abspath(str(src)))[0].lower()
        d_tmp = os.path.splitdrive(os.path.abspath(str(tdir)))[0].lower()
        if d_src and d_tmp and d_src != d_tmp and shutil.disk_usage(str(tdir)).free >= 1024 * 1024 * 1024:
            return tdir / f"qe_vert_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
    except OSError:
        pass
    return dst_tmp


def is_landscape(info: dict) -> bool:
    return info.get("w", 0) > info.get("h", 0) > 0


# 标准竖屏 9:16 = 0.5625;宽 / 高超过 0.6 就算「不够竖」(3:4 = 0.75、正方形 = 1),
# 用户 2026-10-15:「偏正方形的视频 尽量处理成标准竖屏」—— 和横屏一样一键转成 1080×1920(上下黑边,中间原画面)。
VERTICAL_MAX = 0.6


def is_squarish(info: dict) -> bool:
    """竖着但不够竖(3:4、正方形这种);横屏不算在这里。"""
    w, h = info.get("w", 0), info.get("h", 0)
    return w > 0 and h > 0 and w <= h and w / h > VERTICAL_MAX


def _cmd(ff: str, src: str, dst: str, nvenc: bool | str, progress: bool = False,
         max_kbps: int = 4500, fps: float = 30.0, cq: int = DEFAULT_CQ) -> list[str]:
    cap = max(650, int(max_kbps or 4500))
    cq_v = clamp_cq(cq)
    crf_map = {21: 21, 22: 21, 23: 22, 24: 23}
    crf_s = str(crf_map[cq_v])
    cq_s = str(cq_v)
    prog = ["-progress", "pipe:1", "-nostats"] if progress else []
    nv_hq = [
        "-c:v", "h264_nvenc", "-preset", "p4", "-profile:v", "high",
        "-rc", "vbr", "-cq", cq_s, "-b:v", "0",
        "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
        "-spatial_aq", "1", "-rc-lookahead", "16",
    ]
    if nvenc == "gpu_pad":
        return [
            ff, "-hide_banner", "-loglevel", "error", "-y",
            "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", src,
            "-vf", "scale_cuda=1080:-2:interp_algo=bicubic,pad_cuda=1080:1920:(ow-iw)/2:(oh-ih)/2:black",
            *nv_hq,
            "-c:a", "copy", "-movflags", "+faststart", *prog, dst,
        ]
    if nvenc == "gpu_scale_pad":
        # 2026-12-10 单流直通管线：CUDA 硬件解码 + scale_cuda 缩放 → hwdownload + pad 补黑边 → NVENC 编码。
        # 无独立黑底时钟与双流 framesync，严格 1:1 保留每一帧与原始时间戳（30/60fps/变帧率实测 0 丢帧）。
        vf = ("scale_cuda=1080:-2:interp_algo=bicubic:format=nv12,"
              "hwdownload,format=nv12,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1")
        return [
            ff, "-hide_banner", "-loglevel", "error", "-y",
            "-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i", src,
            "-vf", vf,
            *nv_hq,
            "-c:a", "copy", "-movflags", "+faststart", *prog, dst,
        ]
    if nvenc == "nvenc_basic":
        enc = ["-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", cq_s, "-b:v", "0",
               "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"]
    elif nvenc:
        enc = nv_hq
    else:
        enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", crf_s,
               "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"]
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


def paired_orig(path: str) -> str:
    """若 path 位于「竖屏」子文件夹内，去上一级目录找同名横屏原片；找不到返回 ""。"""
    p = Path(path)
    if p.parent.name != VERT_DIR:
        return ""
    parent = p.parent.parent
    if not parent.is_dir():
        return ""
    from .folders import VIDEO_EXTS
    stem_l = p.stem.casefold()
    stem_s = p.stem.strip().casefold()
    fallback = ""
    try:
        for name in os.listdir(parent):
            st, ext = os.path.splitext(name)
            if ext.lower() not in VIDEO_EXTS:
                continue
            full = parent / name
            if not full.is_file():
                continue
            if st.casefold() == stem_l:
                return str(full)
            if not fallback and st.strip().casefold() == stem_s:
                fallback = str(full)
    except OSError:
        return ""
    return fallback


def paired_vert(path: str) -> str:
    """若 path 位于外层目录，去同级「竖屏」子文件夹里找同名竖屏版；找不到返回 ""。"""
    p = Path(path)
    if p.parent.name == VERT_DIR:
        return ""
    vdir = p.parent / VERT_DIR
    if not vdir.is_dir():
        return ""
    from .folders import VIDEO_EXTS
    stem_l = p.stem.casefold()
    stem_s = p.stem.strip().casefold()
    fallback = ""
    try:
        for name in os.listdir(vdir):
            st, ext = os.path.splitext(name)
            if ext.lower() not in VIDEO_EXTS:
                continue
            full = vdir / name
            if not full.is_file():
                continue
            if st.casefold() == stem_l:
                return str(full)
            if not fallback and st.strip().casefold() == stem_s:
                fallback = str(full)
    except OSError:
        return ""
    return fallback


def to_vertical(path: str, ffmpeg: str = "", stop=None, keep_orig: bool = True,
                on_progress=None, total_dur: float = 0.0, cq: int | None = None,
                out_subdir: str = "") -> tuple[str, str]:
    """转成竖屏：
    - out_subdir 非空（如 '竖屏'）：原片留在原目录不动，转好的放进同目录 out_subdir 子文件夹，同名封面一并复制一份过去；
      返回 (竖屏的新位置, 原片位置)。若原片本身已在 out_subdir 里，则原地替换防套娃。
    - out_subdir 为空（兼容旧调用）：keep_orig=True 原片挪进「横屏原片」，keep_orig=False 原片删掉。
    on_progress(done_sec, total_sec):可选实时编码时长回调；cq: 21~24（缺省自动读设置里的 vertical_cq）。
    出错一律抛 RuntimeError,原片放回原处、临时文件删掉(2026-10-15 审查:OSError 时会留下 _处理中_ 文件)。"""
    ff = ffmpeg or ffmpeg_path()
    if not ff:
        raise RuntimeError("找不到 ffmpeg.exe")
    src = Path(path)
    sub = (out_subdir or "").strip()
    if sub and src.parent.name == sub:
        sub = ""
    # 临时文件名只带进程号和随机串(不拼原文件名:NAS Linux 单文件名上限 255 字节,长中文标题再加前缀会报 WinError 123)
    dst_tmp = src.with_name(f"_处理中_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4")
    work_tmp = _pick_work_tmp(src, dst_tmp)
    try:
        return _convert(src, work_tmp, dst_tmp, ff, stop, keep_orig, on_progress=on_progress, total_dur=total_dur, cq=cq, out_subdir=sub)
    except RuntimeError:
        raise
    except OSError as e:
        raise RuntimeError(f"转竖屏失败(文件挪不动:{e.strerror or e})")
    finally:
        if work_tmp != dst_tmp:
            work_tmp.unlink(missing_ok=True)
        dst_tmp.unlink(missing_ok=True)


def _convert(src: Path, work_tmp: Path, dst_tmp: Path, ff: str, stop, keep_orig: bool = True,
             on_progress=None, total_dur: float = 0.0, cq: int | None = None,
             out_subdir: str = "") -> tuple[str, str]:
    import time
    err = ""
    use_prog = on_progress is not None
    cq_val = configured_cq(cq)
    info: dict = {}
    try:
        info = probe(str(src), ff)
    except Exception:
        info = {}
    dur_val = float(total_dur or info.get("dur") or 0.0)
    max_kbps = _target_max_kbps(info, cq=cq_val)
    fps_val = float(info.get("fps") or 0.0)
    rot_val = int(info.get("rot") or 0)
    sw, sh = int(info.get("w") or 0), int(info.get("h") or 0)

    # 4 级编码管线：单流 GPU 加速(NVDEC+scale_cuda+pad+NVENC High/AQ) → CPU 滤镜+NVENC High/AQ → 基础 NVENC → CPU 兜底(libx264)
    modes: list[bool | str] = []
    gmode = _gpu_full_mode(ff)
    if gmode and rot_val == 0 and (sw <= 0 or sh <= 0 or (sw * 1920 >= sh * 1080)):
        modes.append("gpu_pad" if gmode == "pad" else "gpu_scale_pad")
    modes.extend([True, "nvenc_basic", False])

    for nvenc in modes:
        reader_th = None
        try:
            if use_prog:
                try:
                    on_progress(0.0, dur_val)
                except Exception:
                    pass
            p = subprocess.Popen(
                _cmd(ff, str(src), str(work_tmp), nvenc, progress=use_prog, max_kbps=max_kbps, fps=fps_val, cq=cq_val),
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
                    work_tmp.unlink(missing_ok=True)
                    raise RuntimeError("停下了")
            if reader_th is not None:
                reader_th.join(timeout=1.5)
            err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
            if p.returncode == 0 and work_tmp.is_file() and work_tmp.stat().st_size > 1024:
                if use_prog and dur_val > 0:
                    try:
                        on_progress(dur_val, dur_val)
                    except Exception:
                        pass
                break
        except OSError as e:
            err = str(e)
        work_tmp.unlink(missing_ok=True)
    else:
        raise RuntimeError(f"转竖屏失败:{err[-200:] or '不知道为什么'}")
    # 若在本机 SSD 中转完成，一次性顺序拷回原目录临时文件再原子替换（防跨盘 rename 报错与中途断网损原片）
    if work_tmp != dst_tmp:
        shutil.copyfile(str(work_tmp), str(dst_tmp))
        work_tmp.unlink(missing_ok=True)
    tmp = dst_tmp
    if out_subdir:
        vdir = src.parent / out_subdir
        if vdir.exists() and not vdir.is_dir():
            raise RuntimeError(f"转竖屏失败:文件夹里有个叫「{out_subdir}」的文件挡着,竖屏视频没地方放")
        vdir.mkdir(exist_ok=True)
        out = vdir / f"{src.stem}.mp4"
        os.replace(tmp, out)
        # 原片留在原目录不动；若有同名封面图，顺手复制一份到「竖屏」里，发视频时直接配得上
        try:
            from .apicover import find_all
            for cov in find_all(str(src)):
                c_dst = vdir / (src.stem + Path(cov).suffix)
                if not c_dst.exists():
                    shutil.copy2(cov, str(c_dst))
        except Exception:
            pass
        return str(out), str(src)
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


# ---------------- 4K / 超高码率竖屏「大胖子瘦身」（2026-12-23） ----------------
SLIM_MAX_W = 1080
SLIM_MAX_H = 1920
SLIM_MIN_KBPS = 4500
SLIM_MIN_BYTES = 25 * 1024 * 1024
SLIM_MIN_SAVE_RATIO = 0.20
SLIM_FILTER = (
    "scale='min(1080,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease:flags=bicubic,"
    "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
)


def needs_slim(info: dict | None, path: str = "") -> bool:
    """判断一条本来就是竖屏的视频是否属于「4K / 超高码率大胖子」：
    - 仅针对标准竖屏（横屏/偏方走转竖屏）且不在「竖屏」子文件夹里（防重复压）；
    - 满足「分辨率超过 1080×1920（如 2K/4K/8K）」或「码率 ≥ 4500 kbps 且体积 ≥ 25 MB」才触发；
    - 正常 1080p/720p 低码率竖屏一律返回 False，原片直发绝不压糊。"""
    d = info or {}
    w, h = int(d.get("w") or 0), int(d.get("h") or 0)
    if w <= 0 or h <= 0:
        return False
    if is_landscape(d) or is_squarish(d):
        return False
    if path:
        try:
            if Path(path).parent.name == VERT_DIR:
                return False
        except Exception:
            pass
    if w > SLIM_MAX_W or h > SLIM_MAX_H:
        return True
    kbps = int(d.get("kbps") or 0)
    fbytes = 0
    if path:
        try:
            fbytes = os.path.getsize(path)
        except OSError:
            fbytes = 0
    if not kbps and fbytes > 0:
        dur = float(d.get("dur") or 0.0)
        if dur > 0.5:
            kbps = int(fbytes * 8 / dur / 1000)
    return kbps >= SLIM_MIN_KBPS and fbytes >= SLIM_MIN_BYTES


def _slim_cmd(ff: str, src: str, dst: str, nvenc: bool | str, *, max_kbps: int = 4500, cq: int = 23) -> list[str]:
    cap = max(1200, min(6000, int(max_kbps or 4500)))
    cq_v = clamp_cq(cq)
    cq_s = str(cq_v)
    crf_s = str(max(19, cq_v - 1))
    if nvenc == "nvenc_basic":
        enc = ["-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", cq_s, "-b:v", "0",
               "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"]
    elif nvenc:
        enc = ["-c:v", "h264_nvenc", "-preset", "p4", "-profile:v", "high",
               "-rc", "vbr", "-cq", cq_s, "-b:v", "0",
               "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
               "-spatial-aq", "1", "-aq-strength", "8", "-rc-lookahead", "16"]
    else:
        enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", crf_s,
               "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k"]
    return [ff, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
            "-vf", SLIM_FILTER, *enc, "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-movflags", "+faststart", dst]


def slim_vertical(
    path: str,
    ffmpeg: str = "",
    stop=None,
    cq: int | None = None,
    out_subdir: str = VERT_DIR,
    min_save_ratio: float = SLIM_MIN_SAVE_RATIO,
) -> tuple[str, str, bool]:
    """把 4K / 超高码率竖屏大胖子压成 1080p 高画质 H.264 8-bit。
    返回 (最终文件路径, 原片路径, 是否采用了压缩稿)：
    - 若压缩后体积省不到 min_save_ratio（默认 20%），自动放弃压缩稿、保留原片直发（返回 False）；
    - 采用压缩稿时放进同目录「竖屏」子文件夹，原片保留不动，同名封面一并复制过去。"""
    ff = ffmpeg or ffmpeg_path()
    if not ff:
        raise RuntimeError("找不到 ffmpeg.exe")
    src = Path(path)
    orig_bytes = src.stat().st_size if src.is_file() else 0
    info = probe(str(src), ff)
    fps_hi = float(info.get("fps") or 0.0) >= 45.0
    cq_val = configured_cq(cq)
    cap = 5500 if fps_hi else 4500

    sub = (out_subdir or "").strip()
    if sub and src.parent.name == sub:
        sub = ""
    dst_tmp = src.with_name(f"_瘦身中_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4")
    work_tmp = _pick_work_tmp(src, dst_tmp)
    try:
        err = ""
        for nvenc in (True, "nvenc_basic", False):
            try:
                p = subprocess.Popen(
                    _slim_cmd(ff, str(src), str(work_tmp), nvenc, max_kbps=cap, cq=cq_val),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=_NOWIN,
                )
                while p.poll() is None:
                    try:
                        p.wait(0.5)
                    except subprocess.TimeoutExpired:
                        pass
                    if stop and stop():
                        p.kill()
                        p.wait()
                        work_tmp.unlink(missing_ok=True)
                        raise RuntimeError("停下了")
                err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
                if p.returncode == 0 and work_tmp.is_file() and work_tmp.stat().st_size > 1024:
                    break
            except OSError as e:
                err = str(e)
            work_tmp.unlink(missing_ok=True)
        else:
            raise RuntimeError(f"高码率瘦身失败:{err[-200:] or '未知错误'}")

        new_bytes = work_tmp.stat().st_size
        if orig_bytes > 0 and min_save_ratio > 0 and new_bytes > orig_bytes * (1.0 - min_save_ratio):
            work_tmp.unlink(missing_ok=True)
            return str(src), str(src), False

        if work_tmp != dst_tmp:
            shutil.copyfile(str(work_tmp), str(dst_tmp))
            work_tmp.unlink(missing_ok=True)
        tmp = dst_tmp
        if sub:
            vdir = src.parent / sub
            if vdir.exists() and not vdir.is_dir():
                raise RuntimeError(f"文件夹里有个叫「{sub}」的文件挡着")
            vdir.mkdir(exist_ok=True)
            out = vdir / f"{src.stem}.mp4"
            _retry_fs(os.replace, tmp, out)
            try:
                from .apicover import find_all
                for cov in find_all(str(src)):
                    c_dst = vdir / (src.stem + Path(cov).suffix)
                    if not c_dst.exists():
                        shutil.copy2(cov, str(c_dst))
            except Exception:
                pass
            return str(out), str(src), True
        out_p, orig_p = _replace_orig(src, tmp)
        return out_p, orig_p, True
    finally:
        if work_tmp != dst_tmp:
            work_tmp.unlink(missing_ok=True)
        dst_tmp.unlink(missing_ok=True)
