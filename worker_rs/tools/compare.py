"""Compare CPU tasks against the unmodified worker_node in isolated temporary trees."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
import subprocess
import sys
import tempfile
import threading
import time
import types

ROOT = Path(__file__).resolve().parents[2]


def check_video(ff, a, b):
    probe = Path(ff).with_name("ffprobe" + Path(ff).suffix)

    def streams(p):
        return json.loads(subprocess.check_output([
            str(probe), "-v", "error", "-show_entries",
            "stream=codec_type,codec_name,width,height,pix_fmt,duration,nb_frames,r_frame_rate,sample_rate,channels",
            "-of", "json", str(p)]))["streams"]

    def audio(p):
        return subprocess.check_output([ff, "-v", "error", "-i", str(p), "-map", "0:a", "-c:a", "copy",
                                        "-f", "hash", "-hash", "sha256", "-"])

    assert streams(a) == streams(b), "stream metadata mismatch"
    assert audio(a) == audio(b), "audio mismatch"
    if a.read_bytes() == b.read_bytes():
        return
    proc = subprocess.run([ff, "-hide_banner", "-i", str(a), "-i", str(b), "-lavfi", "ssim",
                           "-an", "-f", "null", "-"], check=True, capture_output=True)
    score = float(re.search(rb"All:([\d.]+)", proc.stderr).group(1))
    print("  SSIM", score, "audio identical")
    assert score >= 0.99, score


def compare(exe, ff, scratch):
    os.environ["QE_DATA_DIR"] = str(scratch / "data")
    os.environ["TEMP"] = os.environ["TMP"] = tempfile.tempdir = str(scratch)
    sys.modules["requests"] = types.ModuleType("requests")
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("old", ROOT / "worker_node.py")
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    worker = old.WorkerNode.__new__(old.WorkerNode)
    worker.ff = ff
    worker.has_nvenc = False
    worker.stop_ev = threading.Event()
    worker._progress = lambda *args: None
    fixture = scratch / "test.mov"
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3", "-c:v", "libx264",
                    "-c:a", "aac", str(fixture)], check=True)
    cases = [
        ("vertical", {}), ("vertical", {"keep_orig": False, "cq": 21}),
        ("custom_transcode", {"out_rel": "out.mp4", "enable_resize": False, "target_kbps": 700}),
        ("custom_transcode", {"out_rel": "out.mp4", "orientation": "portrait", "bg_style": "blur",
                              "enable_bitrate": False}),
        ("outro_cut", {"start_sec": 1.5}), ("audio_check", {}),
        ("audio_check", {"has_audio": False}),
        *[("extract_frames", {"mode": mode, "t": 0.5}) for mode in ("outro", "crop", "single", "autocover")],
        ("slim_vertical", {"min_save_ratio": 0.0}), ("slim_vertical", {"min_save_ratio": 0.99}),
        ("blur_video", {"boxes": [{"ratio": [0.1, 0.1, 0.2, 0.2], "spans": [[0.1, 1.3]]}]}),
        ("cut_video", {"spans": [[0.8, 1.3]]}),
    ]
    for n, (kind, params) in enumerate(cases):
        base = scratch / str(n)
        py, rs = base / "reference", base / "media"
        task = dict(kind=kind, task_id=str(n), rel_path="中文 素材.mov", ffmpeg=ff, **params)
        for directory in (py, rs):
            directory.mkdir(parents=True)
            shutil.copyfile(fixture, directory / task["rel_path"])
            if kind == "outro_cut":
                (directory / "中文 素材.mp4").write_bytes(b"untouched")
        worker.share_root = str(py)
        job = base / "job.json"
        job.write_text(json.dumps(task), encoding="utf-8")
        start = time.monotonic()
        expected = getattr(worker, "_do_" + kind)(task)
        middle = time.monotonic()
        subprocess.run([str(exe), "--job", str(job)], cwd=base, check=True, timeout=120)
        actual = json.loads(job.with_suffix(".result.json").read_bytes())
        end = time.monotonic()
        print(n, kind, params.get("mode", ""), "Python %.2fs Rust %.2fs" % (middle-start, end-middle),
              actual.get("error", ""), flush=True)
        assert expected["ok"] and actual["ok"], (kind, expected.get("error"), actual.get("error"))
        assert expected == actual, {k: (str(expected.get(k))[:140], str(actual.get(k))[:140])
                                   for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k)}
        for p in py.rglob("*"):
            if p.is_file():
                other = rs / p.relative_to(py)
                if p.relative_to(py) == Path(expected.get("out_rel", "")) and p.suffix == ".mp4":
                    check_video(ff, p, other)
                else:
                    assert p.read_bytes() == other.read_bytes(), p.name
        assert sorted(p.relative_to(py) for p in py.rglob("*")) == sorted(p.relative_to(rs) for p in rs.rglob("*"))
    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.04)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Sink) as sink:
        handler = threading.Thread(target=sink.serve_forever, daemon=True)
        handler.start()
        try:
            task = dict(kind="uplink_bench", url="http://127.0.0.1:%d/upload" % sink.server_port,
                        duration=2, threads=1, chunk_bytes=65536, probe_ip=False)
            expected = worker._do_uplink_bench(task)
            job = scratch / "bench.json"
            job.write_text(json.dumps(task), encoding="utf-8")
            subprocess.run([str(exe), "--job", str(job)], cwd=scratch, check=True, timeout=30)
            actual = json.loads(job.with_suffix(".result.json").read_bytes())
            assert expected.keys() == actual.keys()
            for r in (actual, expected):
                assert r["ok"] and r["bytes"] > 0 and r["public_ips"] == [] and r["elapsed"] >= 2
                assert abs(r["mbs"] - r["bytes"] / 1048576 / r["elapsed"]) < 0.05
                assert abs(r["mbps"] - r["bytes"] * 8 / 1e6 / r["elapsed"]) < 0.2
            print(len(cases), "uplink_bench loopback")
        finally:
            sink.shutdown()
            handler.join()
    print(len(cases)+1, "CHECK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="qe-compare-") as tmp:
        compare(Path(sys.argv[1]).resolve(), str(Path(sys.argv[2]).resolve()), Path(tmp))
