"""离线回归。直接执行 python tests/test_schedule.py，在独立进程里隔离设置和网络。"""
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def test_isolated():
    with tempfile.TemporaryDirectory(prefix="qe_schedule_") as tmp:
        env = dict(os.environ, QE_DATA_DIR=tmp, QE_SYNC_DIR="off", QE_NO_WINFIX="1",
                   QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1")
        subprocess.run([sys.executable, "-B", __file__, "--isolated"], env=env, check=True)


if __name__ == "__main__" and "--isolated" not in sys.argv:
    test_isolated()
    sys.exit(0)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    socket.socket.connect = Mock(side_effect=AssertionError("禁止网络"))
    socket.getaddrinfo = Mock(side_effect=AssertionError("禁止 DNS"))
    from PySide6.QtWidgets import QApplication
    from gui import schedule
    from gui.api_tab import ApiTab
    from qe import apiacc, apisrc, aplog, gamecheck, omapi, plan, sharedsync
    from qe.lansync import LanError
    from qe.records import Records
    gamecheck.ask_ai = Mock(side_effect=AssertionError("禁止 AI"))
    app = QApplication.instance() or QApplication([])


class Settings(dict):
    def save(self):
        pass


class Harness:
    SHARP_CHECK = COVER_CHECK = _nocover_once = False
    _auto = "等检查"


    def __init__(self, tmp):
        self.run_publish = ApiTab.run_publish.__get__(self)
        self._scheduled_rows = ApiTab._scheduled_rows.__get__(self)
        self._locked_candidates = ApiTab._locked_candidates.__get__(self)
        self._dkey = ApiTab._dkey
        self._sent = ApiTab._sent.__get__(self)
        self.tmp = tmp
        self.st = Settings(api_interval=0, api_cover="不传", api_archive=str(tmp / "archive"),
                           daily_plan=[dict(cat="游戏", accounts={"甲": 2})])
        self.rec = Records(tmp / "test.sqlite")
        self._blocked, self._dups, self.state = {}, {}, {}
        self.videos, self.logs, self.sent = [], [], []
        self.say = self.logs.append
        self.stop_now = False
        self._pub_begin = Mock()
        self._spill = Mock(return_value=0)
        self._refresh_accounts = Mock()
        self._sched_token = "new"
        self._sched_date = "1.1"
        self._sched_day = plan.today()
        self._sched_force_leftover = True
        self._sched_end, self._sched_changed = Mock(), Mock()
        self.k_bad, self.e_find, self.tree = Mock(), Mock(), Mock()

    def day(self):
        return "1.1"

    def target_rows(self, only):
        return list(range(len(self.videos)))

    def selected_rows(self):
        return []

    def busy(self, *args):
        return False

    _is_publishing = busy

    def _start(self, fn, *args, **kwargs):
        self.summary = fn(lambda _, msg: self.logs.append(msg), lambda: self.stop_now)
        return True

    def add(self, title, account="甲", **checks):
        path = self.tmp / f"{len(self.videos)}.mp4"
        path.write_bytes(bytes([len(self.videos)]) * 8192)
        v = apisrc.ApiVideo(str(path), title, account, self.day(), str(self.tmp),
                            {"w": 1080, "h": 1920, **checks})
        self.videos.append(v)
        return v

    def publish(self, fill=True):
        return self.run_publish(auto=True, force_all=fill)


if __name__ == "__main__":
    class ScheduleTests(unittest.TestCase):
        def setUp(self):
            tmp = tempfile.TemporaryDirectory(dir=os.environ["QE_DATA_DIR"])
            self.addCleanup(tmp.cleanup)
            self.h = h = Harness(Path(tmp.name))
            self.addCleanup(h.rec.close)
            self.effects = {}
            self.attempts = []
            self.accounts = [dict(nick="甲", client_id="fake", secret="fake", category=1604)]

            def send(path, title, category, before_publish, **kw):
                self.attempts.append(title)
                effect = self.effects.get(title)
                if effect == "upload":
                    raise omapi.ApiError("断线")
                if effect == "stop":
                    h.stop_now = True
                    raise omapi.Stopped("停下")
                before_publish(title)
                if effect:
                    raise effect
                h.sent.append(title)
                return dict(vid=title, article_id=title, status="成功")

            for p in (patch.object(apiacc, "load", return_value=self.accounts),
                      patch.object(apiacc, "unseal", return_value="fake"),
                      patch.object(omapi, "Client", return_value=SimpleNamespace(send=send)),
                      patch.object(apisrc, "move_published", side_effect=lambda p, d: p),
                      patch.object(aplog, "record_event"), patch("gui.api_tab.time.sleep")):
                p.start()
                self.addCleanup(p.stop)

        def tearDown(self):
            socket.socket.connect.assert_not_called()
            socket.getaddrinfo.assert_not_called()
            gamecheck.ask_ai.assert_not_called()

        def test_priority_and_cap(self):
            h = self.h
            h.add("补位", landscape=True)
            h.add("正常甲")
            h.add("正常乙")
            h.publish()
            self.assertEqual(h.sent, ["正常甲", "正常乙"], h.logs)

        def test_fill(self):
            h = self.h
            h.add("补位", squarish=True)
            h.add("优先")
            h.publish()
            self.assertEqual(h.sent, ["优先", "补位"], h.logs)
            self.assertIn("正常 1 · 补位 1", h.summary)

        def test_only_reserve(self):
            self.h.add("话题", tags=["A", "B"])
            self.h.publish()
            self.assertEqual(self.h.sent, ["话题"])
            self.assertIn("还差 1 条", self.h.summary)
            self.assertTrue(self.h._popup[2])

        def test_opt_out(self):
            self.h.add("横屏", landscape=True)
            self.h.publish(False)
            self.assertFalse(self.attempts)

        def test_hard_blocks(self):
            h = self.h
            h.add("坏", bad_read=True)
            h.add("未查").checks = {}
            h.add("水印", wm={"hits": ["wm"]}, landscape=True)
            h.add("放错号", "乙")
            h._blocked["乙"] = 1
            h.add("同名")
            h._dups[4] = "发过同名"
            h.add("不可用标题", platform=["其他平台"])
            h.add("已发")
            h.state[6] = "已发"
            known = h.add("待核对")
            h.rec.api_begin(known)
            self.assertEqual(h._scheduled_rows(range(len(h.videos)), True), ([], []))

        def test_unknown_reserves_slot(self):
            h = self.h
            self.effects["未知"] = omapi.Unknown("无回执")
            v = h.add("未知")
            h.add("正常")
            h.add("替补", landscape=True)
            h.publish()
            self.assertEqual(self.attempts, ["未知", "正常"])
            self.assertTrue(h.rec.blocked(v.path))
            h._spill.assert_not_called()
            self.assertIn("结果不明 1", h.summary)
            self.assertIn("还差 1 条", h.summary)

        def test_unexpected_exception_after_submit(self):
            h = self.h
            h.st["daily_plan"][0]["accounts"]["甲"] = 1
            self.effects["回执异常"] = RuntimeError("响应损坏")
            v = h.add("回执异常")
            h.add("替补", landscape=True)
            h.publish()
            self.assertEqual(self.attempts, ["回执异常"])
            self.assertTrue(h.rec.blocked(v.path))
            self.assertIn("结果不明 1", h.summary)

        def test_confirmed_failure_replaced(self):
            h = self.h
            self.effects["拒绝"] = omapi.ApiError("不收", code="42")
            h.add("拒绝")
            h.add("正常")
            h.add("替补", landscape=True)
            h.publish()
            self.assertEqual(self.attempts, ["拒绝", "正常", "替补"], h.logs)
            self.assertEqual(h.rec.sent_on(plan.today()), {"甲": 2})
            self.assertNotIn("还差", h.summary)

        def test_upload_retry_bounded(self):
            self.effects["断线"] = "upload"
            self.h.add("断线")
            self.h.add("替补", landscape=True)
            self.h.publish()
            self.assertEqual(self.attempts, ["断线", "断线", "替补"])

        def test_stop(self):
            self.effects["停止"] = "stop"
            self.h.add("停止")
            self.h.add("替补", landscape=True)
            self.h.publish()
            self.assertEqual(self.attempts, ["停止"])

        def test_concurrency(self):
            h = self.h
            h.st["api_per_acc"] = 5
            for t in "甲乙丙丁戊":
                h.add("视频" + t, landscape=t != "甲")
            h.publish()
            self.assertEqual(len(h.sent), 2)
            self.assertIn("视频甲", h.sent)

        def test_missing_file(self):
            h = self.h
            Path(h.add("被移走").path).unlink()
            h.add("替补", landscape=True)
            h.publish()
            self.assertEqual(h.sent, ["替补"])
            self.assertIn("没发成 1", h.summary)

        def test_duplicate_content(self):
            h = self.h
            a = h.add("原片")
            b = h.add("改名副本", landscape=True)
            Path(b.path).write_bytes(Path(a.path).read_bytes())
            h.publish()
            self.assertEqual(h.sent, ["原片"])

        def test_post_lock_history(self):
            h = self.h
            h.add("同名")
            old = h.add("同名")
            h.videos.pop()
            with patch.object(sharedsync, "sync_from_shared", side_effect=lambda *a, **k: h.rec.api_result(old, "已发")):
                h.publish()
            self.assertFalse(self.attempts)
            self.assertIn("还差 1 条", h.summary)

        def test_ledger_error(self):
            self.h.add("视频")
            with patch.object(sharedsync, "sync_from_shared", side_effect=OSError):
                self.h.publish()
            self.assertFalse(self.attempts)
            self.assertTrue(self.h._popup[2])

        def test_lock_busy(self):
            h = self.h
            h.add("视频")
            with patch.object(sharedsync.AccountLockGroup, "acquire", return_value=([], {"甲": {}})):
                h.publish()
            self.assertFalse(self.attempts)
            self.assertTrue(h._popup[2])

        def test_sync_dir(self):
            h = self.h
            h.add("视频")
            with patch.dict(os.environ, QE_SYNC_DIR=str(h.tmp / "sync")):
                h.publish()
            self.assertEqual(h.sent, ["视频"], h.logs)

        def test_bad_ledger(self):
            h = self.h
            h.add("视频")
            folder = h.tmp / "sync" / "ledger"
            folder.mkdir(parents=True)
            (folder / (plan.today() + "__peer.jsonl")).write_bytes(b"{")
            with patch.dict(os.environ, QE_SYNC_DIR=str(folder.parent)):
                h.publish()
            self.assertFalse(self.attempts)
            self.assertTrue(h._popup[2])

        def test_invalid_key_isolated(self):
            self.accounts.append(dict(nick="乙"))
            self.h.add("坏号", "乙")
            self.h.add("好号")
            self.h.publish()
            self.assertEqual(self.h.sent, ["好号"])
            self.assertIn("账号不可用", self.h.summary)

        def test_sync_failure_not_fallback(self):
            h = self.h
            h.add("视频")
            with patch.object(h.rec, "sync_now", side_effect=LanError("断线")) as sync:
                ApiTab._auto_poll(h)
                sync.assert_called_once()
            self.assertFalse(self.attempts)
            self.assertTrue(h._sched_end.call_args.kwargs["problem"])

        def test_expired_callback(self):
            ApiTab._auto_poll(self.h, "old")
            self.h._sched_end.assert_not_called()
            self.assertFalse(self.attempts)

        def test_changed_date(self):
            self.h._sched_date = "9.9"
            ApiTab._auto_poll(self.h)
            self.assertTrue(self.h._sched_end.call_args.kwargs["problem"])

        def test_check_timeout(self):
            h = self.h
            h._sched_wait = 360
            h.busy = lambda: True
            ApiTab._auto_poll(h)
            self.assertTrue(h._sched_end.call_args.kwargs["problem"])

        def queue(self):
            self.fired, self.notes = [], []
            q = schedule.Scheduler(self.h.st, "api", self.h.say, self.fired.append, problem=self.notes.append,
                                   ready=lambda: not self.h.busy())
            self.addCleanup(q.cancel)
            q.add("2030-01-01 09:00", "1.1", True)
            q.add("2030-01-01 09:01", "1.2")
            return q

        def test_queue_busy(self):
            q = self.queue()
            with patch.object(schedule, "now_str", return_value="2030-01-01 09:02"):
                self.h.busy = lambda: True
                q.tick()
                self.assertEqual(len(q.items()), 2)
                self.h.busy = lambda: False
                q.tick()
                self.assertTrue(q.last_fired["force_leftover"])
                q.tick()
                self.assertEqual(self.fired, ["1.1", "1.2"])

        def test_stale_delete(self):
            q = self.queue()
            stale = q.pending()
            with patch.object(schedule, "now_str", return_value="2030-01-01 09:02"):
                q.tick()
            q.remove_item(stale)
            self.assertEqual(q.pending()["date"], "1.2")
            self.assertIsInstance(self.h.st["schedules"]["api"], dict)

        def test_midnight(self):
            q = self.queue()
            with patch.object(schedule, "now_str", return_value="2030-01-02 00:01"):
                q.tick()
            self.assertFalse(self.fired)
            self.assertIn("跨天", self.notes[0])

        def test_queue_dialog_preview(self):
            from PySide6.QtWidgets import QDialog, QLabel, QCheckBox
            q = self.queue()
            preview = Mock(return_value="甲 缺 2 条")

            def inspect(dlg):
                self.assertTrue(any("甲 缺 2 条" in w.text() for w in dlg.findChildren(QLabel)))
                self.assertTrue(dlg.findChild(QCheckBox).isChecked())
                q.timer.timeout.emit()

            with patch.object(QDialog, "exec", inspect):
                schedule.ask_schedule(None, "定时", ["1.1"], "1.1", scheduler=q, overview=preview,
                                      default_force=True)
            self.assertEqual(len(preview.call_args.args), 2)

        def test_preview_by_publish_day(self):
            h = self.h
            h.roots, h.known, h.picked = Mock(), Mock(), Mock()
            h.st["quota_extra"] = {"2030-01-01": {"甲": 3}}
            h.add("视频")
            with patch.object(apisrc, "videos", return_value=h.videos):
                self.assertIn("甲 缺 4 条", ApiTab._sched_overview(h, "1.1", "2030-01-01"))
                self.assertIn("甲 缺 1 条", ApiTab._sched_overview(h, "1.1", "2030-01-02"))

        def test_empty_account(self):
            h = self.h
            h.publish()
            self.assertIn("甲 还差 2 条", h._auto_box.last)

        def test_full(self):
            h = self.h
            for title in ("昨日素材甲", "昨日素材乙"):
                h.rec.api_result(h.add(title), "已发")
            h.add("备用", landscape=True)
            self.assertEqual(h.publish(), "full")
            self.assertFalse(self.attempts)

        def test_rollover_only_if_confirmed(self):
            h = self.h
            h.add("正常")
            h.add("补位", landscape=True)
            h.add("多余", landscape=True)
            h.publish()
            self.assertEqual(len(h.sent), 2)
            h._spill.assert_called_once()

        def test_ledger_recovers(self):
            h = self.h
            h.add("正常")
            with patch.object(sharedsync, "sync_from_shared", side_effect=[OSError(), {}]) as sync:
                h.publish()
            self.assertEqual(sync.call_count, 2)
            self.assertEqual(h.sent, ["正常"])

        def test_lock_lost_before_submit(self):
            h = self.h
            h.add("正常")
            with patch.object(sharedsync.AccountLockGroup, "verify", side_effect=[None, OSError()]):
                h.publish()
            self.assertFalse(h.sent)
            self.assertTrue(h._popup[2])

        def test_disabled_account(self):
            self.accounts[0]["enabled"] = False
            self.h.add("不可发")
            self.h.publish()
            self.assertFalse(self.attempts)

        def test_notice_preserved(self):
            h = self.h
            ApiTab._sched_note(h, "第一天")
            ApiTab._sched_note(h, "第二天")
            h.sched = self.queue()
            h.lab_sched, h.b_sched = Mock(), Mock()
            ApiTab._sched_changed(h)
            self.assertIn("第一天", h.lab_sched.setToolTip.call_args.args[0])
            self.assertIn("第二天", h.lab_sched.setToolTip.call_args.args[0])
            self.assertIn("已排", h.lab_sched.setText.call_args.args[0])

    unittest.main(argv=[sys.argv[0]])
