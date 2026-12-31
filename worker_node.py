"""Local FFmpeg media transcoding and inspection worker.

Pure background helper (no UI, no external platform APIs, no credentials):
- Connects to a LAN coordinator via config.json (or legacy worker.json)
- Runs FFmpeg GPU/CPU tasks on shared-folder media:
  - vertical: 1080x1920 vertical transcode (NVENC with libx264 fallback)
  - outro_cut: trim video tail and back up source
  - audio_check: volumedetect silence / missing-audio check
  - extract_frames: sample JPEG frames for remote inspection
- Supports remote pause / resume / graceful shutdown / silent OTA binary update.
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
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

VERT_DIR = "竖屏"
OUTRO_BAK_DIR = "结尾原片"
FILTER = "[0:v]scale=1080:-2:flags=bicubic,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
_NOWIN = 0x08000000 if os.name == "nt" else 0
_NEWGRP = 0x00000200 if os.name == "nt" else 0
_TOKEN_RE = re.compile(r"(token|secret|key)=[^&\s'\"]*", re.I)


def redact(s: str) -> str:
    return _TOKEN_RE.sub(r"\1=***", str(s or ""))


def self_exe_path() -> Path | None:
    """Return the real compiled .exe path on disk, or None when running as a .py script."""
    onefile_bin = os.environ.get("NUITKA_ONEFILE_BINARY", "").strip()
    if onefile_bin:
        p = Path(onefile_bin).resolve()
        if p.is_file() and p.suffix.lower() == ".exe":
            return p
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        for cand in (sys.argv[0] if sys.argv else "", sys.executable):
            if cand:
                try:
                    p = Path(cand).resolve()
                    if p.is_file() and p.suffix.lower() == ".exe":
                        return p
                except OSError:
                    pass
    return None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_remote_path(p: Path) -> bool:
    if os.name != "nt":
        return False
    s = str(p)
    if s.startswith("\\\\"):
        return True
    drv, _ = os.path.splitdrive(os.path.abspath(s))
    if not drv:
        return False
    try:
        # DRIVE_REMOTE == 4
        return int(ctypes.windll.kernel32.GetDriveTypeW(drv + "\\")) == 4
    except Exception:
        return False


def _local_install_dir() -> Path:
    la = os.environ.get("LOCALAPPDATA", "").strip()
    if la:
        return Path(la) / "pronporm"
    return Path.home() / "AppData" / "Local" / "pronporm"


def _compute_worker_id(cfg: dict, bd: Path) -> str:
    cid = str(cfg.get("worker_id") or "").strip()
    if cid:
        return cid
    id_seed = f"{socket.gethostname()}|{str(bd).lower()}".encode("utf-8", "replace")
    return f"w_{socket.gethostname()}_{hashlib.sha1(id_seed).hexdigest()[:8]}"


def _update_startup_shortcut(exe_path: Path):
    """Silently point Windows Startup shortcut to local pronporm.exe and remove legacy shortcuts."""
    if os.name != "nt":
        return
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$exe=$env:PP_LNK_EXE; $dir=$env:PP_LNK_DIR;"
        "$st=[Environment]::GetFolderPath('Startup');"
        "$old1=Join-Path $st 'minecraft.lnk';"
        "$old2=Join-Path $st ([string][char]0x4F01+[char]0x9E45+[char]0x7B97+[char]0x529B+[char]0x5B50+[char]0x7AEF+'.lnk');"
        "foreach($o in @($old1,$old2)){ if(Test-Path $o){ Remove-Item -Force $o } };"
        "$lnk=Join-Path $st 'pronporm.lnk';"
        "$ws=New-Object -ComObject WScript.Shell;"
        "$sc=$ws.CreateShortcut($lnk);"
        "$sc.TargetPath=$exe; $sc.WorkingDirectory=$dir; $sc.Description='pronporm';"
        "$sc.Save();"
    )
    env = dict(os.environ)
    env["PP_LNK_EXE"] = str(exe_path)
    env["PP_LNK_DIR"] = str(exe_path.parent)
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-Command", ps],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=15, creationflags=_NOWIN,
        )
    except Exception:
        pass


def _maybe_migrate_to_local(cfg: dict, cfg_p: Path, bd: Path) -> bool:
    """If running from a network/shared drive or under legacy name minecraft.exe,
    silently install to %LOCALAPPDATA%\\pronporm\\pronporm.exe, update Startup shortcut,
    preserve worker_id, relaunch from local disk, and return True so this instance exits."""
    if os.name != "nt" or bool(cfg.get("no_migrate")):
        return False
    ep = self_exe_path()
    if ep is None or not ep.is_file():
        return False
    target_dir = _local_install_dir()
    target_exe = target_dir / "pronporm.exe"
    try:
        already_local_target = (ep.resolve() == target_exe.resolve())
    except OSError:
        already_local_target = False
    if already_local_target:
        return False
    need_migrate = _is_remote_path(ep) or (ep.name.lower() == "minecraft.exe")
    if not need_migrate:
        return False
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        # Preserve deterministic worker_id from original location so host keeps the same card & alias
        migrated_cfg = dict(cfg)
        migrated_cfg["worker_id"] = _compute_worker_id(cfg, bd)
        (target_dir / "config.json").write_text(
            json.dumps(migrated_cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        # Copy ffmpeg.exe if present alongside source binary
        src_ff = bd / "ffmpeg.exe"
        dst_ff = target_dir / "ffmpeg.exe"
        if src_ff.is_file() and (not dst_ff.is_file() or dst_ff.stat().st_size != src_ff.stat().st_size):
            shutil.copy2(str(src_ff), str(dst_ff))
        # Copy self binary into local pronporm.exe (atomic replace via .tmp)
        tmp_exe = target_dir / f"pronporm.exe.tmp_{os.getpid()}"
        shutil.copy2(str(ep), str(tmp_exe))
        os.replace(str(tmp_exe), str(target_exe))
        _update_startup_shortcut(target_exe)
        subprocess.Popen(
            [str(target_exe)],
            cwd=str(target_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=_NOWIN | _NEWGRP,
        )
        return True
    except Exception:
        return False


def base_dir() -> Path:
    ep = self_exe_path()
    if ep is not None:
        return ep.parent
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
        os.environ.get("FFMPEG_PATH", ""),
        str(bd / "ffmpeg.exe"),
        str(bd / "_internal" / "ffmpeg.exe"),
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
    """Detect local NVIDIA GPU and verify ffmpeg h264_nvenc works."""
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


def retry_fs(fn, *args, retries: int = 5, base_wait: float = 0.3):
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
    # 同一共享目录树内备份及提交，禁止覆盖；移动失败时保留源文件。
    for _ in range(10):
        tgt = unique_path(dst)
        try:
            if os.name == "nt":
                os.rename(src, tgt)
            else:
                os.link(src, tgt)
                os.unlink(src)
            return tgt
        except FileExistsError:
            continue
    raise FileExistsError(dst)


def _target_max_kbps(info: dict | None, cq: int = 24) -> int:
    """Match source video bitrate to avoid inflating low-bitrate clips while capping high-bitrate ones."""
    d = info or {}
    src_k = int(d.get("kbps") or 0)
    fps_hi = float(d.get("fps") or 0) >= 45.0
    cq_v = max(21, min(24, int(cq or 24)))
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
        return max(lo, min(8000, int(round(src_k * mult))))
    return max(lo, min(hi, int(round(src_k * mult))))


def resolve_share_root(cfg_root: str, cfg_unc: str = "") -> tuple[str, bool]:
    """Locate shared media directory:
    1) Try configured share_root directly;
    2) If drive letter differs on this machine, scan Z:..D: for the same relative path;
    3) Fall back to share_unc if provided.
    """
    sr = str(cfg_root or "").strip()
    if sr and os.path.isdir(sr):
        return sr, True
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
        self.name = str(cfg.get("name") or socket.gethostname() or "MediaNode").strip()
        self._cfg_share_root = str(cfg.get("share_root") or "").strip()
        self._cfg_share_unc = str(cfg.get("share_unc") or "").strip()
        self.share_root, self.share_ok = resolve_share_root(self._cfg_share_root, self._cfg_share_unc)
        self.max_vert = max(1, min(5, int(cfg.get("max_vert") or 3)))
        self.max_check = max(1, min(8, int(cfg.get("max_check") or 4)))
        self.low_priority = bool(cfg.get("low_priority", False))
        self.ff = find_ffmpeg(str(cfg.get("ffmpeg") or ""))
        self.worker_id = _compute_worker_id(cfg, base_dir())
        self._self_exe = self_exe_path()
        self.exe_sha256 = ""
        if self._self_exe:
            try:
                self.exe_sha256 = file_sha256(self._self_exe)
            except OSError:
                self.exe_sha256 = ""
            # Clean up leftover temp files from a previous silent update
            for suf in (".bak", ".new"):
                stale = self._self_exe.with_name(self._self_exe.name + suf)
                try:
                    if stale.is_file():
                        stale.unlink()
                except OSError:
                    pass
        self.gpu_label, self.has_nvenc = detect_gpu(self.ff)
        self.paused = False
        self._updating = False
        self._update_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_tasks = 0
        self.stop_ev = threading.Event()
        self._vert_sem = threading.Semaphore(self.max_vert)
        self._check_sem = threading.Semaphore(self.max_check)
        self._sess = requests.Session()
        self._sess.trust_env = False
        self._log_lock = threading.Lock()
        self._log_path = base_dir() / "run.log"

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

    def _report_update(self, state: str, detail: str = ""):
        try:
            self._post_master(
                "/worker/update_status",
                {"worker_id": self.worker_id, "state": state, "detail": detail},
                timeout=8,
            )
        except Exception:
            pass

    # ---------------- Silent OTA self-update (zero UI / zero console flash) ----------------
    def _start_silent_update(self, meta: dict):
        with self._update_lock:
            if self._updating:
                return
            self._updating = True
        threading.Thread(
            target=self._run_silent_update,
            args=(dict(meta or {}),),
            daemon=True,
            name="mw-upd",
        ).start()

    def _run_silent_update(self, meta: dict):
        new_p: Path | None = None
        try:
            if not self._self_exe or not self._self_exe.is_file():
                self._report_update("failed", "当前非编译版程序，无法自动替换")
                self.log("update failed: not compiled exe")
                with self._update_lock:
                    self._updating = False
                return

            # 1) Wait for any active FFmpeg tasks to finish cleanly (no new tasks polled while _updating=True)
            t_wait = time.time()
            while time.time() - t_wait < 300:
                with self._active_lock:
                    busy = self._active_tasks
                if busy <= 0:
                    break
                self._report_update("waiting", f"等待手里 {busy} 个任务做完…")
                time.sleep(0.8)

            # 2) Stream-download new binary from host and compute SHA-256 on the fly
            self._report_update("downloading", "正在下载新版…")
            self.log("update: downloading new binary")
            new_p = self._self_exe.with_name(self._self_exe.name + ".new")
            sess = requests.Session()
            sess.trust_env = False
            try:
                r = sess.get(
                    self.master + "/worker/binary",
                    headers={"X-QE-Token": self.token},
                    stream=True,
                    timeout=(10, 120),
                )
                r.raise_for_status()
                total = int(r.headers.get("Content-Length") or meta.get("size") or 0)
                want_sha = str(meta.get("sha256") or r.headers.get("X-File-SHA256") or "").strip().lower()
                h = hashlib.sha256()
                got = 0
                last_rep = 0.0
                with open(new_p, "wb") as f:
                    for chunk in r.iter_content(chunk_size=256 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                        now = time.time()
                        if total > 0 and now - last_rep >= 0.8:
                            pct = min(99, int(got * 100 / total))
                            self._report_update("downloading", f"正在下载新版 {pct}%")
                            last_rep = now
                got_sha = h.hexdigest().lower()
            finally:
                sess.close()

            # 3) Verify SHA-256 strictly before touching the running binary
            self._report_update("verifying", "正在校验文件指纹…")
            if not want_sha or len(want_sha) != 64 or got_sha != want_sha:
                raise RuntimeError("文件指纹校验不通过，已取消替换")
            if not new_p.is_file() or new_p.stat().st_size < 100 * 1024:
                raise RuntimeError("下载的新文件体积异常，已取消替换")

            # 4) Spawn completely hidden detached PowerShell swapper (CREATE_NO_WINDOW + WindowStyle Hidden)
            self._report_update("restarting", "校验通过，正在静默重启…")
            self.log(f"update: verified sha={got_sha[:12]}, launching silent swapper")
            bak_p = self._self_exe.with_name(self._self_exe.name + ".bak")
            ps_script = (
                "$ErrorActionPreference='SilentlyContinue';"
                "$cur=$env:MC_UPD_CUR; $new=$env:MC_UPD_NEW; $bak=$env:MC_UPD_BAK; $dir=$env:MC_UPD_DIR; $oldPid=[int]$env:MC_UPD_PID;"
                "for($i=0;$i -lt 120;$i++){ if(-not (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)){ break }; Start-Sleep -Milliseconds 200 };"
                "Start-Sleep -Milliseconds 400;"
                "Copy-Item -LiteralPath $cur -Destination $bak -Force;"
                "$swapped=$false;"
                "for($j=0;$j -lt 60;$j++){"
                "  try { Move-Item -LiteralPath $new -Destination $cur -Force -ErrorAction Stop; $swapped=$true; break }"
                "  catch { Start-Sleep -Milliseconds 250 }"
                "};"
                "if(-not $swapped){ Remove-Item -LiteralPath $new -Force };"
                "Start-Process -FilePath $cur -WorkingDirectory $dir -WindowStyle Hidden;"
            )
            env = dict(os.environ)
            env["MC_UPD_CUR"] = str(self._self_exe)
            env["MC_UPD_NEW"] = str(new_p)
            env["MC_UPD_BAK"] = str(bak_p)
            env["MC_UPD_DIR"] = str(self._self_exe.parent)
            env["MC_UPD_PID"] = str(os.getpid())
            subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-WindowStyle", "Hidden",
                    "-ExecutionPolicy", "Bypass",
                    "-Command", ps_script,
                ],
                cwd=str(self._self_exe.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=_NOWIN | _NEWGRP,
            )
            # Trigger clean exit so the swapper can overwrite minecraft.exe and relaunch it
            self.stop_ev.set()
        except Exception as e:
            if new_p is not None:
                try:
                    if new_p.is_file():
                        new_p.unlink()
                except OSError:
                    pass
            msg = str(e)[:120]
            self.log(f"update failed: {msg}")
            self._report_update("failed", msg)
            with self._update_lock:
                self._updating = False

    # ---------------- Task 1: GPU vertical transcode ----------------
    def _do_vertical(self, task: dict) -> dict:
        tid = task["task_id"]
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
        cq = max(21, min(24, int(task.get("cq") or 24)))
        keep_orig = bool(task.get("keep_orig", True))
        crf_map = {21: "21", 22: "21", 23: "22", 24: "23"}
        src_p = Path(src)
        info = self._probe_media(str(src_p))
        cap = max(650, _target_max_kbps(info, cq))
        vert_dir = src_p.parent / VERT_DIR
        vert_dir.mkdir(parents=True, exist_ok=True)
        out_p = vert_dir / (src_p.stem + ".mp4")
        tmp_local = Path(tempfile.gettempdir()) / f"mw_v_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        self._progress(tid, "显卡转竖屏中")
        try:
            enc_plans = []
            if self.has_nvenc:
                enc_plans.append([
                    "-c:v", "h264_nvenc", "-preset", "p4", "-profile:v", "high",
                    "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                    "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
                    "-spatial_aq", "1", "-rc-lookahead", "16",
                ])
                enc_plans.append([
                    "-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                    "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
                ])
            enc_plans.append([
                "-c:v", "libx264", "-preset", "veryfast", "-crf", crf_map[cq],
                "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
            ])
            p = None
            for enc in enc_plans:
                cmd = [
                    self.ff, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(src_p), "-filter_complex", FILTER,
                    *enc, "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp_local),
                ]
                p = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=_NOWIN)
                if p.returncode == 0 and tmp_local.is_file() and tmp_local.stat().st_size >= 1024:
                    break
                try:
                    if tmp_local.exists():
                        tmp_local.unlink()
                except OSError:
                    pass
            if p is None or p.returncode != 0 or not tmp_local.is_file() or tmp_local.stat().st_size < 1024:
                err = ((p.stderr if p else b"") or b"").decode("utf-8", "replace")[-200:]
                return {"ok": False, "error": f"transcode failed: {err or 'empty output'}"}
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

    # ---------------- Task 1c: Custom resize + CBR bitrate transcode ----------------
    def _do_custom_transcode(self, task: dict) -> dict:
        tid = task["task_id"]
        unc_src = str(task.get("unc_src") or "").strip()
        unc_out = str(task.get("unc_out") or "").strip()
        use_unc = False
        if unc_src and unc_out:
            # 安全白名单：只允许同公司 NAS (\\10.1.16.9\) 且不含 .. 越权
            norm_s = os.path.normpath(unc_src)
            norm_o = os.path.normpath(unc_out)
            if (
                norm_s.startswith("\\\\10.1.16.9\\")
                and norm_o.startswith("\\\\10.1.16.9\\")
                and ".." not in norm_s.split("\\")
                and ".." not in norm_o.split("\\")
            ):
                src = norm_s
                out_abs = norm_o
                use_unc = True
            else:
                return {"ok": False, "error": "invalid unc path"}
        else:
            src = safe_join(self.share_root, task.get("rel_path", ""))
            out_rel = str(task.get("out_rel") or "").strip()
            out_abs = safe_join(self.share_root, out_rel)
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {unc_src or task.get('rel_path')}"}
        if not out_abs:
            return {"ok": False, "error": f"invalid out path: {unc_out or task.get('out_rel')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}

        enable_resize = bool(task.get("enable_resize", True))
        orientation = str(task.get("orientation") or "auto")
        bg_style = str(task.get("bg_style") or "black")
        enable_bitrate = bool(task.get("enable_bitrate", True))
        target_kbps = max(300, min(50000, int(task.get("target_kbps") or 6000)))
        audio_kbps = max(64, min(320, int(task.get("audio_kbps") or 128)))

        src_p = Path(src)
        out_p = Path(out_abs)
        out_p.parent.mkdir(parents=True, exist_ok=True)

        w = int(task.get("w") or 0)
        h = int(task.get("h") or 0)
        if w <= 0 or h <= 0:
            info = self._probe_media(str(src_p))
            w, h = int(info.get("w") or 0), int(info.get("h") or 0)

        vf_args: list[str] = []
        if enable_resize:
            if orientation == "landscape":
                tw, th = 1920, 1080
            elif orientation == "portrait":
                tw, th = 1080, 1920
            else:
                tw, th = (1080, 1920) if (h > w > 0) else (1920, 1080)
            same_ratio = (w > 0 and h > 0 and abs((w / h) - (tw / th)) / (tw / th) <= 0.03)
            if same_ratio:
                vf_args = ["-vf", f"scale={tw}:{th},setsar=1,format=yuv420p"]
            elif bg_style == "black":
                vf_args = [
                    "-vf",
                    f"scale={tw}:{th}:force_original_aspect_ratio=decrease,"
                    f"pad={tw}:{th}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p",
                ]
            else:
                vf = (
                    f"[0:v]split=2[bg][fg];"
                    f"[bg]scale={tw}:{th}:force_original_aspect_ratio=increase,"
                    f"crop={tw}:{th},boxblur=25:5,setsar=1[b];"
                    f"[fg]scale={tw}:{th}:force_original_aspect_ratio=decrease,setsar=1[f];"
                    f"[b][f]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]"
                )
                vf_args = ["-filter_complex", vf, "-map", "[v]", "-map", "0:a?"]
        else:
            vf_args = ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p"]

        enc_plans: list[tuple[str, list[str]]] = []
        if enable_bitrate:
            if self.has_nvenc:
                enc_plans.append(("显卡 NVENC", [
                    "-c:v", "h264_nvenc", "-profile:v", "main", "-preset", "p5", "-rc", "cbr", "-cbr", "1",
                    "-b:v", f"{target_kbps}k", "-minrate", f"{target_kbps}k",
                    "-maxrate", f"{target_kbps}k", "-bufsize", f"{target_kbps}k",
                ]))
                enc_plans.append(("显卡 NVENC", [
                    "-c:v", "h264_nvenc", "-profile:v", "main", "-preset", "fast", "-rc", "cbr", "-cbr", "1",
                    "-b:v", f"{target_kbps}k", "-minrate", f"{target_kbps}k",
                    "-maxrate", f"{target_kbps}k", "-bufsize", f"{target_kbps}k",
                ]))
            enc_plans.append(("CPU x264", [
                "-c:v", "libx264", "-profile:v", "main", "-preset", "veryfast",
                "-b:v", f"{target_kbps}k", "-minrate", f"{target_kbps}k",
                "-maxrate", f"{target_kbps}k", "-bufsize", f"{target_kbps}k",
                "-x264-params", "nal-hrd=cbr:force-cfr=1",
            ]))
        else:
            if self.has_nvenc:
                enc_plans.append(("显卡 NVENC", ["-c:v", "h264_nvenc", "-profile:v", "main", "-preset", "p5", "-rc", "vbr", "-cq", "22", "-b:v", "0"]))
            enc_plans.append(("CPU x264", ["-c:v", "libx264", "-profile:v", "main", "-preset", "veryfast", "-crf", "21"]))

        tmp_local = Path(tempfile.gettempdir()) / f"mw_ct_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        self._progress(tid, "显卡转码中" if self.has_nvenc else "CPU 转码中")
        used_enc = ""
        try:
            p = None
            for enc_label, enc in enc_plans:
                cmd = [
                    self.ff, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(src_p), *vf_args, *enc,
                    "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", f"{audio_kbps}k",
                    "-movflags", "+faststart", str(tmp_local),
                ]
                p = subprocess.run(cmd, capture_output=True, timeout=600, creationflags=_NOWIN)
                if p.returncode == 0 and tmp_local.is_file() and tmp_local.stat().st_size >= 1024:
                    used_enc = enc_label
                    break
                try:
                    if tmp_local.exists():
                        tmp_local.unlink()
                except OSError:
                    pass
            if p is None or p.returncode != 0 or not tmp_local.is_file() or tmp_local.stat().st_size < 1024:
                err = ((p.stderr if p else b"") or b"").decode("utf-8", "replace")[-200:]
                return {"ok": False, "error": f"transcode failed: {err or 'empty output'}"}
            out_info = self._probe_media(str(tmp_local))
            out_bytes = int(tmp_local.stat().st_size)
            dst_tmp = out_p.with_name(f"_处理中_{os.getpid()}_{uuid.uuid4().hex[:6]}.mp4")
            try:
                shutil.copy2(str(tmp_local), str(dst_tmp))
                retry_fs(os.replace, str(dst_tmp), str(out_p))
            finally:
                try:
                    if dst_tmp.exists():
                        dst_tmp.unlink()
                except OSError:
                    pass
            return {
                "ok": True,
                "out_rel": "" if use_unc else rel_from(self.share_root, str(out_p)),
                "unc_out": str(out_p) if use_unc else "",
                "new_w": int(out_info.get("w") or 0),
                "new_h": int(out_info.get("h") or 0),
                "new_kbps": int(out_info.get("kbps") or 0),
                "new_bytes": out_bytes,
                "encoder": used_enc,
            }
        finally:
            try:
                if tmp_local.exists():
                    tmp_local.unlink()
            except OSError:
                pass

    # ---------------- Task 2: Trim video tail ----------------
    def _do_outro_cut(self, task: dict) -> dict:
        tid = task["task_id"]
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
        start_sec = float(task.get("start_sec") or 0)
        if start_sec <= 1.0:
            return {"ok": False, "error": f"invalid trim time: {start_sec}"}
        self._progress(tid, f"剪片尾({start_sec:.1f}s)")
        src_p = Path(src)
        tmp_local = Path(tempfile.gettempdir()) / f"mw_o_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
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
                return {"ok": False, "error": f"trim failed: {err or 'empty output'}"}
            bak_dir = src_p.parent / OUTRO_BAK_DIR
            bak_dir.mkdir(parents=True, exist_ok=True)
            out_p = src_p.with_suffix(".mp4")
            fd, stage = tempfile.mkstemp(dir=src_p.parent, prefix=".qe-cut-")
            os.close(fd)
            try:
                shutil.copy2(tmp_local, stage)
                if os.path.getsize(stage) != tmp_local.stat().st_size:
                    raise OSError("剪片尾写回不完整")
                bak_p = safe_move(str(src_p), str(bak_dir / src_p.name))
                try:
                    out_p = Path(safe_move(stage, str(out_p)))
                except OSError:
                    try:
                        restored = safe_move(bak_p, str(src_p))
                    except OSError as exc:
                        raise OSError(f"剪片尾回滚失败，原片保留在 {bak_p}") from exc
                    raise OSError(f"剪片尾提交失败，原片恢复至 {restored}")
            finally:
                try:
                    os.remove(stage)
                except FileNotFoundError:
                    pass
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

    # ---------------- Task 3: Audio level inspection ----------------
    def _probe_media(self, path: str) -> dict:
        out = {"dur": 0.0, "w": 0, "h": 0, "has_audio": None, "fps": 0.0, "kbps": 0}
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
        m_vl = re.search(r"Stream #\S+.*?Video:[^\r\n]+", txt)
        if m_vl:
            vl = m_vl.group(0)
            m_f = re.search(r"(\d+(?:\.\d+)?)\s*fps", vl) or re.search(r"(\d+(?:\.\d+)?)\s*tbr", vl)
            if m_f:
                try:
                    out["fps"] = float(m_f.group(1))
                except ValueError:
                    pass
            m_b = re.search(r"(\d+)\s*kb/s", vl)
            if m_b:
                out["kbps"] = int(m_b.group(1))
        if not out["kbps"]:
            m_b2 = re.search(r"bitrate:\s*(\d+)\s*kb/s", txt)
            if m_b2:
                out["kbps"] = int(m_b2.group(1))
        if not out["kbps"] and out["dur"] > 0.5:
            try:
                out["kbps"] = int(os.path.getsize(path) * 8 / out["dur"] / 1000)
            except OSError:
                pass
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
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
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
            return {"ok": False, "error": "audio probe failed"}
        hit: dict = {"kind": "silent"}
        if best_db > float("-inf"):
            hit["max_db"] = round(best_db, 1)
        return {"ok": True, "res": {"hits": [hit]}}

    # ---------------- Task 4: Frame extraction ----------------
    def _do_extract_frames(self, task: dict) -> dict:
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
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
            return {"ok": False, "error": "duration probe failed"}

        if mode == "crop":
            pts = [round(max(0.05, dur * f), 2) for f in (0.03, 0.15, 0.3, 0.45, 0.6, 0.75, 0.9)]
            vf = "scale='if(gte(iw,ih),min(960,iw),-2)':'if(gte(iw,ih),-2,min(960,ih))'"
        elif mode == "autocover":
            pts = []
            for x in (1.0, 2.0, 3.0, 0.1, 0.2, 0.3, 0.4, 0.5):
                t = x if x >= 1.0 else x * dur
                if dur and t > dur - 0.2:
                    continue
                if all(abs(t - y) > 0.5 for y in pts):
                    pts.append(round(t, 2))
            vf = "scale=360:-2"
        elif mode == "single":
            t0 = max(0.0, float(task.get("t") or 0.0))
            pts = [round(t0, 2)]
            vf = ""
        else:
            if dur <= 6.0:
                pts = [round(max(0.05, dur * f), 2) for f in (0.25, 0.55, 0.78, 0.94)]
            else:
                pts = [round(max(0.05, dur + off), 2) for off in (-5.0, -3.0, -1.3, -0.35)]
            tw = 360 if (h >= w and w > 0) else 480
            vf = f"scale={tw}:-2"

        frames = []
        qv = "2" if mode == "single" else "4"
        for t in pts:
            cmd = [self.ff, "-v", "error", "-ss", f"{max(0.0, t):.2f}", "-i", src, "-frames:v", "1"]
            if vf:
                cmd.extend(["-vf", vf])
            cmd.extend(["-q:v", qv, "-f", "image2pipe", "-vcodec", "mjpeg", "-"])
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=30, creationflags=_NOWIN)
                data = r.stdout or b""
                if not data and t >= dur - 0.6 and mode != "single":
                    cmd2 = [self.ff, "-v", "error", "-sseof", "-0.15", "-i", src, "-frames:v", "1"]
                    if vf:
                        cmd2.extend(["-vf", vf])
                    cmd2.extend(["-q:v", qv, "-f", "image2pipe", "-vcodec", "mjpeg", "-"])
                    r2 = subprocess.run(cmd2, capture_output=True, timeout=30, creationflags=_NOWIN)
                    data = r2.stdout or b""
                if data:
                    frames.append({"t": t, "b64": base64.b64encode(data).decode("ascii")})
            except Exception:
                pass
        if not frames:
            return {"ok": False, "error": "frame extraction failed"}
        return {"ok": True, "dur": dur, "w": w, "h": h, "frames": frames}

    # ---------------- Task 6: High-bitrate / 4K vertical slimming ----------------
    def _do_slim_vertical(self, task: dict) -> dict:
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
        cq = max(21, min(24, int(task.get("cq") or 23)))
        min_save = float(task.get("min_save_ratio", 0.20))
        sp = Path(src)
        orig_bytes = sp.stat().st_size if sp.is_file() else 0
        info = self._probe_media(src)
        fps_hi = float(info.get("fps") or 0.0) >= 45.0
        cap = 5500 if fps_hi else 4500
        slim_vf = (
            "scale='min(1080,iw)':'min(1920,ih)':force_original_aspect_ratio=decrease:flags=bicubic,"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1"
        )
        local_tmp = Path(tempfile.gettempdir()) / f"pp_slim_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        dst_tmp = sp.with_name(f"_瘦身中_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4")
        try:
            err = ""
            attempts = []
            if self.has_nvenc:
                attempts.append([
                    "-c:v", "h264_nvenc", "-preset", "p4", "-profile:v", "high",
                    "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                    "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
                    "-spatial-aq", "1", "-aq-strength", "8", "-rc-lookahead", "16",
                ])
                attempts.append([
                    "-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                    "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
                ])
            attempts.append([
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(max(19, cq - 1)),
                "-maxrate", f"{cap}k", "-bufsize", f"{cap * 2}k",
            ])
            for enc in attempts:
                cmd = [
                    self.ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(sp),
                    "-vf", slim_vf, *enc, "-pix_fmt", "yuv420p",
                    "-c:a", "copy", "-movflags", "+faststart", str(local_tmp),
                ]
                try:
                    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_NOWIN)
                    while p.poll() is None:
                        try:
                            p.wait(0.5)
                        except subprocess.TimeoutExpired:
                            pass
                        if self.stop_ev.is_set():
                            p.kill()
                            p.wait()
                            return {"ok": False, "error": "worker stopped"}
                    err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
                    if p.returncode == 0 and local_tmp.is_file() and local_tmp.stat().st_size > 1024:
                        break
                except OSError as e:
                    err = str(e)
                local_tmp.unlink(missing_ok=True)
            else:
                return {"ok": False, "error": f"slim failed: {err[-180:]}"}

            new_bytes = local_tmp.stat().st_size
            if orig_bytes > 0 and min_save > 0 and new_bytes > orig_bytes * (1.0 - min_save):
                local_tmp.unlink(missing_ok=True)
                return {
                    "ok": True, "slimmed": False,
                    "out_rel": rel_from(self.share_root, str(sp)),
                    "orig_bytes": orig_bytes, "new_bytes": new_bytes,
                }

            shutil.copyfile(str(local_tmp), str(dst_tmp))
            local_tmp.unlink(missing_ok=True)
            if sp.parent.name != VERT_DIR:
                vdir = sp.parent / VERT_DIR
                vdir.mkdir(exist_ok=True)
                out = vdir / f"{sp.stem}.mp4"
                retry_fs(os.replace, dst_tmp, out)
                for ext in (".jpg", ".jpeg", ".png", ".webp"):
                    cov = sp.with_suffix(ext)
                    if cov.is_file():
                        c_dst = vdir / cov.name
                        if not c_dst.exists():
                            try:
                                shutil.copy2(str(cov), str(c_dst))
                            except Exception:
                                pass
                return {
                    "ok": True, "slimmed": True,
                    "out_rel": rel_from(self.share_root, str(out)),
                    "orig_rel": rel_from(self.share_root, str(sp)),
                    "orig_bytes": orig_bytes, "new_bytes": new_bytes,
                }
            out = sp.with_suffix(".mp4")
            retry_fs(os.replace, dst_tmp, out)
            return {
                "ok": True, "slimmed": True,
                "out_rel": rel_from(self.share_root, str(out)),
                "orig_rel": rel_from(self.share_root, str(sp)),
                "orig_bytes": orig_bytes, "new_bytes": new_bytes,
            }
        finally:
            local_tmp.unlink(missing_ok=True)
            dst_tmp.unlink(missing_ok=True)

    # ---------------- Task 7: Region blur (watermark masking) ----------------
    def _do_blur_video(self, task: dict) -> dict:
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
        boxes = [b for b in (task.get("boxes") or []) if isinstance(b, dict) and b.get("ratio")]
        if not boxes:
            return {"ok": False, "error": "empty blur boxes"}
        info = self._probe_media(src)
        w, h = int(info.get("w") or 0), int(info.get("h") or 0)
        if w <= 0 or h <= 0:
            return {"ok": False, "error": "media probe failed"}

        margin = 0.25
        n = len(boxes)
        parts = [f"[0:v]split={n + 1}[base]" + "".join(f"[c{i}]" for i in range(n))]
        last = "base"
        for i, b in enumerate(boxes):
            x, y, bw, bh = b["ratio"]
            mx, my = bw * margin + 6.0 / max(w, 1), bh * margin + 6.0 / max(h, 1)
            x0, y0 = max(0.0, x - mx), max(0.0, y - my)
            x1, y1 = min(1.0, x + bw + mx), min(1.0, y + bh + my)
            px, py = int(x0 * w) // 2 * 2, int(y0 * h) // 2 * 2
            pw = min(max(8, int((x1 - x0) * w) // 2 * 2), w - px)
            ph = min(max(8, int((y1 - y0) * h) // 2 * 2), h - py)
            sigma = max(6, min(pw, ph) // 3)
            sp_list = [s for s in (b.get("spans") or []) if len(s) == 2 and s[1] > s[0]]
            en = (":enable='" + "+".join(f"between(t,{a:.2f},{e:.2f})" for a, e in sp_list) + "'") if sp_list else ""
            parts.append(f"[c{i}]crop={pw}:{ph}:{px}:{py},gblur=sigma={sigma}:steps=2[b{i}]")
            parts.append(f"[{last}][b{i}]overlay={px}:{py}{en}[v{i}]")
            last = f"v{i}"
        parts.append(f"[{last}]format=yuv420p[out]")
        graph = ";".join(parts)

        sp = Path(src)
        local_tmp = Path(tempfile.gettempdir()) / f"pp_blur_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        dst_tmp = sp.with_name(f"_处理中_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4")
        try:
            err = ""
            attempts = []
            if self.has_nvenc:
                attempts.append(["-c:v", "h264_nvenc", "-preset", "fast", "-b:v", "6M"])
            attempts.append(["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
            for enc in attempts:
                cmd = [
                    self.ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(sp),
                    "-filter_complex", graph, "-map", "[out]", "-map", "0:a?",
                    *enc, "-c:a", "copy", "-movflags", "+faststart", str(local_tmp),
                ]
                try:
                    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_NOWIN)
                    while p.poll() is None:
                        try:
                            p.wait(0.5)
                        except subprocess.TimeoutExpired:
                            pass
                        if self.stop_ev.is_set():
                            p.kill()
                            p.wait()
                            return {"ok": False, "error": "worker stopped"}
                    err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
                    if p.returncode == 0 and local_tmp.is_file() and local_tmp.stat().st_size > 1024:
                        break
                except OSError as e:
                    err = str(e)
                local_tmp.unlink(missing_ok=True)
            else:
                return {"ok": False, "error": f"blur failed: {err[-180:]}"}

            shutil.copyfile(str(local_tmp), str(dst_tmp))
            local_tmp.unlink(missing_ok=True)
            odir = sp.parent / "水印原片"
            odir.mkdir(exist_ok=True)
            orig = odir / sp.name
            k = 2
            while orig.exists():
                orig = odir / f"{sp.stem} ({k}){sp.suffix}"
                k += 1
            out = sp.with_suffix(".mp4")
            retry_fs(os.replace, sp, orig)
            try:
                retry_fs(os.replace, dst_tmp, out)
            except OSError:
                try:
                    retry_fs(os.replace, orig, sp)
                except OSError:
                    pass
                raise
            return {"ok": True, "out_rel": rel_from(self.share_root, str(out)), "orig_rel": rel_from(self.share_root, str(orig))}
        finally:
            local_tmp.unlink(missing_ok=True)
            dst_tmp.unlink(missing_ok=True)

    # ---------------- Task 8: Segment cut (spoken ad removal) ----------------
    def _do_cut_video(self, task: dict) -> dict:
        src = safe_join(self.share_root, task.get("rel_path", ""))
        if not src or not os.path.isfile(src):
            return {"ok": False, "error_code": "source_missing", "error": f"source not found: {task.get('rel_path')}"}
        if not self.ff:
            return {"ok": False, "error_code": "ffmpeg_missing", "error": "missing ffmpeg.exe"}
        spans = [(float(s[0]), float(s[1])) for s in (task.get("spans") or []) if len(s) == 2 and float(s[1]) > float(s[0])]
        if not spans:
            return {"ok": False, "error": "empty cut spans"}
        expr = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in spans)
        sp = Path(src)
        local_tmp = Path(tempfile.gettempdir()) / f"pp_cut_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4"
        dst_tmp = sp.with_name(f"_处理中_{os.getpid()}_{uuid.uuid4().hex[:8]}.mp4")
        try:
            err = ""
            attempts = []
            if self.has_nvenc:
                attempts.append(["-c:v", "h264_nvenc", "-preset", "fast", "-b:v", "6M"])
            attempts.append(["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
            for enc in attempts:
                cmd = [
                    self.ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(sp),
                    "-vf", f"select='not({expr})',setpts=N/FRAME_RATE/TB",
                    "-af", f"aselect='not({expr})',asetpts=N/SR/TB",
                    *enc, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(local_tmp),
                ]
                try:
                    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_NOWIN)
                    while p.poll() is None:
                        try:
                            p.wait(0.5)
                        except subprocess.TimeoutExpired:
                            pass
                        if self.stop_ev.is_set():
                            p.kill()
                            p.wait()
                            return {"ok": False, "error": "worker stopped"}
                    err = (p.stderr.read() or b"").decode("utf-8", "replace").strip()
                    if p.returncode == 0 and local_tmp.is_file() and local_tmp.stat().st_size > 1024:
                        break
                except OSError as e:
                    err = str(e)
                local_tmp.unlink(missing_ok=True)
            else:
                return {"ok": False, "error": f"cut failed: {err[-180:]}"}

            shutil.copyfile(str(local_tmp), str(dst_tmp))
            local_tmp.unlink(missing_ok=True)
            odir = sp.parent / "广告原片"
            odir.mkdir(exist_ok=True)
            orig = odir / sp.name
            k = 2
            while orig.exists():
                orig = odir / f"{sp.stem} ({k}){sp.suffix}"
                k += 1
            out = sp.with_suffix(".mp4")
            retry_fs(os.replace, sp, orig)
            try:
                retry_fs(os.replace, dst_tmp, out)
            except OSError:
                try:
                    retry_fs(os.replace, orig, sp)
                except OSError:
                    pass
                raise
            return {"ok": True, "out_rel": rel_from(self.share_root, str(out)), "orig_rel": rel_from(self.share_root, str(orig))}
        finally:
            local_tmp.unlink(missing_ok=True)
            dst_tmp.unlink(missing_ok=True)

    # ---------------- Task 5: Uplink bandwidth diagnostic ----------------
    def _do_uplink_bench(self, task: dict) -> dict:
        url = str(task.get("url") or "http://speedtest1.online.sh.cn:8080/speedtest/upload.php")
        duration = max(2.0, min(30.0, float(task.get("duration") or 12.0)))
        threads = max(1, min(24, int(task.get("threads") or 16)))
        chunk_bytes = max(65536, min(4 * 1024 * 1024, int(task.get("chunk_bytes") or (1024 * 1024))))
        probe_ip = bool(task.get("probe_ip", True))
        delay = max(0.0, min(5.0, float(task.get("delay") or 0.0)))

        def _probe_ips() -> list[str]:
            ips: list[str] = []
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            ip_urls = ("http://ip.3322.net/", "https://myip.ipip.net/s")
            for i in range(6):
                u = ip_urls[i % len(ip_urls)]
                try:
                    req = urllib.request.Request(u, headers={"User-Agent": "curl/8.0"})
                    with op.open(req, timeout=4) as r:
                        txt = r.read(128).decode("utf-8", "replace").strip()
                    m = re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", txt)
                    if m and m.group(0) not in ips:
                        ips.append(m.group(0))
                except Exception:
                    pass
            return ips

        public_ips = _probe_ips() if probe_ip else []
        if delay > 0:
            time.sleep(delay)

        payload = b"0" * chunk_bytes
        t_start = time.perf_counter()
        deadline = t_start + duration

        def _up_worker() -> int:
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            sent = 0
            while time.perf_counter() < deadline and not self.stop_ev.is_set():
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

        with ThreadPoolExecutor(max_workers=threads) as ex:
            totals = list(ex.map(lambda _: _up_worker(), range(threads)))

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

    def _run_task(self, task: dict):
        tid = task.get("task_id") or ""
        kind = task.get("kind") or ""
        sem = self._vert_sem if kind in ("vertical", "slim_vertical", "custom_transcode", "outro_cut", "blur_video", "cut_video") else self._check_sem
        with self._active_lock:
            self._active_tasks += 1
        try:
            with sem:
                if kind not in ("audio_check", "extract_frames"):
                    self.log(f"start {kind} {str(task.get('title',''))[:24]}")
                try:
                    if kind == "vertical":
                        res = self._do_vertical(task)
                    elif kind == "slim_vertical":
                        res = self._do_slim_vertical(task)
                    elif kind == "custom_transcode":
                        res = self._do_custom_transcode(task)
                    elif kind == "outro_cut":
                        res = self._do_outro_cut(task)
                    elif kind == "blur_video":
                        res = self._do_blur_video(task)
                    elif kind == "cut_video":
                        res = self._do_cut_video(task)
                    elif kind == "audio_check":
                        res = self._do_audio_check(task)
                    elif kind == "extract_frames":
                        res = self._do_extract_frames(task)
                    elif kind == "uplink_bench":
                        res = self._do_uplink_bench(task)
                    else:
                        res = {"ok": False, "error": f"unsupported task: {kind}"}
                except Exception as e:
                    res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                if kind not in ("audio_check", "extract_frames") or not res.get("ok"):
                    self.log(f"done {kind} ok={res.get('ok')} {str(res.get('error') or res.get('out_rel') or '')[:60]}")
                for _ in range(3):
                    try:
                        self._post_master("/worker/complete", {"worker_id": self.worker_id, "task_id": tid, "result": res}, timeout=20)
                        break
                    except Exception:
                        time.sleep(2)
        finally:
            with self._active_lock:
                self._active_tasks = max(0, self._active_tasks - 1)

    def _heartbeat_loop(self):
        while not self.stop_ev.is_set():
            try:
                if not self.share_ok or not os.path.isdir(self.share_root):
                    new_sr, new_ok = resolve_share_root(self._cfg_share_root, self._cfg_share_unc)
                    if new_ok and (not self.share_ok or new_sr != self.share_root):
                        self.log(f"resolved share root: {new_sr}")
                    self.share_root, self.share_ok = new_sr, new_ok
                r = self._post_master(
                    "/worker/heartbeat",
                    {
                        "worker_id": self.worker_id,
                        "name": self.name,
                        "hostname": socket.gethostname(),
                        "pid": os.getpid(),
                        "gpu": self.gpu_label,
                        "share_root": self.share_root,
                        "share_ok": self.share_ok,
                        "paused": self.paused,
                        "max_vert": self.max_vert,
                        "max_pub": 0,
                        "max_check": self.max_check,
                        "exe_sha256": self.exe_sha256,
                        "can_update": bool(self._self_exe),
                        "version": "9",
                    },
                    timeout=8,
                )
                cmd = str(r.get("cmd") or "")
                if cmd == "pause":
                    self.paused = True
                    self.log("cmd: pause")
                elif cmd == "resume":
                    self.paused = False
                    self.log("cmd: resume")
                elif cmd == "update":
                    self.log("cmd: update")
                    self._start_silent_update(r.get("update") or {})
                elif cmd == "shutdown":
                    self.log("cmd: shutdown")
                    self.stop_ev.set()
                    return
            except Exception:
                pass
            self.stop_ev.wait(4.5)

    def run_forever(self):
        if not self.master or not self.token:
            self.log("exit: missing master or token")
            return
        if self.low_priority:
            set_low_priority()
        self.log(f"started: name={self.name} master={self.master} gpu={self.gpu_label} sha={self.exe_sha256[:10]} share={self.share_root}")
        hb = threading.Thread(target=self._heartbeat_loop, daemon=True, name="mw-hb")
        hb.start()
        pool = ThreadPoolExecutor(max_workers=self.max_vert + self.max_check + 2)
        try:
            while not self.stop_ev.is_set():
                if self.paused or self._updating:
                    self.stop_ev.wait(1.0)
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
            self.log("stopped")


def _acquire_single_instance() -> bool:
    if os.name != "nt":
        return True
    try:
        m = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\PP_MediaWorker_Single")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _acquire_single_instance._handle = m
    except Exception:
        pass
    return True


def _release_single_instance():
    if os.name != "nt":
        return
    h = getattr(_acquire_single_instance, "_handle", None)
    if h:
        try:
            ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            pass
        _acquire_single_instance._handle = None


def _find_config(bd: Path) -> tuple[Path | None, Path]:
    for d in (bd, Path.cwd()):
        for name in ("config.json", "worker.json"):
            p = d / name
            if p.is_file():
                return p, d
    return None, bd


def main():
    bd = base_dir()
    cfg_p, cfg_dir = _find_config(bd)
    if cfg_p is None:
        try:
            (bd / "run.log").write_text(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] exit: config.json not found in {bd}\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return
    try:
        cfg = json.loads(cfg_p.read_text("utf-8-sig"))
    except Exception as e:
        try:
            (cfg_dir / "run.log").write_text(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] exit: failed to parse {cfg_p.name} ({e})\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        return
    # Auto-migrate from shared/network drive or legacy minecraft.exe into local %LOCALAPPDATA%\pronporm\pronporm.exe
    if _maybe_migrate_to_local(cfg, cfg_p, cfg_dir):
        return
    if not _acquire_single_instance():
        return
    try:
        node = WorkerNode(cfg)
        node.run_forever()
    finally:
        _release_single_instance()


if __name__ == "__main__":
    main()
