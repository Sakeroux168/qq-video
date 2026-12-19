"""后台查清晰度(qe/sharp.py)、字幕被裁(qe/cropcheck.py)和结尾求关注(qe/outrocheck.py):两个发布页共用。
查过、文件没变的不再查;读不出来的跳过,下次再查。
force = 人点「重新检查」的那些路径:不管查没查过都再查一遍(页面和这里共用同一个 set,查完一条划掉一条;中途被别的活打断,剩下的接着查)。"""
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QThread, Signal

from qe import aierr, audiocheck, cropcheck, outrocheck, sharp, vertical, wmstore


class SharpWorker(QThread):
    one = Signal(int)

    def __init__(self, videos, rows, parent=None, want_sharp: bool = True, crop_key: str = "", need_crop=None, asker=None,
                 force=None, can_crop=None, outro_key="", need_outro=None, outro_asker=None, outro_shot_dir: str = "", skip=None,
                 want_audio: bool = False, st=None):
        """crop_key / outro_key = AI(空 = 不查);need_crop / need_outro(v) = 这条要不要查;can_crop(v) = 这种号查不查(重新检查时看);
        asker / outro_asker:测试里换掉,绝不真问 AI;skip(v):这会儿这个号正忙别的事,先跳过它;want_audio:查有没有声音(只提醒不拦)。"""
        super().__init__(parent)
        self.videos, self.rows = videos, rows
        self.st = st
        self.want_sharp, self.crop_key, self.need_crop, self.asker = want_sharp, crop_key, need_crop or (lambda v: False), asker
        self.outro_key, self.need_outro, self.outro_asker = outro_key, need_outro or (lambda v: False), outro_asker
        self.want_audio = want_audio
        self.outro_shot_dir = outro_shot_dir
        self.force = force if force is not None else set()
        self.can_crop = can_crop or (lambda v: True)
        self.skip = skip or (lambda _v: False)
        self.left = {videos[i].path for i in rows}       # 还没查完的(表格写「查中」)
        self.stop = False
        self.n_bad = 0
        self.n_crop = 0
        self.n_outro = 0
        self.n_audio = 0
        self.errors: list[str] = []
        self.outro_errors: list[str] = []

    def _dur(self, v, ff: str) -> float:
        d = (getattr(v, "checks", None) or {}).get("dur")
        return float(d or vertical.probe(v.path, ff).get("dur") or 0) or 1

    def _sharp(self, v, ff: str, force: bool) -> bool:
        got = None if force else sharp.STORE.get(v.path)
        if got is None:
            try:
                got = sharp.STORE.put(v.path, sharp.check(v.path, ff, self._dur(v, ff), stop=lambda: self.stop))
            except Exception:
                v.sharp_err = not self.stop              # 被打断的不算没查成
                return False
        v.sharp, v.sharp_err = got, False
        self.n_bad += sharp.flagged(got)
        return True

    def _remote_extract(self, v, mode: str, dur: float):
        if self.st is None:
            return None
        from qe import worker_hub
        hub = worker_hub.active_hub()
        if hub is None:
            return None
        wid = hub.pick_worker(getattr(v, "account", ""), "extract_frames", self.st)
        if not wid:
            return None
        try:
            return hub.run_extract_frames(
                self.st, v.path, mode=mode, dur=dur,
                account=getattr(v, "account", ""), title=getattr(v, "title", ""),
                worker_id=wid, stopped=lambda: self.stop,
            )
        except Exception:
            return None

    def _crop(self, v, ff: str, force: bool) -> bool:
        got = None if force else wmstore.CROP.get(v.path)
        if got is None:
            try:
                dur0 = float((getattr(v, "checks", None) or {}).get("dur") or 0)
                pre = None
                rem = self._remote_extract(v, "crop", dur0)
                if rem is not None:
                    dur0, pre = rem
                got = wmstore.CROP.put(v.path, cropcheck.check(
                    v.path, ff, dur0 or self._dur(v, ff), self.crop_key,
                    stop=lambda: self.stop, asker=self.asker, pre_frames=pre,
                ))
            except RuntimeError as e:
                self.errors.append(str(e))
                v.crop_err = True
                if aierr.hard(e):                        # 欠费 / Key 不对:再问也没用,这一轮不再问 AI
                    self.crop_key = ""
                    self.outro_key = ""
                return False
            except Exception:
                v.crop_err = not self.stop
                return False
        v.crop, v.crop_err = got, False
        if getattr(v, "checks", None) is not None:
            v.checks["crop"] = got
        self.n_crop += wmstore.blocks(got)
        return True

    def _outro(self, v, ff: str, force: bool) -> bool:
        got = None if force else wmstore.OUTRO.get(v.path)
        if got is None:
            try:
                dur0 = float((getattr(v, "checks", None) or {}).get("dur") or 0)
                pre = None
                rem = self._remote_extract(v, "outro", dur0)
                if rem is not None:
                    dur0, pre = rem
                res = outrocheck.check(
                    v.path, ff, dur0 or self._dur(v, ff), self.outro_key,
                    stop=lambda: self.stop, asker=self.outro_asker,
                    shot_dir=self.outro_shot_dir, pre_frames=pre,
                )
                got = wmstore.OUTRO.put(v.path, res)
            except RuntimeError as e:
                self.outro_errors.append(str(e))
                v.outro_err = True
                if aierr.hard(e):
                    self.crop_key = ""
                    self.outro_key = ""
                return False
            except Exception:
                v.outro_err = not self.stop
                return False
        v.outro, v.outro_err = got, False
        if getattr(v, "checks", None) is not None:
            v.checks["outro"] = got
        self.n_outro += wmstore.blocks(got)
        return True

    def _audio(self, v, ff: str, force: bool) -> bool:
        got = None if force else audiocheck.STORE.get(v.path)
        if got is None:
            c = getattr(v, "checks", None) or {}
            has_audio = None if force else c.get("has_audio")
            dur = float(c.get("dur") or 0)
            rem_res = None
            if self.st is not None and has_audio is not False:
                from qe import worker_hub
                hub = worker_hub.active_hub()
                wid = hub.pick_worker(getattr(v, "account", ""), "audio_check", self.st) if hub else None
                if wid and hub:
                    try:
                        rem_res = hub.run_audio_check(
                            self.st, v.path, dur=dur, has_audio=has_audio,
                            account=getattr(v, "account", ""), title=getattr(v, "title", ""),
                            worker_id=wid, stopped=lambda: self.stop,
                        )
                    except Exception:
                        rem_res = None
            if rem_res is not None:
                got = audiocheck.STORE.put(v.path, rem_res)
            else:
                if has_audio is None and not dur and ff:
                    info = vertical.probe(v.path, ff)
                    dur = float(info.get("dur") or 0)
                    has_audio = info.get("has_audio")
                try:
                    got = audiocheck.STORE.put(v.path, audiocheck.check(v.path, ff, dur=dur, has_audio=has_audio, stop=lambda: self.stop))
                except Exception:
                    v.audio_err = not self.stop
                    return False
        v.audio, v.audio_err = got, False
        self.n_audio += audiocheck.flagged(got)
        return True

    def run(self):
        ff = vertical.ffmpeg_path()

        def one(i):
            if self.stop:
                return
            v = self.videos[i]
            if self.skip(v):
                self.left.discard(v.path)
                return
            force = v.path in self.force
            if self.want_sharp:
                self._sharp(v, ff, force)
            if self.crop_key and not self.stop and ((force and self.can_crop(v)) or self.need_crop(v)):
                self._crop(v, ff, force)
            if self.outro_key and not self.stop and (force or self.need_outro(v)):
                self._outro(v, ff, force)
            if self.want_audio and not self.stop:
                self._audio(v, ff, force)
            if not self.stop:                            # 被打断的留着:页面接着查
                self.force.discard(v.path)
                self.left.discard(v.path)
                self.one.emit(i)
        rem_cap = 0
        if self.st is not None:
            try:
                from qe import worker_hub
                hub = worker_hub.active_hub()
                if hub is not None:
                    rem_cap = hub.remote_check_capacity()
            except Exception:
                rem_cap = 0
        with ThreadPoolExecutor(3 + rem_cap) as ex:
            list(ex.map(one, self.rows))
