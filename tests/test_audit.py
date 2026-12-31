"""Offline regressions for aa350f5. Run with python -B tests/test_audit.py."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class Audit(unittest.TestCase):
    def test_offline(self):
        # Keep environment, imported modules and the network guard out of other test suites.
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, QE_DATA_DIR=tmp, QE_SYNC_DIR=str(Path(tmp)/"sync"),
                       QE_NO_WINFIX="1", PYTHONUTF8="1")
            subprocess.run([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "--offline"],
                           cwd=tmp, env=env, check=True)


def offline():
    import errno
    import shutil
    import socket
    import types
    from datetime import datetime, timedelta
    from types import SimpleNamespace as NS
    from unittest.mock import patch, create_autospec

    root = Path.cwd()
    assert root == Path(os.environ["QE_DATA_DIR"]).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    def blocked(*args, **kwargs):
        raise AssertionError("Network and external programs disabled")

    socket.socket.connect = socket.create_connection = socket.getaddrinfo = blocked
    subprocess.Popen = blocked
    for module in ("requests", "cv2", "psutil"):
        sys.modules[module] = types.ModuleType(module)
    sys.modules["requests"].get = sys.modules["requests"].post = blocked
    from qe import apisrc, autopilot as ap, assistant, fsops, records, plan, sharedsync as ss
    from qe import unsure, verify, worker_hub as wh
    import worker_node as wn
    import qe

    day = plan.today()
    acc = "测试账号"
    st = dict(api_roots=[str(root/"videos")], api_archive=str(root/"archive"),
              daily_plan=[{"accounts": {acc: 1}}], api_cover="不传")
    def clip(name):
        p = root/(name+".mp4")
        p.write_bytes(b"x"*9000)
        return apisrc.ApiVideo(str(p), name, acc, "12.30", str(root))

    v = clip("视频")
    now = datetime(2026, 12, 30, 12)
    row = dict(note="vid=right;", title=v.title, prepared_at="2026-12-30 11:30:00")
    def article(vid, flag="发布成功"):
        return dict(article_video_info={"vid": vid}, article_pub_flag=flag, article_title=v.title)
    def probe(page):
        return unsure.probe_status(NS(list_articles=lambda *a: page), row, now=now, use_web=False)
    assert probe({"articles": [article("wrong", "发布失败"), article("right")]})["vid"] == "right"
    assert probe({"articles": [article("wrong")]})["outcome"] == "wait"
    assert probe({})["outcome"] == "error"
    assert probe({"articles": [{"article_title": "其他"}]*10, "total": 201})["outcome"] == "wait"
    def webpage(js, **kw):
        if "category=auditing" in js:
            raise TimeoutError
        return {"code": 0, "data": {"articles": []}}
    pg = NS(ev=webpage, close=lambda: None)
    qe.cdp = NS(find_ports=lambda:[1], Page=lambda *a, **kw:pg)
    qe.eduweb = NS(has_profile=lambda n:True)
    with patch.object(verify, "_find_web_tab", lambda n:object()):
        cl = NS(list_articles=lambda *a: {"articles": []})
        assert unsure.probe_status(cl, row, nick=acc, now=now, web_fn=verify.web_between)["outcome"] == "wait"

    for expected in (1, 1, 0):
        db = records.Records(root/"retry.db")
        rid = db.try_begin(v)
        db.api_finish(rid, "结果不明", "vid=right;")
        out = ap.reconcile_unsure_rows(st, db, [{"nick": acc}], day,
            deps={"unsure_probe_fn": lambda *a: {"outcome":"confirmed_missing"}})
        assert len(out["requeued"]) == expected
        db.close()

    db = records.Records(root/"history.db")
    mirror = records.RemoteRecords(None, root/"mirror.db")
    db.api_result(v, "已发")
    snap = db.delta_since(-1)
    mirror.apply_mirror_full(snap["rows"], snap["db_rev"])
    copy = clip("改名")
    for obj in (db, mirror):
        fp = obj.sent_fps_by_account([acc])
        assert records.find_content_dups([(1, acc, copy.path, copy.title)], fp)[1][0] == "history"
        assert obj.sent_in_dir(acc, str(root)) == 1
    assert callable(mirror.void_sent_by_id) and callable(mirror.unstage_path)
    mirror._mirror.conn.execute("DELETE FROM _sync_meta WHERE k='fp_v1'")
    mirror._mirror.conn.commit()
    mirror.close()
    mirror = records.RemoteRecords(None, root/"mirror.db")
    assert mirror.mirror_rev() == -1
    mirror.apply_mirror_full([], 0)
    mirror.apply_mirror_delta(snap["rows"], snap["db_rev"])
    assert mirror.sent_fps_by_account() == db.sent_fps_by_account()
    assert mirror.sent_fps_by_account()
    if os.name == "nt":
        assert mirror.blocked(v.path.swapcase().replace(os.sep, "/"))
    yesterday = (datetime.fromisoformat(day)-timedelta(days=1)).date().isoformat()
    assert db.try_begin(copy, day=yesterday, cap=1) == -1
    db.api_result(copy, "结果不明")
    old = db.unsure_paths()[0]
    db.resolve_unsure(copy.path, False)
    new_id = db.try_begin(copy, "vid=new;")
    assert not db.resolve_snapshot(old["id"], old["status"], old["sync_rev"], False)
    assert db.status_by_id(new_id) == "发布中"
    mirror.close()
    db.close()

    db = records.Records(root/"ledger.db")
    def event(aid, title="视频", op="sent"):
        return dict(op=op, account=acc, aid=aid, title=title, path=str(root/title),
                    note="article_id="+aid+" vid=v", published_at=day+" 11:00:00")
    events = [event("A1"), event("A12", "其他"), event("A1", op="unsent"), event("B2")]
    assert db.apply_shared_events(events)["unsent"] == 1
    assert db.sent_on(day)[acc] == 2
    db.apply_shared_events(events)
    assert db.sent_on(day)[acc] == 2
    db.close()

    src, dst = root/"src", root/"dst"
    src.write_bytes(b"incoming")
    def race(*args):
        dst.write_bytes(b"other")
        raise OSError(errno.EXDEV, "cross-volume")
    with patch.object(fsops, "_replace", race):
        moved = fsops.safe_move_file(str(src), str(dst))
        assert dst.read_bytes() == b"other" and Path(moved).read_bytes() == b"incoming"

    node = NS(share_root=str(root), ff="mock", has_nvenc=False, _progress=lambda *a:None)
    def cut(name):
        return wn.WorkerNode._do_outro_cut(node, dict(task_id="task", rel_path=name, start_sec=5))
    def encode(cmd, **kw):
        Path(cmd[-1]).write_bytes(b"z"*3000)
        return NS(returncode=0)
    with patch.object(subprocess, "run", encode), patch.object(tempfile, "gettempdir", lambda:str(root)):
        (root/"movie.mov").write_bytes(b"original")
        (root/"movie.mp4").write_bytes(b"other")
        with patch.object(shutil, "copy2", side_effect=OSError("full")):
            with unittest.TestCase().assertRaises(OSError):
                cut("movie.mov")
        assert (root/"movie.mov").read_bytes() == b"original"
        move = wn.safe_move
        def fail_commit(src, dst):
            if Path(src).name.startswith(".qe-cut-"):
                raise PermissionError("locked")
            return move(src, dst)
        with patch.object(wn, "safe_move", fail_commit):
            with unittest.TestCase().assertRaises(OSError):
                cut("movie.mov")
        assert (root/"movie.mov").read_bytes() == b"original"
        done = cut("movie.mov")
        assert (root/"movie.mp4").read_bytes() == b"other"
        assert (root/done["out_rel"]).read_bytes() == b"z"*3000
        assert (root/done["bak_rel"]).read_bytes() == b"original"

    folder = root/"videos"/"nick"/"12.30"
    child = folder/"new"
    child.mkdir(parents=True)
    def arrival(*args):
        (child/"new.mp4").write_bytes(b"new")
        return st["api_archive"]
    with patch.object(apisrc, "archive_dir", arrival):
        ap._clean_emptied_dirs(st, {str(folder):{}})
    assert (child/"new.mp4").is_file()

    hub = wh.WorkerHub(store_path=root/"workers.json")
    with patch.object(wh, "worker_binary_info", lambda:{}):
        hub.heartbeat({"worker_id":"w","max_pub":0})
    for i, failure in enumerate((cut("missing.mp4"), {"error":"missing ffmpeg.exe"}, {"error":"未找到视频"})):
        hub._tasks[str(i)] = wh._TaskSlot(str(i), "w", "outro_cut", {})
        hub.complete_task("w", str(i), failure)
    assert hub._workers["w"]["master_paused"]
    for _ in range(2):
        assert ss.acquire_account(st, acc, my_owner="A")[0]
    ss.release_account(st, acc, my_owner="A")
    assert not ss.acquire_account(st, acc, my_owner="B")[0]
    ss.release_account(st, acc, my_owner="A")
    assert ss.acquire_account(st, acc, my_owner="B")[0]
    ss.release_account(st, acc, my_owner="B")

    checks = [create_autospec(mod.check, return_value={"hits":[]})
              for mod in (ap.sharp, ap.cropcheck, ap.outrocheck)]
    vision = NS(key="mock")
    deps = dict(check_one_fn=lambda *a:{"dur":12.0}, worker_hub=NS(pick_worker=lambda *a:None, remote_check_capacity=lambda:0, list_workers=lambda:[]))
    with patch.object(ap.sharp, "check", checks[0]), patch.object(ap.cropcheck, "check", checks[1]), \
            patch.object(ap.outrocheck, "check", checks[2]), patch.object(ap.aiconf, "vision", lambda st:vision):
        ap._check_video_issues(v, st, {"audio_check":False}, "mock", [], deps, None)
        for i, fn in enumerate(checks):
            fn.assert_called_once_with(v.path, "mock", 12.0, *([vision] if i else []), stop=None)
    # No competing account: the second sync must still see a just-published file.
    db = records.Records(root/"batch.db")
    deps.update(api_accounts_fn=lambda:[dict(nick=acc, category=1)], ffmpeg_path="mock", enable_slim=False)
    prep = dict(day_iso=day, md="12.30", missing_accounts=[], done_accounts=[], reason_cannot_start="")
    def run():
        with patch.object(ap, "prepare", return_value=prep):
            return ap.run(st, db, day=day, deps=deps, explicit_videos=[v], skip_batch_game_guard=True)
    def sync(st, rec):
        if ss._HELD_LOCKS:
            rec.api_result(v, "已发")
    with patch.object(ss, "sync_from_shared", sync), patch.object(ap, "_StreamPublisher", blocked):
        assert run()["published_count"] == 0 and db.blocked(v.path)
    db.close()

    db = records.Records(root/"summary.db")
    item = dict(account=acc, title=v.title, path=v.path, row_id=1, can_pull_back=True, new_path=v.path)
    first = dict(published=[item], failed=[], unsure=[dict(item, title="首批不明")])
    retry = dict(published=[], failed=[], unsure=[item])
    with patch.object(ap, "_StreamPublisher") as publisher, patch.object(ap, "_publish_batch", return_value=retry), \
            patch.object(assistant, "AssistantAgent") as agent, patch.object(ap, "_adaptive_vert_workers", return_value=1), \
            patch.object(ap, "_check_video_issues", return_value=({}, [], False, None)):
        publisher.return_value.wait.return_value = first
        publisher.return_value.is_account_halted.return_value = False
        agent.return_value.tool_verify_backend.return_value = {"confirmed_missing":[item]}
        agent.return_value.tool_pull_back_for_republish.return_value = {"moved":[item]}
        agent.return_value.tool_check_black_covers.return_value = {}
        rep = run()
        assert rep["unsure_count"] == rep["per_account"][0]["unsure"] == 2
        assert "结果不明 2" in rep["summary"]
    db.close()

    # An old schema and a full mirror refresh, without opening any production database.
    import sqlite3
    old_db = root/"old.db"
    conn = sqlite3.connect(old_db)
    conn.executescript(records._SCHEMA)
    conn.executemany("INSERT INTO posts(path,status,note) VALUES(?,'已发','旧记录')",
                     ((str(root/str(i)),) for i in range(56000)))
    conn.commit()
    conn.close()
    db = records.Records(old_db)
    assert db.count_all() == 56000 and db.row_by_id(56000)["note"] == "旧记录"
    db.close()
    print("offline audit OK")


if __name__ == "__main__":
    if "--offline" in sys.argv:
        offline()
    else:
        unittest.main()
