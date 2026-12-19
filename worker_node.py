"""企鹅号发布助手 · 纯后台算力子端（用户 2026-12-19，Nuitka 原生编译版）。

设计原则：
1. 纯空壳、零界面、零业务规则、零账号永久密钥：
   - 离开主控台完全休眠，啥也干不了；
   - 不依赖 PySide6 / OpenCV / AI 模型，只依赖标准库 + requests + ffmpeg.exe；
   - 永远不保存 client_id / client_secret，只在内存中使用主控按单下发的临时 access_token。
2. 纯后台不扰民：
   - Windows 进程自动降为 BELOW_NORMAL 优先级，绝不抢占电脑日常使用；
   - 支持主控一键远程「暂停接单 / 恢复 / 优雅退出」。
3. 配置文件：同目录 worker.json（由主控台一键生成），字段：
   {
     "master": "192.168.x.x:18620",
     "token": "6位配对码",
     "name": "空置电脑",
     "share_root": "X:\\2企鹅号视频",
     "max_vert": 2,
     "max_pub": 3,
     "low_priority": true
   }
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

API_BASE = "https://api.om.qq.com"
TRUNK = 8 * 1024 * 1024
TRUNK_TRIES = 3
VERT_DIR = "竖屏"
OUTRO_BAK_DIR = "结尾原片"
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".flv", ".wmv")
FILTER = "[0:v]scale=1080:-2:flags=bicubic,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
_NOWIN = 0x08000000 if os.name == "nt" else 0
_TOKEN_BAD = ("40001", "40014", "42001", "41001")
_SECRET_RE = re.compile(r"(client_secret|access_token|client_id|refresh_to(?:e)?ken)=[^&\s'\"]*", re.I)


def redact(s: str) -> str:
    return _SECRET_RE.sub(r"\1=***", str(s or ""))


def base_dir() -> Path:
    # Nuitka --onefile 时 sys.executable 指向临时解压目录，真正的 exe 路径在 NUITKA_ONEFILE_BINARY / sys.argv[0]
    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY", "").strip()
    if onefile_bin:
        return Path(onefile_bin).resolve().parent
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        if sys.argv and sys.argv[0]:
            try:
                p = Path(sys.argv[0]).resolve().parent
                if p.is_dir():
                    return p
            except OSError:
                pass
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_ffmpeg(cfg_ff: str = "") -> str:
    bd = base_dir()
    for p in (
        cfg_ff,
        os.environ.get("QE_FFMPEG", ""),
        str(bd / "ffmpeg.exe"),
        str(bd / "_internal" / "ffmpeg.exe"),
        r"E:\软件\百家号发布软件\企鹅号发布助手\ffmpeg.exe",
        shutil.which("ffmpeg") or "",
    ):
        if p and os.path.isfile(p):
            return p
    return ""


def set_low_priority():
    if os.name != "nt":
        return
    try:
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        h = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.kernel32.SetPriorityClass(h, BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass


def detect_gpu(ff: str) -> tuple[str, bool]:
    """检测本机 NVIDIA 显卡与 ffmpeg h264_nvenc 可用性。"""
    gpu_name = ""
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, timeout=5, creationflags=_NOWIN,
        )
        if p.returncode == 0:
            gpu_name = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()[0].strip()
    except Exception:
        pass
    has_nvenc = False
    if ff:
        try:
            p = subprocess.run(
                [ff, "-hide_banner", "-encoders"],
                capture_output=True, timeout=8, creationflags=_NOWIN,
            )
            txt = (p.stdout or b"").decode("utf-8", "replace")
            if "h264_nvenc" in txt:
                # 实际 1 帧冒烟验证，防止旧驱动假支持
                t = subprocess.run(
                    [ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                     "-i", "color=black:s=160x90:d=0.1", "-frames:v", "1",
                     "-c:v", "h264_nvenc", "-f", "null", "-"],
                    capture_output=True, timeout=12, creationflags=_NOWIN,
                )
                has_nvenc = (t.returncode == 0)
        except Exception:
            pass
    label = (f"{gpu_name} (NVENC)" if gpu_name else "NVENC") if has_nvenc else (f"{gpu_name} (CPU)" if gpu_name else "CPU")
    return label, has_nvenc


def safe_join(share_root: str, rel: str) -> str:
    if not share_root or not rel:
        return ""
    rp = str(rel).replace("/", os.sep).lstrip("\\/")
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


def rel_from(share_root: str, abs_path: str) -> str:
    if not share_root or not abs_path:
        return ""
    sr = os.path.normpath(os.path.abspath(share_root))
    ap = os.path.normpath(os.path.abspath(abs_path))
    rel = os.path.relpath(ap, sr)
    if rel.startswith("..") or os.path.isabs(rel):
        return ""
    return rel


def unique_path(dst: str) -> str:
    if not os.path.exists(dst):
        return dst
    base, ext = os.path.splitext(dst)
    i = 2
    while True:
        cand = f"{base} ({i}){ext}"
        if not os.path.exists(cand):
            return cand
        i += 1


def safe_move(src: str, dst: str) -> str:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tgt = unique_path(dst)
    try:
        os.replace(src, tgt)
        return tgt
    except OSError:
        tmp = tgt + f".tmp_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, tgt)
            try:
                os.remove(src)
            except OSError:
                pass
            return tgt
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise


def find_paired_covers(video_path: str) -> list[str]:
    d = os.path.dirname(video_path)
    stem = os.path.splitext(os.path.basename(video_path))[0]
    s_l = stem.casefold()
    s_s = stem.strip().casefold()
    out = []
    try:
        for n in os.listdir(d):
            ns, ne = os.path.splitext(n)
            if ne.lower() not in IMG_EXTS:
                continue
            fp = os.path.join(d, n)
            if os.path.isfile(fp) and (ns.casefold() == s_l or ns.strip().casefold() == s_s):
                out.append(fp)
    except OSError:
        pass
    return out


def find_paired_orig(video_path: str) -> str:
    p = Path(video_path)
    if p.parent.name != VERT_DIR:
        return ""
    parent = p.parent.parent
    if not parent.is_dir():
        return ""
    stem_l = p.stem.casefold()
    stem_s = p.stem.strip().casefold()
    fb = ""
    try:
        for n in os.listdir(parent):
            st, ext = os.path.splitext(n)
            if ext.lower() not in VIDEO_EXTS:
                continue
            fp = parent / n
            if not fp.is_file():
                continue
            if st.casefold() == stem_l:
                return str(fp)
            if not fb and st.strip().casefold() == stem_s:
                fb = str(fp)
    except OSError:
        pass
    return fb


def file_hashes(path: str) -> tuple[int, str, str]:
    md5, sha = hashlib.md5(), hashlib.sha1()
    size = 0
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(4 * 1024 * 1024), b""):
            md5.update(b)
            sha.update(b)
            size += len(b)
    return size, md5.hexdigest(), sha.hexdigest()


def resolve_share_root(cfg_root: str, cfg_unc: str = "") -> tuple[str, bool]:
    """智能定位共享盘目录：
    1) 优先用 worker.json 里的 share_root；
    2) 若盘符不同（如主机是 X:\\2企鹅号视频，这台电脑映在 Z:\\2企鹅号视频），自动扫 D:..Z: 同名目录；
    3) 若还没映射盘符，尝试直接走 share_unc（如 \\\\10.1.16.9\\文化8t2\\2企鹅号视频）。"""
    sr = str(cfg_root or r"X:\2企鹅号视频").strip()
    if sr and os.path.isdir(sr):
        return sr, True
    # 扫描 D:..Z: 找同名子目录（比如 \2企鹅号视频）
    _drv, rest = os.path.splitdrive(os.path.normpath(sr)) if sr else ("", "")
    rest_clean = rest.lstrip("\\/")
    if os.name == "nt" and rest_clean:
        for ch in "ZYXWVUTSRQPONMLKJIHGFED":
            cand = f"{ch}:\\{rest_clean}"
            if os.path.isdir(cand):
                return cand, True
    unc = str(cfg_unc or "").strip()
    if unc and os.path.isdir(unc):
        return unc, True
    return sr, False


class WorkerNode:
    def __init__(self, cfg: dict):
        self.master = str(cfg.get("master") or "").strip()
        if self.master and not self.master.startswith(("http://", "https://")):
            self.master = "http://" + self.master
        self.master = self.master.rstrip("/")
        self.token = str(cfg.get("token") or "").strip()
        self.name = str(cfg.get("name") or socket.gethostname() or "算力子端").strip()
        self._cfg_share_root = str(cfg.get("share_root") or r"X:\2企鹅号视频").strip()
        self._cfg_share_unc = str(cfg.get("share_unc") or "").strip()
        self.share_root, self.share_ok = resolve_share_root(self._cfg_share_root, self._cfg_share_unc)
        self.max_vert = max(1, min(5, int(cfg.get("max_vert") or 3)))
        self.max_pub = max(1, min(6, int(cfg.get("max_pub") or 3)))
        self.max_check = max(1, min(8, int(cfg.get("max_check") or 4)))
        self.low_priority = bool(cfg.get("low_priority", False))
        self.ff = find_ffmpeg(str(cfg.get("ffmpeg") or ""))
        self.worker_id = str(cfg.get("worker_id") or "") or f"w_{socket.gethostname()}_{uuid.uuid4().hex[:6]}"
        self.gpu_label, self.has_nvenc = detect_gpu(self.ff)
        self.paused = False
        self.stop_ev = threading.Event()
        self._vert_sem = threading.Semaphore(self.max_vert)
        self._pub_sem = threading.Semaphore(self.max_pub)
        self._check_sem = threading.Semaphore(self.max_check)
        self._sess = requests.Session()
        self._sess.trust_env = False
        self._log_lock = threading.Lock()
        self._log_path = base_dir() / "worker.log"

    def log(self, msg: str):
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {redact(msg)}\n"
        with self._log_lock:
            try:
                if self._log_path.is_file() and self._log_path.stat().st_size > 2 * 1024 * 1024:
                    self._log_path.write_text("", encoding="utf-8")
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError:
                pass

    def _post_master(self, path: str, body: dict, timeout: float = 20.0) -> dict:
        r = self._sess.post(
            self.master + path,
            json=body,
            headers={"X-QE-Token": self.token, "Content-Type": "application/json"},
            timeout=timeout,
        )
        r.raise_for_status()
        return r.json()

    def _progress(self, task_id: str, stage: str):
        try:
            self._post_master("/worker/progress", {"worker_id": self.worker_id, "task_id": task_id, "stage": stage}, timeout=8)
        except Exception:
            pass

    # ---------------- 原子任务 1: 显卡转竖屏 ----------------
    def _do_vertical(self, task: dict) -> dict:
        tid = task["task_id"]
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error": f"共享盘找不到原片:{task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error": "子端缺少 ffmpeg.exe"}
        cq = max(21, min(24, int(task.get("cq") or 24)))
        keep_orig = bool(task.get("keep_orig", True))
        crf_map = {21: "21", 22: "21", 23: "22", 24: "23"}
        src_p = Path(src)
        vert_dir = src_p.parent / VERT_DIR
        vert_dir.mkdir(parents=True, exist_ok=True)
        out_p = vert_dir / (src_p.stem + ".mp4")
        tmp_local = Path(tempfile.gettempdir()) / f"qe_wn_v_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        self._progress(tid, "显卡转竖屏中")
        try:
            enc = (
                ["-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                 "-maxrate", "4500k", "-bufsize", "9000k"]
                if self.has_nvenc
                else ["-c:v", "libx264", "-preset", "veryfast", "-crf", crf_map[cq]]
            )
            cmd = [
                self.ff, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src_p), "-filter_complex", FILTER,
                *enc, "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp_local),
            ]
            p = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=_NOWIN)
            if p.returncode != 0 and self.has_nvenc:
                # 显卡编失败自动兜底 libx264
                cmd_cpu = [
                    self.ff, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(src_p), "-filter_complex", FILTER,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", crf_map[cq],
                    "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp_local),
                ]
                p = subprocess.run(cmd_cpu, capture_output=True, timeout=600, creationflags=_NOWIN)
            if p.returncode != 0 or not tmp_local.is_file() or tmp_local.stat().st_size < 1024:
                err = (p.stderr or b"").decode("utf-8", "replace")[-200:]
                return {"ok": False, "error": f"转竖屏失败:{err or '输出为空'}"}
            # 原子写回共享盘 竖屏\
            dst_tmp = out_p.with_suffix(".mp4.part")
            shutil.copy2(str(tmp_local), str(dst_tmp))
            os.replace(str(dst_tmp), str(out_p))
            orig_rel = rel_from(self.share_root, str(src_p)) if keep_orig else ""
            if not keep_orig:
                try:
                    os.remove(str(src_p))
                except OSError:
                    pass
            return {"ok": True, "out_rel": rel_from(self.share_root, str(out_p)), "orig_rel": orig_rel}
        finally:
            try:
                if tmp_local.exists():
                    tmp_local.unlink()
            except OSError:
                pass

    # ---------------- 原子任务 2: 剪片尾 ----------------
    def _do_outro_cut(self, task: dict) -> dict:
        tid = task["task_id"]
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error": f"共享盘找不到原片:{task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error": "子端缺少 ffmpeg.exe"}
        start_sec = float(task.get("start_sec") or 0)
        if start_sec <= 1.0:
            return {"ok": False, "error": f"剪裁时间不合法:{start_sec}"}
        self._progress(tid, f"剪片尾({start_sec:.1f}s)")
        src_p = Path(src)
        tmp_local = Path(tempfile.gettempdir()) / f"qe_wn_o_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        try:
            enc = (
                ["-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", "22", "-b:v", "0"]
                if self.has_nvenc else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21"]
            )
            cmd = [
                self.ff, "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(src_p), "-t", f"{start_sec:.3f}",
                *enc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", str(tmp_local),
            ]
            p = subprocess.run(cmd, capture_output=True, timeout=300, creationflags=_NOWIN)
            if p.returncode != 0 or not tmp_local.is_file() or tmp_local.stat().st_size < 1024:
                err = (p.stderr or b"").decode("utf-8", "replace")[-200:]
                return {"ok": False, "error": f"剪片尾失败:{err or '输出为空'}"}
            bak_dir = src_p.parent / OUTRO_BAK_DIR
            bak_dir.mkdir(parents=True, exist_ok=True)
            bak_p = safe_move(str(src_p), str(bak_dir / src_p.name))
            out_p = src_p.with_suffix(".mp4")
            dst_tmp = out_p.with_suffix(".mp4.part")
            shutil.copy2(str(tmp_local), str(dst_tmp))
            os.replace(str(dst_tmp), str(out_p))
            return {
                "ok": True,
                "out_rel": rel_from(self.share_root, str(out_p)),
                "bak_rel": rel_from(self.share_root, bak_p),
            }
        finally:
            try:
                if tmp_local.exists():
                    tmp_local.unlink()
            except OSError:
                pass

    # ---------------- 原子任务 3: 拿临时 access_token 上传发布 + 挪归档 ----------------
    def _do_publish(self, task: dict) -> dict:
        tid = task["task_id"]
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error": f"共享盘找不到视频:{task.get('rel_path')}"}
        tok = [str(task.get("access_token") or "")]
        title = str(task.get("title") or "")
        cat = int(task.get("cat") or 0)
        aigc = str(task.get("aigc") or "2")
        self_declare = task.get("self_declare")
        cover_pic = str(task.get("cover_pic") or "")
        archive_rel = str(task.get("archive_rel") or "")

        sess = requests.Session()
        sess.trust_env = False

        def _refresh_tok():
            r = self._post_master("/worker/token", {"worker_id": self.worker_id, "task_id": tid}, timeout=20)
            if r.get("ok") and r.get("access_token"):
                tok[0] = str(r["access_token"])
                return tok[0]
            raise RuntimeError(str(r.get("err") or "刷新临时 token 失败"))

        def _api(method: str, path: str, what: str, timeout: float = 60.0, **kw):
            params = dict(kw.pop("params", {}) or {})
            for attempt in range(2):
                params["access_token"] = tok[0]
                try:
                    r = sess.request(method, API_BASE + path, params=params, timeout=timeout, **kw)
                    j = r.json()
                except requests.RequestException as e:
                    raise ConnectionError(f"{what}:网络异常({type(e).__name__})")
                except ValueError:
                    raise RuntimeError(f"{what}:企鹅号返回非 JSON(HTTP {r.status_code})")
                if isinstance(j, dict) and str(j.get("code", "")) == "0":
                    d = j.get("data")
                    return d if isinstance(d, dict) else {}
                code = str((j or {}).get("code") or "")
                msg = str((j or {}).get("msg") or "")
                if attempt == 0 and (code in _TOKEN_BAD or "token" in msg.lower()):
                    _refresh_tok()
                    continue
                raise _OmErr(f"{what}失败:{msg}(code {code})", code=code, fatal=(code in _TOKEN_BAD))
            raise _OmErr(f"{what}失败")

        try:
            self._progress(tid, "计算校验并准备上传")
            size, md5, sha = file_hashes(src)
            d = _api("POST", "/video/clientuploadready", "准备上传", json={"size": size, "md5": md5, "sha": sha})
            tx_id = d.get("transaction_id")
            if not tx_id:
                return {"ok": False, "error": "准备上传没拿到 transaction_id"}
            off = 0
            with open(src, "rb") as f:
                while off < size:
                    f.seek(off)
                    chunk = f.read(TRUNK)
                    pct = int(off * 100 / max(1, size))
                    self._progress(tid, f"上传中 {pct}%")
                    last_e = None
                    for k in range(TRUNK_TRIES):
                        try:
                            d = _api(
                                "POST", "/video/clientuploadtrunk", "上传视频", timeout=300,
                                data={"transaction_id": tx_id, "start_offset": str(off)},
                                files={"mediatrunk": (f"qepm-chunk-{off}", chunk, "application/octet-stream")},
                            )
                            last_e = None
                            break
                        except _OmErr:
                            raise
                        except Exception as e:
                            last_e = e
                            if k < TRUNK_TRIES - 1:
                                time.sleep(5)
                    if last_e is not None:
                        raise last_e
                    sent_to = off + len(chunk)
                    if sent_to >= size:
                        off = size
                    else:
                        try:
                            nxt = int(d["start_offset"])
                        except (KeyError, TypeError, ValueError):
                            nxt = sent_to
                        off = nxt if off < nxt <= size else sent_to

            self._progress(tid, "等待拿 vid")
            vid = ""
            end_v = time.time() + 300
            while time.time() < end_v:
                td = _api("GET", "/transaction/infoclient", "查进度", params={"transaction_id": tx_id})
                vid = td.get("vid") or ((td.get("article_info") or {}).get("article_video_info") or {}).get("vid") or ""
                if vid:
                    break
                if "失败" in str(td.get("transaction_status") or ""):
                    return {"ok": False, "error": f"上传后平台处理失败:{td.get('transaction_status')}"}
                time.sleep(1.5)
            if not vid:
                return {"ok": False, "error": "等待 vid 超时"}

            # 关键防重发与额度闸：发布前必须向主控领原子发车票！
            self._progress(tid, "向主控领发布许可")
            bp = self._post_master(
                "/worker/before_publish",
                {"worker_id": self.worker_id, "task_id": tid, "vid": vid},
                timeout=25,
            )
            if not bp.get("ok"):
                return {"ok": False, "error": str(bp.get("reason") or "主控取消发布")}
            if bp.get("access_token"):
                tok[0] = str(bp["access_token"])

            # 真正调用企鹅号发布接口（若网络超时/无回话，必须报 unknown=True 绝不重发！）
            self._progress(tid, "提交发布")
            body = {
                "title": title, "tags": "", "vid": vid, "cat": cat,
                "desc": title[:200], "aigc_userstatement": aigc,
            }
            if self_declare is not None:
                body["ext_info"] = json.dumps({"self_declare": int(self_declare)})
            if cover_pic:
                body["cover_pic"] = cover_pic
            cov_note = ""
            try:
                try:
                    pd = _api("POST", "/articlev2/clientpubvideo", "发布", json=body)
                except _OmErr as e:
                    if cover_pic and e.code and ("cover" in str(e).lower() or "封面" in str(e)):
                        cov_note = f"平台不收封面，改由平台自截"
                        body.pop("cover_pic", None)
                        pd = _api("POST", "/articlev2/clientpubvideo", "发布", json=body)
                    else:
                        raise
            except _OmErr as e:
                return {"ok": False, "code": e.code, "fatal": e.fatal, "error": str(e)}
            except Exception as e:
                return {"ok": False, "unknown": True, "vid": vid, "error": f"发布请求已发出但未收到回话({e})"}

            pub_tx = pd.get("transaction_id") or ""
            aid = pd.get("article_id") or ""
            st_pub = "处理中"
            if pub_tx:
                end_p = time.time() + 90
                while time.time() < end_p:
                    try:
                        td = _api("GET", "/transaction/infoclient", "查发布结果", params={"transaction_id": pub_tx})
                        s = str(td.get("transaction_status") or "")
                        if not aid:
                            aid = td.get("article_id") or ((td.get("article_info") or {}).get("article_id") or "")
                        if "成功" in s:
                            st_pub = "成功"
                            break
                        if "失败" in s:
                            return {"ok": False, "code": "pub_fail", "error": f"平台发布失败:{s}"}
                    except Exception:
                        break
                    time.sleep(2)
            else:
                st_pub = "成功"

            # 发完挪归档（连同同名封面 + 若在 竖屏\ 内连同上一级横屏原片）
            moved_rel = ""
            if archive_rel:
                arc_dir = safe_join(self.share_root, archive_rel)
                if arc_dir:
                    try:
                        in_vert = (Path(src).parent.name == VERT_DIR)
                        orig_p = find_paired_orig(src) if in_vert else ""
                        dst_dir = os.path.join(arc_dir, VERT_DIR) if in_vert else arc_dir
                        new_v = safe_move(src, os.path.join(dst_dir, os.path.basename(src)))
                        moved_rel = rel_from(self.share_root, new_v)
                        for cov in find_paired_covers(src):
                            try:
                                safe_move(cov, os.path.join(dst_dir, os.path.basename(cov)))
                            except OSError:
                                pass
                        if orig_p and os.path.isfile(orig_p):
                            try:
                                safe_move(orig_p, os.path.join(arc_dir, os.path.basename(orig_p)))
                            except OSError:
                                pass
                            for oc in find_paired_covers(orig_p):
                                try:
                                    safe_move(oc, os.path.join(arc_dir, os.path.basename(oc)))
                                except OSError:
                                    pass
                    except OSError:
                        pass

            return {
                "ok": True, "vid": vid, "article_id": aid,
                "transaction_id": pub_tx, "status": st_pub,
                "cover": cov_note, "moved_rel": moved_rel,
            }
        except _OmErr as e:
            return {"ok": False, "code": e.code, "fatal": e.fatal, "error": str(e)}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        finally:
            sess.close()

    # ---------------- 原子任务 4: 声音检查（纯 ffmpeg volumedetect） ----------------
    def _probe_media(self, path: str) -> dict:
        out = {"dur": 0.0, "w": 0, "h": 0, "has_audio": None}
        if not self.ff:
            return out
        try:
            r = subprocess.run([self.ff, "-hide_banner", "-i", path], capture_output=True, timeout=20, creationflags=_NOWIN)
            txt = (r.stderr or b"").decode("utf-8", "replace")
        except Exception:
            return out
        m_d = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", txt)
        if m_d:
            out["dur"] = int(m_d.group(1)) * 3600 + int(m_d.group(2)) * 60 + float(m_d.group(3))
        m_v = re.search(r"Stream #\S+.*?Video:.*?,\s*(\d{2,5})x(\d{2,5})", txt)
        if m_v:
            w, h = int(m_v.group(1)), int(m_v.group(2))
            m_rot = re.search(r"rotate\s*:\s*(-?\d+)|rotation of\s*(-?[\d.]+)", txt, re.I)
            if m_rot:
                deg = abs(float(m_rot.group(1) or m_rot.group(2) or 0))
                if int(round(deg)) % 180 == 90:
                    w, h = h, w
            out["w"], out["h"] = w, h
        if re.search(r"Stream #\S+.*?Video:", txt):
            out["has_audio"] = bool(re.search(r"Stream #\S+.*?Audio:", txt))
        return out

    def _do_audio_check(self, task: dict) -> dict:
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error": f"共享盘找不到原片:{task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error": "子端缺少 ffmpeg.exe"}
        has_audio = task.get("has_audio")
        dur = float(task.get("dur") or 0.0)
        if has_audio is False:
            return {"ok": True, "res": {"hits": [{"kind": "none"}]}}
        if has_audio is None and dur <= 0:
            info = self._probe_media(src)
            dur = float(info.get("dur") or 0.0)
            has_audio = info.get("has_audio")
            if has_audio is False:
                return {"ok": True, "res": {"hits": [{"kind": "none"}]}}

        short_dur, win, silent_db = 24.0, 8.0, -50.0
        if not dur or dur <= short_dur:
            windows = [(0.0, short_dur)]
        else:
            windows = []
            for f in (0.5, 0.15, 0.8):
                s = round(max(0.0, min(dur - win, dur * f)), 2)
                if not any(abs(s - x[0]) < 1.0 for x in windows):
                    windows.append((s, win))

        max_vol_re = re.compile(r"max_volume:\s*(-?[\d.]+|-inf)\s*dB", re.I)
        has_vid_re = re.compile(r"Stream #\S+.*?Video:")
        has_aud_re = re.compile(r"Stream #\S+.*?Audio:")
        n_ok = 0
        best_db = float("-inf")
        for s_t, w_t in windows:
            cmd = [
                self.ff, "-hide_banner", "-nostats", "-ss", f"{s_t:.2f}", "-t", f"{w_t:.2f}",
                "-i", src, "-vn", "-af", "volumedetect", "-f", "null", "-",
            ]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=60, creationflags=_NOWIN)
                txt = (r.stderr or b"").decode("utf-8", "replace")
            except Exception:
                continue
            m = max_vol_re.search(txt)
            if m:
                raw = m.group(1).lower()
                db = float("-inf") if raw == "-inf" else float(raw)
                n_ok += 1
                if db > best_db:
                    best_db = db
                if db >= silent_db:
                    return {"ok": True, "res": {"hits": []}}
            elif "does not contain any stream" in txt or (has_vid_re.search(txt) and not has_aud_re.search(txt)):
                return {"ok": True, "res": {"hits": [{"kind": "none"}]}}
        if not n_ok:
            return {"ok": False, "error": "读不出音频"}
        hit: dict = {"kind": "silent"}
        if best_db > float("-inf"):
            hit["max_db"] = round(best_db, 1)
        return {"ok": True, "res": {"hits": [hit]}}

    # ---------------- 原子任务 5: 远端视频抽帧（供主机结尾检查/字幕被裁使用，子端零 AI 密钥） ----------------
    def _do_extract_frames(self, task: dict) -> dict:
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error": f"共享盘找不到原片:{task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error": "子端缺少 ffmpeg.exe"}
        mode = str(task.get("mode") or "outro")
        dur = float(task.get("dur") or 0.0)
        w = int(task.get("w") or 0)
        h = int(task.get("h") or 0)
        if dur <= 0 or w <= 0 or h <= 0:
            info = self._probe_media(src)
            dur = float(dur or info.get("dur") or 0.0)
            w = int(w or info.get("w") or 0)
            h = int(h or info.get("h") or 0)
        if dur <= 0:
            return {"ok": False, "error": "读不出视频时长"}

        if mode == "crop":
            pts = [round(max(0.05, dur * f), 2) for f in (0.03, 0.15, 0.3, 0.45, 0.6, 0.75, 0.9)]
            vf = "scale='if(gte(iw,ih),min(960,iw),-2)':'if(gte(iw,ih),-2,min(960,ih))'"
        else:
            # 与 qe/outrocheck.tail_points 完全一致
            if dur <= 6.0:
                pts = [round(max(0.05, dur * f), 2) for f in (0.25, 0.55, 0.78, 0.94)]
            else:
                pts = [round(max(0.05, dur + off), 2) for off in (-5.0, -3.0, -1.3, -0.35)]
            tw = 360 if (h >= w and w > 0) else 480
            vf = f"scale={tw}:-2"

        frames = []
        for t in pts:
            cmd = [
                self.ff, "-v", "error", "-ss", f"{max(0.0, t):.2f}", "-i", src,
                "-frames:v", "1", "-vf", vf, "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-",
            ]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=_NOWIN)
                data = r.stdout or b""
                if not data and t >= dur - 0.6:
                    r2 = subprocess.run(
                        [self.ff, "-v", "error", "-sseof", "-0.15", "-i", src,
                         "-frames:v", "1", "-vf", vf, "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                        capture_output=True, timeout=30, creationflags=_NOWIN,
                    )
                    data = r2.stdout or b""
                if data:
                    frames.append({"t": t, "b64": base64.b64encode(data).decode("ascii")})
            except Exception:
                pass
        if not frames:
            return {"ok": False, "error": "读不出视频帧"}
        return {"ok": True, "dur": dur, "w": w, "h": h, "frames": frames}

    def _run_task(self, task: dict):
        tid = task.get("task_id") or ""
        kind = task.get("kind") or ""
        if kind in ("vertical", "outro_cut"):
            sem = self._vert_sem
        elif kind in ("audio_check", "extract_frames"):
            sem = self._check_sem
        else:
            sem = self._pub_sem
        with sem:
            if kind not in ("audio_check", "extract_frames"):
                self.log(f"接单 {kind} [{task.get('account','')}] {str(task.get('title',''))[:24]}")
            try:
                if kind == "vertical":
                    res = self._do_vertical(task)
                elif kind == "outro_cut":
                    res = self._do_outro_cut(task)
                elif kind == "publish_video":
                    res = self._do_publish(task)
                elif kind == "audio_check":
                    res = self._do_audio_check(task)
                elif kind == "extract_frames":
                    res = self._do_extract_frames(task)
                else:
                    res = {"ok": False, "error": f"未知任务类型:{kind}"}
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if kind not in ("audio_check", "extract_frames") or not res.get("ok"):
                self.log(f"交单 {kind} ok={res.get('ok')} {str(res.get('error') or res.get('article_id') or res.get('out_rel') or '')[:60]}")
            for _ in range(3):
                try:
                    self._post_master("/worker/complete", {"worker_id": self.worker_id, "task_id": tid, "result": res}, timeout=20)
                    break
                except Exception:
                    time.sleep(2)

    def _heartbeat_loop(self):
        while not self.stop_ev.is_set():
            try:
                if not self.share_ok or not os.path.isdir(self.share_root):
                    new_sr, new_ok = resolve_share_root(self._cfg_share_root, self._cfg_share_unc)
                    if new_ok and (not self.share_ok or new_sr != self.share_root):
                        self.log(f"自动定位到共享盘目录: {new_sr}")
                    self.share_root, self.share_ok = new_sr, new_ok
                r = self._post_master(
                    "/worker/heartbeat",
                    {
                        "worker_id": self.worker_id,
                        "name": self.name,
                        "hostname": socket.gethostname(),
                        "gpu": self.gpu_label,
                        "share_root": self.share_root,
                        "share_ok": self.share_ok,
                        "paused": self.paused,
                        "max_vert": self.max_vert,
                        "max_pub": self.max_pub,
                        "max_check": self.max_check,
                        "version": "3",
                    },
                    timeout=8,
                )
                cmd = str(r.get("cmd") or "")
                if cmd == "pause":
                    self.paused = True
                    self.log("主控指令：暂停接单")
                elif cmd == "resume":
                    self.paused = False
                    self.log("主控指令：恢复接单")
                elif cmd == "shutdown":
                    self.log("收到主控远程关闭指令，优雅退出")
                    self.stop_ev.set()
                    return
            except Exception:
                pass
            self.stop_ev.wait(4.5)

    def run_forever(self):
        if not self.master or not self.token:
            self.log("未配置主控地址或配对码，退出")
            return
        if self.low_priority:
            set_low_priority()
        self.log(f"纯后台子端启动: name={self.name} master={self.master} gpu={self.gpu_label} share={self.share_root}")
        hb = threading.Thread(target=self._heartbeat_loop, daemon=True, name="qe-wn-hb")
        hb.start()
        pool = ThreadPoolExecutor(max_workers=self.max_vert + self.max_pub + self.max_check + 2)
        try:
            while not self.stop_ev.is_set():
                if self.paused:
                    self.stop_ev.wait(1.5)
                    continue
                try:
                    r = self._post_master("/worker/poll", {"worker_id": self.worker_id}, timeout=12)
                    task = r.get("task")
                    if isinstance(task, dict) and task.get("task_id"):
                        pool.submit(self._run_task, task)
                        continue
                except Exception:
                    self.stop_ev.wait(3.0)
                    continue
                self.stop_ev.wait(0.25)
        finally:
            pool.shutdown(wait=True)
            self.log("纯后台子端已退出")


class _OmErr(RuntimeError):
    def __init__(self, msg: str, code: str = "", fatal: bool = False):
        super().__init__(redact(msg))
        self.code = code
        self.fatal = fatal


def _acquire_single_instance() -> bool:
    if os.name != "nt":
        return True
    try:
        m = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\QE_Compute_Worker_Node_Single")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _acquire_single_instance._handle = m
    except Exception:
        pass
    return True


def main():
    if not _acquire_single_instance():
        return
    bd = base_dir()
    cfg_p = bd / "worker.json"
    if not cfg_p.is_file():
        cwd_cfg = Path.cwd() / "worker.json"
        if cwd_cfg.is_file():
            cfg_p = cwd_cfg
            bd = cwd_cfg.parent
        else:
            try:
                (bd / "worker.log").write_text(
                    f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 启动退出：未找到配置文件 {cfg_p}\n",
                    encoding="utf-8",
                )
            except OSError:
                pass
            return
    try:
        cfg = json.loads(cfg_p.read_text("utf-8-sig"))
    except Exception as e:
        try:
            (bd / "worker.log").write_text(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 启动退出：worker.json 解析失败({e})\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return
    node = WorkerNode(cfg)
    node.run_forever()


if __name__ == "__main__":
    main()
