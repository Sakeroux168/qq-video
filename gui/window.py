"""企鹅号发布助手的窗口。

上面:选日期(人自己选,不自动挑最新 —— 员工会提前建好以后的日期)。
左边:每个号下面的员工文件夹(勾要发的),写着几条、发了几条。
中间:勾上的员工的视频,一条一行:标题、员工、封面横 / 竖(和为什么,能改)、状态。
下面:「摆下一批」「这批发好了」「这批不要了」「这天发完了,挪走」;日志。
「记录」页签:每条什么时候发的,按员工汇总,能导出 Excel。
"""
import copy
from datetime import timedelta
import os
import time

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QBrush
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QMenu, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
                               QPushButton, QSizePolicy, QSpinBox, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from qe import audiocheck
from qe import blackcover
from qe import checkline
from qe import cropcheck
from qe import lansync
from qe import outrocheck
from qe import cover as C
from qe import sharp
from qe import folders as F
from qe import plan
from qe.config import APP_VERSION, bj_now, bj_str, data_dir
from qe.adjust import Adjustments
from qe.lansync import LanError
from qe.records import Records
from gui.theme import cur as _tok


class _LanSignal(QObject):
    changed = Signal(object)

YELLOW = QBrush(QColor("#FFF3C4"))
GREEN = QBrush(QColor("#DDF3E2"))
GREY = QBrush(QColor("#EEEEEE"))
RED = QBrush(QColor("#FFE1E1"))


class CoverWorker(QThread):
    """后台认封面上的人(一条几十毫秒,31 条也就几秒;放后台免得界面卡)。"""
    one = Signal(int)
    done = Signal()

    def __init__(self, videos, adj, parent=None):
        super().__init__(parent)
        self.videos, self.adj = videos, adj
        self.stop = False

    def run(self):
        for i, v in enumerate(self.videos):
            if self.stop:
                break
            if not v.cover_kind:
                self.adj.use_own(v)        # 人在预览里自己换过封面的,用他选的
                C.decide(v)
                self.adj.apply(v)          # 人在「封面预览」里调过的套上去
                C.note_wide(v)             # 2.35:1 怎么躲标题区(切头顶 / AI 扩图)
            self.one.emit(i)
        self.done.emit()


class AiCoverWorker(QThread):
    """AI 第二轮看封面(用户 2026-11-03):软件第一轮裁好以后,后台 4 条一起给千问看「主体完不完整、有没有字」,
    不完整的 AI 自己挪框再看一遍(qe.aicover);还不行的 / 有字的标黄、写上原因;人看过 / 手动调过框的不看。
    trust = 「AI 说没问题的直接去黄」(设置里开;关着时 AI 挪过框的也标黄,前期人还要看)。"""
    one = Signal(int)

    def __init__(self, videos, adj, key: str, trust: bool, skip, parent=None, asker=None):
        super().__init__(parent)
        self.videos, self.adj, self.key, self.trust, self.skip, self.asker = videos, adj, key, trust, skip, asker
        self.stop = False
        self.dead = False                 # 阿里百炼欠费 / Key 不对:剩下的不问了
        self.errors: list[str] = []
        self.n_bad = 0
        self.n_moved = 0

    def _todo(self, v) -> bool:
        return bool(v.cover) and not v.skip and not self.skip(v) and not (v.plan or {}).get("manual") \
            and not self.adj.is_ok(v.path, v.cover, v.title)

    def run(self):
        from concurrent.futures import ThreadPoolExecutor
        from qe import aicover

        def look(i):
            if self.stop:
                return
            v = self.videos[i]
            if self.dead:
                return
            try:
                res = aicover.review(v, self.key, asker=self.asker)
            except Exception as e:
                self.errors.append(str(e))
                from qe import aierr
                self.dead = self.dead or aierr.hard(e)   # 欠费 / Key 不对:别的不再问(问也是一样)
                return
            v.ai = res
            aicover.apply(v, res)
            moved = "、".join(res.get("moved") or [])
            if moved:
                self.n_moved += 1
            if not res["ok"]:
                v.warn = True
                self.n_bad += 1
                v.cover_why = f"AI:{res['why']}" + (f"(AI 挪过 {moved} 的框)" if moved else "")
            elif moved:
                v.warn = not self.trust
                v.cover_why += f"(AI 挪了 {moved} 的框" + (")" if self.trust else ",看一眼)")
            elif self.trust and v.warn:
                v.warn = False
                v.cover_why += "(AI 看过没问题)"
            elif "AI 看过" not in v.cover_why:
                v.cover_why += "(AI 看过 ✓)"
            self.one.emit(i)
        idx = [i for i, v in enumerate(self.videos) if self._todo(v)]
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(look, idx))


class WmWorker(QThread):
    """后台查水印(教育号页的「查水印」):一条几秒,3 条一起查;查过、文件没变的不再查(记在 wmstore)。"""
    one = Signal(int)
    log = Signal(str)

    def __init__(self, videos, rows, parent=None):
        super().__init__(parent)
        self.videos, self.rows = videos, rows
        self.stop = False

    def run(self):
        from concurrent.futures import ThreadPoolExecutor
        from qe import vertical, watermark as WM, wmstore
        ff = vertical.ffmpeg_path()

        def one(i):
            if self.stop:
                return
            v = self.videos[i]
            try:
                res = WM.detect(v.path, ff, vertical.probe(v.path, ff), stop=lambda: self.stop)
            except Exception as e:
                self.log.emit(f"「{v.title}」查水印出错:{type(e).__name__} {e}")
                return
            if not self.stop:
                v.wm = wmstore.put(v.path, res)
                self.one.emit(i)
        with ThreadPoolExecutor(3) as ex:
            list(ex.map(one, self.rows))


class BlurWorker(QThread):
    """后台把查到的水印糊掉(教育号页「模糊水印」):2 条一起做,原片挪进「水印原片」。"""
    one = Signal(int, str)            # (行, 出错说明;空 = 糊好了)

    def __init__(self, videos, rows, parent=None):
        super().__init__(parent)
        self.videos, self.rows = videos, rows
        self.stop = False

    def run(self):
        from concurrent.futures import ThreadPoolExecutor
        from qe import blur, vertical, wmstore, worker_hub
        ff = vertical.ffmpeg_path()
        p_st = getattr(self.parent(), "st", None)
        hub = worker_hub.active_hub()
        rem_cap = hub.remote_vert_capacity() if hub is not None else 0

        def one(i):
            if self.stop:
                return
            v = self.videos[i]
            wm = dict(v.wm or {})
            try:
                new, _orig = blur.blur(
                    v.path, blur.boxes_of(wm), ff, stop=lambda: self.stop,
                    st=p_st, account=getattr(v, "account", ""),
                )
            except Exception as e:
                self.one.emit(i, str(e))
                return
            v.path = new
            v.wm = wmstore.put(new, wm, ok=True, blurred=True)
            self.one.emit(i, "")
        with ThreadPoolExecutor(max(2, 2 + rem_cap)) as ex:
            list(ex.map(one, self.rows))


class DimWorker(QThread):
    """后台看勾上的视频是不是横屏 / 偏方(用户 2026-10-25:教育号也要像 16 个号一样识别出来);3 条一起读,读过的记着。"""
    one = Signal(int)

    def __init__(self, videos, rows, parent=None):
        super().__init__(parent)
        self.videos, self.rows = videos, rows
        self.stop = False

    def run(self):
        from concurrent.futures import ThreadPoolExecutor
        from qe import dimcache, vertical
        ff = vertical.ffmpeg_path()

        def one(i):
            if self.stop:
                return
            v = self.videos[i]
            wh = dimcache.get(v.path)
            dur = dimcache.get_dur(v.path)
            p_st = getattr(self.parent(), "st", None)
            need_dur = dur is None and (p_st is None or p_st.get("long_check", True))
            if (wh is None or need_dur) and ff:
                try:
                    info = vertical.probe(v.path, ff)
                except Exception:
                    return
                if not info.get("w"):
                    return
                wh = (info["w"], info["h"])
                dur = float(info.get("dur") or 0)
                dimcache.put(v.path, *wh, dur=dur)
                if info.get("has_audio") is False and (p_st is None or p_st.get("audio_check", True)) and audiocheck.STORE.get(v.path) is None:
                    v.audio = audiocheck.STORE.put(v.path, {"hits": [{"kind": "none"}]})
            if wh and not self.stop:
                v.dims, v.shape = wh, dimcache.shape(*wh)
                if dur is not None:
                    v.dur = float(dur)
                self.one.emit(i)
        with ThreadPoolExecutor(3) as ex:
            list(ex.map(one, self.rows))
        dimcache.save()


class VertWorker(QThread):
    """后台转标准竖屏(教育号页,用户 2026-10-23「教育类也搞一个处理的,要把横屏变成竖屏」):
    一条条看是不是横屏 / 偏方(3:4、正方形),是就转成 1080×1920(上下黑边、中间原画面),原片删掉(和 16 个号一样)。
    one(行, 结果):"" = 本来就是竖的;"转好了 1920×1080" / "失败:…"。"""
    one = Signal(int, str)

    def __init__(self, videos, rows, parent=None):
        super().__init__(parent)
        self.videos, self.rows = videos, rows
        self.stop = False

    def run(self):
        from concurrent.futures import ThreadPoolExecutor
        from qe import vertical
        ff = vertical.ffmpeg_path()

        def one(i):
            if self.stop:
                return
            v = self.videos[i]
            try:
                info = vertical.probe(v.path, ff)
            except Exception as e:
                self.one.emit(i, f"失败:读不出视频({type(e).__name__})")
                return
            if not (vertical.is_landscape(info) or vertical.is_squarish(info)):
                self.one.emit(i, "")
                return
            try:
                new, _orig = vertical.to_vertical(v.path, ff, stop=lambda: self.stop, keep_orig=True, out_subdir=vertical.VERT_DIR)
            except Exception as e:
                self.one.emit(i, f"失败:{e}")
                return
            v.path = new
            self.one.emit(i, f"转好了(原来 {info.get('w', '?')}×{info.get('h', '?')})")
        with ThreadPoolExecutor(3) as ex:                 # 3 条一起转最快(16 个号那边试过)
            list(ex.map(one, self.rows))


class OutroWorker(QThread):
    """后台把查到求关注结尾的视频剪掉最后几秒(教育 / 影视页),2 条一起做,原片挪进「结尾原片」。"""
    one = Signal(int, str, float, str)        # (行, 新位置, 剪掉几秒, 出错说明)

    def __init__(self, videos, plan_cut: list[tuple[int, float]], parent=None):
        super().__init__(parent)
        self.videos, self.plan = videos, plan_cut
        self.stop = False

    def run(self):
        from concurrent.futures import ThreadPoolExecutor
        from qe import audiocheck, outrocheck, sharp, vertical, wmstore
        ff = vertical.ffmpeg_path()

        def one(pair):
            if self.stop:
                return
            i, start_sec = pair
            v = self.videos[i]
            old_path = v.path
            old_outro = dict(getattr(v, "outro", None) or {})
            old_sharp = sharp.STORE.get(old_path)
            old_audio = audiocheck.STORE.get(old_path)
            old_crop = wmstore.CROP.get(old_path)
            try:
                new, _orig, gone = outrocheck.cut(old_path, start_sec, ff, stop=lambda: self.stop)
            except Exception as e:
                self.one.emit(i, "", 0.0, str(e))
                return
            v.path = new
            hits = old_outro.get("hits") or [{"start": start_sec, "cut": gone}]
            v.outro = wmstore.OUTRO.put(new, {"hits": hits, "shot": old_outro.get("shot") or ""}, ok=True, blurred=True)
            if old_sharp and not sharp.flagged(old_sharp):
                sharp.STORE.move(old_path, new)
                v.sharp = sharp.STORE.get(new)
            else:
                v.sharp = None
            if old_audio and not audiocheck.flagged(old_audio):
                audiocheck.STORE.move(old_path, new)
                v.audio = audiocheck.STORE.get(new)
            else:
                v.audio = None
            if old_crop and not wmstore.blocks(old_crop):
                wmstore.CROP.move(old_path, new)
                v.crop = wmstore.CROP.get(new)
            elif old_crop:
                v.crop = None
            self.one.emit(i, new, gone, "")
        with ThreadPoolExecutor(2) as ex:
            list(ex.map(one, self.plan))


WAIT_NOTE = "上传中(这批一起传,传完再一条条弄封面)"
READY = "摆好等发布"          # 记录里的「摆好」:在罐头里摆好了,还没点发布(审查 17:原来「摆好没发 / 没发 / 还没发」三个词混着用)
PICK_DAY = "先在左上角「要发哪天的」里选一天"       # 审查 13:刚打开是空白,不知道先干什么
PICK_EMP = "左边勾上要发的员工(可以勾好几个)"


class BatchWorker(QThread):
    log = Signal(str)
    one = Signal(object, bool, str)
    finished_batch = Signal(object, str, str)      # (结果列表 or None, 出错说明, 自动发布:""没发 / "ok"发了 / 其它 = 为什么没发)

    def __init__(self, account, videos, shot_dir, parent=None, auto_publish: bool = False, unattended: bool = False,
                 sched_at: str = "", publish_only: bool = False):
        super().__init__(parent)
        self.account, self.videos, self.shot_dir = account, videos, shot_dir
        self.publish_only = publish_only          # 这批已经摆好了(因为标黄停下来),人说「封面看过了」:只点「全部发布」
        self.auto_publish = auto_publish or unattended
        self.unattended = unattended              # 定时发布(没人看着):没摆好的再试一次,还不行关掉不发,其它照发
        self.sched_at = sched_at                  # 北京时间:点「全部定时发布」定到这个点(不点「全部发布」)
        st = getattr(parent, "st", None)
        self.direct = bool(st.get("edu_fast_direct", True)) if (st is not None and (self.auto_publish or self.unattended) and not self.publish_only) else False
        self.draft_only = False                   # True = 只存草稿箱测试（绝不发布，也不标成已发）
        self._stop = False

    def stop(self):
        self._stop = True

    def run(self):
        if self.direct or self.draft_only:
            self._run_direct()
            return
        from qe.prepare import PrepError, Runner, Stop
        r = None
        try:
            r = Runner(log=self.log.emit, stopped=lambda: self._stop, shot_dir=self.shot_dir)
            if self.publish_only:
                r.open_account(self.account)
                try:
                    pub = r.publish_all([v.title for v in self.videos])
                except PrepError as e:
                    pub = f"自动发布停下了:{e}"
                self.finished_batch.emit([(v, True, "") for v in self.videos], "", pub)
                return
            res = r.prepare_batch(self.account, self.videos, on_one=lambda v, ok, why: self.one.emit(v, ok, why),
                                  retry=self.unattended)
            pub = ""
            if self.unattended:
                bad = [v for v, ok, _w in res if not ok]
                good = [v for v, ok, _w in res if ok]
                try:
                    if bad:
                        r.discard([v.title for v in bad])
                    if not good:
                        pub = "none"
                    elif self.sched_at:
                        from qe.prepare import sched_local
                        pub = r.schedule_all([v.title for v in good], sched_local(self.sched_at))
                    else:
                        pub = r.publish_all([v.title for v in good])
                except PrepError as e:
                    pub = f"自动发布停下了:{e}"
            elif self.auto_publish:
                bad = [v for v, ok, _w in res if not ok]
                yellow = [v for v, ok, _w in res if ok and v.warn]
                if bad:
                    pub = f"有 {len(bad)} 条没摆好,没自动发布"
                elif yellow:
                    pub = f"有 {len(yellow)} 条封面标黄(要人看一眼),没自动发布"
                else:
                    try:
                        pub = r.publish_all([v.title for v in self.videos])
                    except PrepError as e:
                        pub = f"自动发布停下了:{e}"
            self.finished_batch.emit(res, "", pub)
        except Stop:
            self.finished_batch.emit(None, "停下了", "")
        except PrepError as e:
            self.finished_batch.emit(None, str(e), "")
        except Exception as e:
            self.finished_batch.emit(None, f"{type(e).__name__}: {e}", "")
        finally:
            if r:
                r.close()

    def _run_direct(self):
        """教育号极速直发/存草稿（qe/edu_direct.py）：本地 0.1 秒裁 4 图 + 并发上传直交网页接口，0 弹窗、0 推荐封面抢跑。"""
        from qe import edu_direct
        mode = "draft" if self.draft_only else ("schedule" if self.sched_at else "publish")
        # 立即自动发时若有未确认的标黄封面，发前直接拦截，绝不带着标黄封面发出
        if mode == "publish" and not self.unattended:
            yellow = [v for v in self.videos if getattr(v, "warn", False)]
            if yellow:
                self.finished_batch.emit([], "", f"有 {len(yellow)} 条封面标黄(要人看一眼),没自动发布")
                return
        try:
            def _on_one(v, ok, aid_or_err, vid):
                if ok:
                    tag = f"DRAFT:{aid_or_err}" if mode == "draft" else f"DIRECT:{aid_or_err}|{vid}"
                    self.one.emit(v, True, tag)
                else:
                    self.one.emit(v, False, str(aid_or_err))
            raw = edu_direct.run_batch(
                self.account, self.videos, mode=mode, sched_at=self.sched_at,
                max_workers=2, on_one=_on_one, log=self.log.emit, stopped=lambda: self._stop,
                st=getattr(self.parent(), "st", None),
            )
            res = [(v, ok, ("" if ok else str(err))) for v, ok, err, _vid in raw]
            ok_n = sum(1 for _v, ok, _e in res if ok)
            if self._stop:
                self.finished_batch.emit(res, "停下了", "draft" if mode == "draft" else "direct_stop")
                return
            if mode == "draft":
                self.finished_batch.emit(res, "", "draft")
            elif ok_n > 0:
                self.finished_batch.emit(res, "", "direct_ok")
            else:
                first_err = next((e for _v, ok, e in res if not ok and e), "全部提交失败")
                self.finished_batch.emit(res, first_err, "none")
        except edu_direct.DirectStop:
            self.finished_batch.emit(None, "停下了", "")
        except edu_direct.DirectError as e:
            self.finished_batch.emit(None, str(e), "")
        except Exception as e:
            self.finished_batch.emit(None, f"{type(e).__name__}: {e}", "")


class MainWindow(QMainWindow):
    def __init__(self, st, records: Records | None = None):
        super().__init__()
        self.st = st
        self._lan_sig = _LanSignal(self)
        self._lan_pending: set[str] = set()
        self._lan_coalesce = QTimer(self)
        self._lan_coalesce.setSingleShot(True)
        self._lan_coalesce.setInterval(250)
        self._lan_coalesce.timeout.connect(self._flush_lan_change)
        self._lan_sig.changed.connect(self._enqueue_lan_change)
        self._lan_bind_err = ""
        self._lan_init_err = ""
        self._lan_poll_busy = False
        self._has_custom_rec = records is not None
        if records is not None:
            self.rec = records
            self.adj = Adjustments(os.path.join(os.path.dirname(self.rec.path), "封面调整.json"))
        else:
            self.adj = Adjustments()
            try:
                self.rec = lansync.setup(st, adj=self.adj, on_change=lambda kinds: self._lan_sig.changed.emit(kinds))
            except OSError as e:
                self._lan_bind_err = str(e)
                self.rec = Records()
        self.videos: list = []            # 中间表里的
        self.batch_id = ""                # 摆好了、等人点发布的那一批
        self.batch_videos: list = []
        self.worker: BatchWorker | None = None
        self.cover_worker: CoverWorker | None = None
        self.ai_worker: AiCoverWorker | None = None
        self.black_worker = None
        self.sharp_worker = None
        self.outro_worker = None
        self._recheck_paths: set[str] = set()   # 人点了「重新检查」、还没查到的
        self._ck_cfg = None
        self._black_timer = None
        self._unattended = False          # 定时发布正在自己发(没人看着)
        self._sched_skip: set[str] = set()  # 定时发布这一轮跳过的(没摆好 / 文件没了):不再拿来摆
        self._sched_tries = 0             # 一整批出错(罐头没开 / 掉登录 …)连着重试了几次
        self._chain_stop = False          # 人点了「停」:连发(自动发布 / 定时)手上这批做完不再接着摆
        C.AI_KEY = st.ai_key() if hasattr(st, "ai_key") else ""
        from qe import longcheck
        longcheck.configure(st)
        self.setWindowTitle(f"企鹅号发布助手(第{APP_VERSION}版)")
        self.resize(1280, 820)
        self._build()
        self._sched_changed()
        self._load_dates()
        try:
            ob = self.rec.open_batches()
        except LanError as e:
            ob = []
            self._lan_init_err = str(e)
        if ob:
            b = ob[-1]
            self.batch_id = b["batch"]
            self._batch_acc = b["account"]
            self.say(f"上次摆好的一批还没确认:「{b['account']}」{b['n']} 条({b['at']})。在罐头里发了就点「这批发好了」,不要了就点「这批不要了」。")
        self._refresh_buttons()
        self._lan_timer = QTimer(self)
        self._lan_timer.setInterval(3000)
        self._lan_timer.timeout.connect(self._lan_poll_tick)
        self._update_lan_ui()
        self._register_leader_board_hooks()
        # 共享盘防撞车与汇总同步（每 8 秒增量把另一台电脑的已发/撤回同步进本机，零配置生效）
        from qe import sharedsync
        sharedsync.bind_records(self.st, self.rec)
        self._shared_sync_timer = QTimer(self)
        self._shared_sync_timer.setInterval(8000)
        self._shared_sync_timer.timeout.connect(self._shared_sync_tick)
        self._shared_sync_timer.start()
        if not self._has_custom_rec:
            QTimer.singleShot(350, self._lan_after_start)
            QTimer.singleShot(500, self._shared_sync_startup)
            QTimer.singleShot(2500, self._housekeep_startup)

    # ---------------- 界面 ----------------
    def _build(self):
        """教育号页(用户 2026-10-18 选的「G 一键驾驶舱」):最上面一句大字说下一步(摆「家长小天地」2 条),
        大按钮就在旁边;摆好了大字变「这批摆好了」、主按钮变「这批发好了」。下面左边勾员工、右边看视频。"""
        from gui.widgets import Hero, PillDelegate, StatCards, shell
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 18, 24, 14)
        v.setSpacing(12)
        self.hero = Hero(open_=True)
        top = self.hero.meta
        top.addWidget(QLabel("要发哪天的:"))
        self.c_date = QComboBox()
        self.c_date.setMinimumWidth(130)
        self.c_date.currentIndexChanged.connect(self._load_tree)
        top.addWidget(self.c_date)
        b = self.b_refresh = QPushButton("刷新")
        b.setToolTip("重新读一遍素材文件夹(F5)。员工往文件夹里加了视频 / 补了封面 / 改了名,点这个才看得到;勾着的员工还勾着")
        b.clicked.connect(self._load_dates)
        top.addWidget(b)
        from PySide6.QtGui import QKeySequence, QShortcut
        sc = QShortcut(QKeySequence("F5"), w)              # 只在教育号这页管用(16 个号那页有它自己的 F5)
        sc.activated.connect(lambda: self.b_refresh.isEnabled() and self._load_dates())
        self.lab_root = QLabel("")
        self.lab_root.setObjectName("heroMeta")
        from PySide6.QtWidgets import QSizePolicy
        self.lab_root.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)   # 路径太长就截,不撑宽窗口
        self.lab_root.setMinimumWidth(120)
        top.addWidget(self.lab_root, 1)
        self._top = top
        v.addWidget(self.hero)
        # 用词统一(审查 17):已发 / 摆好等发布(在罐头里摆好了、还没点发布)/ 还没发(还没动过)/ 没发成(出错了)
        self.cards = StatCards([("all", "勾上的视频"), ("sent", "已发"), ("ready", READY), ("todo", "还没发")])
        self.cards.hide()                              # 数字写在大字下面那行了
        v.addWidget(self.cards)
        self.hint = QLabel("")
        self.hint.setObjectName("hint")
        self.hint.setWordWrap(True)
        self.hint.hide()                               # 「正在摆 / 这批摆好了」改成大字写
        v.addWidget(self.hint)
        self.row_note: dict[str, str] = {}            # 这一批里每条的临时状态:排队中 / 没摆成:原因

        sp = QSplitter(Qt.Orientation.Horizontal)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["号 / 员工", "条数"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.itemChanged.connect(self._tree_changed)
        self.tree.itemClicked.connect(self._top_clicked)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        self.tree.setIndentation(18)
        from gui.widgets import EduTableDelegate, EduTreeDelegate
        self.tree.setItemDelegate(EduTreeDelegate(self.tree))
        sp.addWidget(self.tree)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        self.lab_sum = QLabel(PICK_DAY)
        self.lab_sum.setObjectName("hint")
        rv.addWidget(self.lab_sum)
        # 清晰度 / 字幕被裁查到哪了 + 手动再查一次(用户 2026-11-07:我要知道他有没有过这道工序,也要能自己让它再查)
        ck = QHBoxLayout()
        self.lab_check = QLabel("")
        self.lab_check.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        ck.addWidget(self.lab_check, 1)
        self.b_recheck = QPushButton("重新检查")
        self.b_recheck.setToolTip("不管查没查过,再查一遍清晰度和字幕被裁(字幕被裁只查影视号)。跟着选中走,没选管全部。你点过「没问题」的还算数。")
        self.b_recheck.clicked.connect(lambda: self.recheck())
        self.b_recheck.hide()
        ck.addWidget(self.b_recheck)
        rv.addLayout(ck)

        # 教育页双层分类筛选栏 + 搜标题（用户 2026-12-21：有问题一眼筛出来，不用往下滑着找）
        self._edu_filter = "all"     # all / bad / ok / sent
        self._edu_sub_filter = ""    # "" 或具体问题子分类键
        fbar = QHBoxLayout()
        fbar.setSpacing(6)
        self._edu_seg_btns: dict[str, QPushButton] = {}
        for k, label in (("all", "全部"), ("bad", "有问题"), ("ok", "能发"), ("sent", "已发")):
            fb = QPushButton(label)
            fb.setCheckable(True)
            fb.setChecked(k == "all")
            fb.setObjectName("seg")
            fb.setFixedHeight(28)
            fb.setCursor(Qt.CursorShape.PointingHandCursor)
            fb.clicked.connect(lambda _c=False, key=k: self._set_edu_filter(key))
            fbar.addWidget(fb)
            self._edu_seg_btns[k] = fb
        fbar.addStretch(1)
        self.e_edu_find = QLineEdit()
        self.e_edu_find.setPlaceholderText("搜标题…")
        self.e_edu_find.setClearButtonEnabled(True)
        self.e_edu_find.setFixedWidth(210)
        self.e_edu_find.setFixedHeight(28)
        self.e_edu_find.textChanged.connect(lambda _t="": self._apply_edu_filter())
        fbar.addWidget(self.e_edu_find)
        rv.addLayout(fbar)

        self._edu_sub_wrap = QWidget()
        sbar = QHBoxLayout(self._edu_sub_wrap)
        sbar.setContentsMargins(0, 0, 0, 2)
        sbar.setSpacing(6)
        self._edu_sub_btns: dict[str, QPushButton] = {}
        self._edu_sub_specs = [
            ("no_cover", "缺封面"),
            ("warn_cover", "封面待看"),
            ("long", "超5分钟"),
            ("dup", "重名"),
            ("vert", "横屏要转"),
            ("title_bad", "标题/备注异常"),
            ("media_bad", "水印/片尾/模糊/无声"),
            ("fail", "没摆成"),
        ]
        for sk, slabel in self._edu_sub_specs:
            sb = QPushButton(slabel)
            sb.setCheckable(True)
            sb.setFixedHeight(24)
            sb.setCursor(Qt.CursorShape.PointingHandCursor)
            sb.setStyleSheet(
                "QPushButton { padding: 0 10px; border-radius: 12px; font-size: 12px; "
                "border: 1px solid rgba(217,119,6,0.45); background: rgba(217,119,6,0.10); }"
                "QPushButton:checked { background: #d97706; color: #ffffff; border-color: #d97706; font-weight: 600; }"
            )
            sb.clicked.connect(lambda _c=False, key=sk: self._toggle_edu_sub_filter(key))
            sb.hide()
            sbar.addWidget(sb)
            self._edu_sub_btns[sk] = sb
        sbar.addStretch(1)
        self._edu_sub_wrap.hide()
        rv.addWidget(self._edu_sub_wrap)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["标题(= 文件名)", "号", "员工", "封面", "状态", "检查"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(62)
        self.table.setItemDelegateForColumn(0, EduTableDelegate(self.table))   # 封面小图 + 标题 + 号 · 员工
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setItemDelegateForColumn(4, PillDelegate(4, self.table))
        self.table.setToolTip("双击一条:预览封面、拖裁剪框")
        self.table.cellDoubleClicked.connect(lambda r, _c: self.preview_cover(r))
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._table_menu)
        self.table.itemSelectionChanged.connect(self._check_line)
        self.table.itemSelectionChanged.connect(self._crop_button)
        self.table.itemSelectionChanged.connect(self._long_button)
        self.table.itemSelectionChanged.connect(self._update_check_qq_btn)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        for i, wd in ((1, 104), (2, 70), (3, 200), (4, 120), (5, 245)):
            self.table.setColumnWidth(i, wd)
        self.table.setColumnHidden(1, True)           # 号 / 员工写在标题下面那行小字里了(列还在)
        self.table.setColumnHidden(2, True)
        sc_del = QShortcut(QKeySequence("Delete"), self.table)    # 用户 2026-11-03:确实重复的,点一下按 Delete 删掉
        sc_del.setContext(Qt.ShortcutContext.WidgetShortcut)
        sc_del.activated.connect(self.edu_delete)
        rv.addWidget(self.table, 1)
        self.lab_more = QLabel("左边再勾几个员工,视频会出现在这里")
        self.lab_more.setObjectName("muted")
        self.lab_more.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lab_more.setMinimumHeight(40)
        self.lab_more.hide()
        rv.addWidget(self.lab_more)
        sp.addWidget(right)
        sp.setSizes([330, 900])
        self.tree.setColumnWidth(1, 170)                  # 「发了 21/24 · 2 没封面」放得下
        sp.setStretchFactor(0, 1)
        sp.setStretchFactor(1, 3)

        self.b_go = QPushButton("摆下一批")
        self.b_go.setObjectName("primary")
        self.b_go.setMinimumHeight(40)
        self.b_go.setToolTip("在罐头里打开这个号的发布页,传视频、传封面并裁好、选自主声明、补 AI 声明,停在发布前。发布你自己点。")
        self.b_go.clicked.connect(self.start_batch)
        self.b_stop = QPushButton("停")
        self.b_stop.setObjectName("danger")
        self.b_stop.setMinimumHeight(34)
        self.b_stop.clicked.connect(self.stop_batch)
        self.b_sent = QPushButton("这批发好了")
        self.b_sent.setMinimumHeight(40)
        self.b_sent.setToolTip("你在罐头里点完「发布 → 全部发布」以后点这个:记下发布时间。")
        self.b_sent.clicked.connect(self.batch_sent)
        from PySide6.QtWidgets import QCheckBox
        self.k_auto = QCheckBox("摆好后自动点发布")
        self.k_auto.setToolTip("勾上:整批都摆好、没有标黄的,软件自己在罐头里点「发布 → 全部发布」,记下发布时间,再摆下一批,直到勾上的都发完。\n"
                               "有一条没摆好、或者有标黄的,就停下来叫你。点完发布弹出没见过的框也停下来。")
        self.k_auto.setChecked(False)                  # 每次打开都不勾(审查 2026-10-18:记住了容易忘,一点「摆下一批」就真发了)
        self.k_auto.toggled.connect(self._auto_toggled)
        self.b_pubgo = QPushButton("封面看过了,接着自动发布")
        self.b_pubgo.setObjectName("primary")
        self.b_pubgo.setMinimumHeight(40)
        self.b_pubgo.setToolTip("这批因为有封面标黄停下来了:在罐头里 / 预览里看过没问题,点这个 → 软件自己点「全部发布」,接着摆下一批")
        self.b_pubgo.clicked.connect(self.continue_publish)
        self.b_pubgo.hide()
        self._yellow_stop = False
        self.b_drop = QPushButton("这批不要了")
        self.b_drop.setToolTip("这批没发(在罐头里删了):记录作废,下次还会再摆这些视频。")
        self.b_drop.clicked.connect(self.batch_dropped)
        self.b_check_batch = QPushButton("去后台核对这批")
        self.b_check_batch.setToolTip("罐头中途弹窗/断了、不确定这批哪几条发出去了：去企鹅号后台（含定时发布）查一遍，已发/已定时的标成已发，没发上的解开回到待发。")
        self.b_check_batch.clicked.connect(self.check_batch_on_qq)
        self.b_manual = QPushButton("标成已发")
        self.b_manual.setToolTip("你在罐头里自己手动发了的(软件没摆成 / 没摆):选中点这个,记成已发,下次就不会再摆它")
        self.b_manual.clicked.connect(self.mark_manual)
        self.b_open = QPushButton("打开文件夹")
        self.b_open.setObjectName("link")
        self.b_open.setToolTip("在资源管理器里打开选中这条视频所在的文件夹,并选中它(右键列表 / 左边员工也有)")
        self.b_open.clicked.connect(lambda: self.open_selected("video"))
        self.b_preview = QPushButton("预览封面…")
        self.b_preview.setToolTip("看每个比例的裁剪框在哪;不满意就拖框(双击列表里一条也行)")
        self.b_preview.clicked.connect(lambda: self.preview_cover())
        self.b_find = QPushButton("找视频重发…")
        self.b_find.setObjectName("link")
        self.b_find.setToolTip("发过的视频要删了重发(比如发出去才发现是横屏):输入标题,软件去发布归档里找,连封面挪回今天的文件夹")
        self.b_find.clicked.connect(self.open_find)
        self.b_move = QPushButton("这天发完,挪走…")
        self.b_move.setObjectName("link")
        self.b_move.clicked.connect(self.move_day)
        self.b_vert = QPushButton("转标准竖屏")
        self.b_vert.setToolTip("勾上的员工的视频里,横屏 / 偏方(3:4、正方形)的转成标准竖屏 1080×1920:上下黑边、中间原画面。\n"
                               "先一条条看是不是横的,竖的不动;原片保留在原目录,转好的放进同目录「竖屏」文件夹里发布。封面不动。")
        self.b_vert.clicked.connect(self.run_vertical)
        self.vert_worker = None
        self.b_wm = QPushButton("查水印")
        self.b_wm.setToolTip("勾上的员工的视频,查一遍有没有别的平台的水印 / 广告图标(B站、抖音、快手、得物、转转 …)。\n"
                             "查到的标黄、不摆;鼠标放在状态上看截图,不是水印就右键「没水印,能摆」。查过的记着,不再查。")
        self.b_wm.clicked.connect(self.run_wm)
        self.wm_worker = None
        self.b_blur = QPushButton("模糊水印")
        self.b_blur.setToolTip("查到水印的(标黄的),把水印那块糊掉(只糊水印出现的那几段);原片挪进同文件夹的「水印原片」,不删。")
        self.b_blur.clicked.connect(self.run_blur)
        self.blur_worker = None
        self.b_allok = QPushButton("封面都看过了")       # 审查 16:原来叫「全部调好了」,看不出是说封面
        self.b_allok.setToolTip("标黄的封面都在「预览封面」里看过、调好了:点这个,勾上的员工里标黄的封面都算没问题,不再停下来等你。\n"
                                "(换了封面图的又会标黄;定时发布时还标黄的不发,留给你)")
        self.b_allok.clicked.connect(self.all_covers_ok)
        self.b_review = QPushButton("快速过封面")         # 用户 2026-10-19 看草图定的:一屏看完所有标黄的,回车 = 没问题
        self.b_review.setToolTip("一屏铺开勾上的员工里所有标黄的封面,每张带 4 个比例的小图。\n"
                                 "没问题按回车(去黄、跳下一张);脸被切了的点一下进去拖框;「剩下的都没问题」一下子全去黄。")
        self.b_review.clicked.connect(self.quick_review)
        self.b_sched = QPushButton("摆好并定时发出…")
        self.b_sched.setObjectName("pill")
        self.b_sched.setMinimumHeight(36)
        self.b_sched.setToolTip("选哪天的素材、几点发:软件现在就一批一批在罐头里摆好,每批点罐头的「全部定时发布」定到那个点。\n"
                                "摆完电脑能关,到点企鹅号自己发。没摆好的再试一次,还不行就关掉不发,接着摆别的。")
        self.b_sched.clicked.connect(self.schedule_clicked)
        # 审查 18:主按钮上面一行绿字写「这次摆 N 条 / 跳过 N 条(为什么)」(像 16 个号页那样)
        self.lab_scope = QLabel("")
        self.lab_scope.setObjectName("scope")
        self.lab_scope.setWordWrap(True)
        from PySide6.QtCore import QTimer
        self._scope_timer = QTimer(self)              # 一行一行刷的时候(认封面 / 查水印)攒一下再算,不每行都算一遍
        self._scope_timer.setSingleShot(True)
        self._scope_timer.setInterval(200)
        self._scope_timer.timeout.connect(self._update_scope)
        self._check_timer = QTimer(self)              # 一条一条刷的时候攒一下再算
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(300)
        self._check_timer.timeout.connect(self._check_line)
        # 大按钮那一排:定时离主按钮远一点(和 16 个号页一样,免得点错)
        bar = self.hero.acts
        bar.addWidget(self.b_sched)
        self.lab_sched = QLabel("")
        self.lab_sched.setObjectName("warnText")
        bar.addWidget(self.lab_sched)
        bar.addSpacing(28)
        from gui.widgets import help_dot
        for b in (self.b_drop, self.b_check_batch, self.b_sent, self.b_pubgo, self.b_go, self.b_stop):
            bar.addWidget(b)
            if b is self.b_go:
                bar.addWidget(help_dot("摆"))
        # 工具那一排:这次摆几条(绿字)+ 查水印 / 模糊水印 / 封面都看过了 / 自动点发布
        tools = QHBoxLayout()
        tools.setSpacing(8)
        tools.addWidget(self.lab_scope, 1)
        self.b_dupname = QPushButton("处理重名")
        self.b_dupname.setToolTip("重名的(发过同名 / 同一天有几条同名):AI 照原标题改一个意思相近的新标题,先给你看,点「改」才改。\n"
                                  "确实是重复的视频:点一下那条,按键盘 Delete 删掉(挪进「重复删除」文件夹)。")
        self.b_dupname.clicked.connect(self.edu_dupname)
        self.b_check_qq = QPushButton("查罐头状态")
        self.b_check_qq.setToolTip(
            "去创作罐头实时查选中的视频有没有传上去（不管已发布、审核中、加工中、定时发布、草稿还是还在发布页摆着，都能查出来）。\n"
            "不选默认查当前这批或列表全部；查完可一键同步「已发 / 解开待发 / 改回还没发」，不发也不删。"
        )
        self.b_check_qq.clicked.connect(lambda: self.check_on_qq())
        self.b_draft = QPushButton("存草稿测试…")
        self.b_draft.setToolTip(
            "走极速直发通道把选中的视频（没选则取下一批）直接存进企鹅号草稿箱，0 弹窗、本地 0.1 秒裁 4 张无字封面。\n"
            "绝不会发布，也不会记成已发，专门用来安心验货。"
        )
        self.b_draft.clicked.connect(self.start_draft_test)
        self.b_crop = QPushButton("打回字幕被裁的")
        self.b_crop.setToolTip("影视号字幕被裁的:视频连封面挪进素材盘的「打回视频\\账号名」文件夹,你再跟同事说重新处理")
        self.b_crop.clicked.connect(self.crop_back)
        self.b_crop.hide()
        self.b_long_back = QPushButton("打回超5分钟的")
        self.b_long_back.setToolTip("教育视频超过 5 分钟的:视频连封面挪进素材盘的「打回视频\\账号名」文件夹并复制名单发同事重做(不真删)")
        self.b_long_back.clicked.connect(self.long_back)
        self.b_long_back.hide()
        self.b_outro = QPushButton("剪掉结尾")
        self.b_outro.setToolTip("结尾有求关注 / 别人账号 / 二维码的:先给你看截帧和剪切时间,确认后把那几秒剪掉;原片挪进旁边的「结尾原片」")
        self.b_outro.clicked.connect(self.cut_outro)
        self.b_outro.hide()
        for b in (self.b_vert, self.b_wm, self.b_blur, self.b_dupname, self.b_check_qq, self.b_draft, self.b_crop, self.b_long_back, self.b_outro, self.b_review, self.b_allok):
            tools.addWidget(b)
            if b is self.b_review:
                tools.addWidget(help_dot("标黄"))
        tools.addSpacing(6)
        tools.addWidget(self.k_auto)
        tools.addWidget(help_dot("自动点发布"))
        v.addLayout(tools)
        v.addWidget(sp, 1)
        self.b_eduweb = QPushButton("登录教育网页…")
        self.b_eduweb.setObjectName("pill")
        self.b_eduweb.setToolTip("给每个教育号扫码登录独立 Edge 网页（扫一次长期有效），极速直发/定时发/摆稿/查状态彻底不用开创作罐头")
        self.b_eduweb.clicked.connect(lambda: self.manage_edu_web(self))
        for b in (self.b_eduweb, self.b_open, self.b_move, self.b_find):  # 次要的放上面一行右边;「标成已发」「预览封面」在列表右键里
            self._top.addWidget(b)
        self.b_manual.hide()
        self.b_preview.hide()
        logrow = QHBoxLayout()
        self.lab_last = QLabel("")
        self.lab_last.setObjectName("muted")
        self.lab_last.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        logrow.addWidget(self.lab_last, 1)
        self.b_log = QPushButton("展开日志")
        self.b_log.setObjectName("link")
        self.b_log.clicked.connect(self._toggle_log)
        logrow.addWidget(self.b_log)
        v.addLayout(logrow)
        self.logbox = QPlainTextEdit()
        self.logbox.setObjectName("log")
        self.logbox.setReadOnly(True)
        self.logbox.setMaximumBlockCount(3000)
        self.logbox.setMaximumHeight(160)
        self.logbox.hide()                            # 平时只露最近一句,「展开日志」看全
        v.addWidget(self.logbox)
        from gui.api_tab import ApiTab
        self.api_tab = ApiTab(self.st, self.rec, self.say, self)

        # 记录页(用户 2026-10-18 看草图定的:彩色数字卡 + 表格放进白卡片 + 「每一条」合成一行)
        r = QWidget()
        rv2 = QVBoxLayout(r)
        from gui.widgets import RecDelegate
        from PySide6.QtWidgets import QFrame
        rv2.setContentsMargins(24, 18, 24, 14)
        rv2.setSpacing(12)
        title = QLabel("数据记录")
        title.setObjectName("pageTitle")
        rv2.addWidget(title)
        sub = QLabel("每条哪天、哪个号、什么时候发的")
        sub.setObjectName("heroSub")
        rv2.addWidget(sub)
        self.rec_cards = StatCards([("sent", "已发"), ("fail", "没发成"), ("unsure", "不确定发没发"), ("ready", READY)],
                                   icons={"sent": ("check", "ok"), "fail": ("error", "bad"), "unsure": ("help", "warn"),
                                          "ready": ("clock", "acc")})
        rv2.addWidget(self.rec_cards)

        def panel(title_text):
            f = QFrame()
            f.setObjectName("panel")
            pv = QVBoxLayout(f)
            pv.setContentsMargins(1, 1, 1, 1)
            pv.setSpacing(0)
            head = QHBoxLayout()
            head.setContentsMargins(16, 10, 12, 10)
            head.setSpacing(8)
            t = QLabel(title_text)
            t.setObjectName("secTitle")
            head.addWidget(t)
            pv.addLayout(head)
            return f, pv, head
        p1, pv1, rh = panel("每个员工发了多少")
        rh.addWidget(QLabel("日期:"))
        self.c_rec_date = QComboBox()
        self.c_rec_date.currentIndexChanged.connect(self.refresh_records)
        rh.addWidget(self.c_rec_date)
        from PySide6.QtWidgets import QCheckBox as _QCB2
        self.k_rec_bad = _QCB2("只看出问题的")
        self.k_rec_bad.setToolTip("下面「每一条」只列没发成、不确定发没发、摆好了还没确认的")
        self.k_rec_bad.toggled.connect(lambda _on: self.refresh_records())
        rh.addWidget(self.k_rec_bad)
        rh.addStretch(1)
        b = QPushButton("刷新")
        b.clicked.connect(self.refresh_records)
        rh.addWidget(b)
        b = QPushButton("导出 Excel…")
        b.clicked.connect(self.export_records)
        rh.addWidget(b)
        b = QPushButton("找视频重发…")
        b.setToolTip("输入标题里的几个字,找出发过的视频:挪回素材盘重发(视频和封面一起),或者在企鹅号上删掉(16 个号)")
        b.clicked.connect(self.open_find)
        rh.addWidget(b)
        self.t_sum = QTableWidget(0, 9)
        self.t_sum.setHorizontalHeaderLabels(["日期", "号", "员工", "已发", READY, "没发成", "结果不明", "第一条发布", "最后一条发布"])
        self.t_sum.verticalHeader().setVisible(False)
        self.t_sum.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.t_sum.setShowGrid(False)
        self.t_sum.verticalHeader().setDefaultSectionSize(34)
        self.t_sum.setMaximumHeight(240)
        pv1.addWidget(self.t_sum)
        rv2.addWidget(p1)
        p2, pv2, rh3 = panel("每一条")
        tip = QLabel("点一条没发成的,下面能重试 / 标成已发")
        tip.setObjectName("muted")
        rh3.addWidget(tip)
        rh3.addStretch(1)
        self.rec_empty = QLabel("")                   # 审查 20:空表没提示,不知道是没记录还是坏了
        self.rec_empty.setObjectName("hint")
        self.rec_empty.setWordWrap(True)
        self.rec_empty.hide()
        rv2.addWidget(self.rec_empty)
        self.t_rec = QTableWidget(0, 8)
        self.t_rec.setHorizontalHeaderLabels(["日期", "号", "员工", "标题", "状态", "摆好 / 开始发", "发布时间", "备注(没发成的原因)"])
        self.t_rec.verticalHeader().setVisible(False)
        self.t_rec.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.t_rec.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.t_rec.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.t_rec.setShowGrid(False)
        self.t_rec.verticalHeader().setDefaultSectionSize(54)
        self.t_rec.setItemDelegate(RecDelegate(self.t_rec))
        rh2 = self.t_rec.horizontalHeader()           # 标题那格占满(下面一行小字写号 · 员工 · 时间 · 备注)
        rh2.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        rh2.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        for c in (1, 2, 5, 6, 7):                     # 合成到标题那格里了,列还在(右键 / 导出照旧)
            self.t_rec.setColumnHidden(c, True)
        self.t_rec.setColumnWidth(0, 70)
        self.t_rec.setColumnWidth(4, 130)
        self.t_rec.itemSelectionChanged.connect(self._rec_sel)
        pv2.addWidget(self.t_rec, 1)
        rv2.addWidget(p2, 1)
        # 审查 23:点一条没发成 / 不确定发没发的,下面直接能「重试 / 标成已发」
        ra = QHBoxLayout()
        self.lab_rec_sel = QLabel("")
        self.lab_rec_sel.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        ra.addWidget(self.lab_rec_sel, 1)
        self.b_rec_retry = QPushButton("重试(去 16 个号页)")
        self.b_rec_retry.setToolTip("跳到「16 个号」页、选好这一天和这一条;你再点「再发一次没发成的」就发(不会自己发)")
        self.b_rec_retry.clicked.connect(self.rec_retry)
        self.b_rec_sent = QPushButton("标成已发")
        self.b_rec_sent.setToolTip("你去企鹅号后台看了,其实发出去了:记成已发,软件不会再发它")
        self.b_rec_sent.clicked.connect(lambda: self.rec_mark(True))
        self.b_rec_unsent = QPushButton("标成没发出去")
        self.b_rec_unsent.setToolTip("你去企鹅号后台看了,没发出去:记成没发成,之后能再发")
        self.b_rec_unsent.clicked.connect(lambda: self.rec_mark(False))
        self.b_rec_back = QPushButton("改回没发(拎回来重发)")
        self.b_rec_back.setToolTip("选中的「已发」其实没发上(去企鹅号后台看了 / 核对出来的):视频连封面挪进今天的文件夹,记录改成没发成,\n"
                                   "之后在「16 个号」页刷新、再发就行。选好几条一起改。")
        self.b_rec_back.clicked.connect(self.rec_unsend)
        self.b_rec_void = QPushButton("仅作废记录(不挪文件)")
        self.b_rec_void.setToolTip("你已经去企鹅号后台删了旧视频、准备用新视频重发:只把选中的「已发」记录标成作废，不从归档挪回旧视频。\n"
                                   "空出今天规定条数名额、解除发过同名、以后去企鹅号核对也不再报丢失。")
        self.b_rec_void.clicked.connect(self.rec_void_only)
        for b in (self.b_rec_retry, self.b_rec_sent, self.b_rec_unsent, self.b_rec_back, self.b_rec_void):
            ra.addWidget(b)
        rv2.addLayout(ra)
        self._rec_sel()
        # 外壳:左边导航(教育号 / 16 个号 / 数据记录 / 设置),右边一页一页换(用户选的「抖音创作者中心」那种)
        from gui.daily_tab import DailyTab
        self.daily = DailyTab(self.st, self.rec, self)
        from gui.today_tab import TodayTab
        self.today = TodayTab(self.st, self.rec, self)
        from gui.assistant_panel import AssistantHub, AssistantView
        self.ai_hub = AssistantHub(self.st, self.rec, owner=self)
        self.ai_hub.data_changed.connect(self._on_ai_data_changed)
        self.ai_hub.key_alert.connect(self._on_ai_key_alert)
        self.ai_page = AssistantView(self.ai_hub, compact=False, parent=self)
        self.ai_drawer = AssistantView(self.ai_hub, compact=True, on_close=lambda: self.toggle_ai_drawer(False), parent=self)
        from gui.remote_tab import RemoteManageTab
        self.remote_tab = RemoteManageTab(self.st, self.rec, self, on_mutated=self._on_ai_data_changed)
        self.pages = {"today": self.today, "edu": w, "api": self.api_tab, "daily": self.daily, "records": r, "ai": self.ai_page, "remote": self.remote_tab}
        root, self.nav, self.stack = shell(
            [("today", "今天", self.today), ("school", "教育", w), ("game", "游戏 / 动漫 / 娱乐", self.api_tab),
             ("chart", "每日汇总", self.daily), ("table", "数据记录", r), ("chat", "AI 助手", self.ai_page),
             ("remote", "后台管理", self.remote_tab)],
            self.edit_settings, f"第 {APP_VERSION} 版",
            drawer=self.ai_drawer, on_toggle_drawer=self.toggle_ai_drawer,
        )
        self.setCentralWidget(root)
        self.stack.currentChanged.connect(self._page_changed)
        from gui.widgets import set_badge
        self.api_tab.on_badge = lambda n: set_badge(self.nav, 2, str(n) if n else "")
        self.api_tab._update_sum()
        self._black_cards(blackcover.load(self._black_day()))
        # 算力子端闲时自动预热（每 3 分钟巡检一次，仅在主机空闲且有子端在线时触发，绝不发稿）
        from qe import preheat
        def _host_busy() -> bool:
            try:
                if hasattr(self, "api_tab") and self.api_tab.busy():
                    return True
                if hasattr(self, "ai_hub") and self.ai_hub.is_busy():
                    return True
                if self.worker is not None and self.worker.isRunning():
                    return True
            except Exception:
                return True
            return False
        self.preheat_ctrl = preheat.PreheatController(self.st, self.rec, is_busy=_host_busy)
        self._preheat_timer = QTimer(self)
        self._preheat_timer.setInterval(180_000)
        self._preheat_timer.timeout.connect(lambda: self.preheat_ctrl.trigger_async(force=False))
        self._preheat_timer.start()

    def _on_ai_key_alert(self, _msg: str):
        """只有「账号密钥失效」这种硬故障才亮左侧「AI 助手」导航红点提醒用户。"""
        from gui.widgets import set_badge
        set_badge(self.nav, 5, "!")

    def toggle_ai_drawer(self, show: bool | None = None):
        """展开 / 收起右侧 AI 助手抽屉；如果当前正停在全屏 AI 助手页，则自动收起抽屉避免重复。"""
        if show is None:
            show = self.ai_drawer.isHidden()
        if show and self.stack.currentWidget() is self.ai_page:
            show = False
        self.ai_drawer.setVisible(bool(show))
        if show:
            from gui.widgets import set_badge
            set_badge(self.nav, 5, "")
        btn = getattr(self.nav, "drawer_btn", None)
        if btn is not None:
            btn.blockSignals(True)
            btn.setChecked(bool(show))
            btn.blockSignals(False)

    def _on_ai_data_changed(self):
        """AI 助手拎回视频修改了目录 / 记录后，刷新各页数据。"""
        if hasattr(self, "today"):
            self.today.refresh(animate_=False)
        if hasattr(self, "daily"):
            self.daily.refresh()
        if hasattr(self, "api_tab"):
            self.api_tab.refresh()
        self.refresh_records()

    def goto(self, key: str):
        """跳到某一页(「今天」页的「下一步」点了用):today / edu / api / daily / records / ai。"""
        p = self.pages.get(key)
        if p is not None:
            self.stack.setCurrentWidget(p)

    def _page_changed(self, _i: int):
        from gui.widgets import fade_in
        p = self.stack.currentWidget()
        if p is self.ai_page:
            from gui.widgets import set_badge
            set_badge(self.nav, 5, "")
            if hasattr(self, "ai_drawer") and not self.ai_drawer.isHidden():
                self.toggle_ai_drawer(False)
            if hasattr(self, "ai_hub") and not self.ai_hub.is_busy():
                self.ai_hub.refresh_board()
        if p is self.daily:
            self.daily.refresh()
        elif p is self.remote_tab:
            self.remote_tab.reload_accounts()
        elif p is self.pages.get("records"):
            self.refresh_records()
        if p is not self.today:
            fade_in(p, 260)                           # 换页淡入一下(用户要活泼一点)

    # ---------------- 多台电脑局域网互通 ----------------
    def _update_lan_ui(self):
        ver = getattr(self.nav, "ver_label", None)
        role = str(self.st.get("lan_role") or lansync.ROLE_OFF).lower()
        h = lansync.active_host()
        c = lansync.active_client()
        if role == lansync.ROLE_HOST:
            if h is not None:
                txt = f"第 {APP_VERSION} 版\n局域网主机 :{h.bound_port}"
                tip = f"别的电脑从机可填电脑名或本机 IP:端口 {h.bound_port}"
            else:
                txt = f"第 {APP_VERSION} 版\n⚠ 主机未开启"
                tip = self._lan_bind_err or "局域网主机端口没开成功"
            if self._lan_timer.isActive():
                self._lan_timer.stop()
        elif role == lansync.ROLE_CLIENT:
            addr = str(self.st.get("lan_host") or "")
            if c is not None and c.online:
                txt = f"第 {APP_VERSION} 版\n已连主机"
                tip = f"已连局域网主机:{addr}"
            else:
                txt = f"第 {APP_VERSION} 版\n⚠ 主机离线"
                tip = (c.last_err if c and c.last_err else f"连不上主机:{addr}")
            if not self._lan_timer.isActive():
                self._lan_timer.start()
        else:
            txt = f"第 {APP_VERSION} 版"
            tip = ""
            if self._lan_timer.isActive():
                self._lan_timer.stop()
        if ver is not None:
            ver.setText(txt)
            ver.setToolTip(tip)

    def _lan_poll_tick(self):
        c = lansync.active_client()
        if c is None or self._lan_poll_busy:
            if self._lan_timer.isActive():
                self._lan_timer.stop()
            return
        self._lan_poll_busy = True
        import threading
        def _bg():
            try:
                was = c.online
                kinds = c.sync_poll(strict=False)
                if c.online != was and not kinds:
                    self._lan_sig.changed.emit([])
            finally:
                self._lan_poll_busy = False
        threading.Thread(target=_bg, daemon=True).start()

    def _enqueue_lan_change(self, kinds):
        # 把 str 规范成 list（修复 HostServer._notify 传裸字符串 "workers" 被 list("workers") 拆成 ['w','o',...] 的严重卡死根因）
        items = [kinds] if isinstance(kinds, str) else list(kinds or [])
        if not items:
            return
        if all(k == "workers" for k in items):
            if hasattr(self, "api_tab") and hasattr(self.api_tab, "_refresh_worker_badge"):
                self.api_tab._refresh_worker_badge()
            return
        self._lan_pending.update(items)
        if not self._lan_coalesce.isActive():
            self._lan_coalesce.start()

    def _flush_lan_change(self):
        if not self._lan_pending:
            return
        kinds = list(self._lan_pending)
        self._lan_pending.clear()
        self._on_lan_change(kinds)

    def _on_lan_change(self, kinds):
        kinds = [kinds] if isinstance(kinds, str) else list(kinds or [])
        if not kinds:
            return
        # 算力子端心跳 / 接单 / 交单高频变化：只做 0.1ms 按钮文字刷新，绝不触发全页/全库刷新（防主界面卡死）
        if "workers" in kinds:
            if hasattr(self, "api_tab") and hasattr(self.api_tab, "_refresh_worker_badge"):
                self.api_tab._refresh_worker_badge()
            kinds = [k for k in kinds if k != "workers"]
            if not kinds:
                return
        self._update_lan_ui()
        self._register_leader_board_hooks()
        cur = self.stack.currentWidget()
        if cur is self.today:
            self.today.refresh(animate_=False)
        elif cur is self.daily:
            self.daily.refresh()
        elif cur is self.pages.get("records"):
            self.refresh_records()
        if "settings" in kinds:
            from qe import longcheck
            longcheck.configure(self.st)
        if "rec" in kinds or "settings" in kinds or "adjust" in kinds or any(k in kinds for k in ("sharp", "audio", "crop", "outro", "wm", "longcheck", "titledate", "titleclean")):
            if not (self.worker and self.worker.isRunning()):
                if any(k in kinds for k in ("sharp", "audio", "crop", "outro", "wm")):
                    from qe import wmstore
                    for v in self.videos:
                        v.wm = wmstore.get(v.path)
                        v.crop = wmstore.CROP.get(v.path)
                        v.outro = wmstore.OUTRO.get(v.path)
                        v.sharp = sharp.STORE.get(v.path)
                        v.audio = audiocheck.STORE.get(v.path)
                for i in range(len(self.videos)):
                    self._fill_row(i)
                self._update_sum()
                self._update_tree_counts()
                self._refresh_buttons()
        if hasattr(self, "api_tab") and hasattr(self.api_tab, "_on_lan_changed"):
            self.api_tab._on_lan_changed(kinds)

    def _lan_after_start(self):
        self._update_lan_ui()
        self._register_leader_board_hooks()
        if self._lan_bind_err:
            QMessageBox.warning(self, "局域网主机没开起来", f"这台电脑开了「局域网主机」,但端口被别的程序占了:\n{self._lan_bind_err}\n\n去「设置」里换个端口号。")
            return
        c = lansync.active_client()
        if c is None:
            return
        if not c.online:
            QMessageBox.warning(self, "连不上主机",
                                f"现在开的是「局域网从机」模式,{c.last_err or '连不上主机'}。\n\n"
                                "请确认主机电脑上的企鹅号发布助手已经打开,且局域网能通。\n"
                                "(连上之前软件不会擅自改本地记录或发视频;也能点左边「设置」核对主机地址)")
            return
        if not self.st.get("lan_merged_at"):
            try:
                unm = lansync.unmerged_local_rows(c)
                if unm:
                    if self._ask("并入本机旧记录", f"检测到这台电脑原来本地有 {len(unm)} 条发布记录,主机那边还没有。\n\n"
                                 "现在并入主机吗?(按路径和日期去重,不会重复发)", "现在并入主机", "先不"):
                        m, _sk = lansync.merge_local_to_host(c)
                        self.say(f"已把本机 {m} 条记录并入主机")
                        self.today.refresh(animate_=False)
                self.st["lan_merged_at"] = bj_str()
                self.st.save()
            except Exception:
                pass

    def _housekeep_startup(self):
        import threading
        from qe import housekeep
        def _bg():
            try:
                housekeep.auto_prune()
            except Exception:
                pass
        threading.Thread(target=_bg, daemon=True, name="qe-housekeep").start()

    def _shared_sync_startup(self):
        from qe import sharedsync
        try:
            sharedsync.backfill_recent_to_ledger(self.st, self.rec, days=3)
            res = sharedsync.sync_from_shared(self.st, self.rec)
            if res.get("merged") or res.get("unsent"):
                self._refresh_after_shared_sync()
        except Exception:
            pass

    def _shared_sync_tick(self):
        from qe import sharedsync
        try:
            res = sharedsync.sync_from_shared(self.st, self.rec)
            if res.get("merged") or res.get("unsent"):
                self._refresh_after_shared_sync()
        except Exception:
            pass

    def _refresh_after_shared_sync(self):
        try:
            cur = self.stack.currentWidget()
            if cur is self.today:
                self.today.refresh(animate_=False)
            elif cur is self.daily:
                self.daily.refresh()
            elif cur is self.pages.get("records"):
                self.refresh_records()
            if hasattr(self, "ai_hub"):
                self.ai_hub.refresh_board()
        except Exception:
            pass

    def _swap_rec(self, new_rec):
        old_rec = getattr(self, "rec", None)
        self.rec = new_rec
        from qe import sharedsync
        sharedsync.bind_records(self.st, new_rec)
        self.today.rec = new_rec
        self.daily.rec = new_rec
        self.api_tab.rec = new_rec
        if old_rec is not None and old_rec is not new_rec and hasattr(old_rec, "close"):
            try:
                old_rec.close()
            except Exception:
                pass

    def _apply_lan_settings(self):
        self._lan_bind_err = ""
        try:
            new_rec = lansync.setup(self.st, adj=self.adj, on_change=lambda kinds: self._lan_sig.changed.emit(kinds))
            self._swap_rec(new_rec)
        except OSError as e:
            self._lan_bind_err = str(e)
            QMessageBox.warning(self, "局域网设置", f"切换失败:{e}")
            self._swap_rec(Records())
        self._update_lan_ui()
        self._register_leader_board_hooks()
        c = lansync.active_client()
        if c is not None and not c.online:
            QMessageBox.warning(self, "连不上主机", f"连不上主机({self.st.get('lan_host')}),请确认主机软件已打开、防火墙已放行端口。")
        self.today.refresh(animate_=False)
        self._refresh_buttons()
        self.api_tab.load()

    def _register_leader_board_hooks(self):
        """把本机实时运行状态与发布回调挂到组长局域网看板（qe/leader_board.py）。"""
        from qe import leader_board as _lb

        def _get_running() -> dict:
            out = {}
            try:
                hub = getattr(self, "ai_hub", None)
                if hub is not None and hasattr(hub, "account_cards_info"):
                    for item in (hub.account_cards_info() or []):
                        if not isinstance(item, dict) or item.get("status") != "running":
                            continue
                        nk = str(item.get("account") or item.get("nick") or "").strip()
                        if nk:
                            out[nk] = {
                                "stage": str(item.get("stage") or "发布中"),
                                "detail": str(item.get("detail") or "主机正在处理，已锁定"),
                            }
            except Exception:
                pass
            try:
                atab = getattr(self, "api_tab", None)
                if atab is not None and hasattr(atab, "busy_accounts"):
                    for nk, title in (atab.busy_accounts() or {}).items():
                        if nk:
                            out[nk] = {"stage": str(title or "处理中"), "detail": "主机正在处理，已锁定"}
                elif atab is not None and hasattr(atab, "running_jobs"):
                    for j in atab.running_jobs():
                        if getattr(j, "quiet", False):
                            continue
                        for nk in (getattr(j, "accounts", None) or ()):
                            out[nk] = {"stage": str(getattr(j, "title", "") or "发布中"), "detail": "主机正在处理，已锁定"}
            except Exception:
                pass
            return out

        def _on_mutated():
            try:
                self._lan_sig.changed.emit([])
            except Exception:
                pass

        def _on_release_event(kind: str, nick: str, payload: dict):
            try:
                hub = getattr(self, "ai_hub", None)
                if hub is None:
                    return
                if kind == "start":
                    hub.notify_external_start(nick, int(payload.get("count") or 0))
                elif kind == "done":
                    hub.notify_external_done(nick, payload.get("report"), str(payload.get("error") or ""))
                elif kind == "edu_ready":
                    hub.notify_edu_ready(nick, int(payload.get("count") or 0))
            except Exception:
                pass

        _lb.register_runtime(
            get_running=_get_running,
            trigger_publish=None,
            on_mutated=_on_mutated,
            on_release_event=_on_release_event,
        )
        # 2026-12-31: 守护创作罐头 1.8.5，每 15 秒极轻量巡检一次（0.1ms Win32 检查），
        # 一旦罐头弹出隐藏的「1.8.7 软件更新」模态子窗导致主窗冻住点不动，立刻无感关掉弹窗并解冻主窗
        if not os.environ.get("QE_NO_WINFIX"):
            def _czgt_unfreeze_tick():
                try:
                    from qe import winfix
                    winfix.dismiss_update_modal()
                except Exception:
                    pass
            self._czgt_guard_timer = QTimer(self)
            self._czgt_guard_timer.setInterval(5_000)
            self._czgt_guard_timer.timeout.connect(_czgt_unfreeze_tick)
            self._czgt_guard_timer.start()

    # ---------------- 黑封面 ----------------
    BLACK_SCAN = True                                 # 测试里关掉(不去读真号)
    BLACK_WAIT_MS = 10 * 60 * 1000                    # 发完等 10 分钟再查:平台要处理封面

    @staticmethod
    def _black_day() -> str:
        return bj_now().strftime("%Y-%m-%d")

    def schedule_black_scan(self):
        """发完了:等一会儿去读平台上的封面(用户 2026-11-06)。又发了一批就重新等。"""
        if not self.BLACK_SCAN:
            return
        if self._black_timer is None:
            self._black_timer = QTimer(self)
            self._black_timer.setSingleShot(True)
            self._black_timer.timeout.connect(self._black_fire)
        self._black_timer.start(self.BLACK_WAIT_MS)

    def _black_fire(self):
        if self.api_tab.busy():                       # 还在发:发完会再等一轮
            return
        if self.black_worker and self.black_worker.isRunning():
            return
        from gui.black_dialog import BlackWorker
        day = self._black_day()
        w = BlackWorker(day, self, st=self.st)
        w.finished.connect(lambda w=w, d=day: self._black_got(d, w.items, w.errs))
        self.black_worker = w
        w.start()

    def _black_got(self, day: str, items: list, errs: list | None = None):
        if day != self._black_day():
            return
        blackcover.save(day, items)
        self._black_cards(items)
        if items:
            n_cov = sum(1 for x in items if x.get("cover_file"))
            extra = f",已截好 {n_cov} 张清晰封面" if n_cov else ""
            self.say(f"查了平台封面:今天有 {blackcover.summary_text(items)}{extra},双击去创作罐头改")
        if errs:
            self.say(f"⚠ 查黑封面:{len(errs)} 个号没查成({errs[0]})")

    def _black_cards(self, items: list):
        """亮红 / 收起(今天页、游戏 / 动漫页各一张)。"""
        txt = f"今天有 {blackcover.summary_text(items)},去后台改" if items else ""
        for c in (self.today.card_black, self.api_tab.card_black):
            c.set(txt, "bad")
            c.setVisible(bool(items))

    def show_black(self, day: str = ""):
        from gui.black_dialog import BlackDialog
        day = day or self._black_day()
        BlackDialog(day, self, items=blackcover.load(day) or None, on_scan=self._black_got, st=self.st).exec()

    def play_splash(self):
        """开场:「Hi,欢迎使用本工作台」→ 淡出,露出「今天」页(用户 2026-10-18)。设置里能关。"""
        from gui.widgets import Splash
        from qe.config import bj_now
        n = bj_now()
        s = Splash(self.centralWidget(), f"{n.month} 月 {n.day} 日 星期{'一二三四五六日'[n.weekday()]}")
        self.centralWidget().installEventFilter(s)
        s.done.connect(lambda: self.today.refresh(animate_=True))
        s.play()

    def say(self, m: str):
        self.logbox.appendPlainText(f"[{bj_str()[11:]}] {m}")
        if hasattr(self, "lab_last"):
            last = m.strip().splitlines()[0] if m.strip() else ""
            self.lab_last.setText(f"最近 {bj_str()[11:16]}:{last}")
            self.lab_last.setToolTip(m)

    def _toggle_log(self):
        big = self.logbox.isHidden()
        self.logbox.setVisible(big)
        self.b_log.setText("收起日志" if big else "展开日志")
        if big:
            self.logbox.verticalScrollBar().setValue(self.logbox.verticalScrollBar().maximum())

    # ---------------- 日期 / 员工 / 视频 ----------------
    def _load_dates(self):
        from concurrent.futures import ThreadPoolExecutor
        root = self.st["material_root"]
        self.lab_root.setText(f"素材在 {root}")
        self.lab_root.setToolTip(root)
        from gui.widgets import fill_dates, newest_first
        from qe.folders import day_of
        raw_dates = list(F.all_dates(self.st))
        have_days = {day_of(d) for d in raw_dates}
        now = bj_now()
        # 始终把今天 / 明天 / 后天放进下拉顶部（方便节假日提前准备视频与定时）
        extra_future: set[str] = set()
        for off in (0, 1, 2):
            dt = now + timedelta(days=off)
            md_f = f"{dt.month}.{dt.day}"
            if md_f not in have_days:
                raw_dates.append(md_f)
                have_days.add(md_f)
                extra_future.add(md_f)
        dates = newest_first(raw_dates)                 # 审查 15:和 16 个号页一样,最新的在上面(支持跨年 1.2/1.1 在 12.31 上方)
        check_list = [d for d in dates if d not in extra_future]
        empty = set(extra_future)
        if len(check_list) > 2:
            with ThreadPoolExecutor(max_workers=min(8, len(check_list))) as ex:
                for d, ok in zip(check_list, ex.map(lambda x: self._date_has_files(root, x), check_list)):
                    if not ok:
                        empty.add(d)
        else:
            for d in check_list:
                if not self._date_has_files(root, d):
                    empty.add(d)
        cur = self.c_date.currentData()
        if not cur:                                     # 刚打开:今天的文件夹有东西就选今天(试用 2026-10-21:每次都停在「选一天」)
            today = f"{now.month}.{now.day}"
            cur = next((d for d in dates if day_of(d) == today and d not in empty), "") or self.st.get("last_date", "")
        fill_dates(self.c_date, dates, cur, "(选一天)", empty=empty)
        if not dates:
            self.say(f"素材文件夹里没有日期文件夹:{root}(网络盘连上了吗?)")
        self._load_tree()

    def _date_has_files(self, root: str, date: str) -> bool:
        """这天有没有东西(下拉里没视频的灰掉):有认得出的号文件夹、而且里面不是空的。只看一两层,不把网络盘翻到底。"""
        try:
            for dirs in F.account_dirs(root, date, self.st).values():
                for d in dirs:
                    with os.scandir(d) as it:
                        if any(True for _e in it):
                            return True
        except OSError:
            return True                                # 打不开的不灰(说不准),点进去会说打不开
        return False

    def _load_tree(self):
        date = self.c_date.currentData() or ""
        if self.st.get("last_date") != date:          # 真换了日期才存(审查:原来一打开就存一次,会冲掉别处改的设置)
            self.st["last_date"] = date
            self.st.save()
        # 同一天点「刷新」:原来勾着的员工还勾着(勾员工用的是下面翻好的缓存,员工加了视频 / 补了封面要点刷新才看得到,
        # 刷新一下勾选全没了很烦);换了日期就都不勾
        keep = set(self.checked_dirs()) if date and date == getattr(self, "_tree_date", None) else set()
        self._tree_date = date
        self.tree.blockSignals(True)
        self.tree.clear()
        self._scan = {}                                # 号文件夹 → 翻出来的视频(勾员工时不再翻网络盘)
        if date:
            root = self.st["material_root"]
            for acc, dirs in F.account_dirs(root, date, self.st).items():
                top = QTreeWidgetItem([acc, ""])
                top.setFlags(top.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                top.setToolTip(0, f"点这一行 = 「{acc}」的员工全勾上(再点一下全不勾)")
                n_all = 0
                rep: list = []
                for d in dirs:                                 # 先把这个号的文件夹都翻完(同号同名要跨文件夹比)
                    # 每个人放法都不一样(用户:「跟他们沟通不了的」):号文件夹整个翻一遍,按人分,封面按名字配
                    self._scan[d] = F.scan_account(d, acc, date, rep)
                self._mark_skips([v for d in dirs for v in self._scan[d]])
                bad = self._say_report(acc, rep)
                for d in dirs:
                    vs_all = self._scan[d]
                    for emp, _n in F.groups(vs_all):
                        vids = [x for x in vs_all if x.employee == emp]
                        it = QTreeWidgetItem([emp, ""])
                        self._emp_set(it, vids)
                        it.setToolTip(0, f"{emp}({os.path.basename(d)})" +
                                      ("\n视频直接放在号文件夹里,没按人分" if emp == F.NO_EMP else ""))
                        it.setData(0, Qt.ItemDataRole.UserRole, F.emp_dir(d, emp))
                        it.setData(0, Qt.ItemDataRole.UserRole + 1, acc)
                        it.setData(0, Qt.ItemDataRole.UserRole + 2, d)
                        it.setData(0, Qt.ItemDataRole.UserRole + 3, emp)
                        it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                        it.setCheckState(0, Qt.CheckState.Checked if (acc, d, emp) in keep else Qt.CheckState.Unchecked)
                        top.addChild(it)
                        n_all += len(vids)
                for kind, p, n in rep:                 # 审查 11:名字带「已发」的文件夹不再悄悄消失,留一行灰的说为什么不发
                    if kind == "跳过" and n:
                        top.addChild(self._grey_row(os.path.basename(p), f"{n} 条,不发", p, self._skip_why(p)))
                top.setText(1, (f"{n_all} 条" if dirs else "这天没有它的文件夹") + (f",⚠ {bad} 个文件夹打不开" if bad else ""))
                self.tree.addTopLevelItem(top)
                top.setExpanded(True)
            unk = F.unknown_dirs(root, date, self.st)
            if unk:
                self.say(f"⚠ {date} 里这些文件夹没读(认不出是哪个号 / 两个号都像 / 名字带已发):{'、'.join(unk)}"
                         "(是哪个号的,就在「设置」里给号加上这个缩写)")
                top = QTreeWidgetItem(["没读的文件夹", f"{len(unk)} 个"])
                top.setFlags(top.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                top.setToolTip(0, "这天里认不出是哪个号的文件夹,里面的视频没读")
                for u in unk:
                    top.addChild(self._grey_row(u, "没读", os.path.join(root, date, u),
                                                "认不出是哪个号的(名字带「已发 / 不要」,或者两个号都像,或者缩写没在设置里)。\n"
                                                "是哪个号的,就在左下角「设置」→「号和缩写」里给号加上这个名字,再点「刷新」。"))
                for c in range(2):
                    top.setForeground(c, QBrush(QColor(_tok()["mu"])))
                self.tree.addTopLevelItem(top)
                top.setExpanded(True)
        self.tree.blockSignals(False)
        self._load_videos()

    @staticmethod
    def _grey_row(name: str, count: str, path: str, why: str) -> QTreeWidgetItem:
        """左边不能勾的灰行:跳过的 / 没读的文件夹(右键能打开它看看)。"""
        it = QTreeWidgetItem([f"{name}(不发)" if count != "没读" else name, count])
        it.setFlags((it.flags() & ~Qt.ItemFlag.ItemIsUserCheckable) | Qt.ItemFlag.ItemIsEnabled)
        it.setData(0, Qt.ItemDataRole.UserRole, path)                 # 只有路径(右键「打开这个文件夹」用);没有号 / 员工,勾不了
        for c in range(2):
            it.setForeground(c, QBrush(QColor(_tok()["dim"])))
            it.setToolTip(c, f"{path}\n\n{why}")
        return it

    @staticmethod
    def _skip_why(p: str) -> str:
        name = os.path.basename(p).strip()
        if name in F.ORIG_DIRS:
            return f"「{name}」里是处理前的原片(转竖屏 / 糊水印 / 剪广告 / 剪结尾以前的),处理好的那份已经在外面了,不再发。"
        return ("文件夹名带「已发 / 不能用 / 不要 / 重复 / 作废 / 脏话」,软件当成不发的。\n"
                "里面的其实要发:让员工把名字里这些字去掉,再点「刷新」。")

    def _emp_text(self, vids) -> str:
        """员工那行第二列:几条、发了几条、发过同名几条、几条没无字封面、几条不发(同名 / 坏的)。
        「发过同名」单写(用户 2026-11-07:发了的 50 条被挪到别的日期文件夹,算进「不发」,看着像只发了一半)。"""
        sent = sum(1 for x in vids if self.rec.status_of(x.path) == "已发")
        nocov = sum(1 for x in vids if not x.png)
        left = [x for x in vids if x.skip and not self.rec.status_of(x.path)]
        same = sum(1 for x in left if x.skip == "发过同名")
        skip = len(left) - same
        return f"{len(vids)} 条" + (f",发了 {sent}" if sent else "") + (f",发过同名 {same}" if same else "") + \
            (f",{nocov} 条没无字封面" if nocov else "") + (f",{skip} 条不发(同名 / 坏的)" if skip else "")

    def _emp_short(self, vids) -> str:
        """员工那行的小标签(用户 2026-11-10:原来一长串「32 条,发了 32,1 条没无字封面」被截成「…」看不见):
        「发了 21/24」+ 有事的短写(2 没封面 · 1 不发 · 2 发过同名);整句放鼠标悬停(_emp_text)。"""
        sent = sum(1 for x in vids if self.rec.status_of(x.path) == "已发")
        nocov = sum(1 for x in vids if not x.png)
        left = [x for x in vids if x.skip and not self.rec.status_of(x.path)]
        same = sum(1 for x in left if x.skip == "发过同名")
        skip = len(left) - same
        extra = [t for t in (f"{nocov} 没封面" if nocov else "", f"{skip} 不发" if skip else "", f"{same} 发过同名" if same else "") if t]
        return (f"发了 {sent}/{len(vids)}" if sent else f"{len(vids)} 条") + "".join(" · " + t for t in extra)

    def _emp_set(self, it, vids):
        it.setText(1, self._emp_short(vids))
        it.setToolTip(1, self._emp_text(vids))

    def _mark_skips(self, vs):
        """不摆的写上原因(Video.skip):① 同一个号里同名的只留一条(已经发了 / 摆了的那条优先);
        ② 这个号以前发过同名的 —— 发布记录是按路径认的,员工把发过的挪了地方(10.15 真有人把发过的 31 条挪进
        「31条（已发）」),路径一变就认不出来了,所以再按 号 + 标题 对一遍。
        ③ 同一天的(文件夹被改了名:10.17 有人把「10.14」改成「10.14（101）」)就是发过的那条 → 记下新位置,
        直接算「已发」(不然显示没发,人会再标一遍手动发过,每日汇总就多算了)。"""
        F.mark_dups(vs, prefer=lambda v: bool(self.rec.status_of(v.path)))
        from qe import titleclean
        for v in vs:                                  # 标题的乱码尾巴 / @ 那段:摆的时候在罐头里删掉再发(用户 2026-10-18);删完没字了的不发
            if titleclean.dirty(v.title) and not titleclean.clean(v.title) and not titleclean.ad_words(v.title)                     and not v.skip and not self.rec.status_of(v.path):
                v.skip = "标题去掉乱码 / @ 那段以后就没字了,让员工改个正常的名字"
        sent = {}
        for r in self.rec.rows():
            if r["status"] == "已发":
                sent.setdefault((r["account"], F.norm_name(r["title"]) or r["title"]), r)
        for v in vs:
            if v.skip or self.rec.status_of(v.path):
                continue
            r = sent.get(F.dup_key(v))
            if not r:
                continue
            day = F.day_of(v.date)
            if day and F.day_of(r["date"]) == day and self.rec.relink(r["id"], v.path):
                continue
            v.skip = "发过同名"                              # 用户 2026-11-03:备注写短
        # 第二层：按文件内容指纹查重（抓出字节一模一样的重复副本，保留真正的 (2)/(3) 分集，且不让 AI 改名）
        from qe.records import find_content_dups
        accs_v = {v.account for v in vs if v.account}
        sent_fps = self.rec.sent_fps_by_account(accs_v) if hasattr(self.rec, "sent_fps_by_account") else {}
        ordered_vs = sorted(
            [v for v in vs if not v.skip],
            key=lambda v: (not bool(self.rec.status_of(v.path)), v.employee == F.NO_EMP, v.employee, v.path),
        )
        cdups = find_content_dups([(id(v), v.account, v.path, v.title) for v in ordered_vs], sent_fps)
        for v in ordered_vs:
            if v.skip or self.rec.status_of(v.path):
                continue
            hit = cdups.get(id(v))
            if hit:
                v.skip = "发过相同视频" if hit[0] == "history" else "同批重复视频"

    def _say_report(self, acc: str, rep: list) -> int:
        """翻文件夹时跳过的 / 打不开的说给人听(不悄悄漏掉)。返回打不开的个数。"""
        bad = 0
        for kind, p, n in rep:
            if kind == "跳过":
                if n:
                    self.say(f"「{acc}」跳过了「{os.path.basename(p)}」里的 {n} 条视频(文件夹名带 已发 / 不要 / 重复…,当成不发的)")
            else:
                bad += 1
                self.say(f"⚠「{acc}」有个文件夹打不开,里面的视频没读到:{p}(路径太长 / 没权限 / 网断了?)")
        return bad

    def _update_tree_counts(self):
        """「这批发好了」「标成已发」以后,左边员工那行的「发了 N」跟着变(不重新翻文件夹,用缓存)。"""
        scan = getattr(self, "_scan", {})
        self.tree.blockSignals(True)
        try:
            for i in range(self.tree.topLevelItemCount()):
                top = self.tree.topLevelItem(i)
                for k in range(top.childCount()):
                    it = top.child(k)
                    d, emp = it.data(0, Qt.ItemDataRole.UserRole + 2), it.data(0, Qt.ItemDataRole.UserRole + 3)
                    if d in scan:
                        self._emp_set(it, [x for x in scan[d] if x.employee == emp])
        finally:
            self.tree.blockSignals(False)

    def batch_account(self) -> str:
        """摆好的这批是哪个号的(软件重开以后 batch_videos 是空的,从记录里拿)。"""
        return self.batch_videos[0].account if self.batch_videos else getattr(self, "_batch_acc", "")

    def show_problems(self):
        """首页「今天出问题」:去数据记录,只看没发成 / 不确定 / 摆好没确认的。"""
        self.goto("records")
        self.k_rec_bad.setChecked(True)
        self.c_rec_date.setCurrentIndex(0)            # 全部日期(不确定 / 摆好没确认的可能是前几天的)
        self.refresh_records()

    def _tree_changed(self, *_a):
        self._load_videos()

    def _top_clicked(self, it, _col=0):
        """点号那一行:这个号能勾的员工全勾上;都勾着就全不勾(老手 / 新员工试用:原来要一个个勾)。只认一次封面,不是勾一个认一次。"""
        if it is None or it.parent() is not None:
            return
        kids = [it.child(k) for k in range(it.childCount()) if it.child(k).data(0, Qt.ItemDataRole.UserRole + 2)]
        if not kids:
            return
        on = not all(k.checkState(0) == Qt.CheckState.Checked for k in kids)
        self.tree.blockSignals(True)
        for k in kids:
            k.setCheckState(0, Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.tree.blockSignals(False)
        self.tree.viewport().update()
        self._load_videos()

    def checked_dirs(self) -> list[tuple[str, str, str]]:
        """勾上的员工:[(号, 号文件夹, 员工)]。"""
        out = []
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for k in range(top.childCount()):
                it = top.child(k)
                if it.checkState(0) == Qt.CheckState.Checked and it.data(0, Qt.ItemDataRole.UserRole + 2):   # 灰行(不发的文件夹)不算
                    out.append((it.data(0, Qt.ItemDataRole.UserRole + 1), it.data(0, Qt.ItemDataRole.UserRole + 2),
                                it.data(0, Qt.ItemDataRole.UserRole + 3)))
        return out

    def _load_videos(self):
        date = self.c_date.currentData() or ""
        for wk in (getattr(self, "wm_worker", None), getattr(self, "blur_worker", None),
                   getattr(self, "dim_worker", None), getattr(self, "outro_worker", None)):
            if wk and wk.isRunning():                   # 列表要换了:查水印 / 糊水印 / 读尺寸 / 剪结尾停下(行号会对不上)
                wk.stop = True
                wk.wait(60000)
        self.videos = []
        scan = getattr(self, "_scan", {})
        for acc, d, emp in self.checked_dirs():
            if d not in scan:
                scan[d] = F.scan_account(d, acc, date)
                self._mark_skips(scan[d])
            self.videos += [copy.deepcopy(v) for v in scan[d] if v.employee == emp]      # 拷一份:和以前每次新读一样
        from qe import wmstore
        for v in self.videos:                          # 查过水印的(记在硬盘上)
            v.wm = wmstore.get(v.path)
            v.crop = wmstore.CROP.get(v.path)
            v.outro = wmstore.OUTRO.get(v.path)
            v.sharp = sharp.STORE.get(v.path)          # 查过清晰度的直接挂上,刷新不再排队重查(用户 2026-11-09)
            v.audio = audiocheck.STORE.get(v.path)
        self.table.setRowCount(len(self.videos))
        for i, v in enumerate(self.videos):
            self._fill_row(i)
        self._update_sum()
        if self.cover_worker and self.cover_worker.isRunning():
            self.cover_worker.stop = True
            self.cover_worker.wait(3000)
        if self.ai_worker and self.ai_worker.isRunning():
            self.ai_worker.stop = True
            self.ai_worker.wait(15000)
        if self.sharp_worker and self.sharp_worker.isRunning():
            self.sharp_worker.stop = True
        todo = [v for v in self.videos if not self.rec.status_of(v.path)]
        if todo:
            self.cover_worker = CoverWorker(self.videos, self.adj, self)
            self.cover_worker.one.connect(self._fill_row)
            self.cover_worker.finished.connect(self._update_scope)     # 认完了:「这次摆几条」重算
            self.cover_worker.finished.connect(self._sharp_start)      # 查清晰度 / 字幕 / 结尾 / 声音
            self.cover_worker.start()
        rows = [i for i, v in enumerate(self.videos) if not self.rec.status_of(v.path)]
        if rows:                                       # 看哪些是横屏 / 偏方(读过的直接用)
            self.dim_worker = DimWorker(self.videos, rows, self)
            self.dim_worker.one.connect(self._fill_row)
            self.dim_worker.finished.connect(self._vert_count)
            self.dim_worker.start()
        self._vert_count()
        self._refresh_buttons()

    SHARP_CHECK = True                               # 测试里关掉

    def _sharp_start(self):
        """后台查还没查过的清晰度,只提醒不拦。换了员工勾选就停,下一轮接着查。"""
        if not self.SHARP_CHECK or (self.cover_worker and self.cover_worker.stop):
            return
        if self.sharp_worker and self.sharp_worker.isRunning():
            return
        want = bool(self.st.get("sharp_check", True))
        want_audio = bool(self.st.get("audio_check", True))
        from qe import aiconf
        ai = aiconf.vision(self.st)                   # 自己的模型认得图才用它
        key = ai if self.st.get("crop_check", True) and ai.key else ""
        outro_key = ai if self.st.get("outro_check", True) and ai.key else ""
        rows = [i for i, v in enumerate(self.videos) if not self.rec.status_of(v.path) and
                (v.path in self._recheck_paths or (want and getattr(v, "sharp", None) is None)
                 or (want_audio and getattr(v, "audio", None) is None)
                 or (key and self._crop_todo(v)) or (outro_key and self._outro_todo(v)))]
        if not rows:
            return
        from gui.sharp_worker import SharpWorker
        w = SharpWorker(self.videos, rows, self, want_sharp=want, crop_key=key, need_crop=self._crop_todo, asker=self.CROP_ASKER,
                        force=self._recheck_paths, can_crop=self._crop_can,
                        outro_key=outro_key, need_outro=self._outro_todo, outro_asker=self.OUTRO_ASKER,
                        want_audio=want_audio)
        w.one.connect(lambda i, w=w: self._sharp_row(w, i))
        w.finished.connect(lambda w=w: self._sharp_done(w))
        self.sharp_worker = w
        w.start()
        self._check_refresh()

    def _sharp_row(self, w, i: int):
        if w.videos is self.videos:
            self._fill_row(i)
            self._crop_button()
            self._outro_button()
            self._check_timer.start()

    def _sharp_done(self, w):
        if w.stop:
            self._sharp_start()
            self._check_refresh()
            return
        if self.sharp_worker is w:                       # 人刚点了重新检查、又起了新的一轮:别把它要查的划掉
            self._recheck_paths.clear()
        self._check_refresh()
        if w.n_bad:
            self.say(f"查了清晰度:{w.n_bad} 条疑似模糊,不拦发布,看一下状态那一格")
        if w.n_audio:
            self.say(f"查了声音:{w.n_audio} 条没有声音或疑似无声,不拦发布,看一下状态那一格")
        if w.n_crop:
            self.say(f"查到 {w.n_crop} 条字幕被裁:这些先不摆,点上面的「打回」")
        if w.n_outro:
            self.say(f"查到 {w.n_outro} 条结尾求关注:这些先不摆,点上面的「剪掉结尾」")
        if w.errors:
            self.say(f"⚠ 查字幕被裁:{len(w.errors)} 条没查成({w.errors[0]}),下次再查")
        if w.outro_errors:
            self.say(f"⚠ 查结尾求关注:{len(w.outro_errors)} 条没查成({w.outro_errors[0]}),下次再查")

    # ---------------- 字幕被裁:打回同事重找(用户 2026-11-07,影视号;教育是真人口播,先不查)----------------
    CROP_ASKER = None                                # 测试里换掉(绝不真问 AI)
    OUTRO_ASKER = None                               # 测试里换掉(绝不真问 AI)
    OUTRO_DIALOG = None                              # 测试里可替换对话框

    def _crop_can(self, v) -> bool:
        return v.account in F.film_accounts(self.st)

    def _crop_todo(self, v) -> bool:
        return self._crop_can(v) and getattr(v, "crop", None) is None

    @staticmethod
    def _outro_todo(v) -> bool:
        return getattr(v, "outro", None) is None

    # ---------------- 「检查」那一格、进度、重新检查(用户 2026-11-07)----------------
    def _check_cfg(self, fresh: bool = False) -> tuple[bool, bool, bool, bool, bool]:
        """(清晰度开着, 字幕被裁开着, 结尾求关注开着, 声音开着, 有 Key)。ai_key 可能要读文件,不每行都读。"""
        if fresh or self._ck_cfg is None:
            from qe import aiconf
            self._ck_cfg = (bool(self.st.get("sharp_check", True)), bool(self.st.get("crop_check", True)),
                            bool(self.st.get("outro_check", True)), bool(self.st.get("audio_check", True)),
                            bool(aiconf.vision(self.st).key))
        return self._ck_cfg

    def _check_pair(self, v) -> tuple:
        sharp_on, crop_on, outro_on, audio_on, has_key = self._check_cfg()
        return checkline.pair(v, self.sharp_worker, getattr(v, "crop", None), bool(self.rec.status_of(v.path)),
                              self._crop_can(v), sharp_on, crop_on, has_key,
                              outro=getattr(v, "outro", None), outro_on=outro_on,
                              audio=getattr(v, "audio", None), audio_on=audio_on)

    def _check_refresh(self):
        """一下子变了很多条(开始查 / 查完):只刷「检查」那一格和进度。"""
        self._check_cfg(fresh=True)
        for r, v in enumerate(self.videos):
            it = self.table.item(r, 5)
            if it is not None:
                p = self._check_pair(v)
                it.setText(checkline.cell(p))
                it.setToolTip(checkline.tip(p))
        self._check_line()

    def _check_line(self):
        self.lab_check.setText(checkline.progress([self._check_pair(v) for v in self.videos if not self.rec.status_of(v.path)]))
        n = len(self._recheck_rows())
        self.b_recheck.setText(f"重新检查 {n} 条")
        self.b_recheck.setVisible(bool(n))

    def _recheck_rows(self) -> list[int]:
        sel = {ix.row() for ix in self.table.selectedIndexes()}
        return [r for r, v in enumerate(self.videos) if (r in sel or not sel) and not self.rec.status_of(v.path)]

    def recheck(self):
        """人点的:不管查没查过,再查一遍(跟着选中走,没选管全部)。你点过「没问题」的还算数。"""
        rows = self._recheck_rows()
        if not rows or self.batch_id or (self.worker and self.worker.isRunning()):
            return
        want, crop_on, outro_on, audio_on, has_key = self._check_cfg(fresh=True)
        crop = crop_on and has_key and any(self._crop_can(self.videos[r]) for r in rows)
        outro = outro_on and has_key
        if not want and not crop and not outro and not audio_on:
            QMessageBox.information(self, "重新检查", "这些视频要查的项目都没开(或者没填阿里百炼 Key),去「设置」里打开。")
            return
        if len(rows) > 30 and (crop or outro) and not self._ask("重新检查", f"重新查这 {len(rows)} 条?\n\n字幕被裁 / 结尾求关注要问 AI,条数多会花点时间和额度。"
                                                                "后台查,不耽误你干别的。", "重新检查", "先不"):
            return
        for r in rows:
            v = self.videos[r]
            v.sharp_err = v.crop_err = v.outro_err = v.audio_err = False
            self._recheck_paths.add(v.path)
        self.say(f"重新检查 {len(rows)} 条,进度看列表上面那一行")
        if self.sharp_worker and self.sharp_worker.isRunning():
            self.sharp_worker.stop = True                 # 手上这一轮停下来,接着从人点的这些查(_sharp_done 会接上)
        else:
            self._sharp_start()
        self._check_refresh()

    def _crop_rows(self, rows=None) -> list[int]:
        from qe import wmstore
        pool = range(len(self.videos)) if rows is None else rows
        return [r for r in pool if r < len(self.videos) and not self.rec.status_of(self.videos[r].path)
                and wmstore.blocks(getattr(self.videos[r], "crop", None))]

    def _crop_button(self):
        total = self._crop_rows()
        sel = self._crop_rows({ix.row() for ix in self.table.selectedIndexes()})
        self.b_crop.setVisible(bool(total))
        self.b_crop.setText(f"打回字幕被裁的 {len(sel) or len(total)} 条")

    def crop_back(self):
        """选中的 / 没选就全部:视频连封面挪进 打回视频\\账号名,名单放进剪贴板(用户自己去跟同事说)。"""
        if self.batch_id or (self.worker and self.worker.isRunning()):
            return
        rows = sorted(self._crop_rows({ix.row() for ix in self.table.selectedIndexes()}) or self._crop_rows())
        if not rows:
            return
        vs = [self.videos[r] for r in rows]
        names = "\n".join(f" · {v.title[:30]}" for v in vs[:6]) + ("\n …" if len(vs) > 6 else "")
        if not self._confirm("打回", f"打回这 {len(vs)} 条(连同名封面)?\n\n{names}\n\n挪进素材盘的「打回视频\\账号名」文件夹,不会发、不删。"
                             "AI 可能看错,不确定的先点开看一眼。", "打回"):
            return
        done = []
        for v in vs:
            try:
                cropcheck.send_back(v.path, cropcheck.back_dir(self.st["material_root"], v.account))
                done.append((v.account, v.title))
            except OSError as e:
                self.say(f"「{v.title[:24]}」挪不动:{e.strerror or e}")
        if done:
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.clipboard().setText(cropcheck.names_text(done))
        self.say(f"打回了 {len(done)} 条,在「{cropcheck.FOLDER}」文件夹里,名单也复制好了")
        self._load_tree()

    def _long_rows(self, rows=None) -> list[int]:
        """当前列表里超过 5 分钟且未放行、未发的教育视频行号。"""
        from qe import longcheck
        if not self.st.get("long_check", True):
            return []
        pool = range(len(self.videos)) if rows is None else rows
        out = []
        for r in pool:
            if r >= len(self.videos):
                continue
            v = self.videos[r]
            if self.rec.status_of(v.path):
                continue
            if longcheck.is_long(getattr(v, "dur", 0), edu=True) and not longcheck.store().ok(v.account, v.title):
                out.append(r)
        return out

    def _long_button(self):
        if not hasattr(self, "b_long_back"):
            return
        total = self._long_rows()
        sel = self._long_rows({ix.row() for ix in self.table.selectedIndexes()})
        self.b_long_back.setVisible(bool(total))
        self.b_long_back.setText(f"打回超5分钟的 {len(sel) or len(total)} 条")

    def long_back(self, only_rows: list[int] | None = None):
        """打回超过 5 分钟的教育视频（连同名封面与封面子夹一起挪进「打回视频\\账号名」，名单复制进剪贴板）。"""
        from qe import longcheck
        if self.batch_id or (self.worker and self.worker.isRunning()):
            return
        if only_rows is not None:
            rows = sorted(self._long_rows(only_rows))
        else:
            rows = sorted(self._long_rows({ix.row() for ix in self.table.selectedIndexes()}) or self._long_rows())
        if not rows:
            return
        vs = [self.videos[r] for r in rows]
        names = "\n".join(
            f" · {v.title[:28]} ({longcheck.fmt_dur(getattr(v, 'dur', 0))})" for v in vs[:6]
        ) + ("\n …" if len(vs) > 6 else "")
        if not self._confirm(
            "打回超长视频",
            f"打回这 {len(vs)} 条超过 5 分钟的视频(连同名封面/封面子夹)?\n\n{names}\n\n"
            "挪进素材盘的「打回视频\\账号名」文件夹,不会发、不删,同时把名单复制到剪贴板方便发给同事。",
            "打回",
        ):
            return
        done = []
        for v in vs:
            try:
                cropcheck.send_back(v.path, cropcheck.back_dir(self.st["material_root"], v.account))
                done.append((v.account, v.title, float(getattr(v, "dur", 0) or 0)))
            except OSError as e:
                self.say(f"「{v.title[:24]}」挪不动:{e.strerror or e}")
        if done:
            from PySide6.QtGui import QGuiApplication
            QGuiApplication.clipboard().setText(longcheck.names_text(done, edu=True))
        self.say(f"打回了 {len(done)} 条超 5 分钟视频,在「{cropcheck.FOLDER}」文件夹里,名单也复制好了")
        self._load_tree()

    def set_crop_ok(self, ok: bool):
        from qe import wmstore
        for r in sorted({ix.row() for ix in self.table.selectedIndexes()}):
            v = self.videos[r]
            if (getattr(v, "crop", None) or {}).get("hits"):
                wmstore.CROP.set_ok(v.path, ok)
                v.crop = wmstore.CROP.get(v.path)
                self._fill_row(r)
        self._crop_button()
        self._update_scope()

    def set_sharp_ok(self):
        for r in sorted({ix.row() for ix in self.table.selectedIndexes()}):
            v = self.videos[r]
            if sharp.flagged(getattr(v, "sharp", None)):
                sharp.STORE.set_ok(v.path, True)
                v.sharp = sharp.STORE.get(v.path)
                self._fill_row(r)

    def set_audio_ok(self):
        for r in sorted({ix.row() for ix in self.table.selectedIndexes()}):
            v = self.videos[r]
            if audiocheck.flagged(getattr(v, "audio", None)):
                audiocheck.STORE.set_ok(v.path, True)
                v.audio = audiocheck.STORE.get(v.path)
                self._fill_row(r)
        self._check_refresh()

    def _outro_rows(self, rows=None) -> list[int]:
        from qe import wmstore
        pool = range(len(self.videos)) if rows is None else rows
        return [r for r in pool if r < len(self.videos) and not self.rec.status_of(self.videos[r].path)
                and wmstore.blocks(getattr(self.videos[r], "outro", None))]

    def _outro_button(self):
        total = self._outro_rows()
        sel = self._outro_rows({ix.row() for ix in self.table.selectedIndexes()})
        self.b_outro.setVisible(bool(total))
        if not (self.outro_worker and self.outro_worker.isRunning()):
            self.b_outro.setText(f"剪掉结尾 {len(sel) or len(total)} 条")

    def set_outro_ok(self, ok: bool, rows=None):
        from qe import wmstore
        rows = sorted(rows if rows is not None else {ix.row() for ix in self.table.selectedIndexes()})
        changed = []
        for r in rows:
            if 0 <= r < len(self.videos):
                v = self.videos[r]
                if (getattr(v, "outro", None) or {}).get("hits"):
                    wmstore.OUTRO.set_ok(v.path, ok)
                    v.outro = wmstore.OUTRO.get(v.path)
                    self._fill_row(r)
                    changed.append(r)
        if changed:
            self.say(f"{len(changed)} 条标成" + ("「结尾没问题,能摆」" if ok else "「结尾要求关注,先不摆」"))
        self._outro_button()
        self._update_scope()

    def cut_outro(self):
        from qe import vertical
        busy = [w for w in (self.wm_worker, self.blur_worker, self.vert_worker, self.outro_worker, self.worker) if w and w.isRunning()]
        if busy:
            QMessageBox.information(self, "剪掉结尾", "还在查水印 / 摆 / 糊 / 转 / 剪结尾,等它做完。")
            return
        rows = sorted(self._outro_rows({ix.row() for ix in self.table.selectedIndexes()}) or self._outro_rows())
        if not rows:
            return
        ff = vertical.ffmpeg_path()
        items = []
        for r in rows:
            v = self.videos[r]
            oh = outrocheck.hit_info(getattr(v, "outro", None)) or {}
            dur = float(oh.get("dur") or 0)
            if not dur and ff:
                dur = float(vertical.probe(v.path, ff).get("dur") or 0)
            start = float(oh.get("start") or max(0.5, dur - 2.5))
            items.append({"row": r, "title": v.title, "account": v.account, "path": v.path, "start": start, "dur": dur,
                          "kind": oh.get("kind") or "求关注", "reason": oh.get("reason") or "",
                          "shot": (getattr(v, "outro", None) or {}).get("shot") or ""})
        if self.OUTRO_DIALOG is not None:
            plan_cut = self.OUTRO_DIALOG(items, self)
        else:
            from gui.outro_dialog import OutroDialog
            dlg = OutroDialog(items, self, on_ok=lambda r: self.set_outro_ok(True, rows=[r]))
            plan_cut = dlg.chosen() if dlg.exec() == dlg.DialogCode.Accepted else []
        if not plan_cut:
            return
        if self.sharp_worker and self.sharp_worker.isRunning():
            self.sharp_worker.stop = True
        self.outro_worker = OutroWorker(self.videos, plan_cut, self)
        self._outro_left = len(plan_cut)
        self.outro_worker.one.connect(self._outro_one)
        self.outro_worker.finished.connect(self._outro_done)
        self.b_outro.setEnabled(False)
        self.say(f"剪掉求关注结尾:{len(plan_cut)} 条(2 条一起做)")
        self.outro_worker.start()

    def _outro_one(self, i: int, _new: str, gone: float, err: str):
        self._outro_left -= 1
        self.b_outro.setText(f"剪结尾中(还剩 {self._outro_left})")
        v = self.videos[i]
        self.say(f"「{v.title}」剪结尾失败:{err}" if err else f"「{v.title}」剪掉了 {gone} 秒求关注结尾")
        self._fill_row(i)

    def _outro_done(self):
        self.b_outro.setEnabled(True)
        self._outro_button()
        self._update_scope()
        self._check_refresh()
        self.say(f"剪结尾做完了(原片在各自文件夹的「{outrocheck.ORIG_DIR}」里)")
        self._sharp_start()

    AI_ASKER = None
    AI_COVER = False                                 # 用户 2026-11-26:彻底取消 AI 看封面

    def _ai_covers(self):
        return

    def _ai_covers_done(self, w):
        if w.stop:
            return
        if w.dead:                                     # 欠费 / Key 不对:说清楚,别写成「看完了」
            self.say(f"⚠ AI 看封面停下了:{w.errors[0]}。这次封面就用软件第一轮的框,没让 AI 看")
            self._update_scope()
            self._refresh_buttons()
            return
        err = f";{len(w.errors)} 条没看成({w.errors[0]})" if w.errors else ""
        mv = f";{w.n_moved} 条 AI 自己挪了框" if w.n_moved else ""
        self.say(f"AI 看完封面了:{w.n_bad} 条还要你调 / 有字(标黄了,鼠标放在封面那格看原因){mv}{err}" if w.n_bad or err
                 else f"AI 看完封面了:都没问题{mv}")
        self._update_scope()
        self._refresh_buttons()

    def _vert_count(self):
        """「转标准竖屏」按钮上写有几条横屏 / 偏方。"""
        n = sum(1 for v in self.videos if getattr(v, "shape", "") and not self.rec.status_of(v.path))
        if not (self.vert_worker and self.vert_worker.isRunning()):
            self.b_vert.setText(f"转标准竖屏({n} 条)" if n else "转标准竖屏")

    def _fill_row(self, i: int):
        if i >= len(self.videos) or i >= self.table.rowCount():
            return
        v = self.videos[i]
        stt = self.rec.status_of(v.path)
        note = "" if stt else self.row_note.get(v.path, "")
        cov = v.cover_why if (v.cover_kind or v.warn) else "认人中…"
        skip = "" if stt or note else v.skip               # 不摆的(同号同名 / 0 字节 / 发过同名的)写清楚为什么
        from qe import checks, titleclean, wmstore
        tad = "" if stt or note or skip else self._title_block(v)   # 标题有广告词:不摆
        if tad:
            skip = tad
        wmb = not (stt or note or skip) and wmstore.blocks(v.wm)       # 查到水印、人还没说没问题:不摆
        wtxt = f"有水印:{checks.wm_text(v.wm)}" if wmb else ""
        newt = "" if stt else titleclean.clean(v.title)
        stt_txt = READY if stt == "摆好" else stt
        shp = "" if (stt or note or skip or wmb) else getattr(v, "shape", "")
        dims = getattr(v, "dims", None)
        stxt = f"{shp} {dims[0]}×{dims[1]},要转竖屏" if shp and dims else ""
        fuzzy = "" if stt or note or skip or wmb or stxt else sharp.text(getattr(v, "sharp", None))
        mute = "" if stt or note or skip or wmb or stxt else audiocheck.text(getattr(v, "audio", None))
        warn_txt = "、".join(x for x in (fuzzy, mute) if x)
        pair = self._check_pair(v)
        for c, t in enumerate([v.title, v.account, v.employee, cov, stt_txt or note or (f"不发:{skip}" if skip else wtxt or stxt or warn_txt or "还没发"),
                               checkline.cell(pair)]):
            it = QTableWidgetItem(t)
            if c == 5:
                it.setToolTip(checkline.tip(pair))
            if c == 0:
                from gui.widgets import THUMB
                it.setData(THUMB, v.cover or v.png or v.vcover or v.jpg)      # 封面小图(草图 ②)
            if c == 4 and (note or skip):
                it.setToolTip(note or skip)
            if c == 4 and (skip or wmb or stxt or warn_txt):
                it.setBackground(YELLOW)
            if c == 4 and warn_txt:
                tips = []
                if fuzzy:
                    tips.append("清晰度:只是提醒,不拦发布。看过没问题:右键「清晰度没问题」")
                if mute:
                    tips.append(audiocheck.detail(getattr(v, "audio", None)) + "。只是提醒,不拦发布。看过没问题:右键「声音没问题」")
                it.setToolTip("\n".join(tips))
            if c == 4 and stxt:
                it.setToolTip("横屏 / 偏方(3:4、正方形):点上面「转标准竖屏」转成 1080×1920(上下黑边、中间原画面)")
            if c == 4 and wmb:
                shot = (v.wm or {}).get("shot") or ""
                from PySide6.QtCore import QUrl
                it.setToolTip(f"<b>{checks.wm_text(v.wm)}</b>" + (f"<br><img src='{QUrl.fromLocalFile(shot).toString()}' width='300'>"
                              if shot and os.path.isfile(shot) else "") + "<br>不是水印:右键「没水印,能摆」")
            elif c == 4 and tad == outrocheck.TEXT and wmstore.blocks(getattr(v, "outro", None)):
                oh = outrocheck.hit_info(v.outro) or {}
                shot = (v.outro or {}).get("shot") or ""
                from PySide6.QtCore import QUrl
                it.setToolTip(f"<b>{outrocheck.TEXT}({oh.get('kind') or '求关注'})</b> "
                              f"从 {outrocheck.fmt_time(oh.get('start', 0))} 剪到最后(约 {oh.get('cut', 0):.1f} 秒)" +
                              (f"<br>{oh.get('reason')}" if oh.get("reason") else "") +
                              (f"<br><img src='{QUrl.fromLocalFile(shot).toString()}' width='300'>"
                               if shot and os.path.isfile(shot) else "") +
                              "<br>点上面「剪掉结尾」剪完就能摆;误报右键「结尾没问题,能摆」")
            if stt == "已发":
                it.setBackground(GREEN)
            elif stt == "摆好":
                it.setBackground(GREY)
            elif note.startswith("没摆成"):
                it.setBackground(RED)
            elif v.warn and c == 3:
                it.setBackground(YELLOW)
            if c == 0 and len(v.title) > 64:
                it.setToolTip("标题超过 64 个字,企鹅号放不下")
            if c == 0 and newt:
                it.setToolTip(f"摆的时候标题会改成:{newt}(去掉乱码 / @ 那段;文件名不动)")
                it.setText(f"{v.title}  → {newt}")
            self.table.setItem(i, c, it)
        if hasattr(self, "_scope_timer"):
            self._scope_timer.start()
        if hasattr(self, "_check_timer"):
            self._check_timer.start()

    def _update_sum(self):
        n = len(self.videos)
        st = [self.rec.status_of(v.path) for v in self.videos]
        self.lab_sum.setText("" if n else PICK_DAY if not self.c_date.currentData() else PICK_EMP)
        self.lab_sum.setVisible(not n)
        if hasattr(self, "lab_more"):
            self.lab_more.setVisible(0 < n < 6)
        self.cards.set(all=n, sent=(st.count("已发"), "good" if n and st.count("已发") == n else ""),
                       ready=(st.count("摆好"), "warn" if st.count("摆好") else ""), todo=st.count(""))
        self._update_scope()
        self._edu_hero()

    def _skip_reasons(self) -> list[tuple[str, list]]:
        """勾上的里面这次不摆的,按原因分:[(原因, [视频])](绿字那行和「摆下一批」确认框共用)。"""
        from qe import titleclean, wmstore
        left = [v for v in self.videos if not self.rec.status_of(v.path)]
        out = [("没无字封面", [v for v in left if (v.cover_kind or v.cover_why) and not v.cover and not v.skip]),
               ("同名 / 发过 / 坏文件", [v for v in left if v.skip]),
               ("有水印", [v for v in left if not v.skip and wmstore.blocks(v.wm)]),
               ("标题有广告词 / 日期不对 / 被裁 / 结尾求关注", [v for v in left if not v.skip and self._title_block(v)])]
        return [(k, vs) for k, vs in out if vs]

    def _update_scope(self):
        """审查 18:主按钮上面写清楚「这次摆 N 条 / 跳过 N 条(为什么)」。"""
        if not hasattr(self, "lab_scope"):
            return
        self._crop_button()
        self._long_button()
        self._outro_button()
        self._apply_edu_filter()
        if not self.c_date.currentData():
            text, tip = PICK_DAY, ""
        elif not self.videos:
            text, tip = PICK_EMP + ",这里会写这次摆几条", ""
        elif self.worker and self.worker.isRunning() or self.batch_id:
            text, tip = "", ""                         # 正在摆 / 等确认:上面横幅写着呢
        else:
            acc, vids = self.next_batch()
            todo = self._todo()
            nb = len({v.account for v in todo})
            bs = max(1, min(10, int(self.st.get("batch_size", 10) or 10)))
            import math
            nbatch = sum(math.ceil(sum(1 for v in todo if v.account == a) / bs) for a in {v.account for v in todo})
            text = (f"这次摆「{acc}」{len(vids)} 条" + (f"(能摆的一共 {len(todo)} 条,分 {nbatch} 批" +
                                                      (f",{nb} 个号" if nb > 1 else "") + ")" if len(todo) > len(vids) else "")
                    if vids else "勾上的都发了 / 都不能摆")
            if self.cover_worker and self.cover_worker.isRunning():
                text += " · 封面还在认人…"
            sk = self._skip_reasons()
            if sk:
                text += f" · 跳过 {sum(len(vs) for _k, vs in sk)} 条(" + "、".join(f"{k} {len(vs)}" for k, vs in sk) + ")"
            warn = [v for v in vids if v.warn]
            if warn:
                text += f" · 其中 {len(warn)} 条封面标黄,先看一眼"
            tip = "\n".join(f"{k}:" + "、".join(f"「{v.title[:20]}」" for v in vs[:5]) + ("…" if len(vs) > 5 else "")
                            for k, vs in sk)
        self.lab_scope.setText(text)
        self.lab_scope.setToolTip(tip + ("\n\n(鼠标放在列表的状态上看每条为什么)" if tip else ""))
        self.lab_scope.setVisible(bool(text))
        self._edu_hero()

    # ---------- 打开文件所在位置 ----------
    @staticmethod
    def _find_arke_exe() -> str:
        """检测电脑是否安装了 Arke（Rust 开源高速文件管理器）。"""
        import shutil
        p = shutil.which("arke")
        if p and os.path.isfile(p):
            return p
        la = os.environ.get("LOCALAPPDATA", "")
        up = os.environ.get("USERPROFILE", "")
        pf = os.environ.get("ProgramFiles", "")
        for cand in (
            os.path.join(la, "Programs", "Arke", "arke.exe"),
            os.path.join(la, "Arke", "arke.exe"),
            os.path.join(up, "scoop", "apps", "arke", "current", "arke.exe"),
            os.path.join(pf, "Arke", "arke.exe"),
        ):
            if cand and os.path.isfile(cand):
                return cand
        return ""

    @staticmethod
    def reveal(path: str) -> bool:
        """在文件管理器里打开 path 所在的文件夹(已安装 Arke 时文件夹优先用 Arke 秒开，选中单个文件仍走资源管理器高亮定位)。"""
        import subprocess
        if not path or not os.path.exists(path):
            return False
        norm = os.path.normpath(path)
        if os.path.isdir(norm):
            arke = MainWindow._find_arke_exe()
            if arke:
                try:
                    subprocess.Popen([arke, norm])
                    return True
                except OSError:
                    pass
            os.startfile(norm)
        else:
            subprocess.Popen(["explorer", "/select,", norm])
        return True

    def open_selected(self, what: str = "video"):
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        if not rows:
            d = self._cur_dir()
            if d and self.reveal(d):
                return
            QMessageBox.information(self, "打开所在文件夹", "先在列表里选中一条视频(或者左边点一个员工)。")
            return
        v = self.videos[rows[0]]
        path = C.orig_of(v.cover) if what == "cover" else v.path
        if not self.reveal(path):
            QMessageBox.information(self, "打开所在文件夹", f"找不到这个文件了(被挪走了?):{path}")

    def _cur_dir(self) -> str:
        it = self.tree.currentItem()
        if it is None:
            return ""
        d = it.data(0, Qt.ItemDataRole.UserRole)
        if d:
            return d
        date = self.c_date.currentData() or ""
        day = os.path.join(self.st["material_root"], date) if date else ""
        return day if day and os.path.isdir(day) else self.st["material_root"]      # 没有日期文件夹了(11-05 起):开素材文件夹

    def _table_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if row < 0:
            return
        if not self.table.item(row, 0) or not self.table.item(row, 0).isSelected():
            self.table.selectRow(row)
        m = QMenu(self)
        m.addAction("打开视频所在文件夹", lambda: self.open_selected("video"))
        m.addAction("打开封面所在文件夹", lambda: self.open_selected("cover"))
        m.addSeparator()
        m.addAction("预览 / 调封面…", lambda: self.preview_cover(row))
        m.addAction("标成已发(我手动发了)", self.mark_manual)
        n_sent = len(self._sent_sel())
        if n_sent:
            m.addAction(f"不算已发(按错了,其实没发)— {n_sent} 条", self.unmark_sent).setEnabled(not (self.worker and self.worker.isRunning()))
        n_sel = len({ix.row() for ix in self.table.selectedIndexes()})
        m.addAction(f"去企鹅号查选中的 {n_sel} 条(有没有发上去)", self.check_on_qq)
        from qe import titleclean
        v0 = self.videos[row] if row < len(self.videos) else None
        if v0 is not None and titleclean.ad_words(v0.title) and not self.rec.status_of(v0.path):
            m.addSeparator()
            if titleclean.store().ok(v0.account, v0.title):
                m.addAction("标题广告:其实还没剪(先不摆)", lambda: self.set_title_ad_ok(False))
            else:
                m.addAction("标题有广告词:视频里的广告剪好了 / 不是广告,能摆", lambda: self.set_title_ad_ok(True))
        from qe import titledate
        if v0 is not None and not self.rec.status_of(v0.path):
            if titledate.store().ok(v0.account, v0.title):
                m.addSeparator()
                m.addAction("标题日期:其实过期了(先不摆)", lambda: self.set_title_date_ok(False))
            elif titledate.bad_dates(v0.title):
                m.addSeparator()
                m.addAction("标题日期没问题(不是日期 / 就要发),能摆", lambda: self.set_title_date_ok(True))
        from qe import longcheck
        if v0 is not None and not self.rec.status_of(v0.path) and longcheck.is_long(getattr(v0, "dur", 0), edu=True):
            dur0 = getattr(v0, "dur", 0)
            m.addSeparator()
            if longcheck.store().ok(v0.account, v0.title):
                m.addAction(f"超5分钟({longcheck.fmt_dur(dur0)}):先不摆", lambda: self.set_long_ok(False))
            elif self.st.get("long_check", True):
                m.addAction(f"打回超5分钟视频({longcheck.fmt_dur(dur0)})…", lambda: self.long_back([row]))
                m.addAction(f"时长没问题({longcheck.fmt_dur(dur0)}),能摆", lambda: self.set_long_ok(True))
        wm = self.videos[row].wm if row < len(self.videos) else None
        if wm and wm.get("hits"):
            m.addSeparator()
            if wm.get("shot"):
                m.addAction("看水印截图", lambda: os.startfile(wm["shot"]) if os.path.isfile(wm["shot"]) else None)
            if wm.get("blurred"):
                m.addAction("水印已经糊掉了(原片在「水印原片」里)").setEnabled(False)
            elif wm.get("ok"):
                m.addAction("其实有水印(先不摆)", lambda: self.set_wm_ok(False))
            else:
                m.addAction("没水印 / 不用管,能摆", lambda: self.set_wm_ok(True))
        if any(sharp.flagged(getattr(self.videos[r], "sharp", None)) for r in {ix.row() for ix in self.table.selectedIndexes()}):
            m.addAction("清晰度没问题", self.set_sharp_ok)
        if any(audiocheck.flagged(getattr(self.videos[r], "audio", None)) for r in {ix.row() for ix in self.table.selectedIndexes()}):
            m.addAction("声音没问题", self.set_audio_ok)
        crops = [getattr(self.videos[r], "crop", None) or {} for r in {ix.row() for ix in self.table.selectedIndexes()}]
        if any(c.get("hits") and not c.get("ok") for c in crops):
            m.addAction("没被裁,能摆", lambda: self.set_crop_ok(True))
        elif any(c.get("hits") for c in crops):
            m.addAction("其实字幕被裁了(先不摆)", lambda: self.set_crop_ok(False))
        outros = [getattr(self.videos[r], "outro", None) or {} for r in {ix.row() for ix in self.table.selectedIndexes()}]
        if any(o.get("hits") for o in outros):
            m.addSeparator()
            o0 = next((o for o in outros if o.get("shot")), {})
            if o0.get("shot"):
                m.addAction("看结尾截图", lambda p=o0["shot"]: os.startfile(p) if os.path.isfile(p) else None)
            if all(o.get("blurred") for o in outros if o.get("hits")):
                m.addAction("求关注结尾已经剪掉了(原片在「结尾原片」里)").setEnabled(False)
            elif any(o.get("hits") and not o.get("ok") for o in outros):
                m.addAction("结尾没问题,能摆", lambda: self.set_outro_ok(True))
            elif any(o.get("hits") for o in outros):
                m.addAction("其实结尾要求关注(先不摆)", lambda: self.set_outro_ok(False))
        m.exec(self.table.viewport().mapToGlobal(pos))

    # ---------- 查水印 ----------
    def run_wm(self):
        """查勾上的员工的视频(没发的)有没有水印。查过、文件没变的直接用上次的。"""
        if self.wm_worker and self.wm_worker.isRunning():
            self.wm_worker.stop = True
            self.say("正在停查水印…(手上的几条查完就停,查完的记着)")
            return
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, "查水印", "正在摆,摆完再查。")
            return
        rows = [i for i, v in enumerate(self.videos) if not self.rec.status_of(v.path) and v.wm is None and not v.skip]
        if not self.videos:
            QMessageBox.information(self, "查水印", "先在左边勾上员工。")
            return
        if not rows:
            n = sum(1 for v in self.videos if v.wm and v.wm.get("hits") and not v.wm.get("ok"))
            QMessageBox.information(self, "查水印", "勾上的都查过了" + (f",有 {n} 条有水印(标黄的)。" if n else ",没查到水印。"))
            return
        self.wm_worker = WmWorker(self.videos, rows, self)
        self._wm_left = len(rows)
        self.wm_worker.one.connect(self._wm_one)
        self.wm_worker.log.connect(self.say)
        self.wm_worker.finished.connect(self._wm_done)
        self.b_wm.setText("停查水印")
        self.say(f"查水印:{len(rows)} 条(一条几秒,3 条一起查;再点一下按钮就停)")
        self.wm_worker.start()

    def _wm_one(self, i: int):
        self._wm_left -= 1
        self._fill_row(i)
        self.b_wm.setText(f"停查水印(还剩 {self._wm_left})")

    def _wm_done(self):
        from qe import wmstore
        self.b_wm.setText("查水印")
        n = sum(1 for v in self.videos if wmstore.blocks(v.wm))
        self.say(f"查水印完了:{n} 条有水印(标黄,不摆;鼠标放在状态上看截图,不是水印就右键「没水印,能摆」)" if n else "查水印完了:没查到水印")

    def run_vertical(self):
        """教育号:勾上的里横屏 / 偏方的转成标准竖屏(用户 2026-10-23,和 16 个号一样;原片删掉)。"""
        busy = [w for w in (self.wm_worker, self.blur_worker, self.vert_worker, self.worker) if w and w.isRunning()]
        if busy:
            QMessageBox.information(self, "转标准竖屏", "还在查水印 / 摆 / 糊 / 转,等它做完。")
            return
        rows = [i for i, v in enumerate(self.videos) if not self.rec.status_of(v.path) and os.path.isfile(v.path)
                and not self.row_note.get(v.path, "")]
        if not rows:
            QMessageBox.information(self, "转标准竖屏", "先在左边勾上要处理的员工(发过的不转)。")
            return
        if not self._ask("转标准竖屏", f"勾上的 {len(rows)} 条里,横屏 / 偏方的转成标准竖屏 1080×1920(上下黑边、中间原画面)?\n\n"
                         "先一条条看是不是横的,竖的不动;转好以后原来的横屏视频删掉。一条一两分钟,3 条一起转。",
                         "转", "先不"):
            return
        self.vert_worker = VertWorker(self.videos, rows, self)
        self._vert = {"left": len(rows), "done": 0, "fail": 0}
        self.vert_worker.one.connect(self._vert_one)
        self.vert_worker.finished.connect(self._vert_end)
        self.b_vert.setEnabled(False)
        self.say(f"转标准竖屏:先看 {len(rows)} 条里哪些是横的(3 条一起转)")
        self.vert_worker.start()

    def _vert_one(self, i: int, res: str):
        self._vert["left"] -= 1
        self.b_vert.setText(f"转竖屏中(还剩 {self._vert['left']})")
        if not res:
            return
        v = self.videos[i]
        if res.startswith("失败"):
            self._vert["fail"] += 1
            self.say(f"「{v.title}」转竖屏{res}")
        else:
            self._vert["done"] += 1
            self.say(f"「{v.title}」{res.replace('转好了', '转成竖屏了')}")
            v.shape, v.dims = "", (1080, 1920)
            from qe import dimcache
            dimcache.put(v.path, 1080, 1920)
        self._fill_row(i)

    def _vert_end(self):
        self.b_vert.setEnabled(True)
        from qe import dimcache
        dimcache.save()
        self._vert_count()
        s = getattr(self, "_vert", {})
        self.say(f"转标准竖屏做完了:转了 {s.get('done', 0)} 条" + (f",{s.get('fail')} 条没转成" if s.get("fail") else "") +
                 (";都是竖的,不用转" if not s.get("done") and not s.get("fail") else ""))

    def run_blur(self):
        """把查到水印、还没处理的糊掉。"""
        from qe import blur, wmstore
        busy = [w for w in (self.wm_worker, self.blur_worker, self.worker) if w and w.isRunning()]
        if busy:
            QMessageBox.information(self, "模糊水印", "还在查水印 / 摆 / 糊,等它做完。")
            return
        rows = [i for i, v in enumerate(self.videos) if not self.rec.status_of(v.path) and wmstore.blocks(v.wm)
                and blur.boxes_of(v.wm)]
        if not rows:
            QMessageBox.information(self, "模糊水印", "勾上的里面没有查到水印的(还没查的先点「查水印」)。")
            return
        if not self._ask("模糊水印", f"把 {len(rows)} 条查到的水印糊掉(只糊水印出现的那几段)?\n\n"
                         "原片挪进同一个文件夹里的「水印原片」,不删。", "糊掉", "先不"):
            return
        self.blur_worker = BlurWorker(self.videos, rows, self)
        self._blur_left = len(rows)
        self.blur_worker.one.connect(self._blur_one)
        self.blur_worker.finished.connect(lambda: (self.b_blur.setText("模糊水印"), self.b_blur.setEnabled(True),
                                                   self.say("模糊水印做完了(原片在各自文件夹的「水印原片」里)")))
        self.b_blur.setEnabled(False)
        self.say(f"模糊水印:{len(rows)} 条(2 条一起做)")
        self.blur_worker.start()

    def _blur_one(self, i: int, err: str):
        self._blur_left -= 1
        self.b_blur.setText(f"糊水印中(还剩 {self._blur_left})")
        v = self.videos[i]
        self.say(f"「{v.title}」模糊水印失败:{err}" if err else f"「{v.title}」水印糊掉了")
        self._fill_row(i)

    @staticmethod
    def _title_block(v) -> str:
        """这条先不摆:标题带问题备注 / 有广告词 / 标题日期过期 / 超 5 分钟(教育号 2026-12-21)/ 字幕被裁 / 结尾求关注。"""
        from qe import longcheck, titleclean, titledate, wmstore
        return titleclean.warn_remark_problem(v.title) or titleclean.ad_problem(v.account, v.title) or \
            titledate.problem(v.account, v.title) or \
            longcheck.problem(v.account, v.title, getattr(v, "dur", 0), edu=True) or \
            (cropcheck.TEXT if wmstore.blocks(getattr(v, "crop", None)) else "") or \
            (outrocheck.TEXT if wmstore.blocks(getattr(v, "outro", None)) else "")

    def set_long_ok(self, ok: bool):
        """超过 5 分钟的视频确认能摆 / 改回先不摆(选中的一起标)。"""
        from qe import longcheck
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        rows = [r for r in rows if r < len(self.videos) and longcheck.is_long(getattr(self.videos[r], "dur", 0), edu=True)]
        for r in rows:
            v = self.videos[r]
            longcheck.store().set(v.account, v.title, ok)
            self._fill_row(r)
        if rows:
            self.say(f"{len(rows)} 条超长视频标成" + ("「时长没问题,能摆」" if ok else "「超5分钟,先不摆」"))
        self._update_sum()
        self._update_scope()

    # ---------------- 教育页双层分类筛选（用户 2026-12-21）----------------
    def _edu_row_tags(self, i: int) -> tuple[str, set[str]]:
        """返回第 i 行所属主类('sent'|'ready'|'bad'|'ok')与具体问题子标签集合。"""
        from qe import longcheck, titleclean, titledate, wmstore
        v = self.videos[i]
        stt = self.rec.status_of(v.path)
        if stt == "已发":
            return "sent", set()
        if stt == "摆好":
            return "ready", set()
        tags: set[str] = set()
        note = self.row_note.get(v.path, "")
        if note.startswith("没摆成"):
            tags.add("fail")
        # 封面问题：缺封面 vs 封面待看(标黄)
        if (v.cover_kind or v.cover_why) and not v.cover:
            tags.add("no_cover")
        elif v.warn:
            tags.add("warn_cover")
        # 重名 / 重复文件 / 坏文件
        if v.skip:
            if self._is_dup(v) or v.skip in ("发过相同视频", "同批重复视频"):
                tags.add("dup")
            else:
                tags.add("title_bad")
        # 超 5 分钟
        if longcheck.problem(v.account, v.title, getattr(v, "dur", 0), edu=True):
            tags.add("long")
        # 标题备注 / 广告词 / 日期不对 / 标题超 64 字
        if (
            titleclean.warn_remark_problem(v.title)
            or titleclean.ad_problem(v.account, v.title)
            or titledate.problem(v.account, v.title)
            or len(v.title) > 64
        ):
            tags.add("title_bad")
        # 横屏 / 偏方需要转竖屏
        if getattr(v, "shape", ""):
            tags.add("vert")
        # 水印 / 字幕被裁 / 结尾求关注 / 模糊 / 无声
        if (
            wmstore.blocks(v.wm)
            or wmstore.blocks(getattr(v, "crop", None))
            or wmstore.blocks(getattr(v, "outro", None))
            or sharp.flagged(getattr(v, "sharp", None))
            or audiocheck.flagged(getattr(v, "audio", None))
        ):
            tags.add("media_bad")
        return ("bad" if tags else "ok"), tags

    def _set_edu_filter(self, key: str):
        self._edu_filter = key
        self._edu_sub_filter = ""
        for k, b in self._edu_seg_btns.items():
            b.setChecked(k == key)
        for b in self._edu_sub_btns.values():
            b.setChecked(False)
        self._apply_edu_filter()

    def _toggle_edu_sub_filter(self, key: str):
        if self._edu_sub_filter == key:
            self._edu_sub_filter = ""
            self._edu_sub_btns[key].setChecked(False)
        else:
            self._edu_sub_filter = key
            self._edu_filter = "bad"
            for k, b in self._edu_seg_btns.items():
                b.setChecked(k == "bad")
            for k, b in self._edu_sub_btns.items():
                b.setChecked(k == key)
        self._apply_edu_filter()

    def _apply_edu_filter(self):
        if not hasattr(self, "_edu_seg_btns") or not hasattr(self, "table"):
            return
        n = len(self.videos)
        q = self.e_edu_find.text().strip().lower() if hasattr(self, "e_edu_find") else ""
        counts = {"all": n, "bad": 0, "ok": 0, "sent": 0}
        sub_counts = {sk: 0 for sk, _ in self._edu_sub_specs}
        row_info: list[tuple[str, set[str]]] = []
        for i in range(n):
            bucket, tags = self._edu_row_tags(i)
            row_info.append((bucket, tags))
            if bucket == "sent":
                counts["sent"] += 1
            elif bucket == "bad":
                counts["bad"] += 1
                for t in tags:
                    if t in sub_counts:
                        sub_counts[t] += 1
            elif bucket == "ok":
                counts["ok"] += 1

        # 如果当前选中的细分类已经全部处理完归零，自动退回「有问题」或「全部」
        if self._edu_sub_filter and sub_counts.get(self._edu_sub_filter, 0) == 0:
            self._edu_sub_filter = ""
            for b in self._edu_sub_btns.values():
                b.setChecked(False)
            if counts["bad"] == 0 and self._edu_filter == "bad":
                self._edu_filter = "all"
                for k, b in self._edu_seg_btns.items():
                    b.setChecked(k == "all")

        labels = {
            "all": f"全部 {counts['all']}" if n else "全部",
            "bad": f"有问题 {counts['bad']}" if counts["bad"] else "有问题 0",
            "ok": f"能发 {counts['ok']}" if n else "能发",
            "sent": f"已发 {counts['sent']}" if n else "已发",
        }
        for k, b in self._edu_seg_btns.items():
            b.setText(labels[k])
            b.setChecked(self._edu_filter == k)

        any_sub = False
        for sk, slabel in self._edu_sub_specs:
            cnt = sub_counts.get(sk, 0)
            btn = self._edu_sub_btns[sk]
            btn.setVisible(cnt > 0)
            if cnt > 0:
                any_sub = True
                btn.setText(f"{slabel} {cnt}")
                btn.setChecked(self._edu_sub_filter == sk)
        self._edu_sub_wrap.setVisible(any_sub)

        flt = self._edu_filter
        sflt = self._edu_sub_filter
        for i, (bucket, tags) in enumerate(row_info):
            if i >= self.table.rowCount():
                break
            show = True
            if flt == "bad":
                show = (bucket == "bad") and (not sflt or sflt in tags)
            elif flt == "ok":
                show = (bucket == "ok")
            elif flt == "sent":
                show = (bucket == "sent")
            if show and q and q not in (self.videos[i].title or "").lower():
                show = False
            self.table.setRowHidden(i, not show)

    def set_title_date_ok(self, ok: bool):
        """标题日期认错了 / 就要发 → 能摆(选中的一起标)。"""
        from qe import titledate
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        rows = [r for r in rows if r < len(self.videos) and titledate.bad_dates(self.videos[r].title)]
        for r in rows:
            v = self.videos[r]
            titledate.store().set(v.account, v.title, ok)
            self._fill_row(r)
        if rows:
            self.say(f"{len(rows)} 条标题日期标成" + ("「没问题,能摆」" if ok else "「过期了,先不摆」"))
        self._update_sum()

    DUP_ASKER = None                                 # 测试里换掉(绝不真问 AI)

    @staticmethod
    def _is_dup(v) -> bool:
        return v.skip == "发过同名" or v.skip.startswith("同一天有")

    def edu_dupname(self):
        """处理重名(用户 2026-11-03):选中的(没选 = 列表里全部)里重名的,AI 照原标题改一个意思相近的,
        先列「原 → 新」给人看,点「改」才改文件名;同名封面(按名字配在别处的也算)跟着改。"""
        from qe import dupname, topic
        sel = sorted({ix.row() for ix in self.table.selectedIndexes()})
        rows = [r for r in (sel or range(len(self.videos))) if r < len(self.videos)
                and self._is_dup(self.videos[r]) and not self.rec.status_of(self.videos[r].path)]
        if not rows:
            QMessageBox.information(self, "处理重名", "没有重名的视频" + ("(选中的里面)" if sel else "") + "。")
            return
        from qe import aiconf
        key = aiconf.text(self.st)                    # 填了「自己的模型」就问它
        if not key.key and self.DUP_ASKER is None:
            QMessageBox.warning(self, "处理重名", "要 AI 改标题,先在「设置」里填阿里百炼 Key(或者「自己的模型」)。")
            return
        if hasattr(self.rec, "sent_titles_by_account"):
            accs_v = {v.account for v in self.videos if v.account}
            by_a = self.rec.sent_titles_by_account(accs_v or None)
            used = {(a, t) for a, ts in by_a.items() for t in ts}
        else:
            used = {(r["account"], F.norm_name(r["title"]) or r["title"]) for r in self.rec.rows() if r["status"] == "已发"}
        used |= {F.dup_key(v) for v in self.videos}
        got = []
        from PySide6.QtWidgets import QApplication
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            for r in rows:
                v = self.videos[r]

                def taken(full, acc=v.account):
                    k = (acc, F.norm_name(full) or full)
                    if k in used:
                        return True
                    used.add(k)
                    return False
                try:
                    new = dupname.new_title(v.title, taken, key, asker=self.DUP_ASKER)
                except Exception as e:
                    self.say(f"「{v.title[:24]}」AI 没改出来:{e}")
                    new = ""
                if new:
                    got.append((r, new))
                QApplication.processEvents()
        finally:
            QApplication.restoreOverrideCursor()
        if not got:
            QMessageBox.information(self, "处理重名", "AI 没想出合适的新标题(日志里有原因),这次没改。")
            return
        ex = "\n".join(f"{self.videos[r].title[:30]}\n   → {new[:30]}" for r, new in got[:6])
        if not self._confirm("处理重名", f"{len(got)} 条重名的,AI 改了意思相近的新标题:\n\n{ex}\n\n"
                             "改文件名,同名封面跟着改(原名记在下面日志里)。", "改"):
            return
        n = 0
        for r, new in got:
            v = self.videos[r]
            old_stem = os.path.splitext(os.path.basename(v.path))[0]
            try:
                moves = topic.rename_with_sidecars(v.path, new)
            except OSError as e:
                self.say(f"「{v.title[:24]}」改名失败:{e.strerror or e}")
                continue
            from qe import wmstore
            for st_wm in (wmstore.WM, wmstore.CROP, wmstore.OUTRO, sharp.STORE, audiocheck.STORE):
                st_wm.move(v.path, moves[0][1])
            stem = os.path.splitext(os.path.basename(moves[0][1]))[0]
            for c in (v.png, v.jpg, v.vpng):                # 封面按名字配在别的文件夹里的:也改成新名字
                if c and os.path.isfile(c) and os.path.splitext(os.path.basename(c))[0].strip() == old_stem.strip():
                    dst = os.path.join(os.path.dirname(c), stem + os.path.splitext(c)[1])
                    if not os.path.exists(dst):
                        try:
                            os.rename(c, dst)
                        except OSError:
                            pass
            self.say(f"处理重名:{v.title} → {stem}")
            n += 1
        if n:
            self._load_tree()

    def _confirm(self, title: str, text: str, yes: str) -> bool:
        box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.NoButton, self)
        b_yes = box.addButton(yes, QMessageBox.ButtonRole.YesRole)
        b_no = box.addButton("先不", QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(b_no)
        box.setEscapeButton(b_no)
        box.exec()
        return box.clickedButton() is b_yes

    def edu_delete(self):
        """按 Delete(用户 2026-11-03):选中的没发的视频连同名封面挪进旁边的「重复删除」文件夹(网络盘没有回收站,挪走不真删)。"""
        from qe import dupname
        if self.batch_id or (self.worker and self.worker.isRunning()):
            return
        sel = sorted({ix.row() for ix in self.table.selectedIndexes()})
        rows = [r for r in sel if r < len(self.videos) and not self.rec.status_of(self.videos[r].path)]
        if not rows:
            if sel:
                QMessageBox.information(self, "删除", "选中的都已经发了 / 摆了,不能这样删。")
            return
        names = "\n".join(f" · {self.videos[r].title[:30]}" for r in rows[:6]) + ("\n …" if len(rows) > 6 else "")
        if not self._confirm("删除", f"删掉这 {len(rows)} 条视频(连同名封面)?\n\n{names}\n\n"
                             "挪进同一个文件夹下面的「重复删除」文件夹,软件不再读它们;删错了去那里拿回来。", "删掉"):
            return
        n = 0
        for r in rows:
            v = self.videos[r]
            try:
                dupname.trash(v.path, covers=(v.png, v.jpg, v.vpng))
                n += 1
            except OSError as e:
                self.say(f"「{v.title[:24]}」删不掉:{e.strerror or e}")
        self.say(f"删了 {n} 条(挪进了「重复删除」文件夹)")
        self._load_tree()

    def set_title_ad_ok(self, ok: bool):
        """标题有广告词的:人剪好了 / 看过不是广告 → 能摆(按 号 + 标题 记,剪完视频文件变了也认得)。"""
        from qe import titleclean
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        rows = [r for r in rows if r < len(self.videos) and titleclean.ad_words(self.videos[r].title)]
        for r in rows:
            v = self.videos[r]
            titleclean.store().set(v.account, v.title, ok)
            self._fill_row(r)
        if rows:
            self.say(f"{len(rows)} 条标题有广告词的标成" + ("「剪好了,能摆」" if ok else "「还没剪,先不摆」"))
        self._update_sum()

    def set_wm_ok(self, ok: bool):
        from qe import wmstore
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        rows = [r for r in rows if r < len(self.videos) and (self.videos[r].wm or {}).get("hits")]
        for r in rows:
            v = self.videos[r]
            wmstore.set_ok(v.path, ok)
            v.wm["ok"] = ok
            self._fill_row(r)
        if rows:
            self.say(f"{len(rows)} 条标成" + ("「没水印,能摆」" if ok else "「有水印,先不摆」"))

    def _tree_menu(self, pos):
        it = self.tree.itemAt(pos)
        if it is None:
            return
        self.tree.setCurrentItem(it)
        m = QMenu(self)
        m.addAction("打开这个文件夹", lambda: self.reveal(self._cur_dir()))
        acc = it.text(0) if it.parent() is None else (it.data(0, Qt.ItemDataRole.UserRole + 1) or "")
        if acc and plan.quota_of(self.st, acc):
            m.addSeparator()
            m.addAction(f"「{acc}」今天临时多发几条…(今天规定 {plan.quota_on(self.st, acc)} 条)", lambda: self.add_extra(acc))
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def add_extra(self, acc: str, n: int | None = None) -> int:
        """今天临时多发几条(用户 2026-10-23「今天 50 条发满了,临时又要多发 5 条」):
        16 个号的交给接口页;教育号:今天上限加 n,明天文件夹里挪 n 条回今天的(文件夹结构不变)。返回挪回来几条。"""
        if acc not in {a["name"] for a in self.st["accounts"]}:
            return self.api_tab.add_extra_today(acc, n)
        if self.worker and self.worker.isRunning():
            return 0
        if n is None:
            from PySide6.QtWidgets import QInputDialog
            n, ok = QInputDialog.getInt(self, "今天临时多发", f"「{acc}」今天规定 {plan.quota_on(self.st, acc)} 条,临时再多发几条?\n"
                                        "(只管今天,明天还是原来的条数;已经挪到明天文件夹的,挪这么多条回今天的文件夹)", 5, 1, 500, 1)
            if not ok:
                return 0
        total = plan.add_extra(self.st, acc, n)
        moved = self._edu_pull_back(acc, n)
        self.say(f"「{acc}」今天临时多发 {total} 条(今天一共 {plan.quota_on(self.st, acc)} 条)" +
                 (f";从明天的文件夹挪回 {moved} 条" if moved else ""))
        self._load_dates()
        return moved

    def _edu_pull_back(self, acc: str, n: int) -> int:
        """教育号:明天日期文件夹里这个号最前面 n 条(连同封面)挪回今天的日期文件夹,里面的文件夹结构不变(和挪到明天反过来)。"""
        root = self.st["material_root"]
        tmr = plan.tomorrow_folder()
        today_md = f"{bj_now().month}.{bj_now().day}"
        today_dir = next((os.path.join(root, d) for d in F.list_dates(root) if F.day_of(d) == today_md), os.path.join(root, today_md))
        tmr_dir = os.path.join(root, tmr)
        moved = 0
        for d in F.account_dirs(root, tmr, self.st).get(acc, []):
            if not os.path.normcase(d).startswith(os.path.normcase(tmr_dir) + os.sep):
                continue                                   # 影视号自己的文件夹(不在素材文件夹的日期下面):不挪
            vids = sorted(F.scan_account(d, acc, tmr), key=lambda x: x.title)
            for v in vids:
                if moved >= n:
                    return moved
                if self.rec.status_of(v.path) or not os.path.isfile(v.path):
                    continue
                try:
                    for f in [v.path] + [p for p in (v.png, v.jpg, v.vpng) if p and os.path.isfile(p)
                                         and os.path.normcase(p).startswith(os.path.normcase(tmr_dir) + os.sep)]:
                        rel = os.path.relpath(f, tmr_dir)
                        plan.move_noclobber(f, os.path.join(today_dir, os.path.dirname(rel)))
                    moved += 1
                except OSError as e:
                    self.say(f"⚠「{v.title[:24]}」挪不回今天的文件夹:{e}")
        return moved

    def mark_manual(self):
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        vids = [self.videos[r] for r in rows if self.rec.status_of(self.videos[r].path) != "已发"]
        if not vids:
            QMessageBox.information(self, "标成已发", "先在列表里选中你手动发了的那几条(已经是「已发」的不用选)。")
            return
        if not self._ask("标成已发", f"这 {len(vids)} 条你已经在罐头里手动发了?\n\n"
                         + "\n".join(f"· {v.title[:30]}" for v in vids[:8]), "标成已发", "先不"):
            return
        try:
            for v in vids:
                self.rec.manual_published(v)
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        self.say(f"记下:{len(vids)} 条是你手动发的")
        for r in rows:
            self._fill_row(r)
        self._update_sum()
        self._update_tree_counts()

    def _sent_sel(self) -> list:
        """选中的里面记成「已发」的视频。"""
        rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        return [self.videos[r] for r in rows if r < len(self.videos) and self.rec.status_of(self.videos[r].path) == "已发"]

    def unmark_sent(self):
        """右键「不算已发」(用户 2026-11-09:「我按错了 没发没发…居然还不能弄回来」):选中的已发改回还没发。
        只改软件里的记录,不挪文件、不碰平台;因为发够条数「留到明天」的,现在不够了就放回来能摆。"""
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, "不算已发", "正在摆,摆完再改。")
            return
        vids = self._sent_sel()
        if not vids:
            QMessageBox.information(self, "不算已发", "先在列表里选中按错了的那几条(绿的「已发」)。")
            return
        if not self._ask("不算已发", f"这 {len(vids)} 条其实没发?\n\n" + "\n".join(f"· {v.title[:30]}" for v in vids[:8]) +
                         ("\n…" if len(vids) > 8 else "") + "\n\n改回「还没发」:之后还会摆它们,每天的已发数也跟着减。"
                         "只改软件里的记录,不动文件、不碰企鹅号。", "改回还没发", "先不", default_no=True):
            return
        try:
            n = sum(1 for v in vids if self.rec.undo_sent(v.path))
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        back = self._after_status_change({v.account for v in vids})
        self.say(f"改回还没发:{n} 条(按错了标成已发的)" + (f";留到明天的 {back} 条放回来了" if back else ""))

    def _after_status_change(self, accs: set) -> int:
        """改过已发 / 没发以后:因为发够条数「留到明天」的,现在不够了就放回来能摆;整页刷新。返回放回来几条。"""
        back = 0
        for v in self.videos:
            if v.account in accs and self.row_note.get(v.path) == "留到明天" and self._edu_left(v.account) != 0:
                self.row_note.pop(v.path, None)
                if (v.skip or "").startswith("这天发够规定条数了"):
                    v.skip = ""
                back += 1
        for i in range(len(self.videos)):
            self._fill_row(i)
        self._update_sum()
        self._update_tree_counts()
        return back

    def _update_check_qq_btn(self):
        """查罐头状态按钮跟着选中走：选了几条就查几条，没选则查当前这批或列表全部。"""
        if not hasattr(self, "b_check_qq"):
            return
        running = bool(self.worker and self.worker.isRunning())
        sel = sorted({ix.row() for ix in self.table.selectedIndexes() if ix.row() < len(self.videos)})
        if sel:
            self.b_check_qq.setText(f"查罐头状态({len(sel)}条)")
            self.b_check_qq.setEnabled(not running)
        elif self.batch_id and self.batch_videos:
            self.b_check_qq.setText(f"查罐头状态(这批{len(self.batch_videos)}条)")
            self.b_check_qq.setEnabled(not running)
        elif self.videos:
            self.b_check_qq.setText(f"查罐头状态(全部{len(self.videos)}条)")
            self.b_check_qq.setEnabled(not running)
        else:
            self.b_check_qq.setText("查罐头状态")
            self.b_check_qq.setEnabled(False)

    def check_on_qq(self, rows: list[int] | None = None):
        """「查罐头状态」/ 右键「去企鹅号查选中的」:通过创作罐头实时查选中的视频是否上传（含已发布/审核中/加工中/定时/草稿/发布页待发布）。"""
        from qe import titleclean
        from gui.vcheck_dialog import VCheckDialog
        if rows is not None:
            vids = [self.videos[r] for r in rows if r < len(self.videos)]
        else:
            sel = sorted({ix.row() for ix in self.table.selectedIndexes() if ix.row() < len(self.videos)})
            if sel:
                vids = [self.videos[r] for r in sel]
            elif self.batch_id and self.batch_videos:
                vids = list(self.batch_videos)
            else:
                vids = list(self.videos)
        if not vids:
            QMessageBox.information(self, "查罐头状态", "列表里现在没有视频，先在左边勾上员工。")
            return
        items, today = [], bj_now().strftime("%Y-%m-%d")
        for k, v in enumerate(vids):
            row = self.rec.sent_row(v.path)
            st = self.rec.status_of(v.path)
            alt = titleclean.clean(v.title)
            items.append({
                "i": k, "title": v.title, "alts": [alt] if alt else [], "account": v.account,
                "sent_day": (str(row.get("published_at") or "")[:10] or today) if row else "",
                "staged": (st == "摆好"),
            })
        d = VCheckDialog(self.rec, vids, items, today, self)
        d.exec()
        if d.changed:
            if self.batch_id:
                try:
                    left = self.rec.ready_in_batch(self.batch_id)
                except LanError:
                    left = 1
                if left == 0:
                    self._yellow_stop = False
                    self.batch_id = ""
            back = self._after_status_change({v.account for v in vids})
            self._refresh_buttons()
            self.say("去罐头查完已同步记录" + (f";留到明天的 {back} 条放回来了" if back else ""))

    def preview_cover(self, row: int | None = None):
        """封面预览:看软件选的、拖框改。"""
        if self.cover_worker and self.cover_worker.isRunning():
            QMessageBox.information(self, "封面预览", "封面还在认人,等几秒再看。")
            return
        if not self.videos:
            QMessageBox.information(self, "封面预览", "先在左边勾上员工。")
            return
        if row is None:
            sel = sorted({ix.row() for ix in self.table.selectedIndexes()})
            row = sel[0] if sel else 0
        from gui.cover_dialog import CoverDialog
        d = CoverDialog(self.videos, row, self.adj, self)
        d.changed.connect(self._fill_row)
        d.exec()

    # ---------------- 一批 ----------------
    def _refresh_buttons(self):
        running = bool(self.worker and self.worker.isRunning())
        waiting = bool(self.batch_id) and not running
        yellow = waiting and getattr(self, "_yellow_stop", False)
        for b, main in ((self.b_go, not waiting), (self.b_sent, waiting and not yellow)):
            if (b.objectName() == "primary") != main:
                b.setObjectName("primary" if main else "")
                b.style().unpolish(b)
                b.style().polish(b)
        if running:
            self.hint.setText("正在摆…摆的时候别在罐头里切到别的号。要停就点「停」。")
        elif waiting:
            try:
                n = self.rec.ready_in_batch(self.batch_id)
            except LanError:
                n = len(self.batch_videos)
            acc = self.batch_videos[0].account if self.batch_videos else ""
            self.hint.setText(f"「{acc}」这批 {n} 条摆好了 → 去罐头里检查,点「发布 → 全部发布」→ 回来点「这批发好了」"
                              "(不确定哪几条发上了点「去后台核对这批」；不要了就删掉点「这批不要了」)")
        else:
            self.hint.setText("")
        # 大按钮那排只露现在该点的:平时「摆下一批」;摆好了「这批发好了 / 去后台核对这批 / 这批不要了」;摆的时候「停」
        self.b_go.setVisible(not waiting)
        self.b_check_batch.setVisible(bool(self.batch_id))
        self.b_sent.setVisible(bool(self.batch_id))
        self.b_drop.setVisible(bool(self.batch_id))
        self.b_pubgo.setVisible(yellow)
        self.b_stop.setVisible(running)
        # 审查 16:摆的时候 / 摆好等确认时底栏只留要点的,「查水印 / 模糊水印 / 封面都看过了」先藏起来
        for b in (self.b_wm, self.b_blur, self.b_allok, self.b_review, self.b_draft):
            b.setVisible(not running and not waiting)
        self.b_recheck.setEnabled(not running and not self.batch_id)
        self.b_go.setEnabled(not running and not self.batch_id)
        self.b_stop.setEnabled(running)
        self.b_check_batch.setEnabled(not running and bool(self.batch_id))
        self.b_sent.setEnabled(not running and bool(self.batch_id))
        self.b_drop.setEnabled(not running and bool(self.batch_id))
        self.b_move.setEnabled(not running and bool(self.c_date.currentData()))
        self.c_date.setEnabled(not running)
        self.b_refresh.setEnabled(not running)          # 摆的时候不许刷新(会换掉中间的列表)
        self.tree.setEnabled(not running)
        if hasattr(self, "lab_scope"):
            self._update_scope()
        self._update_check_qq_btn()
        self._edu_hero()

    def _edu_hero(self):
        """教育号页的大字:现在该干什么。"""
        if not hasattr(self, "hero"):
            return
        running = bool(self.worker and self.worker.isRunning())
        n = len(self.videos)
        st = [self.rec.status_of(v.path) for v in self.videos]
        counts = f"勾上 {n} 条 · 已发 {st.count('已发')} · {READY} {st.count('摆好')} · 还没发 {st.count('')}" if n else ""
        if running:
            big, sub, tone = "正在摆…", "摆的时候别在罐头里切到别的号。要停就点「停」。", ""
            if self._unattended:
                big = "正在自己摆、自己发…"
        elif self.batch_id:
            try:
                nb = self.rec.ready_in_batch(self.batch_id)
            except LanError:
                nb = len(self.batch_videos)
            acc = self.batch_account()
            big, tone = (f"「{acc}」这批 {nb} 条摆好了" if acc else f"这批 {nb} 条摆好了"), "good"
            sub = "去罐头里检查,点「发布 → 全部发布」→ 回来点「这批发好了」(罐头中途断了不确定发没发上,点「去后台核对这批」)"
            if getattr(self, "_yellow_stop", False):
                ny = sum(1 for v in self.batch_videos if v.warn)
                big, tone = f"「{acc}」这批摆好了,{ny} 条封面标黄" if ny else big, "warn"
                sub = "看过没问题就点「封面看过了,接着自动发布」,软件自己点发布、接着摆下一批;要改就去罐头里改好再点"
        elif not self.c_date.currentData():
            big, sub, tone = "先选要发哪天的", PICK_DAY, ""
        elif not n:
            big, sub, tone = "勾上要发的员工", PICK_EMP, ""
        else:
            acc, vids = self.next_batch()
            if vids:
                big, tone = f"下一步:摆「{acc}」{len(vids)} 条", ""
                sub = "摆好停在发布前,发布你自己点 · " + counts
                left = self._edu_left(acc)
                if left is not None:
                    sub += f" · 「{acc}」今天还能发 {left} 条"
            elif st.count("") == 0:
                big, sub, tone = "勾上的都发了 √", counts, "good"
            else:
                big, sub, tone = "勾上的都不能摆", "看列表里的状态(鼠标放上去看为什么)· " + counts, "warn"
        self.hero.set(big, sub, tone)

    def next_batch(self) -> tuple[str, list]:
        """下一批:勾上的里面还没发 / 没摆的,同一个号的前 10 条(一批只能是一个号)。
        用户 2026-10-20:每个号最多发到这天的规定条数(家长小天地 54 / 家长研习空间 102),最后一批只摆差的那几条。"""
        todo = self._todo()
        if not todo:
            return "", []
        acc = todo[0].account
        n = max(1, min(10, int(self.st.get("batch_size", 10) or 10)))
        left = self._edu_left(acc)
        if left is not None:
            n = min(n, left)
        return acc, [v for v in todo if v.account == acc][:n]

    def _quota_day(self) -> str:
        """闸按哪天算:罐头定时发到哪天就算哪天,平时算今天(北京时间)。"""
        at = getattr(self, "_sched_at", "") if self._unattended else ""
        return at[:10] if at else plan.today()

    def _edu_left(self, acc: str) -> int | None:
        """这个号这天还能发几条(已经发出去的 / 罐头定时定到这天的都算);不限 = None。"""
        return plan.left_today(self.rec, self.st, acc, self._quota_day())

    def _edu_spill(self) -> int:
        """这天发够规定条数的号:勾上的里面它还没发的视频(连同封面)挪到明天的日期文件夹,文件夹结构不变
        (小学生教育\10.20\小天地\张\a.mp4 → 小学生教育\10.21\小天地\张\a.mp4)。返回挪了几条。"""
        if self.worker and self.worker.isRunning() or self.batch_id:
            return 0
        root = os.path.normcase(os.path.normpath(self.st["material_root"]))
        tmr = plan.tomorrow_folder()
        n, kept, accs = 0, 0, set()
        for v in self.videos:
            if self.rec.status_of(v.path) or self.row_note.get(v.path, "").startswith(("挪到明天", "留到明天")) or not os.path.isfile(v.path):
                continue
            if self._edu_left(v.account) != 0:
                continue
            if F.in_flat(v.path, self.st):             # 号文件夹里没有日期(11-05 起):不用挪,留着明天接着发
                kept += 1
                accs.add(v.account)
                v.skip = "这天发够规定条数了,留到明天"
                self.row_note[v.path] = "留到明天"
                self._fill_row(self.videos.index(v))
                continue
            day_dir = os.path.dirname(v.path)
            while day_dir and os.path.normcase(os.path.dirname(day_dir)) != root and os.path.dirname(day_dir) != day_dir:
                day_dir = os.path.dirname(day_dir)
            if os.path.normcase(os.path.dirname(day_dir)) != root:
                continue                               # 不在素材文件夹的日期文件夹下面:不动
            dst_root = os.path.join(self.st["material_root"], tmr)
            try:
                for f in [v.path] + [p for p in (v.png, v.jpg, v.vpng) if p and os.path.isfile(p)
                                     and os.path.normcase(p).startswith(os.path.normcase(day_dir) + os.sep)]:
                    rel = os.path.relpath(f, day_dir)
                    plan.move_noclobber(f, os.path.join(dst_root, os.path.dirname(rel)))
            except OSError as e:
                self.say(f"⚠「{v.title[:24]}」挪不到明天的文件夹:{e}")
                continue
            n += 1
            accs.add(v.account)
            v.skip = f"这天发够规定条数了,挪到明天({tmr})"
            self.row_note[v.path] = f"挪到明天({tmr})"
            if v in self.videos:
                self._fill_row(self.videos.index(v))
        if n or kept:
            self.say(f"{'、'.join(sorted(accs))} 这天发够规定条数了:还没发的 " +
                     "、".join(x for x in (f"{n} 条挪到了明天的文件夹 {tmr}" if n else "", f"{kept} 条留在号文件夹里明天接着发" if kept else "") if x))
            self._update_scope()
        return n + kept

    def _edu_short(self) -> str:
        """勾上的号里这天还没发够、又没得摆了的:「家长小天地 还差 3 条」(不能少发:素材不够要说)。"""
        out = []
        for acc in sorted({v.account for v in self.videos}):
            left = self._edu_left(acc)
            if left:
                out.append(f"{acc} 还差 {left} 条")
        return "、".join(out)

    def _todo(self) -> list:
        """勾上的里面能摆、还没发 / 没摆的。"""
        from qe import wmstore
        todo = [v for v in self.videos if not self.rec.status_of(v.path) and (v.cover_kind or v.cover_why) and v.cover
                and not v.skip                        # 同号同名 / 0 字节 / 发过同名的不摆(表里写着为什么)
                and not wmstore.blocks(v.wm)]         # 查到水印、人还没说没问题的不摆
        from qe import titleclean                     # 标题有广告词的(视频里八成有广告):人右键「剪好了」才摆
        todo = [v for v in todo if not self._title_block(v)]
        if self._unattended:                          # 定时发布:还标黄的(人没看过)、这一轮跳过的不摆
            todo = [v for v in todo if not v.warn and v.path not in self._sched_skip]
        full = {a for a in {v.account for v in todo} if self._edu_left(a) == 0}     # 这天发够规定条数的号不再摆(用户 2026-10-20)
        return [v for v in todo if v.account not in full]

    def _ask(self, title: str, text: str, yes: str, no: str, default_no: bool = False, head: str = "",
             danger: bool = False, slide: bool = False) -> bool:
        import gui.api_tab as A                       # 中文动词按钮的确认框(和接口页同一个);head = 第一行红字
        return A.ask(self, title, text, yes, no, default_no=default_no, head=head, danger=danger, slide=slide)

    def _ask_yellow(self, n: int, how: dict) -> bool:
        """A:勾了「摆好后自动点发布」、勾上的员工里有标黄的封面 → 问一次。True = 都看过了(去黄,一路自动发);
        how["stop"] = 还没看(照旧,有标黄的那批停下来叫人);都不是 = 先不摆。"""
        import gui.api_tab as A
        return A.ask(self, "摆下一批", f"勾上的员工里有 {n} 条封面标黄(软件拿不准框得对不对)。\n\n"
                                    "都在「预览封面」里看过、没问题了吗?\n"
                                    "· 都看过了:它们不再标黄,这次一路自动发到底,中间不再停\n"
                                    "· 还没看:照旧摆,摆到有标黄的那批就停下来叫你",
                     "都看过了,一路自动发", "先不摆", extra="还没看,停下来叫我", on_extra=lambda: how.update(stop=True),
                     default_no=True, danger=True)        # 会真发出去:回车 = 先不摆(新员工试用 2026-10-21)

    def continue_publish(self):
        """B:这批因为封面标黄停下来了,人看过了 → 软件在罐头里点「全部发布」,然后接着摆下一批。"""
        if not self.batch_id or (self.worker and self.worker.isRunning()):
            return
        vids = list(self.batch_videos)
        acc = vids[0].account if vids else ""
        ylw = [v for v in vids if v.warn]
        if not self._ask("接着自动发布", f"「{acc}」这批 {len(vids)} 条已经摆好了" + (f",其中 {len(ylw)} 条封面标黄" if ylw else "") + "。\n\n"
                         "封面都看过了、没问题?点「看过了,发布」以后软件在罐头里点「全部发布」,"
                         + ("然后接着摆下一批。" if self.k_auto.isChecked() else "发完就停。"),
                         "看过了,发布", "先不", default_no=True, head="这次会自动点发布:马上发出去(不是定时)", danger=True):
            return
        self._mark_covers_ok(ylw)
        self._yellow_stop = False
        shots = str(data_dir() / "截图" / bj_str()[:10])
        self.worker = BatchWorker(acc, vids, shots, self, auto_publish=True, publish_only=True)
        self.worker.log.connect(self.say)
        self.worker.finished_batch.connect(self._batch_done)
        self.worker.start()
        self.say(f"封面看过了:软件在罐头里给「{acc}」这批点「全部发布」…")
        self._refresh_buttons()

    def _nothing_left(self) -> str:
        """没有能摆的了:前面先写发够规定条数的号 / 没发够的号(用户 2026-10-20:不能多发也不能少发),再写别的原因。"""
        full = [a for a in sorted({v.account for v in self.videos}) if self._edu_left(a) == 0]
        short = self._edu_short()
        head = ((f"这天发够规定条数的号:{'、'.join(full)}(还没发的挪到明天的文件夹)。\n\n" if full else "") +
                (f"⚠ 还没发够:{short}(素材不够 / 没摆成 / 不能摆,要补的话让员工再放一些)。\n\n" if short else ""))
        return head + self._nothing_left0()

    def _nothing_left0(self) -> str:
        """没有能摆的了:说清楚是真发完了,还是剩下的缺无字封面(png)。"""
        nocover = [v for v in self.videos if not self.rec.status_of(v.path) and (v.cover_kind or v.cover_why) and not v.cover]
        from qe import wmstore
        skip = [v for v in self.videos if not self.rec.status_of(v.path) and v.skip]
        tail = (f"\n\n另有 {len(skip)} 条不发:「{skip[0].title[:24]}」{skip[0].skip}" + ("等" if len(skip) > 1 else "")) if skip else ""
        wmv = [v for v in self.videos if not self.rec.status_of(v.path) and not v.skip and wmstore.blocks(v.wm)]
        if wmv:
            tail += f"\n\n有 {len(wmv)} 条查到水印没摆(标黄的),比如「{wmv[0].title[:24]}」;不是水印就右键「没水印,能摆」。"
        from qe import titleclean
        tad = [v for v in self.videos if not self.rec.status_of(v.path) and not v.skip and self._title_block(v)]
        if tad:
            tail += (f"\n\n有 {len(tad)} 条先不摆({self._title_block(tad[0])}),比如「{tad[0].title[:24]}」;"
                     "处理好或右键「…能摆」后再摆。")
        if nocover:
            return (f"能摆的都摆完了,但还有 {len(nocover)} 条没有无字封面(png),没摆,比如「{nocover[0].title[:24]}」。\n\n"
                    "让员工补上 png 以后点「刷新」再摆。" + tail)
        if tail:
            return "能摆的都摆完了,剩下的这次不摆:" + tail
        return "勾上的员工都发完了(或者都摆好了等你确认)。"

    def _auto_toggled(self, on: bool):
        if on:
            self.say("已勾上:摆好后软件自己点「全部发布」,接着摆下一批(有问题会停下来叫你)")

    def start_batch(self, chained: bool = False):
        try:
            if hasattr(self.rec, "sync_now"):
                self.rec.sync_now(strict=True)
        except LanError as e:
            if self._unattended:
                self._sched_finish(f"连不上主机,定时发布先停下:{e}")
            else:
                QMessageBox.warning(self, "连不上主机", f"{e}\n\n为防止两台电脑重发或超发,先不摆。")
            return
        if not self._unattended and not chained:        # 审查 10:没勾员工原来说「都发完了」,人以为发完了
            if not self.c_date.currentData():
                QMessageBox.information(self, "摆下一批", PICK_DAY + ",再勾上员工。")
                return
            if not self.checked_dirs():
                QMessageBox.information(self, "摆下一批", "你还没勾员工:先在左边勾上要发的员工(可以勾好几个),再点「摆下一批」。")
                return
        busy = ("还在查水印,查完再摆(或者点「停查水印」)。" if self.wm_worker and self.wm_worker.isRunning() else
                "还在糊水印,糊完再摆。" if getattr(self, "blur_worker", None) and self.blur_worker.isRunning() else
                "还在剪结尾,剪完再摆。" if getattr(self, "outro_worker", None) and self.outro_worker.isRunning() else
                "封面还在认人,等几秒再点。" if self.cover_worker and self.cover_worker.isRunning() else
                "AI 还在看封面(第二轮),等一会儿再点。" if self.ai_worker and self.ai_worker.isRunning() else "")
        if busy:
            if self._unattended:                       # 定时发布:等一会儿再来,不弹框
                from PySide6.QtCore import QTimer
                QTimer.singleShot(5000, lambda: self._unattended and self.start_batch(chained=True))
            else:
                QMessageBox.information(self, "企鹅号发布助手", busy)
            return
        if not chained and not self._unattended:
            self._edu_spill()                          # 发够规定条数的号:还没发的先挪到明天
        acc, vids = self.next_batch()
        if not vids:
            if self._unattended:
                self._sched_finish()
            else:
                QMessageBox.information(self, "企鹅号发布助手", self._nothing_left())
            return
        # 列表是打开 / 刷新时翻的(缓存):员工后来改了名 / 挪走了,罐头里会传个不存在的文件 → 先挡下来叫人刷新
        gone = [v for v in vids if not os.path.isfile(v.path)]
        if gone and self._unattended:                 # 定时发布:找不到的跳过,接着摆别的
            for v in gone:
                self._sched_skip.add(v.path)
                self.say(f"⚠ 视频文件找不到了(员工改名 / 挪走了?),跳过:「{v.title[:30]}」")
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda: self._unattended and self.start_batch(chained=True))
            return
        if gone:
            QMessageBox.information(self, "企鹅号发布助手",
                                    f"这批里有 {len(gone)} 条视频文件找不到了(员工改名 / 挪走了?),比如「{gone[0].title[:24]}」。\n\n"
                                    "点「刷新」重新读一遍文件夹再摆。")
            return
        if self.k_auto.isChecked() and not chained and not self._unattended:
            # 用户 2026-10-19:不定时的时候标黄的去不掉,每批都停下来叫我手动发 → 开始前问一次(和定时那边一样)
            ylw = [v for v in self.videos if v.warn and v.cover and not self.rec.status_of(v.path) and not v.skip]
            if ylw:
                how = {}
                yes = self._ask_yellow(len(ylw), how)
                if how.get("stop"):
                    pass                                    # 还没看:照旧,有标黄的那批停下来叫人
                elif not yes:
                    return
                else:
                    self._mark_covers_ok(ylw)
        warn = [v for v in vids if v.warn]
        # 没有无字封面(png)的不摆,跳过(审查:原来一条没 png 就挡住这个号后面所有的)
        nocover = [v for v in self.videos if not self.rec.status_of(v.path) and (v.cover_kind or v.cover_why) and not v.cover]
        msg = f"在罐头里给「{acc}」摆 {len(vids)} 条:\n\n" + "\n".join(f"· {v.title[:30]}" for v in vids)
        if nocover:
            msg += (f"\n\n另有 {len(nocover)} 条没有无字封面(png)先跳过,比如「{nocover[0].title[:24]}」"
                    "(jpg 有字不能用,让员工补上 png)。")
        skip = [v for v in self.videos if not self.rec.status_of(v.path) and v.skip]
        if skip:
            msg += f"\n\n另有 {len(skip)} 条不发(同号同名 / 坏文件 / 发过同名的),比如「{skip[0].title[:24]}」:{skip[0].skip}。"
        if warn:
            msg += f"\n\n其中 {len(warn)} 条封面标黄,建议先点「预览封面」看一眼。"
        todo_chk = checkline.unchecked_text([self._check_pair(v) for v in vids]) if self.SHARP_CHECK else ""
        if todo_chk:
            msg += "\n\n" + todo_chk
        auto = self.k_auto.isChecked()
        msg += ("\n\n摆好后软件自己点「全部发布」,接着摆下一批(有标黄 / 没摆好的会停下来叫你)。" if auto else
                "\n\n软件只摆好,不点发布。") + "摆的时候别在罐头里切到别的号。开始吗?"
        if not chained and not self._ask("摆下一批", msg, "开始摆,并自动发布" if auto else "开始摆", "先不",
                                         head="这次会自动点发布:摆好就马上发出去(不是定时)" if auto else "",
                                         default_no=auto, danger=auto, slide=auto):   # 自动点发布 = 真发:回车 = 先不(新员工试用 2026-10-21)
            return
        if chained:
            if (self.c_date.currentData(), sorted(self.checked_dirs())) != getattr(self, "_chain_key", None):
                if self._unattended:                   # 没人看着:不弹框卡住,写日志、收尾(审查 B8)
                    self.say("⚠ 摆的时候有人换了日期 / 改了勾选的员工,定时发布先停下")
                    self._sched_finish("摆的时候换了日期 / 改了勾选的员工,定时发布先停下了")
                    return
                QMessageBox.information(self, "自动发布停下了", "摆的时候换了日期 / 改了勾选的员工,自动连发先停下。\n\n"
                                                              "要接着发,确认一下日期和员工,再点「摆下一批」。")
                return
        else:
            self._chain_key = (self.c_date.currentData(), sorted(self.checked_dirs()))
            self._chain_stop = False                   # 人自己点「摆下一批」:之前点过的「停」不算了
        self.batch_id = f"{acc}-{bj_str().replace(' ', '_').replace(':', '')}"
        self.batch_videos = vids
        self._batch_acc = acc
        shots = str(data_dir() / "截图" / bj_str()[:10])
        self.worker = BatchWorker(acc, vids, shots, self, auto_publish=self.k_auto.isChecked(), unattended=self._unattended,
                                  sched_at=getattr(self, "_sched_at", "") if self._unattended else "")
        self.worker.log.connect(self.say)
        self.worker.one.connect(self._one_done)
        self.worker.finished_batch.connect(self._batch_done)
        self.worker.start()
        for v in vids:                                # 这批的行先写「上传中」:罐头先把整批视频传完,再一条条弄封面
            self.row_note[v.path] = WAIT_NOTE            # (用户:一直「排队中」以为卡住了,其实在传)
            if v in self.videos:
                self._fill_row(self.videos.index(v))
        self.say(f"开始给「{acc}」摆 {len(vids)} 条:" + (
            "极速直发中（大文件优先 + 8MB 分片并发上传 + 0.1 秒本地裁 4 图直交企鹅号）…"
            if getattr(self.worker, "direct", False) else
            "视频传上去后马上边传边提前填封面和声明，传完自动复检…"
        ))
        self._refresh_buttons()

    def start_draft_test(self):
        """只存草稿箱测试（走极速直发通道，绝不发布也不记已发）：选了视频只测选中的，没选测下一批。"""
        if self.worker and self.worker.isRunning() or self.batch_id:
            QMessageBox.information(self, "存草稿测试", "正在处理上一批，等弄完再试。")
            return
        if not self.c_date.currentData():
            QMessageBox.information(self, "存草稿测试", PICK_DAY + ",再勾上员工。")
            return
        sel_rows = sorted({ix.row() for ix in self.table.selectedIndexes()})
        if sel_rows:
            vids = [self.videos[r] for r in sel_rows if r < len(self.videos) and self.videos[r].cover and os.path.isfile(self.videos[r].path)]
            if not vids:
                QMessageBox.information(self, "存草稿测试", "选中的视频没有可用无字封面(.png)或文件不存在。")
                return
            acc = vids[0].account
            vids = [v for v in vids if v.account == acc]
        else:
            acc, vids = self.next_batch()
            if not vids:
                QMessageBox.information(self, "存草稿测试", self._nothing_left())
                return
        msg = (f"把「{acc}」这 {len(vids)} 条视频走极速通道存进企鹅号【草稿箱】（绝不发布，也不记已发）:\n\n"
               + "\n".join(f"· {v.title[:32]}" for v in vids[:10])
               + (f"\n… 共 {len(vids)} 条" if len(vids) > 10 else "")
               + "\n\n开始存草稿测试吗?")
        if not self._ask("存草稿测试", msg, "开始存草稿", "先不"):
            return
        self.batch_id = ""
        self.batch_videos = vids
        self._batch_acc = acc
        shots = str(data_dir() / "截图" / bj_str()[:10])
        self.worker = BatchWorker(acc, vids, shots, self, auto_publish=False, unattended=False)
        self.worker.direct = True
        self.worker.draft_only = True
        self.worker.log.connect(self.say)
        self.worker.one.connect(self._one_done)
        self.worker.finished_batch.connect(self._batch_done)
        self.worker.start()
        for v in vids:
            self.row_note[v.path] = "极速存草稿中…"
            if v in self.videos:
                self._fill_row(self.videos.index(v))
        self.say(f"开始极速存草稿测试「{acc}」{len(vids)} 条（绝不发布）…")
        self._refresh_buttons()

    def stop_batch(self):
        self._chain_stop = True                         # 自动接着摆的那 3 秒里点了停:不再接着摆
        if self.worker:
            self.worker.stop()
            self.say("正在停…")

    def _one_done(self, v, ok, why):
        try:
            if ok and str(why).startswith("DRAFT:"):
                aid = str(why)[6:]
                self.row_note[v.path] = f"已存草稿({aid})"
            elif ok and str(why).startswith("DIRECT:"):
                raw = str(why)[7:]
                aid, _, vid = raw.partition("|")
                at = getattr(self, "_sched_at", "") if self._unattended else ""
                note = f"极速直发 article_id={aid} vid={vid}" + (f"(定时 {at})" if at else "")
                self.rec.manual_published(v, note=note, at=(f"{at}:00" if at else ""))
                self.row_note.pop(v.path, None)
            elif ok:
                self.rec.prepared(v, self.batch_id)
                self.row_note.pop(v.path, None)
            else:
                if not getattr(self.worker, "draft_only", False):
                    self.rec.failed(v, self.batch_id, why)
                self.row_note[v.path] = f"没成:{why}" if getattr(self.worker, "direct", False) else f"没摆成:{why}"
        except LanError as e:
            self.row_note[v.path] = f"没记上:{e}"
            if self.worker:
                self.worker.stop()
        if v in self.videos:
            self._fill_row(self.videos.index(v))
        self._update_sum()

    def _batch_done(self, res, err, pub=""):
        for v in self.batch_videos:                   # 没轮到摆的(停了 / 出错)不再写「排队中」
            if self.row_note.get(v.path) in (WAIT_NOTE, "极速存草稿中…"):
                self.row_note.pop(v.path, None)
                if v in self.videos:
                    self._fill_row(self.videos.index(v))
        ok = [x for x in (res or []) if x[1]]
        bad = [x for x in (res or []) if not x[1]]
        if pub == "draft":
            self.batch_id = ""
            summary = f"极速存草稿测试完成：成功 {len(ok)} 条" + (f"，失败 {len(bad)} 条" if bad else "")
            if err:
                summary += f"（{err}）"
            self.say(summary)
            QMessageBox.information(self, "存草稿测试", summary + "\n\n可以去企鹅号后台「草稿箱」核对封面和声明（都没发布，也没记已发）。")
            self._refresh_buttons()
            self._update_sum()
            return
        if pub == "direct_stop":
            self.batch_id = ""
            self.say(f"极速直发已手动停止：已发成 {len(ok)} 条（都已记为已发），未发 {len(bad)} 条留在原地")
            self._after_batch()
            if self._unattended:
                self._sched_finish(f"你点了「停」,定时发布停下了(已定好 {len(ok)} 条)")
                return
            self._refresh_buttons()
            self._update_sum()
            return
        try:
            ready = self.rec.ready_in_batch(self.batch_id) if self.batch_id else 0
        except LanError as e:
            ready = len(ok)
            err = err or str(e)
        if not ok and not ready:
            self.batch_id = ""                         # 一条都没摆上:不用等人确认
        if self._unattended and self._sched_batch_done(ok, bad, ready, err, pub):
            return
        if pub in ("ok", "direct_ok"):
            try:
                from qe import wecom_sheet as _ws
                _ws.schedule_auto_fill(self.st, self.rec)
            except Exception:
                pass
            if pub == "direct_ok":
                n = len(ok)
                self.say(f"极速直发完成：这批 {n} 条已发出({bj_str()})" + (f"，另有 {len(bad)} 条失败留在原地" if bad else ""))
            else:
                n = self.rec.mark_batch_published(self.batch_id)
                self.say(f"软件点了「全部发布」:这批 {n} 条发出去了({bj_str()})")
            self.batch_id = ""
            self._after_batch()
            if bad and pub == "direct_ok":
                QMessageBox.warning(self, "极速直发部分失败",
                                    f"这批成功发出 {len(ok)} 条，有 {len(bad)} 条没发成（已安全停下，未发出的留在原地）：\n"
                                    + "\n".join(f"· {v.title[:24]}:{why}" for v, _o, why in bad[:6])
                                    + "\n\n如果疑似企鹅号改接口，可在设置里关掉「教育号极速直发」退回网页点按钮。")
                return
            if self._chain_stop:                       # 摆的时候点了「停」,这批还是发完了:不再接着摆(审查 B5)
                self.say("你点了「停」,不再接着摆下一批")
            elif self.k_auto.isChecked() and self.next_batch()[1]:
                delay_ms = 500 if pub == "direct_ok" else 3000
                self.say(("0.5 秒后继续极速直发下一批…" if pub == "direct_ok" else "3 秒后摆下一批…") + "(点「停」不再继续)")
                from PySide6.QtCore import QTimer
                QTimer.singleShot(delay_ms, lambda: None if getattr(self, "_chain_stop", False) or not self.k_auto.isChecked()
                                  else self.start_batch(chained=True))
            elif self.k_auto.isChecked():
                QMessageBox.information(self, "发完了", self._nothing_left())
            return
        self._yellow_stop = bool(pub) and "标黄" in pub and not err and bool(ok) and not bad
        if pub:
            self.say(f"⚠ {pub}")
        if err:
            n_ok = max(len(ok), ready)
            self.say(f"没摆完:{err}" + (f"(已经摆好 {n_ok} 条,在罐头里看看)" if n_ok else ""))
            box = (lambda *a: None) if err == "停下了" and not n_ok else \
                QMessageBox.information if err == "停下了" else QMessageBox.warning
            box(self, "摆下一批", ("你点了「停」,停下来了。" if err == "停下了" else f"没摆完:{err}") + (
                f"\n\n已经摆好 {n_ok} 条,在罐头里看看:要发就点「发布 → 全部发布」再回来点「这批发好了」;"
                "不要就在罐头里删掉,回来点「这批不要了」。" if n_ok else ""))
        elif ok:
            text = f"「{self.batch_videos[0].account}」摆好 {len(ok)} 条。\n\n去罐头里检查,没问题就点「发布 → 全部发布」,再回来点「这批发好了」。"
            if bad:
                text += f"\n\n有 {len(bad)} 条没摆成(在罐头里也把它们的小页签关掉,或者手动弄好):\n" + "\n".join(
                    f"· {v.title[:24]}:{why}" for v, _o, why in bad[:6])
            self.say(f"摆好 {len(ok)} 条,等你在罐头里点发布")
            if pub:
                text = f"{pub}。\n\n" + text
            if self._yellow_stop:
                text += "\n\n封面看过了没问题的话,点上面的「封面看过了,接着自动发布」,软件自己点发布、接着摆下一批。"
            QMessageBox.information(self, "摆好了", text)
        self._refresh_buttons()
        self._update_sum()

    # ---------------- 定时发布(没人看着,发到完为止) ----------------
    def _sched_changed(self):
        at = getattr(self, "_sched_at", "")
        self.lab_sched.setText(("⏰ 正在摆,每批定时到 " + at[5:] + "(北京时间)…" if at else "⏰ 正在自己发…") if self._unattended else "")
        self.b_sched.setText("停下定时发布" if self._unattended else "摆好并定时发出…")

    def schedule_clicked(self):
        """教育号用罐头自带的「全部定时发布」(用户 2026-10-17):现在就一批一批摆好、每批定时到同一个点,
        到点企鹅号自己发,电脑能关。只能定 7 天以内、5 分钟一档。"""
        if self._unattended:
            if self._ask("定时发布", "正在一批一批摆、定时。停下来吗?(手上这批做完就停,已经定好的记着)", "停下", "接着弄"):
                self._chain_stop = True
                if self.worker and self.worker.isRunning():
                    self.worker.stop()
                    self.say("正在停…")
                else:
                    self._sched_finish("你让定时发布停下了")
            return
        if self.worker and self.worker.isRunning() or self.batch_id:
            QMessageBox.information(self, "定时发布", "上一批还在摆 / 摆好了没确认,弄完那批再定时。")
            return
        from gui.schedule import ask_schedule, now_str, short_at
        dates = [self.c_date.itemData(i) for i in range(1, self.c_date.count())]
        if not dates:
            QMessageBox.information(self, "定时发布", "素材文件夹里没有日期文件夹。")
            return
        while True:
            r = ask_schedule(self, "定时发布 · 教育号", dates, self.c_date.currentData() or "",
                             "用罐头自带的「全部定时发布」:点「定好了」软件就开始一批一批摆,每批都定时到这个点。\n"
                             "摆完电脑就能关,到点企鹅号自己发。只能定 7 天以内、分钟选 00 / 05 / 10 … 55。\n"
                             "还标黄的封面不发(先在「预览封面」里看好,点「封面都看过了」);没摆好的再试一次,还不行关掉不发。",
                             tip="这里的时间都是北京时间(企鹅号也按北京时间算)。",
                             head="教育号用罐头自带的定时:软件现在就一批批摆好定上,摆完电脑就能关,到点企鹅号自己发。",
                             overview=self._sched_overview)
            if not r:
                return
            at, date = r
            import datetime as _dt
            gap = (_dt.datetime.strptime(at, "%Y-%m-%d %H:%M") - _dt.datetime.strptime(now_str(), "%Y-%m-%d %H:%M")).total_seconds() / 60
            if int(at[-2:]) % 5:
                QMessageBox.information(self, "定时发布", "罐头的定时只能选 5 分钟一档:分钟要是 00、05、10 … 55。")
            elif gap < 30:
                QMessageBox.information(self, "定时发布", "至少定在半小时以后(摆一批要几分钟,太近了来不及)。")
            elif gap > 6 * 24 * 60:
                QMessageBox.information(self, "定时发布", "罐头只能定 7 天以内。")
            else:
                n, nb = self._sched_estimate(date)     # 审查 B7:批数多、定得近,后面的批摆好时已经不到 10 分钟,罐头不让定
                need = nb * 10 + 10                    # 每批大约 5~10 分钟,按 10 算,另留 10 分钟余量
                if gap >= need or self._ask(
                        "时间可能不够", f"{date} 还有大约 {n} 条没发,要摆 {nb} 批,每批 5~10 分钟,全部摆完大概要 "
                        f"{nb * 5}~{nb * 10} 分钟。\n\n现在离 {short_at(at)} 只有 {int(gap)} 分钟,后面几批可能来不及定"
                        "(罐头不让定在 10 分钟以内),来不及的就不定了。\n\n"
                        f"建议定在 {need} 分钟以后。", "照样开始", "改时间", default_no=True):
                    break
        if not self._ask("定时发布", f"现在开始摆 {date} 的(勾上这天所有员工),每批都在罐头里「全部定时发布」到\n"
                                     f"{short_at(at)}(北京时间)。\n\n摆的时候别动罐头;摆完电脑能关,到点企鹅号自己发。开始吗?",
                         "开始", "先不"):
            return
        self._sched_fire(date, at)

    def _sched_counts(self, date: str) -> dict[str, int]:
        """这天每个号还有几条没发(不算不发的)。"""
        per: dict[str, int] = {}
        try:
            for acc, dirs in F.account_dirs(self.st["material_root"], date, self.st).items():
                vs = [v for d in dirs for v in F.scan_account(d, acc, date)]
                F.mark_dups(vs, prefer=lambda v: bool(self.rec.status_of(v.path)))     # 同号同名只算一条
                per[acc] = sum(1 for v in vs if not v.skip and not self.rec.status_of(v.path))
        except OSError:
            pass
        return {k: n for k, n in per.items() if n}

    def _sched_estimate(self, date: str) -> tuple[int, int]:
        """定时前估一下:这天还有几条没发、要摆几批(一批只能一个号,每个号按「一批几条」分)。"""
        import math
        per = self._sched_counts(date)
        bs = max(1, min(10, int(self.st.get("batch_size", 10) or 10)))
        return sum(per.values()), sum(math.ceil(k / bs) for k in per.values())

    def _sched_overview(self, date: str) -> str:
        """定时框最上面的总览(审查 12):这天每个号要摆几条、几批。"""
        import math
        per = self._sched_counts(date)
        if not per:
            return "这天没有要发的视频(都发过了 / 还没有素材)"
        bs = max(1, min(10, int(self.st.get("batch_size", 10) or 10)))
        return (f"要摆 {sum(per.values())} 条(封面还标黄的不发):" +
                "、".join(f"{a} {n} 条({math.ceil(n / bs)} 批)" for a, n in per.items()))

    def all_covers_ok(self):
        vs = [v for v in self.videos if v.warn and v.cover and not self.rec.status_of(v.path)]
        if not vs:
            QMessageBox.information(self, "封面都看过了", "勾上的员工里现在没有标黄的封面。" if self.videos else "左边先勾上员工。")
            return
        if not self._ask("封面都看过了", f"勾上的员工里有 {len(vs)} 条封面标黄。\n\n都在「预览封面」里看过、调好了?点了以后它们不再标黄,"
                                        "自动发布 / 定时发布不会再为它们停下来。", "都看过了", "还没看完"):
            return
        self._mark_covers_ok(vs)

    def quick_review(self):
        """快速过封面:勾上的员工里还标黄的,一屏看完。"""
        vs = [v for v in self.videos if v.warn and v.cover and not self.rec.status_of(v.path) and not v.skip]
        if not vs:
            QMessageBox.information(self, "快速过封面", "勾上的员工里现在没有标黄的封面。" if self.videos else "左边先勾上员工。")
            return
        from gui.cover_review import QuickReview
        d = QuickReview(vs, self.adj, self)
        d.changed.connect(lambda v: v in self.videos and self._fill_row(self.videos.index(v)))
        d.exec()
        n = sum(1 for v in vs if not v.warn)
        if n:
            self.say(f"快速过封面:{n} 张标黄的封面看过了,不再标黄" + (f"(还有 {len(vs) - n} 张标黄)" if n < len(vs) else ""))
        self._update_scope()

    def _mark_covers_ok(self, vs):
        """这几条标黄的封面记成「人看过了」:不再标黄,自动发布 / 定时发布不会再为它们停下来。"""
        for v in vs:
            self.adj.set_ok(v.path, v.cover, title=v.title)
            v.warn = False
            if "人看过" not in v.cover_why:
                v.cover_why += "(人看过了)"
            if v in self.videos:
                self._fill_row(self.videos.index(v))
        if vs:
            self.say(f"{len(vs)} 条标黄的封面记成「人看过了」,不再标黄")
        self._update_scope()

    def _sched_fire(self, date: str, at: str = ""):
        """选这天、勾上所有员工、开始一批一批摆 + 自己点「全部发布」;at(北京时间)= 每批点「全部定时发布」定到这个点。"""
        if self.worker and self.worker.isRunning() or self.batch_id:
            self.say("⚠ 到点了,但上一批还在摆 / 摆好了没确认,定时发布没开始(弄完那批再点「摆下一批」)")
            return
        i = self.c_date.findData(date)
        if i < 0:
            self._load_dates()
            i = self.c_date.findData(date)
        if i < 0:
            self.say(f"⚠ 到点了,但素材里没有「{date}」这天的文件夹,定时发布没开始")
            return
        self.c_date.setCurrentIndex(i)                 # 换日期会重读;同一天也重读一遍(员工可能加了视频)
        self._load_tree()
        self.tree.blockSignals(True)
        for k in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(k)
            for j in range(top.childCount()):
                if top.child(j).data(0, Qt.ItemDataRole.UserRole + 2):     # 员工行才勾(灰的「不发」文件夹不勾)
                    top.child(j).setCheckState(0, Qt.CheckState.Checked)
        self.tree.blockSignals(False)
        self._load_videos()
        self._unattended, self._sched_skip, self._sched_tries, self._sched_at = True, set(), 0, at
        self._chain_stop = False                       # 以前点过的「停」不算(审查 B6:不清掉的话重试永远不跑、也不收尾)
        self._sched_n0 = sum(1 for v in self.videos if self.rec.status_of(v.path) == "已发")
        from gui.schedule import keep_awake
        keep_awake("定时-edu-发", True)
        self._chain_key = (self.c_date.currentData(), sorted(self.checked_dirs()))
        self._sched_changed()
        warn = [v for v in self.videos if v.warn and not self.rec.status_of(v.path)]
        self.say(f"⏰ 定时发布开始:{date},{len(self.videos)} 条" + (f"(其中 {len(warn)} 条封面还标黄,不发)" if warn else ""))
        self.start_batch(chained=True)

    def _sched_batch_done(self, ok, bad, ready, err, pub) -> bool:
        """定时发布时一批弄完:接着下一批 / 等一会儿重试 / 停下。返回 True = 这里处理完了。"""
        from PySide6.QtCore import QTimer
        for v, _o, why in bad:                        # 没摆好、已经关掉没发的:这一轮不再拿
            self._sched_skip.add(v.path)
        if pub in ("ok", "direct_ok", "none") and not err:
            if pub == "direct_ok":
                at = getattr(self, "_sched_at", "")
                n = len(ok)
                self.say((f"极速直发定时完成：这批 {n} 条已定好,{at}(北京时间)企鹅号自己发" if at else
                          f"极速直发完成：这批 {n} 条已发出({bj_str()})") + (f";{len(bad)} 条失败留在原地" if bad else ""))
            elif pub == "ok":
                at = getattr(self, "_sched_at", "")
                n = self.rec.mark_batch_published(self.batch_id, at)
                self.say((f"软件点了「全部定时发布」:这批 {n} 条定好了,{at}(北京时间)企鹅号自己发" if at else
                          f"软件点了「全部发布」:这批 {n} 条发出去了({bj_str()})") + (f";{len(bad)} 条没摆好,关掉了没发" if bad else ""))
            else:
                self.say(f"这批 {len(bad)} 条都没摆好,关掉了没发,接着下一批")
            self.batch_id = ""
            self._sched_tries = 0
            self._after_batch()
            if self._chain_stop:                       # 摆的时候点了「停」但这批照样定好了:不再接着摆(审查 B5)
                self._sched_finish("你点了「停」,定时发布停下了")
                return True
            delay_ms = 500 if pub == "direct_ok" else 3000
            self.say(("0.5 秒后继续下一批…" if pub == "direct_ok" else "3 秒后摆下一批…") + "(点「停」不再继续)")
            QTimer.singleShot(delay_ms, self._sched_next)
            return True
        if err == "停下了":                            # 人点了停
            self._sched_finish(f"你点了「停」,定时发布停下了" + (f"(罐头里还摆着 {max(len(ok), ready)} 条没发,看一眼)" if ok or ready else ""))
            return True
        if err and not ok and not ready and self._sched_tries < 2:     # 一条都没摆上(罐头没开 / 网断 …):歇 1 分钟再试
            self._sched_tries += 1
            self.say(f"⚠ 这批没摆成:{err}。1 分钟后再试(第 {self._sched_tries} 次)")
            self._after_batch()
            QTimer.singleShot(60000, self._sched_next)
            return True
        self._refresh_buttons()
        self._sched_finish(f"定时发布停下了:{pub or err}" + (f"\n\n罐头里还摆着 {max(len(ok), ready)} 条没发,看一眼:要发就点「发布 → 全部发布」"
                                                             "再回来点「这批发好了」,不要就删掉点「这批不要了」。" if self.batch_id else ""))
        return True

    def _sched_next(self):
        """定时连发:等了 3 秒 / 1 分钟以后接着摆。已经收尾了就不管;等的时候点了「停」就收尾。"""
        if not self._unattended:
            return
        if self._chain_stop:
            self._sched_finish("你点了「停」,定时发布停下了")
            return
        self.start_batch(chained=True)

    def _sched_finish(self, why: str = ""):
        """定时发布结束:why 空 = 都弄完了;有 why = 中途停下了(写清楚停在哪、还剩多少,别说「电脑可以关了」)。
        写总结,恢复让电脑睡。"""
        from gui.schedule import keep_awake
        self._edu_spill()                              # 发够规定条数的号:还没发的挪到明天(按定时定到的那天算)
        rest = self._todo() if why else []             # 本来要摆、还没摆的(要在 _unattended 关掉之前算:标黄 / 跳过的不算)
        self._unattended = False
        keep_awake("定时-edu-发", False)
        self._sched_changed()
        n = sum(1 for v in self.videos if self.rec.status_of(v.path) == "已发") - getattr(self, "_sched_n0", 0)
        left = [v for v in self.videos if not self.rec.status_of(v.path)]
        skipped = [v for v in left if v.path in self._sched_skip]
        warn = [v for v in left if v.warn and v.path not in self._sched_skip]
        at = getattr(self, "_sched_at", "")
        if not why:
            text = ("定时发布都定好了" if at else "定时发布发完了") + (
                f"\n\n这次定好了 {n} 条,{at}(北京时间)企鹅号自己发,电脑可以关了。" if at else f"\n\n这次发了 {n} 条。")
        else:                                          # 中途停下(审查 B7):别说「可以关了」
            text = why + (f"\n\n停在这里:已经定好 {n} 条({at} 北京时间企鹅号自己发)" if at else f"\n\n停在这里:已经发了 {n} 条")
            if rest:
                text += (f",还有 {len(rest)} 条没{'定' if at else '发'}(比如「{rest[0].title[:24]}」),它们不会自己发。\n"
                         "要发就再点「摆好并定时发出…」(定好的不会重摆)。")
            else:
                text += "。" + ("没有剩下要定的了。" if not self.batch_id else "")
        rest_ids = {v.path for v in rest}
        if skipped:
            text += f"\n没摆好、跳过没发的 {len(skipped)} 条:" + "".join(f"\n · {v.title[:26]}" for v in skipped[:8]) + ("\n · …" if len(skipped) > 8 else "")
        if warn:
            text += f"\n封面标黄没发的 {len(warn)} 条(先在「预览封面」里看一眼):" + "".join(f"\n · {v.title[:26]}" for v in warn[:5])
        other = [v for v in left if v not in skipped and v not in warn and v.path not in rest_ids]
        if other:
            text += f"\n\n另外 {len(other)} 条本来就不发(没无字封面 / 同名 / 查到水印 …)。"
        self.say("⏰ " + text.replace("\n", " "))
        self._sched_skip, self._sched_at = set(), ""
        self._refresh_buttons()
        QMessageBox.information(self, "定时发布", text)

    def batch_sent(self):
        if not self.batch_id:
            return
        try:
            n_ready = self.rec.ready_in_batch(self.batch_id)
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        acc = self.batch_videos[0].account if self.batch_videos else ""
        if not self._ask("这批发好了", f"「{acc}」这批 {n_ready} 条,你已经在罐头里点了「发布 → 全部发布」,都发出去了?\n\n"
                                       "点「都发了,记下」以后这批算发出去了,软件不会再摆这批。还没发就点「还没」。",
                         "都发了,记下", "还没", default_no=True):
            return
        try:
            n = self.rec.mark_batch_published(self.batch_id)
            self._yellow_stop = False
            self.say(f"记下:这批 {n} 条发了({bj_str()})")
            bad = self.rec.failed_in_batch(self.batch_id)
            if bad and self._ask("这批发好了", f"这批里还有 {len(bad)} 条软件没摆成(比如「{bad[0]['title'][:20]}」)。\n\n"
                                             "你在罐头里手动补好、一起发出去了吗?", "补好一起发了", "没有"):
                m = self.rec.mark_failed_published(self.batch_id)
                self.say(f"记下:没摆成的 {m} 条也是你手动补好一起发的")
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        self.batch_id = ""
        self._after_batch()
        self.schedule_black_scan()
        try:
            from qe import wecom_sheet as _ws
            _ws.schedule_auto_fill(self.st, self.rec)
        except Exception:
            pass

    def batch_dropped(self):
        if not self.batch_id:
            return
        if not self._ask("这批不要了", "这批没发(在罐头里删掉了)?记录作废,下次这些视频还会再摆。", "不要了", "先留着"):
            return
        try:
            n = self.rec.drop_batch(self.batch_id)
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        self._yellow_stop = False
        self.say(f"这批 {n} 条作废了")
        self.batch_id = ""
        self._after_batch()

    def check_batch_on_qq(self):
        """罐头中途卡住/不确定这批哪几条发上去了：一键去企鹅号后台（含定时发布）核对并更新本批状态。"""
        if not self.batch_id:
            return
        try:
            staged = self.rec.staged_rows_in_batch(self.batch_id)
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        if not staged:
            self._yellow_stop = False
            self.batch_id = ""
            self._after_batch()
            self.say("这批里已经没有摆好待确认的视频了")
            return
        from qe import titleclean
        from qe.records import pkey
        from gui.vcheck_dialog import VCheckDialog
        vmap = {pkey(v.path): v for v in self.videos}
        for v in self.batch_videos:
            vmap.setdefault(pkey(v.path), v)
        vids, items = [], []
        today = bj_now().strftime("%Y-%m-%d")
        for k, r in enumerate(staged):
            pk = pkey(r.get("path") or "")
            v = vmap.get(pk)
            if v is None:
                v = F.Video(
                    path=r.get("path") or "",
                    title=r.get("title") or "",
                    account=r.get("account") or "",
                    employee=r.get("employee") or "",
                    date=r.get("date") or "",
                )
            vids.append(v)
            alt = titleclean.clean(v.title)
            items.append({
                "i": k,
                "title": v.title,
                "alts": [alt] if alt else [],
                "account": v.account,
                "sent_day": "",
                "staged": True,
            })
        d = VCheckDialog(self.rec, vids, items, today, self, batch_id=self.batch_id)
        d.exec()
        if d.changed:
            try:
                left = self.rec.ready_in_batch(self.batch_id)
            except LanError:
                left = 1
            if left == 0:
                self._yellow_stop = False
                self.batch_id = ""
                self._after_batch()
                self.say("去后台核对完已更新本批状态（已发/已定时的标成已发，没发上的已放回待发）")
            else:
                back = self._after_status_change({v.account for v in vids})
                self._refresh_buttons()
                self.say(f"已按核对结果更新，本批还剩 {left} 条摆好未处理" + (f"；留到明天的 {back} 条放回来了" if back else ""))

    def _after_batch(self):
        for v in self.batch_videos:                   # 这批确认完了:临时状态清掉(没摆成的原因在记录里)
            self.row_note.pop(v.path, None)
        self._edu_spill()                             # 发够规定条数的号:还没发的挪到明天
        for i in range(len(self.videos)):
            self._fill_row(i)
        self._update_sum()
        self._update_tree_counts()
        self._refresh_buttons()

    # ---------------- 挪走一整天 ----------------
    def move_day(self):
        date = self.c_date.currentData() or ""
        if not date:
            return
        if self.batch_id:
            QMessageBox.information(self, "挪走", "还有一批摆好了没确认,先点「这批发好了」或「这批不要了」。")
            return
        dst = F.archive_target(self.st, date)
        src = os.path.join(self.st["material_root"], date)
        if not os.path.isdir(src) and F.flat_account_dirs(self.st):
            return self._move_flat(date, dst)
        left = []
        for acc, dirs in F.account_dirs(self.st["material_root"], date, self.st).items():
            for d in dirs:
                left += [v for v in F.scan_account(d, acc, date) if self.rec.status_of(v.path) != "已发"]
        msg = f"把整个「{date}」文件夹挪到:\n{dst}\n"
        if left:
            per = {}
            for v in left:
                per[f"{v.account} · {v.employee}"] = per.get(f"{v.account} · {v.employee}", 0) + 1
            msg += f"\n注意:里面还有 {len(left)} 条软件没记成「已发」:\n" + "\n".join(f"  · {k}:{n} 条" for k, n in per.items())
            msg += "\n(手动发了的可以先选中点「标成已发」)"
        if not self._ask("这天发完了,挪走", msg + "\n\n挪吗?", "挪走", "先不", default_no=bool(left)):
            return
        from qe.fsops import MoveError
        try:
            self._bg(f"正在把「{date}」挪走…(网络盘上可能要一会儿)", lambda: F.move_date(self.st, date))
        except FileExistsError:
            # 先留的口子(用户:「先留个功能接口 后面我搞清楚在做」):目标已有同名日期文件夹,问人要不要合并
            if QMessageBox.question(self, "已经有了", f"那边已经有「{date}」文件夹了:\n{dst}\n\n把这边的东西合并进去吗?(同名的文件不覆盖,改名加 (2))"
                                    ) != QMessageBox.StandardButton.Yes:
                return
            try:
                self._bg(f"正在把「{date}」合并过去…", lambda: F.move_date(self.st, date, merge=True))
            except MoveError as e:
                QMessageBox.warning(self, "挪走", str(e))
                self._load_dates()
                return
            except OSError as e:
                QMessageBox.warning(self, "挪走", f"合并时出错:{e.strerror or e}")
                return
        except MoveError as e:
            QMessageBox.warning(self, "挪走", str(e))
            self._load_dates()
            return
        except OSError as e:
            QMessageBox.warning(self, "挪走", f"挪不动:{e.strerror or e}\n\n(有文件开着?关掉再试)")
            return
        self.say(f"「{date}」挪到了 {dst}")
        self._load_dates()

    def _move_flat(self, date: str, dst: str):
        """没有日期文件夹了(11-05 起):只挪已发的(连同封面),没发的留在号文件夹明天接着发。"""
        sent, left = [], 0
        for acc, d in F.flat_account_dirs(self.st):
            for v in F.scan_account(d, acc, date):
                if self.rec.status_of(v.path) == "已发":
                    sent.append((d, v))
                else:
                    left += 1
        if not sent:
            QMessageBox.information(self, "挪走", "号文件夹里还没有已发的视频,没有要挪的。")
            return
        if not self._ask("这天发完了,挪走", f"把已发的 {len(sent)} 条(连同封面)挪到:\n{dst}\n\n" +
                         (f"没发的 {left} 条留在号文件夹里,明天接着发。\n\n" if left else "") + "挪吗?", "挪走", "先不"):
            return
        from qe.fsops import MoveError
        try:
            n, errs = self._bg(f"正在把已发的 {len(sent)} 条挪走…(网络盘上可能要一会儿)", lambda: F.move_flat(self.st, date, sent))
        except MoveError as e:
            QMessageBox.warning(self, "挪走", str(e))
            return
        if errs:
            QMessageBox.warning(self, "挪走", f"挪了 {n} 条,还有 {len(errs)} 个挪不动(留在原处):\n" + "\n".join(errs[:5]))
        self.say(f"已发的 {n} 条挪到了 {dst}" + (f",没发的 {left} 条留着明天发" if left else ""))
        self._load_dates()

    def _bg(self, title: str, fn):
        """fn 放到后台线程跑(挪网络盘上几个 G 的文件夹,窗口不卡成「未响应」),期间转个圈。返回 fn 的结果,出错照样抛出来。"""
        from PySide6.QtCore import QEventLoop, QThread
        from PySide6.QtWidgets import QProgressDialog
        res = {}

        class T(QThread):
            def run(self_):
                try:
                    res["v"] = fn()
                except BaseException as e:            # 交回界面线程再抛
                    res["e"] = e
        t = T(self)
        loop = QEventLoop()
        t.finished.connect(loop.quit)
        dlg = QProgressDialog(title, None, 0, 0, self)
        dlg.setWindowTitle("请稍等")
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setValue(0)                               # Qt6 要先 setValue 才会按时弹出来(审查)
        dlg.show()
        self.setEnabled(False)
        try:
            t.start()
            if t.isRunning():
                loop.exec()
            t.wait()
        finally:
            dlg.close()
            self.setEnabled(True)
        if "e" in res:
            raise res["e"]
        return res.get("v")

    # ---------------- 记录 ----------------
    def refresh_records(self):
        cur = self.c_rec_date.currentData()
        def _dk(d):
            try:
                return tuple(int(x) for x in str(d).split(".")[:2])
            except ValueError:
                return (99, 99)
        try:
            raw_dates = self.rec.distinct_dates() if hasattr(self.rec, "distinct_dates") else list({r["date"] for r in self.rec.rows() if r.get("date")})
        except LanError as e:
            self.rec_empty.setText(f"⚠ {e}")
            self.rec_empty.setVisible(True)
            return
        dates = sorted(set(raw_dates), key=_dk, reverse=True)    # 和另外两页一样:最新的在上面
        self.c_rec_date.blockSignals(True)
        self.c_rec_date.clear()
        self.c_rec_date.addItem("全部", "")
        for d in dates:
            self.c_rec_date.addItem(d, d)
        i = self.c_rec_date.findData(cur) if cur is not None else -1
        self.c_rec_date.setCurrentIndex(i if i >= 0 else (1 if dates else 0))   # 默认最新的一天
        self.c_rec_date.blockSignals(False)
        date = self.c_rec_date.currentData() or ""
        s = self.rec.summary(date)
        tot = {k: sum(int(x[k] or 0) for x in s) for k in ("sent", "failed", "unsure", "ready")}
        self.rec_cards.set(sent=(tot["sent"], "good" if tot["sent"] else ""), fail=(tot["failed"], "warn" if tot["failed"] else ""),
                           unsure=(tot["unsure"], "warn" if tot["unsure"] else ""), ready=tot["ready"],
                           sent_sub="" if date else "全部日期")
        self.t_sum.setRowCount(len(s))
        def short(t):                              # 「2026-10-15 18:42:45」→「10.15 18:42:45」(审查:时分秒被截掉了;21:日期统一写 10.15)
            s = str(t or "")
            if s[:2] == "20" and len(s) >= 10 and s[4] == "-" and s[7] == "-":
                return f"{int(s[5:7])}.{int(s[8:10])}{s[10:]}"
            return s
        for i, x in enumerate(s):
            for c, k in enumerate(["date", "account", "employee", "sent", "ready", "failed", "unsure", "first_at", "last_at"]):
                val = x[k] if x[k] is not None else ""
                self.t_sum.setItem(i, c, QTableWidgetItem(short(val) if k.endswith("_at") else str(val)))
        rows = self.rec.rows(date)
        if self.k_rec_bad.isChecked():
            sent = {r.get("pkey") for r in rows if r["status"] == "已发"}
            rows = [r for r in rows if r["status"] in ("结果不明", "发布中", "摆好")
                    or (r["status"] == "没发成" and r.get("pkey") not in sent)]
        self._rec_rows = rows
        self.rec_empty.setText("" if rows else
                               ("还没有记录。在「教育号」摆好、点了「这批发好了」,或者在「16 个号」发了以后,这里会一条条记下来。"
                                if not dates else f"{date} 这天没有记录,上面换个日期看看(或者选「全部」)。"))
        self.rec_empty.setVisible(not rows)
        self.t_rec.setRowCount(len(rows))
        for i, x in enumerate(rows):
            for c, k in enumerate(["date", "account", "employee", "title", "status", "prepared_at", "published_at", "note"]):
                val = short(x[k]) if k.endswith("_at") else str(x[k] or "")
                if k == "status":
                    val = {"摆好": READY, "结果不明": "不确定发没发", "发布中": "不确定发没发"}.get(val, val)
                if k == "employee" and val == "接口":
                    val = "16 个号"                       # 接口发的,员工一栏写人话
                if k == "note" and val.startswith("article_id="):
                    val = ""                              # 发成了的编号放鼠标悬停,不占地方
                it = QTableWidgetItem(val)
                it.setToolTip(str(x[k] or ""))
                self.t_rec.setItem(i, c, it)
            if x["status"] in ("没发成", "结果不明", "发布中"):
                for c in range(self.t_rec.columnCount()):
                    item = self.t_rec.item(i, c)
                    if item:
                        item.setBackground(RED if x["status"] == "没发成" else YELLOW)
        for c in (0, 1, 2, 5, 6):
            self.t_rec.resizeColumnToContents(c)
        self.t_rec.setColumnWidth(0, max(64, self.t_rec.columnWidth(0)))
        self.t_rec.setColumnWidth(4, 130)                 # 状态胶囊要的宽度(按字算会太窄,画成「…」)
        self._rec_sel()
        self.t_sum.resizeColumnsToContents()
        self.t_sum.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh = self.t_sum.horizontalHeader().sizeHint().height()       # 有几行就多高,不空一大块(草图 ④)
        self.t_sum.setFixedHeight(min(240, hh + max(1, self.t_sum.rowCount()) * 34 + 4))
        for i in range(self.t_sum.rowCount()):
            it = self.t_sum.item(i, 2)
            if it and it.text() == "接口":
                it.setText("16 个号")

    def _rec_cur(self) -> dict | None:
        rows = sorted({ix.row() for ix in self.t_rec.selectedIndexes()})
        recs = getattr(self, "_rec_rows", [])
        return recs[rows[0]] if rows and rows[0] < len(recs) else None

    def _rec_sel(self):
        """审查 23:选中一条没发成 / 不确定发没发的,下面的「重试 / 标成已发」才亮。"""
        r = self._rec_cur()
        now = self.rec.status_of(r["path"]) if r else ""
        bad = bool(r) and r["status"] in ("没发成", "结果不明", "发布中") and now != "已发"
        unsure = bad and now == "结果不明"
        api = bool(r) and r["employee"] == "接口"
        if not r:
            txt = "点一条「没发成 / 不确定发没发」的(红的),这里能重试或者标成已发"
        elif r["status"] in ("没发成", "结果不明", "发布中") and now == "已发":
            txt = f"「{r['title'][:24]}」后来发成了,不用管"
        elif unsure:
            txt = f"「{r['title'][:24]}」不确定发没发:先去企鹅号后台看一眼,再点下面的"
        elif bad:
            txt = f"「{r['title'][:24]}」没发成:{(r['note'] or '')[:40]}"
        elif r["status"] == "已发":
            txt = f"「{r['title'][:24]}」记成已发:后台其实没有的话,点「改回没发」拎回来重发"
        else:
            txt = ""
        self.lab_rec_sel.setText(txt)
        self.b_rec_retry.setVisible(api and bad and not unsure)
        self.b_rec_sent.setVisible(bad)
        self.b_rec_unsent.setVisible(unsure)
        self.b_rec_back.setVisible(bool(r) and r["status"] == "已发")
        if hasattr(self, "b_rec_void"):
            self.b_rec_void.setVisible(bool(r) and r["status"] == "已发")

    def rec_mark(self, sent: bool):
        r = self._rec_cur()
        if not r:
            return
        if self.api_tab.busy() and not getattr(self.api_tab, "_quiet", False):
            QMessageBox.information(self, "数据记录", "16 个号那边正在发,发完再改。")
            return
        what = "标成已发" if sent else "标成没发出去"
        if not self._ask(what, f"「{r['title'][:40]}」\n\n" + ("你去企鹅号后台看了,这条其实发出去了?记成已发以后软件不会再发它。" if sent else
                                                         "你去企鹅号后台看了,这条没发出去?记成没发成,之后能在「16 个号」页再发。"),
                         what, "先不"):
            return
        try:
            if self.rec.status_of(r["path"]) == "结果不明":
                self.rec.resolve_unsure(r["path"], sent)
            elif sent:
                self.rec.mark_sent(r["id"])
                from qe import plan
                if plan.undo_room(self.st, r["id"]):           # 拎回来时给今天多加过 1 条额度:其实发上了,退回去(审查 2026-10-26)
                    self.say(f"数据记录:「{r['title'][:30]}」拎回来时多加的 1 条额度退回去了")
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        self.say(f"数据记录:「{r['title'][:30]}」{what}")
        if not self.api_tab.busy():
            self.api_tab.load()                       # 16 个号页的状态跟着变
        self.refresh_records()

    def open_find(self):
        """找视频重发(用户 2026-10-25):输入标题,从发布归档里找出来挪回去重发。"""
        from gui.find_dialog import FindDialog

        def after():
            self._load_dates()
            if not self.api_tab.busy():
                self.api_tab.reload_dates()
            self.refresh_records()
        FindDialog(self.rec, self.st, self, after=after).exec()

    def rec_unsend(self):
        """选中的「已发」改回没发:视频挪进今天的文件夹,记录改成没发成(用户 2026-10-24;10-26 改成挪进今天的)。"""
        recs = getattr(self, "_rec_rows", [])
        rows = [recs[i] for i in sorted({ix.row() for ix in self.t_rec.selectedIndexes()}) if i < len(recs) and recs[i]["status"] == "已发"]
        if not rows:
            return
        if self.api_tab.busy() and not getattr(self.api_tab, "_quiet", False):
            QMessageBox.information(self, "数据记录", "16 个号那边正在发,发完再改。")
            return
        if not self._ask("改回没发", f"这 {len(rows)} 条记成已发的,其实没发上?\n\n" + "\n".join(f"· {r['title'][:30]}" for r in rows[:8]) +
                         ("\n…" if len(rows) > 8 else "") + "\n\n视频连封面挪进今天的文件夹、记录改成没发成,之后能再发(不会自己发)。",
                         "改回没发", "先不", default_no=True):
            return
        from gui.api_tab import unsend_to_today
        notes, room = [], 0
        try:
            for r in rows:
                msg, got = unsend_to_today(self.st, self.rec, r)   # 挪进今天的文件夹(和核对的「拎回来」一样;额度在里面加)
                if msg:
                    notes.append(f"{r['title'][:20]}:{msg}")
                room += got
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        self.say(f"数据记录:{len(rows)} 条改回没发" + (";" + ";".join(notes) if notes else "") +
                 (f";补发的 {room} 条今天另外加了额度" if room else ""))
        if notes:
            QMessageBox.information(self, "改回没发", "\n".join(notes))
        if not self.api_tab.busy():
            self.api_tab.load()
        self.refresh_records()

    def rec_void_only(self):
        """选中的「已发」仅作废记录（不从归档挪回旧视频）：空出今日额度、解除重名、核对不再报丢失。"""
        recs = getattr(self, "_rec_rows", [])
        rows = [recs[i] for i in sorted({ix.row() for ix in self.t_rec.selectedIndexes()}) if i < len(recs) and recs[i]["status"] == "已发"]
        if not rows:
            return
        if self.api_tab.busy() and not getattr(self.api_tab, "_quiet", False):
            QMessageBox.information(self, "数据记录", "16 个号那边正在发,发完再改。")
            return
        if not self._ask("仅作废记录", f"把这 {len(rows)} 条「已发」记录标成作废（不挪回归档里的旧视频）?\n\n" +
                         "\n".join(f"· {r['title'][:30]}" for r in rows[:8]) + ("\n…" if len(rows) > 8 else "") +
                         "\n\n只清软件记录、不动任何视频文件：今天规定条数名额会释放、同名不再拦截、核对不再报丢失。",
                         "确认作废", "先不", default_no=True):
            return
        n = 0
        try:
            for r in rows:
                n += int(self.rec.void_sent_by_id(r["id"]) or 0)
        except LanError as e:
            QMessageBox.warning(self, "连不上主机", str(e))
            return
        self.say(f"数据记录:已作废 {n} 条记录（未挪回归档文件）")
        if not self.api_tab.busy():
            self.api_tab.load()
        self.refresh_records()

    def rec_retry(self):
        """跳到 16 个号页、选好这天和这一条;发不发还是人点「现在发布 / 再发一次没发成的」(这里不发)。"""
        r = self._rec_cur()
        if not r:
            return
        tab = self.api_tab
        if tab.busy() and not getattr(tab, "_quiet", False):
            QMessageBox.information(self, "重试", "16 个号那边正在发 / 处理别的,弄完再重试。")
            return
        self.stack.setCurrentWidget(tab)
        if tab.day() != r["date"] and not tab.set_day(r["date"]):
            QMessageBox.information(self, "重试", f"16 个号页里没有「{r['date']}」这天了(素材挪走了?)。")
            return
        from qe.records import pkey
        k = pkey(r["path"])
        i = next((j for j, v in enumerate(tab.videos) if pkey(v.path) == k), None)
        if i is None or i not in tab.items:
            QMessageBox.information(self, "重试", f"「{r['date']}」里找不到这条了(文件被改名 / 挪走了?):\n{r['title']}")
            return
        tab.k_bad.setChecked(False)
        tab.e_find.clear()
        it = tab.items[i]
        tab.tree.clearSelection()
        if it.parent():
            it.parent().setExpanded(True)
        it.setSelected(True)
        tab.tree.setCurrentItem(it)
        tab.tree.scrollToItem(it)
        tab.say(f"从数据记录跳过来:选中了「{r['title'][:30]}」,要再发就点下面的「再发一次没发成的」")

    def export_records(self):
        date = self.c_rec_date.currentData() or ""
        p, _ = QFileDialog.getSaveFileName(self, "导出发布记录", f"企鹅号发布记录_{date or '全部'}.xlsx", "Excel (*.xlsx)")
        if not p:
            return
        try:
            self.rec.export_xlsx(p, date)
            QMessageBox.information(self, "导出", f"导出到了:\n{p}")
        except PermissionError:
            QMessageBox.warning(self, "导出", "导不出来:这个文件在 Excel 里开着,关掉再导(或者换个文件名)。")
        except Exception as e:
            QMessageBox.warning(self, "导出", f"导不出来:{e}")

    # ---------------- 设置 ----------------
    def manage_accounts(self, parent=None):
        """账号管理(用户 2026-11-03):新增账号、改分组 / 条数、去掉号。改完两页和每日汇总都重读。"""
        from gui.accounts_dialog import AccountsDialog
        d = AccountsDialog(self.st, parent or self, on_key=lambda p: self.api_tab.relogin_key(p))
        d.exec()
        if d.changed:
            self._load_dates()
            if not self.api_tab.busy():
                self.api_tab.load()
            try:
                self.daily.refresh()
            except Exception:
                pass

    def edit_settings(self):
        from PySide6.QtWidgets import QCheckBox, QGroupBox
        d = QDialog(self)
        d.setWindowTitle("设置")
        from PySide6.QtWidgets import QScrollArea
        d.resize(860, 680)
        avail = self.screen().availableGeometry().height() if self.screen() else 900
        d.setMaximumHeight(max(480, avail - 60))
        dv = QVBoxLayout(d)
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QScrollArea.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)   # 设计师试用:右边被切、多一条横滚动条
        inner = QWidget()
        inner.setObjectName("page")
        outer = QVBoxLayout(inner)
        sa.setWidget(inner)
        dv.addWidget(sa, 1)

        def path_row(text: str) -> tuple[QWidget, QLineEdit]:
            """路径框 + 「选…」按钮(审查:路径框太短看不全,也没法点选文件夹)。{month} 这种模板就只取前面那截当起点。"""
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            e = QLineEdit(text)
            e.setMinimumWidth(260)
            b = QPushButton("选…")

            def pick():
                start = e.text().split("{")[0] or ""
                p = QFileDialog.getExistingDirectory(d, "选文件夹", start)
                if p:
                    e.setText(os.path.normpath(p))
            b.clicked.connect(pick)
            h.addWidget(e, 1)
            h.addWidget(b)
            return w, e

        def tpl_row(text: str, default: str):
            """审查 19:「发完挪到」里的 {month} / {date} 容易被改坏(真填成过 …\\教育\\10.15)→ 只让改前面那段(盘 + 文件夹),
            带 {month} 的后半截灰字不能改。原来的已经坏了(没有 { })就换回默认的后半截,红字说一声。返回 (控件, 前半截框, 取完整路径)。"""
            def split(t):
                i = t.find("{")
                j = max(t.rfind("\\", 0, i), t.rfind("/", 0, i)) if i >= 0 else -1
                return (t[:j], t[j + 1:]) if j >= 0 else ("", t)
            pre, suf = split(text)
            broken = "{" not in text
            if broken:
                pre, suf = split(default)
            w0 = QWidget()
            vv = QVBoxLayout(w0)
            vv.setContentsMargins(0, 0, 0, 0)
            w1, e1 = path_row(pre)
            lab = QLabel("后面自动接上:\\" + suf)              # 放到框下面(原来夹在框和「选…」中间,把窗口撑出去了)
            lab.setObjectName("muted")
            lab.setWordWrap(True)
            lab.setToolTip("这半截是按月份 / 日期自动换的({month} = 月份,{date} = 日期),不能改")
            vv.addWidget(w1)
            vv.addWidget(lab)
            if broken:
                warn = QLabel(f"原来填的「{text}」里没有 {{month}},每个月都会挪到同一个地方 —— 已经换回按月份的,点「确定」才存")
                warn.setObjectName("warnText")
                warn.setWordWrap(True)
                vv.addWidget(warn)
            return w0, e1, lambda: (os.path.join(e1.text().strip().rstrip("\\/") + "\\", suf) if e1.text().strip() else "")

        def note(text: str) -> QLabel:
            x = QLabel(text)
            x.setObjectName("muted")
            x.setWordWrap(True)
            return x

        g1 = QGroupBox("教育号(在创作罐头里摆,人点发布;影视号在「账号管理」里加)")
        f = QFormLayout(g1)
        w_root, e_root = path_row(self.st["material_root"])
        from qe.config import DEFAULTS
        w_arc, e_arc, arc_get = tpl_row(self.st["archive_root"], DEFAULTS["archive_root"])
        e_acc = QPlainTextEdit("\n".join(f"{a['name']}={'、'.join(a.get('aliases') or [])}" for a in self.st["accounts"]
                                         if not a.get("dir")))
        e_acc.setToolTip("一行一个号:罐头里的号名=日期文件夹下面的缩写(几个用顿号隔开)")
        e_acc.setMaximumHeight(70)
        sp = QSpinBox()
        sp.setRange(1, 10)
        sp.setValue(int(self.st.get("batch_size", 10)))
        f.addRow("素材文件夹", w_root)
        f.addRow("一天发完挪到", w_arc)
        prev = QLabel("")
        prev.setObjectName("muted")
        prev.setWordWrap(True)

        def show_prev():
            prev.setText("比如 10.15 那天的会挪到:" + os.path.join(arc_get().replace("{month}", "10"), "10.15"))
        e_arc.textChanged.connect(lambda _t: show_prev())
        show_prev()
        f.addRow("", prev)
        f.addRow("号和缩写", e_acc)
        f.addRow("一批几条", sp)
        from PySide6.QtWidgets import QCheckBox as _QCB_EDU
        k_edu_fast = _QCB_EDU("极速直发（0.1 秒本地裁 4 图 + 直调网页接口，0 弹窗/防推荐封面覆盖；出问题取消勾选退回网页点按钮）")
        k_edu_fast.setChecked(bool(self.st.get("edu_fast_direct", True)))
        f.addRow("发布模式", k_edu_fast)
        from qe import eduweb as _EDUWEB
        w_eduweb = QWidget()
        h_eduweb = QHBoxLayout(w_eduweb)
        h_eduweb.setContentsMargins(0, 0, 0, 0)
        h_eduweb.setSpacing(8)
        lab_eduweb = QLabel()
        b_eduweb_mgr = QPushButton("管理教育网页登录…")

        def _refresh_eduweb_sum():
            names = self._edu_account_names()
            n_ok = sum(1 for nm in names if _EDUWEB.has_profile(nm))
            tcur = _tok()
            if names and n_ok == len(names):
                lab_eduweb.setText(f"✓ 全部 {n_ok}/{len(names)} 个教育号已登录独立网页（不用开罐头）")
                lab_eduweb.setStyleSheet(f"color:{tcur['ok']}; font-size:12px;")
            elif n_ok > 0:
                lab_eduweb.setText(f"已登录 {n_ok}/{len(names)} 个教育号（其余仍可扫码加入独立网页）")
                lab_eduweb.setStyleSheet(f"color:{tcur['warn']}; font-size:12px;")
            else:
                lab_eduweb.setText(f"未登录（共 {len(names)} 个教育号，各扫一次码彻底脱离创作罐头）")
                lab_eduweb.setStyleSheet(f"color:{tcur['mu']}; font-size:12px;")

        b_eduweb_mgr.clicked.connect(lambda: (self.manage_edu_web(d), _refresh_eduweb_sum()))
        _refresh_eduweb_sum()
        h_eduweb.addWidget(lab_eduweb, 1)
        h_eduweb.addWidget(b_eduweb_mgr)
        f.addRow("独立网页登录", w_eduweb)
        outer.addWidget(g1)

        from PySide6.QtWidgets import QCheckBox
        g_chk = QGroupBox("发布前自动检查（两边共用，取消勾选后不触发）")
        f_chk = QFormLayout(g_chk)
        k_sharp = QCheckBox("查清晰度：疑似低清放大、很糊的标出来（只提醒，不拦发布）")
        k_sharp.setChecked(bool(self.st.get("sharp_check", True)))
        f_chk.addRow("", k_sharp)
        k_crop = QCheckBox("查字幕被裁：满屏的视频 AI 看帧，被裁的先不发，打回让同事重新处理")
        k_crop.setChecked(bool(self.st.get("crop_check", True)))
        f_chk.addRow("", k_crop)
        k_outro = QCheckBox("查结尾求关注：看最后几秒有没有别人头像 / 求关注 / 抖音号 / 二维码，查到了可以剪掉再发")
        k_outro.setChecked(bool(self.st.get("outro_check", True)))
        f_chk.addRow("", k_outro)
        k_audio = QCheckBox("查有没有声音：没音轨或整条静音的标出来（只提醒，不拦发布）")
        k_audio.setChecked(bool(self.st.get("audio_check", True)))
        f_chk.addRow("", k_audio)
        k_long = QCheckBox("查超长视频：教育号超 5 分钟（支持打回）、16 个号超 10 分钟默认先不发，右键可放行")
        k_long.setChecked(bool(self.st.get("long_check", True)))
        f_chk.addRow("", k_long)
        from qe import vertical as _VERT
        c_vcq = QComboBox()
        for cq_val, cq_label in _VERT.CQ_CHOICES:
            c_vcq.addItem(cq_label, cq_val)
        cur_cq = _VERT.clamp_cq(self.st.get("vertical_cq", _VERT.DEFAULT_CQ))
        c_vcq.setCurrentIndex(max(0, c_vcq.findData(cur_cq)))
        c_vcq.setToolTip("只影响需要转竖屏（横屏/偏方）的视频；本身就是竖屏的视频原样直传不重编。\n"
                         "数字越小越接近原片（文件更大），数字越大压缩越省体积（上传更快）。")
        f_chk.addRow("转竖屏画质档位", c_vcq)
        outer.addWidget(g_chk)

        g2 = QGroupBox("接口发(游戏 / 动漫 / 娱乐号)")
        f2 = QFormLayout(g2)
        sp_thr = QSpinBox()
        sp_thr.setRange(1, 5)
        from gui.api_tab import _num
        sp_thr.setValue(_num(self.st.get("api_threads"), 1))
        sp_per = QSpinBox()
        sp_per.setRange(1, 5)
        sp_per.setSuffix(" 条")
        sp_per.setValue(max(1, min(5, _num(self.st.get("api_per_acc"), 1))))
        sp_per.setToolTip("一个号一次同时传几条:1 = 一条一条发(原来的样子)。\n"
                          "流水线并发:任意一条发完立刻补下一条(不再等最慢那条),所有号加起来同时最多 8 路上传。\n"
                          "同号调用发布接口会自动错峰,平台要是报「太频繁」就调低一点(没发成的点「再发一次没发成的」补发)。")
        sp_gap = QSpinBox()
        sp_gap.setRange(0, 600)
        sp_gap.setSuffix(" 秒")
        sp_gap.setValue(_num(self.st.get("api_interval"), 5))
        w_api, e_api_arc, api_get = tpl_row(self.st.get("api_archive", "") or DEFAULTS["api_archive"], DEFAULTS["api_archive"])
        k_game = QCheckBox("按游戏放进子文件夹(CSGO、DNF、光与夜之恋 …)")
        k_game.setChecked(bool(self.st.get("api_archive_by_game", True)))
        f2.addRow("发成了挪到", w_api)
        f2.addRow("", k_game)
        from qe import apicover, omcover
        c_cov = QComboBox()
        for m in apicover.CHOICES:
            c_cov.addItem({"原样": "原样(文件夹里什么样就传什么样)", "不传": "不传(平台自己截一帧)"}.get(m, f"裁成 {m}"), m)
        c_cov.setCurrentIndex(max(0, c_cov.findData(self.st.get("api_cover", "原样"))))
        f2.addRow("封面(视频旁边的同名图)", c_cov)
        # 独立传封面网页（2026-12-29：登任意一个企鹅号，16+ 个接口号通用，彻底摆脱创作罐头）
        w_covweb = QWidget()
        h_covweb = QHBoxLayout(w_covweb)
        h_covweb.setContentsMargins(0, 0, 0, 0)
        h_covweb.setSpacing(8)
        lab_covweb = QLabel()
        lab_covweb.setWordWrap(True)
        b_covweb = QPushButton()
        b_covweb_test = QPushButton("测一下")
        b_covweb_test.setToolTip("检查当前独立网页（或创作罐头）能不能正常传封面，不会发任何视频")

        def _refresh_covweb():
            inf = omcover.standalone_info()
            tcur = _tok()
            if inf.get("configured"):
                who = inf.get("nick") or "已登录账号"
                lab_covweb.setText(f"✓ 已登录：{who}（独立网页 · 全部号通用）")
                lab_covweb.setStyleSheet(f"color:{tcur['ok']}; font-size:12px;")
                b_covweb.setText("重新登录 / 换号…")
            else:
                lab_covweb.setText("未登录（扫任意一个企鹅号，16+ 个号全通用）")
                lab_covweb.setStyleSheet(f"color:{tcur['mu']}; font-size:12px;")
                b_covweb.setText("登录传封面网页…")

        def _do_covweb_login():
            inf = omcover.standalone_info()
            fresh = bool(inf.get("configured"))
            if self.api_tab.login_cover_web(d, fresh=fresh):
                _refresh_covweb()

        def _do_covweb_test():
            from PySide6.QtWidgets import QApplication
            b_covweb_test.setEnabled(False)
            b_covweb_test.setText("检测中…")
            QApplication.processEvents()
            try:
                r = omcover.check_detail()
            except Exception as ex:
                r = {"ok": False, "source": "", "nick": "", "reason": str(ex)}
            finally:
                b_covweb_test.setEnabled(True)
                b_covweb_test.setText("测一下")
            _refresh_covweb()
            if r.get("ok"):
                src_map = {
                    "standalone": "独立传封面网页（后台静默，不用开罐头）",
                    "eduweb": "教育号独立网页共享（后台静默，不用开罐头）",
                    "czgt": "创作罐头兜底",
                }
                src_txt = src_map.get(r.get("source") or "", "独立网页")
                who = f"（{r['nick']}）" if r.get("nick") else ""
                QMessageBox.information(d, "传封面通道检测", f"✓ 传封面正常！\n\n当前通道：{src_txt}{who}\n所有 16+ 个接口号都能正常带封面发布。")
            else:
                hint = r.get("hint") or ""
                QMessageBox.warning(d, "传封面通道检测", f"当前传不了封面：\n{r.get('reason') or '未登录'}{hint}\n\n点旁边的「登录传封面网页…」扫一次码就能用。")

        b_covweb.clicked.connect(_do_covweb_login)
        b_covweb_test.clicked.connect(_do_covweb_test)
        _refresh_covweb()
        h_covweb.addWidget(lab_covweb, 1)
        h_covweb.addWidget(b_covweb)
        h_covweb.addWidget(b_covweb_test)
        f2.addRow("独立网页传封面", w_covweb)
        f2.addRow("", note("扫任意一个企鹅号登录后，所有 16+ 个接口号在后台自动静默传封面，不用开创作罐头（罐头开着时也能自动兜底）"))
        k_bad_cov = QCheckBox("查到黑 / 模糊封面后,自动去原视频截一张清晰封面放到下面文件夹(关掉就自己找)")
        k_bad_cov.setChecked(bool(self.st.get("bad_cover_auto", True)))
        w_bad_dir, e_bad_dir = path_row(self.st.get("bad_cover_dir") or DEFAULTS["bad_cover_dir"])
        w_bad_dir.setEnabled(k_bad_cov.isChecked())
        k_bad_cov.toggled.connect(w_bad_dir.setEnabled)
        f2.addRow("坏封面补救", k_bad_cov)
        f2.addRow("封面保存到", w_bad_dir)
        f2.addRow("几个号一起发", sp_thr)
        f2.addRow("同一个号一次传几条", sp_per)
        from PySide6.QtWidgets import QCheckBox as _QCB
        k_gate = _QCB("开闸:允许超过每天规定条数(教育号、16 个号都管)")
        k_gate.setChecked(bool(self.st.get("quota_open", False)))
        k_gate.setToolTip("关着(默认):每个号每天最多发到规定条数(每日汇总里那张表),发够了这个号就停,还没发的挪到明天的文件夹;\n"
                          "没发成的会拿下一条补,不会少发。\n打开:不管规定条数,能发的都发(小心发多了)。")
        f2.addRow("每天规定条数", k_gate)
        from qe import gamecheck as GC
        e_games = QPlainTextEdit("\n".join(f"{g}={'、'.join(ks)}" for g, ks in GC.words().items()))
        e_games.setMaximumHeight(110)
        e_games.setToolTip("每行一个游戏:游戏名=关键词、关键词…(英文不分大小写)。\n"
                           "游戏号的视频标题里有别的游戏的词、又没有自己游戏的词 → 标「标题像是《某游戏》的」,不发;\n"
                           "一个号这天有 3 条以上(或超过一成)这样的 → 整批先不发。关键词看不出来的检查时问 AI。")
        f2.addRow("游戏关键词", e_games)
        f2.addRow("每条间隔", sp_gap)
        f2.addRow("", note("1 = 一个号一个号地发,最稳;间隔 = 上一条发完歇几秒再发下一条"))
        b_mig = QPushButton("从旧软件搬账号…")
        b_mig.setToolTip("从旧软件「企鹅号批量发布」的数据库(qepm.db)把 16 个号搬过来。密钥加密存在这台电脑上,不显示。")
        b_mig.clicked.connect(self.api_tab.migrate)
        b_mig.setEnabled(not self.api_tab.busy())
        b_login = QPushButton("登录取钥匙…")
        b_login.setToolTip("某个号发布报「号的密钥不对」时用:开一个浏览器,扫码登录这个号的企鹅号,软件自己读出新钥匙换上。\n"
                           "不用再开旧软件。")
        b_login.clicked.connect(lambda: self.api_tab.relogin_key(d))
        b_login.setEnabled(not self.api_tab.busy())
        hk = QWidget()
        hkl = QHBoxLayout(hk)
        hkl.setContentsMargins(0, 0, 0, 0)
        b_accs = QPushButton("账号管理…")
        b_accs.setObjectName("primary")
        b_accs.setToolTip("新增账号、改分组(游戏 / 动漫 / 娱乐 / 教育)、改每天规定几条、去掉不用的号。")
        b_accs.clicked.connect(lambda: (self.manage_accounts(d), e_acc.setPlainText(      # 加了 / 去掉了教育号:框里跟着变
            "\n".join(f"{a['name']}={'、'.join(a.get('aliases') or [])}" for a in self.st["accounts"] if not a.get("dir")))))
        b_accs.setEnabled(not self.api_tab.busy())
        hkl.addWidget(b_accs)
        hkl.addWidget(b_mig)
        hkl.addWidget(b_login)
        f2.addRow("账号", hk)
        outer.addWidget(g2)

        from gui import theme as TH
        g4 = QGroupBox("界面")
        f4 = QFormLayout(g4)
        c_theme = QComboBox()
        for n, t in TH.THEMES.items():
            c_theme.addItem(f"{n} —— {t['desc']}", n)
        c_theme.setCurrentIndex(max(0, c_theme.findData(self.st.get("theme", ""))))
        f4.addRow("界面颜色", c_theme)
        from PySide6.QtWidgets import QCheckBox
        k_splash = QCheckBox("打开软件时放「Hi,欢迎使用本工作台」开场动画")
        k_splash.setChecked(bool(self.st.get("splash", True)))
        f4.addRow("", k_splash)
        outer.addWidget(g4)
        g3 = QGroupBox("AI(两边共用)")
        f3 = QFormLayout(g3)
        e_key = QLineEdit(self.st.get("ai_key", ""))
        e_key.setEchoMode(QLineEdit.EchoMode.Password)
        e_key.setPlaceholderText("空着就用百家号发布助手里填的" + ("(找到了)" if self.st.ai_key() else "(没找到)"))
        f3.addRow("阿里百炼 Key", e_key)
        f3.addRow("", note("教育:大头照的 2.35:1 封面 AI 扩图;接口:「整理话题」里挂好几个话题的让 AI 挑一个"))
        # 自己的模型(用户 2026-11-09:百炼欠费,试试自己部署的;地址 / 模型 / Key 自己填)
        from qe import aiconf
        e_ourl = QLineEdit(self.st.get("own_ai_url", ""))
        e_ourl.setPlaceholderText("比如 http://127.0.0.1:8788/v1(空着就全用阿里百炼)")
        e_omodel = QLineEdit(self.st.get("own_ai_model", ""))
        e_omodel.setPlaceholderText("比如 deepseek-v4.1-flash")
        e_okey = QLineEdit(self.st.get("own_ai_key", ""))
        e_okey.setEchoMode(QLineEdit.EchoMode.Password)
        f3.addRow("自己的模型 地址", e_ourl)
        f3.addRow("模型", e_omodel)
        f3.addRow("Key", e_okey)
        vis = [str(self.st.get("own_ai_vision") or "")]     # 认得图的是哪个「地址|模型」(点「试一下」认对了才记)
        b_try = QPushButton("试一下")
        lab_try = QLabel("")
        lab_try.setWordWrap(True)

        def try_text():
            o = aiconf.own(self.st) if self.st.get("own_ai_url") else None
            if not o:
                return "三项都填了才用它:处理重名、串游戏判断、挑话题改问它;认得图的话看封面、字幕被裁、结尾求关注也问它"
            return ("上次试过:认得图,文字和看图的活都问它" if vis[0] == aiconf.sig(o.base, o.model)
                    else "文字的活问它;看图的活还问阿里百炼(点「试一下」看它认不认图)")
        lab_try.setText(try_text())

        def do_try():
            ai = aiconf.AI(e_ourl.text().strip(), e_okey.text().strip(), e_omodel.text().strip(), True)
            if not (ai.base and ai.model and ai.key):
                lab_try.setText("地址、模型、Key 三项都填了才能试")
                return
            import threading
            from PySide6.QtCore import QTimer
            got: dict = {}
            b_try.setEnabled(False)
            lab_try.setText("正在问它一句话、给它看一张图…(最多一分钟)")
            def run():
                try:
                    got["r"] = aiconf.probe(ai)
                except Exception as e:                   # 什么错都要回话,不能一直转圈
                    got["r"] = {"text": (False, str(e)[:80]), "image": (False, "没试")}
            threading.Thread(target=run, daemon=True).start()

            def poll():
                if "r" not in got:
                    QTimer.singleShot(300, poll)
                    return
                r = got["r"]
                b_try.setEnabled(True)
                vis[0] = aiconf.sig(ai.base, ai.model) if r["image"][0] else ""
                use = ("文字和看图的活都问它" if r["text"][0] and r["image"][0] else
                       "文字的活问它,看图的活还问阿里百炼" if r["text"][0] else "现在用不了,先照上面的原因改好(三项填着,文字的活就会问它、会报错)")
                lab_try.setText(f"文字:{'能用' if r['text'][0] else '不行'},{r['text'][1]}\n"
                                f"看图:{r['image'][1]}\n→ {use}")
            poll()
        b_try.clicked.connect(do_try)
        f3.addRow("", b_try)
        f3.addRow("", lab_try)
        outer.addWidget(g3)

        from qe import apiacc as _AA, plan as _PL, sharedsync as _SS
        g_sync = QGroupBox("多台电脑防撞车与分工（共享盘自动同步）")
        fs = QFormLayout(g_sync)
        sinfo = _SS.status_info(self.st)
        e_mname = QLineEdit(str(self.st.get("machine_name") or ""))
        e_mname.setPlaceholderText(f"留空默认用电脑名：{sinfo['host']}")
        fs.addRow("本机显示名", e_mname)

        lab_sstat = QLabel(
            (f"✓ 共享同步已生效：{sinfo['sync_dir']}（自动贴施工牌防撞车 + 每日汇总实时同步）"
             if sinfo["enabled"] else "⚠ 未检测到共享素材目录（配好上方素材路径后自动开启防撞车与汇总同步）")
        )
        lab_sstat.setWordWrap(True)
        lab_sstat.setObjectName("muted")
        fs.addRow("共享防撞车", lab_sstat)

        c_scope = QComboBox()
        c_scope.addItem("自动抢单分工（推荐：哪台空就自动接空闲号，施工牌绝不撞车）", "auto")
        c_scope.addItem("本机固定划片（只自动处理下面勾选的号，汇总数据仍全同步）", "custom")
        c_scope.setCurrentIndex(1 if sinfo["scope_mode"] == "custom" else 0)
        fs.addRow("本机分工", c_scope)

        w_scope_box = QWidget()
        vsc = QVBoxLayout(w_scope_box)
        vsc.setContentsMargins(0, 0, 0, 0)
        vsc.setSpacing(6)
        h_qbtn = QHBoxLayout()
        h_qbtn.setContentsMargins(0, 0, 0, 0)
        h_qbtn.setSpacing(6)
        b_sc_game = QPushButton("全选游戏")
        b_sc_anime = QPushButton("全选动漫")
        b_sc_all = QPushButton("全选全部")
        b_sc_none = QPushButton("清空")
        for _b in (b_sc_game, b_sc_anime, b_sc_all, b_sc_none):
            h_qbtn.addWidget(_b)
        h_qbtn.addStretch(1)
        vsc.addLayout(h_qbtn)

        from PySide6.QtWidgets import QGridLayout
        grid_sc = QGridLayout()
        grid_sc.setContentsMargins(0, 0, 0, 0)
        grid_sc.setHorizontalSpacing(12)
        grid_sc.setVerticalSpacing(4)
        cat_by_nick: dict[str, str] = {}
        for g_p in _PL.plan(self.st):
            cat_p = str(g_p.get("cat") or "")
            for nk_p in (g_p.get("accounts") or {}):
                cat_by_nick[nk_p] = cat_p
        all_api_nicks = [str(a.get("nick") or "").strip() for a in _AA.load() if a.get("enabled", True) and str(a.get("nick") or "").strip()]
        saved_scope = set(sinfo["scope_accounts"])
        scope_cbs: list[tuple[str, QCheckBox]] = []
        for idx_s, nk_s in enumerate(all_api_nicks):
            cb = QCheckBox(nk_s)
            cb.setChecked(nk_s in saved_scope)
            grid_sc.addWidget(cb, idx_s // 3, idx_s % 3)
            scope_cbs.append((nk_s, cb))
        vsc.addLayout(grid_sc)
        b_sc_game.clicked.connect(lambda: [cb.setChecked(cat_by_nick.get(nk) == "游戏") for nk, cb in scope_cbs])
        b_sc_anime.clicked.connect(lambda: [cb.setChecked(cat_by_nick.get(nk) == "动漫") for nk, cb in scope_cbs])
        b_sc_all.clicked.connect(lambda: [cb.setChecked(True) for _nk, cb in scope_cbs])
        b_sc_none.clicked.connect(lambda: [cb.setChecked(False) for _nk, cb in scope_cbs])
        fs.addRow("", w_scope_box)

        def _sync_scope_vis():
            w_scope_box.setVisible(c_scope.currentData() == "custom")
        c_scope.currentIndexChanged.connect(lambda _i: _sync_scope_vis())
        _sync_scope_vis()
        outer.addWidget(g_sync)

        from qe import housekeep as _HK
        g_cache = QGroupBox("本地缓存瘦身（不动发布记录、账号钥匙和水印库）")
        f_cache = QFormLayout(g_cache)
        lab_cache = QLabel("")
        lab_cache.setWordWrap(True)
        lab_cache.setObjectName("muted")
        k_clean_browser = QCheckBox("同时清理「浏览器登录」旧缓存（如果最近用内置浏览器取钥匙，不建议勾）")
        k_clean_browser.setChecked(False)
        h_cact = QHBoxLayout()
        h_cact.setContentsMargins(0, 0, 0, 0)
        b_clean_cache = QPushButton("一键清理过期缓存")
        h_cact.addWidget(b_clean_cache)
        h_cact.addStretch(1)

        def _upd_cache_lab():
            cs = _HK.cache_stats()
            lab_cache.setText(
                f"临时截图/封面：{_HK.fmt_size(cs['temp_bytes'])}（{cs['temp_files']} 个文件） · "
                f"旧库备份：{_HK.fmt_size(cs['backup_bytes'])} · "
                f"浏览器缓存：{_HK.fmt_size(cs['browser_bytes'])} · "
                f"检查 JSON：{_HK.fmt_size(cs['json_bytes'])}\n"
                "每次启动也会自动清理 7 天前的临时图和 60 天前的旧检查缓存。"
            )

        def _do_clean_cache():
            inc_b = k_clean_browser.isChecked()
            res = _HK.clean_caches(clean_temp_images=True, keep_recent_days=1,
                                   clean_old_backups=True, clean_browser_cache=inc_b, prune_json=True)
            _upd_cache_lab()
            QMessageBox.information(
                d, "清理缓存",
                f"已释放 {_HK.fmt_size(res['freed_bytes'])}（删掉 {res['removed_files']} 个过期缓存文件，"
                f"精简 {res['removed_entries']} 条陈旧检查记录）。"
            )

        b_clean_cache.clicked.connect(_do_clean_cache)
        _upd_cache_lab()
        f_cache.addRow("当前占用", lab_cache)
        f_cache.addRow("", k_clean_browser)
        f_cache.addRow("", h_cact)
        outer.addWidget(g_cache)

        g5 = QGroupBox("多台电脑互通(局域网)")
        f5 = QFormLayout(g5)
        c_lan_role = QComboBox()
        for code, txt in (
            (lansync.ROLE_OFF, "单机用(不互通)"),
            (lansync.ROLE_HOST, "主机(这台软件一直开着,让另一台电脑连我同步数据)"),
            (lansync.ROLE_CLIENT, "从机(连到另一台主机电脑,两台共用同一份记录与防重发)"),
        ):
            c_lan_role.addItem(txt, code)
        old_role = str(self.st.get("lan_role") or lansync.ROLE_OFF).lower()
        c_lan_role.setCurrentIndex(max(0, c_lan_role.findData(old_role)))
        f5.addRow("本台电脑角色", c_lan_role)

        w_host_box = QWidget()
        fh = QFormLayout(w_host_box)
        fh.setContentsMargins(0, 0, 0, 0)
        sp_lport = QSpinBox()
        sp_lport.setRange(1024, 65535)
        old_port = _num(self.st.get("lan_port"), lansync.DEFAULT_PORT)
        sp_lport.setValue(old_port)
        old_token = str(self.st.get("lan_token") or "")
        e_hpin = QLineEdit(old_token or lansync.gen_pin())
        e_hpin.setPlaceholderText("比如 6 位数字配对码")
        hname, hips = lansync.host_info()
        lab_haddr = QLabel("")
        lab_haddr.setWordWrap(True)
        lab_haddr.setObjectName("muted")
        def _upd_haddr():
            p_ = sp_lport.value()
            ips = " / ".join(f"{ip}:{p_}" for ip in hips[:2])
            lab_haddr.setText(f"别的电脑从机里填: {hname}:{p_}" + (f" (或 {ips})" if ips else "") +
                              f" · 配对码: {e_hpin.text().strip() or '(空)'}")
        sp_lport.valueChanged.connect(lambda _v: _upd_haddr())
        e_hpin.textChanged.connect(lambda _t: _upd_haddr())
        _upd_haddr()
        fh.addRow("监听端口", sp_lport)
        fh.addRow("配对码", e_hpin)
        fh.addRow("连接地址", lab_haddr)

        w_cli_box = QWidget()
        fc = QFormLayout(w_cli_box)
        fc.setContentsMargins(0, 0, 0, 0)
        old_lhost = str(self.st.get("lan_host") or "")
        e_chost = QLineEdit(old_lhost)
        e_chost.setPlaceholderText(f"比如 {hname}:{lansync.DEFAULT_PORT} 或 10.1.16.144:{lansync.DEFAULT_PORT}")
        e_cpin = QLineEdit(old_token)
        e_cpin.setPlaceholderText("填主机设置里显示的配对码")
        h_cbtn = QHBoxLayout()
        h_cbtn.setContentsMargins(0, 0, 0, 0)
        b_test_lan = QPushButton("测一下连不连得上")
        b_merge_lan = QPushButton("把本机旧记录并入主机…")
        b_merge_lan.setToolTip("如果这台电脑以前单独发过视频,点这个把本地记录去重并进主机(不重发)。")
        lab_cstate = QLabel("")
        lab_cstate.setWordWrap(True)
        lab_cstate.setObjectName("muted")
        def _do_test_lan():
            from PySide6.QtWidgets import QApplication
            addr = e_chost.text().strip()
            pin = e_cpin.text().strip()
            lab_cstate.setText("正在连主机…")
            QApplication.processEvents()
            try:
                info = lansync.test_connection(addr, pin)
                lab_cstate.setText(f"✓ 连上了主机「{info.get('host')}」· 主机有 {info.get('posts', 0)} 条发布记录")
            except Exception as ex:
                lab_cstate.setText(f"✕ 连不上:{ex}")
        def _do_merge_lan():
            c_now = lansync.active_client()
            if c_now is None:
                QMessageBox.information(d, "并入旧记录", "先在上面选好主机地址和配对码、点「确定」连成从机,再来点合并。")
                return
            try:
                unm = lansync.unmerged_local_rows(c_now)
                if not unm:
                    QMessageBox.information(d, "并入旧记录", "本机没有未并入主机的旧记录。")
                    return
                if not self._ask("并入旧记录", f"把本机本地库里还没同步的 {len(unm)} 条记录合并进主机吗?(按路径去重)", "合并", "先不"):
                    return
                m, sk = lansync.merge_local_to_host(c_now)
                self.st["lan_merged_at"] = bj_str()
                self.st.save()
                lab_cstate.setText(f"✓ 并入主机 {m} 条,跳过重复 {sk} 条")
                self.today.refresh(animate_=False)
            except Exception as ex:
                QMessageBox.warning(d, "并入旧记录", f"没并成:{ex}")
        b_test_lan.clicked.connect(_do_test_lan)
        b_merge_lan.clicked.connect(_do_merge_lan)
        h_cbtn.addWidget(b_test_lan)
        h_cbtn.addWidget(b_merge_lan)
        h_cbtn.addStretch(1)
        fc.addRow("主机地址", e_chost)
        fc.addRow("配对码", e_cpin)
        fc.addRow("", h_cbtn)
        fc.addRow("", lab_cstate)

        f5.addRow("", w_host_box)
        f5.addRow("", w_cli_box)
        def _sync_lan_vis():
            r_ = c_lan_role.currentData()
            w_host_box.setVisible(r_ == lansync.ROLE_HOST)
            w_cli_box.setVisible(r_ == lansync.ROLE_CLIENT)
        c_lan_role.currentIndexChanged.connect(lambda _i: _sync_lan_vis())
        _sync_lan_vis()
        outer.addWidget(g5)

        # 组长局域网网页看板（2026-12-29：对方电脑零安装、4~6位口令登录、只看发布量与5类硬伤）
        from qe import leader_board as _LB
        g_lb = QGroupBox("组长实时看板（局域网网页 · 对方零安装）")
        flb = QFormLayout(g_lb)
        k_board = QCheckBox("开启组长局域网网页看板（看实时发布量 + 5 项质检预览 + 点「已检查，可发」立即开跑）")
        k_board.setChecked(bool(self.st.get("board_enabled", True)))
        flb.addRow("", k_board)
        w_bpin = QWidget()
        h_bpin = QHBoxLayout(w_bpin)
        h_bpin.setContentsMargins(0, 0, 0, 0)
        h_bpin.setSpacing(6)
        e_bpin = QLineEdit(_LB.ensure_pin(self.st))
        e_bpin.setMaxLength(12)
        e_bpin.setMaximumWidth(140)
        e_bpin.setPlaceholderText("4~6 位数字口令")
        b_rand_bpin = QPushButton("随机换口令")
        b_rand_bpin.clicked.connect(lambda: e_bpin.setText(str(__import__("random").randint(1000, 9999))))
        h_bpin.addWidget(e_bpin)
        h_bpin.addWidget(b_rand_bpin)
        h_bpin.addStretch(1)
        flb.addRow("访问口令", w_bpin)

        w_burl = QWidget()
        h_burl = QHBoxLayout(w_burl)
        h_burl.setContentsMargins(0, 0, 0, 0)
        h_burl.setSpacing(6)
        lab_burl = QLabel("")
        lab_burl.setWordWrap(True)
        lab_burl.setObjectName("muted")
        b_copy_burl = QPushButton("复制网址和口令")
        b_open_burl = QPushButton("本机预览")

        def _board_url_str() -> str:
            p_ = sp_lport.value()
            ip0 = hips[0] if hips else "127.0.0.1"
            return f"http://{ip0}:{p_}/board"

        def _upd_burl():
            url_s = _board_url_str()
            if c_lan_role.currentData() == lansync.ROLE_HOST:
                lab_burl.setText(f"{url_s}  （组长用浏览器或手机连公司 WiFi 直接打开）")
            else:
                lab_burl.setText(f"{url_s}  （需将上方「本台电脑角色」设为主机后生效）")

        def _copy_burl():
            from PySide6.QtWidgets import QApplication
            txt = f"今日发布进度看板：{_board_url_str()}\n访问口令：{e_bpin.text().strip() or _LB.ensure_pin(self.st)}"
            QApplication.clipboard().setText(txt)
            QMessageBox.information(d, "已复制", f"已复制到剪贴板，直接发给组长即可：\n\n{txt}")

        def _open_burl():
            import webbrowser
            webbrowser.open(_board_url_str())

        b_copy_burl.clicked.connect(_copy_burl)
        b_open_burl.clicked.connect(_open_burl)
        sp_lport.valueChanged.connect(lambda _v: _upd_burl())
        c_lan_role.currentIndexChanged.connect(lambda _i: _upd_burl())
        _upd_burl()
        h_burl.addWidget(lab_burl, 1)
        h_burl.addWidget(b_copy_burl)
        h_burl.addWidget(b_open_burl)
        flb.addRow("看板网址", w_burl)

        w_bmem = QWidget()
        h_bmem = QHBoxLayout(w_bmem)
        h_bmem.setContentsMargins(0, 0, 0, 0)
        h_bmem.setSpacing(6)
        lab_bmem = QLabel("")
        lab_bmem.setObjectName("muted")

        def _upd_bmem():
            ms = _LB.list_members(self.st)
            if ms:
                lab_bmem.setText(f"已配 {len(ms)} 名成员：" + "、".join(f"{m['name']}({m['pin']})" for m in ms[:5]))
            else:
                lab_bmem.setText("未配成员访问码（点右侧新增，可给教育剪辑分配转竖屏+剪片尾）")

        def _open_bmem():
            from gui.board_members_dialog import BoardMembersDialog
            BoardMembersDialog(self.st, _board_url_str(), d).exec()
            _upd_bmem()

        b_bmem = QPushButton("管理成员访问码…")
        b_bmem.clicked.connect(_open_bmem)
        _upd_bmem()
        h_bmem.addWidget(lab_bmem, 1)
        h_bmem.addWidget(b_bmem)
        flb.addRow("成员分工", w_bmem)
        outer.addWidget(g_lb)

        labs = [fl.itemAt(r, QFormLayout.ItemRole.LabelRole).widget() for fl in (f, f2, f4, f3, fs, f_cache, f5, fh, fc, flb) for r in range(fl.rowCount())
                if fl.itemAt(r, QFormLayout.ItemRole.LabelRole) and fl.itemAt(r, QFormLayout.ItemRole.LabelRole).widget()]
        lw = max((x.sizeHint().width() for x in labs), default=0)
        for x in labs:                                   # 四组的左边标签一样宽:输入框左边对齐(设计师试用)
            x.setMinimumWidth(lw)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        dv.addWidget(bb)
        if d.exec() != QDialog.DialogCode.Accepted:
            return
        accs = []
        for line in e_acc.toPlainText().splitlines():
            if "=" in line:
                n, a = line.split("=", 1)
                if n.strip():
                    accs.append({"name": n.strip(), "aliases": [x.strip() for x in a.replace(",", "、").replace("，", "、").split("、") if x.strip()]})
            elif line.strip():
                accs.append({"name": line.strip(), "aliases": []})
        if accs:                                         # 影视号(有自己文件夹的)不在这个框里:原样留着(在「账号管理」里改)
            accs += [a for a in self.st["accounts"] if a.get("dir") and a.get("name") not in {x["name"] for x in accs}]
        new_role = str(c_lan_role.currentData() or lansync.ROLE_OFF)
        new_port = int(sp_lport.value())
        new_host = e_chost.text().strip()
        new_token = (e_hpin.text().strip() or lansync.gen_pin()) if new_role == lansync.ROLE_HOST else (
            e_cpin.text().strip() if new_role == lansync.ROLE_CLIENT else old_token)
        lan_changed = (old_role, old_port, old_lhost, old_token) != (new_role, new_port, new_host, new_token)
        new_vals = dict(
            material_root=e_root.text().strip() or self.st["material_root"],
            archive_root=arc_get() or self.st["archive_root"], accounts=accs or self.st["accounts"],
            batch_size=sp.value(), edu_fast_direct=k_edu_fast.isChecked(), ai_key=e_key.text().strip(),
            sharp_check=k_sharp.isChecked(),
            crop_check=k_crop.isChecked(), outro_check=k_outro.isChecked(), audio_check=k_audio.isChecked(),
            long_check=k_long.isChecked(), game_ai_check=False,
            bad_cover_auto=k_bad_cov.isChecked(),
            bad_cover_dir=e_bad_dir.text().strip() or DEFAULTS["bad_cover_dir"],
            api_threads=sp_thr.value(), api_per_acc=sp_per.value(), quota_open=k_gate.isChecked(),
            game_words={ln.split("=", 1)[0].strip(): [x.strip() for x in ln.split("=", 1)[1].replace(",", "、").replace("，", "、").split("、") if x.strip()]
                        for ln in e_games.toPlainText().splitlines() if "=" in ln and ln.split("=", 1)[0].strip()},
            api_interval=sp_gap.value(), api_cover=c_cov.currentData() or "原样",
            api_archive=api_get() or self.st.get("api_archive", ""),
            api_archive_by_game=k_game.isChecked(),
            vertical_cq=_VERT.clamp_cq(c_vcq.currentData()),
            theme=c_theme.currentData() or TH.DEFAULT,
            splash=k_splash.isChecked(), own_ai_url=e_ourl.text().strip(), own_ai_model=e_omodel.text().strip(),
            own_ai_key=e_okey.text().strip(), own_ai_vision=vis[0],
            machine_name=e_mname.text().strip(),
            machine_scope_mode=str(c_scope.currentData() or "auto"),
            machine_scope_accounts=[nk for nk, cb in scope_cbs if cb.isChecked()],
            lan_role=new_role, lan_port=new_port, lan_host=new_host, lan_token=new_token,
            board_enabled=k_board.isChecked(),
            board_pin=(e_bpin.text().strip() if len(e_bpin.text().strip()) >= 4 else _LB.ensure_pin(self.st)))
        changed_vals = {k: v for k, v in new_vals.items() if self.st.get(k) != v}
        if changed_vals:
            self.st.update(changed_vals)
        C.AI_KEY = self.st.ai_key()
        try:
            if changed_vals:
                self.st.save()
        except LanError as e:
            if not lan_changed:
                QMessageBox.warning(self, "保存设置到主机失败", str(e))
        if lan_changed:
            self._apply_lan_settings()
        from PySide6.QtWidgets import QApplication
        TH.apply(QApplication.instance(), self.st["theme"])
        from gui.widgets import retheme_shell
        retheme_shell(self)                              # 换颜色当场生效(原来要关掉重开,设计师 / 买家试用)
        if hasattr(self, "today"):
            self.today.retheme()
        if hasattr(self, "ai_page"):
            self.ai_page.retheme()
        if hasattr(self, "ai_hub"):
            self.ai_hub.refresh_board()
        if hasattr(self, "ai_drawer"):
            self.ai_drawer.retheme()
        from qe import gamecheck as GC2, longcheck as LC2
        GC2.configure(self.st)
        LC2.configure(self.st)
        self._check_refresh()
        for r in range(len(self.videos)):
            self._fill_row(r)
        self.api_tab._check_refresh()
        for i in list(self.api_tab.items):
            self.api_tab._fill(i)
        self.api_tab._update_sum()
        self._load_dates()

    def closeEvent(self, e):
        pend = [s.label() for s in (self.api_tab.sched,) if s.pending()]
        if (pend or self._unattended or self.api_tab._auto) and not self._ask(
                "企鹅号发布助手", ("定着时间还没到:\n" + "\n".join(pend) if pend else "定时发布正在自己发。") +
                "\n\n关了软件就不会自己发了。真要关吗?", "关掉", "不关", default_no=True):
            e.ignore()
            return
        if hasattr(self, "_preheat_timer"):
            self._preheat_timer.stop()
        if hasattr(self, "preheat_ctrl"):
            self.preheat_ctrl.stop()
        for wk in (self.wm_worker, self.blur_worker, getattr(self, "dim_worker", None), self.vert_worker, self.sharp_worker,
                   getattr(self, "outro_worker", None), getattr(self.api_tab, "sharp_worker", None), self.black_worker):
            if wk and wk.isRunning():
                wk.stop = True
                wk.wait(60000)
        if self.cover_worker and self.cover_worker.isRunning():
            self.cover_worker.stop = True
            self.cover_worker.wait(10000)
        if self.worker and self.worker.isRunning():
            if QMessageBox.question(self, "企鹅号发布助手", "还在摆,要停下来关掉吗?") != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
            self.worker.stop()
            from PySide6.QtWidgets import QApplication, QProgressDialog
            dlg = QProgressDialog("正在停:手上这条摆完就关…", None, 0, 0, self)
            dlg.setWindowTitle("请稍等")
            dlg.setMinimumDuration(0)
            dlg.setValue(0)
            dlg.show()
            while not self.worker.wait(200):
                QApplication.processEvents()
            QApplication.processEvents()              # 让摆好的那几条记进记录
            dlg.close()
        rs = self.api_tab.running_jobs() if getattr(self, "api_tab", None) and hasattr(self.api_tab, "running_jobs") else (
            [self.api_tab.job] if getattr(getattr(self, "api_tab", None), "job", None) and self.api_tab.job.isRunning() else [])
        loud_rs = [j for j in rs if not getattr(j, "quiet", False)]
        if loud_rs:
            if QMessageBox.question(self, "企鹅号发布助手", "接口那边还在做(发布 / 转竖屏 / 改话题),要停下来关掉吗?") \
                    != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
        if rs:
            for j in rs:
                j.stop()
            if loud_rs:
                from PySide6.QtWidgets import QApplication, QProgressDialog
                dlg = QProgressDialog("正在停:手上这条做完就关(上传大文件可能要一会儿)…", None, 0, 0, self)
                dlg.setWindowTitle("请稍等")
                dlg.setMinimumDuration(0)
                dlg.setValue(0)
                dlg.show()
                while any(not j.wait(200) for j in rs):
                    QApplication.processEvents()
                dlg.close()
            else:
                for j in rs:
                    j.wait(5000)
        if hasattr(self, "_shared_sync_timer"):
            self._shared_sync_timer.stop()
        if hasattr(self, "ai_hub"):
            self.ai_hub.shutdown()
        from qe import eduweb, omcover, sharedsync
        eduweb.shutdown_all()
        omcover.shutdown_standalone()
        sharedsync.release_all_held()
        lansync.stop()
        super().closeEvent(e)

    # ---------------- 教育号独立 Edge 网页登录管理（2026-12-29） ----------------
    def _edu_account_names(self) -> list[str]:
        from qe import plan as P
        names = [str(a.get("name") or "").strip() for a in (self.st.get("accounts") or []) if not a.get("dir") and a.get("name")]
        for g in P.plan(self.st):
            if g.get("cat") in P.CZGT_CATS:
                for n in (g.get("accounts") or {}):
                    if n and n not in names:
                        names.append(n)
        return names

    def login_edu_web(self, account: str, parent=None, fresh: bool = False) -> bool:
        """为单个教育号扫码登录专属独立 Edge 网页（含防串号保护）。"""
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication, QProgressDialog
        from qe import eduweb, omlogin

        parent = parent or self
        try:
            proc, port = eduweb.launch_login(account, fresh=fresh)
        except Exception as e:
            QMessageBox.warning(parent, f"登录「{account}」", f"浏览器打不开:{e}")
            return False

        res = {}

        class _WaitEduLogin(QThread):
            def run(self_):
                res["r"] = eduweb.wait_login(
                    account, port, proc=proc, stopped=lambda: res.get("stop", False), timeout=600.0
                )

        t = _WaitEduLogin(self)
        base_text = (
            f"已打开「{account}」的专属浏览器。\n"
            f"请用「{account}」对应的微信/QQ 扫码登录企鹅号后台（登录成功后会自动记住并关闭浏览器）。"
            + ("\n（已清空该号旧登录态，请重新扫码）" if fresh else "")
        )
        eduweb.LAST_LOGIN["detail"] = "正在等浏览器打开…"
        dlg = QProgressDialog(base_text, "取消", 0, 0, parent)
        dlg.setWindowTitle(f"登录教育网页 · {account}")
        dlg.setMinimumDuration(0)
        dlg.setValue(0)
        dlg.setMinimumWidth(520)
        dlg.canceled.connect(lambda: res.__setitem__("stop", True))
        dlg.show()
        t.start()
        shown = ""
        while not t.wait(200):
            QApplication.processEvents()
            cur = eduweb.LAST_LOGIN.get("detail", "")
            if cur != shown:
                shown = cur
                dlg.setLabelText(base_text + (f"\n\n现在:{cur}" if cur else ""))
        dlg.close()
        eduweb.graceful_close(proc, port)

        status, nick = res.get("r", ("停下了", ""))
        if status == "串号":
            eduweb.clear_login(account)
            QMessageBox.warning(
                parent,
                "扫错号了（已拦截）",
                f"你要登录的是「{account}」，但刚才扫码登进去了「{nick}」！\n\n"
                "为防止两个教育号发串，软件已自动清掉刚才的登录态。\n"
                f"请重新点「扫码登录…」，用「{account}」的号再扫一次。",
            )
            return False
        if status != "已登录":
            why = {"停下了": "已取消", "关闭了": "你关掉了浏览器窗口", "超时": "等待登录超时"}.get(status, status)
            self.say(f"登录教育网页「{account}」:{why}")
            return False
        eduweb.save_meta(account, nick or account)
        self.say(f"✓ 教育号「{account}」独立网页登录成功（彻底不用开创作罐头，同时可兼任 16+ 接口号传封面）")
        QMessageBox.information(
            parent,
            "登录成功",
            f"「{account}」独立网页登录好了！\n\n"
            "以后极速直发、定时发布、手动摆稿、查状态全部自动走独立网页，彻底不用开创作罐头。\n"
            "同时它也能顺带给 16+ 个接口号传封面。",
        )
        return True

    def manage_edu_web(self, parent=None):
        """教育号独立 Edge 网页管理弹窗：一键扫码登录、打开网页后台、检测登录态。"""
        from PySide6.QtWidgets import QApplication, QFrame
        from qe import eduweb

        parent = parent or self
        names = self._edu_account_names()
        if not names:
            QMessageBox.information(parent, "登录教育网页", "还没有配置教育号，请先在「设置 → 账号管理」里添加教育号。")
            return

        t = _tok()
        dlg = QDialog(parent)
        dlg.setWindowTitle("教育号独立网页登录（告别创作罐头）")
        dlg.setMinimumWidth(580)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)

        head = QLabel(
            "每个教育号各自扫码登录一次，长期记住登录态。以后极速直发、定时发、摆稿、查状态全部用软件自带独立 Edge 完成，"
            "彻底不用开创作罐头（顺带还能给 16+ 个接口号传封面）。"
        )
        head.setWordWrap(True)
        head.setStyleSheet(f"color:{t['mu']}; font-size:12px;")
        lay.addWidget(head)

        row_refreshers = []

        for acc in names:
            card = QFrame()
            card.setStyleSheet(
                f"QFrame {{ background:{t['card']}; border:1px solid {t['line']}; border-radius:10px; }}"
            )
            hl = QHBoxLayout(card)
            hl.setContentsMargins(12, 10, 12, 10)
            hl.setSpacing(10)

            left = QVBoxLayout()
            left.setSpacing(2)
            lb_name = QLabel(acc)
            lb_name.setStyleSheet(f"color:{t['tx']}; font-size:13px; font-weight:600; border:none; background:transparent;")
            lb_st = QLabel()
            lb_st.setStyleSheet(f"color:{t['mu']}; font-size:12px; border:none; background:transparent;")
            left.addWidget(lb_name)
            left.addWidget(lb_st)
            hl.addLayout(left, 1)

            b_login = QPushButton()
            b_login.setObjectName("primary")
            b_open = QPushButton("打开网页")
            b_open.setToolTip(f"弹出「{acc}」的专属 Edge 窗口直接看企鹅号后台（看作品、草稿或手动删稿）")
            b_test = QPushButton("测一下")
            b_test.setToolTip("后台静默检测登录态有没有过期，不发任何视频")

            def _make_handlers(a_name=acc, s_lb=lb_st, btn_l=b_login, btn_o=b_open, btn_t=b_test):
                def _refresh():
                    inf = eduweb.account_info(a_name)
                    if inf.get("configured"):
                        s_lb.setText("✓ 已登录（独立网页 · 后台静默可用）")
                        s_lb.setStyleSheet(f"color:{t['ok']}; font-size:12px; border:none; background:transparent;")
                        btn_l.setText("重新扫码…")
                        btn_o.setEnabled(True)
                    else:
                        s_lb.setText("未登录（点右侧「扫码登录…」扫一次码即可）")
                        s_lb.setStyleSheet(f"color:{t['mu']}; font-size:12px; border:none; background:transparent;")
                        btn_l.setText("扫码登录…")
                        btn_o.setEnabled(False)

                def _do_login():
                    fresh = eduweb.has_profile(a_name)
                    if self.login_edu_web(a_name, parent=dlg, fresh=fresh):
                        _refresh()

                def _do_open():
                    btn_o.setEnabled(False)
                    QApplication.processEvents()
                    try:
                        res = eduweb.open_visible(a_name, url="https://om.qq.com/main")
                        if not res:
                            QMessageBox.warning(dlg, "打开网页", f"打不开「{a_name}」的浏览器，请确认电脑已安装 Edge。")
                    finally:
                        btn_o.setEnabled(eduweb.has_profile(a_name))

                def _do_test():
                    btn_t.setEnabled(False)
                    btn_t.setText("检测中…")
                    QApplication.processEvents()
                    try:
                        r = eduweb.check_account(a_name)
                    except Exception as ex:
                        r = {"ok": False, "nick": "", "reason": str(ex)}
                    finally:
                        btn_t.setEnabled(True)
                        btn_t.setText("测一下")
                    _refresh()
                    if r.get("ok"):
                        QMessageBox.information(dlg, "登录状态正常", f"✓ 「{a_name}」独立网页在线，可直接极速直发、定时发、摆稿、查状态！")
                    else:
                        QMessageBox.warning(dlg, "需要重新登录", f"「{a_name}」当前不可用：\n{r.get('reason') or '未登录'}")

                btn_l.clicked.connect(_do_login)
                btn_o.clicked.connect(_do_open)
                btn_t.clicked.connect(_do_test)
                _refresh()
                return _refresh

            row_refreshers.append(_make_handlers())
            hl.addWidget(b_login)
            hl.addWidget(b_open)
            hl.addWidget(b_test)
            lay.addWidget(card)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        dlg.exec()
