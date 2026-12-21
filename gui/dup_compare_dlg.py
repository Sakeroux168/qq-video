"""重复文件左右对比弹窗（驾驶舱风，用户 2026-12-21）：
把「本次待发」与「以前发过的 / 本批另一条」左右并排展示：
- 标题、发布日期、大小、时长、分辨率；
- 后台异步抽取 开头 / 中间 / 结尾 3 帧缩略图对齐对比（弹窗 0ms 秒开不卡界面）；
- 两边各带「播放视频」「打开文件夹」；老片已挪归档时自动去归档目录定位；
- 底部明确提供「不是重复，放行并直接发」与默认选中的「确实重复，先不发」。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout, QWidget,
)

from qe import redo, vertical

RESULT_CANCEL = 0
RESULT_RELEASE = 2
RESULT_TRASH = 3

_NOWIN = (0x08000000 | 0x00004000) if os.name == "nt" else 0


def _fmt_size(n: int) -> str:
    if n <= 0:
        return "-"
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / 1024:.0f} KB"


def _fmt_dur(sec: float) -> str:
    s = max(0, int(round(float(sec or 0))))
    m, r = divmod(s, 60)
    return f"{m}:{r:02d}" if m else f"{r} 秒"


def _grab_three_frames(path: str, ff: str) -> tuple[dict, list[tuple[str, bytes]]]:
    """后台线程抽取视频元信息与 3 个时间点（开头 10% / 中间 50% / 结尾 85%）的 JPEG 字节。"""
    meta = {"exists": False, "size": 0, "dur": 0.0, "w": 0, "h": 0}
    if not path or not os.path.isfile(path):
        return meta, []
    meta["exists"] = True
    try:
        meta["size"] = os.path.getsize(path)
    except OSError:
        meta["size"] = 0
    if not ff:
        return meta, []
    info = vertical.probe(path, ff)
    dur = float(info.get("dur") or 0.0)
    meta["dur"] = dur
    meta["w"] = int(info.get("w") or 0)
    meta["h"] = int(info.get("h") or 0)
    pts = [
        ("开头", max(0.2, dur * 0.10) if dur > 2 else 0.1),
        ("中间", max(0.5, dur * 0.50) if dur > 2 else 0.5),
        ("结尾", max(0.5, dur * 0.85) if dur > 2 else max(0.1, dur - 0.2)),
    ]
    frames: list[tuple[str, bytes]] = []
    for label, t in pts:
        cmd = [
            ff, "-v", "error", "-ss", f"{t:.2f}", "-i", path,
            "-frames:v", "1", "-vf", "scale=240:-2",
            "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=20, creationflags=_NOWIN)
            data = r.stdout or b""
            if not data and label == "结尾":
                r2 = subprocess.run(
                    [ff, "-v", "error", "-sseof", "-0.3", "-i", path,
                     "-frames:v", "1", "-vf", "scale=240:-2",
                     "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                    capture_output=True, timeout=20, creationflags=_NOWIN,
                )
                data = r2.stdout or b""
            frames.append((f"{label} ({_fmt_dur(t)})", data))
        except Exception:
            frames.append((label, b""))
    return meta, frames


def resolve_ref_info(
    st,
    rec,
    account: str,
    cur_path: str,
    dup_ref: dict | None = None,
    ref_title_hint: str = "",
) -> dict:
    """补齐对比原片信息：{kind, title, path, date, published_at}，并尽量自动定位归档里的老文件。"""
    ref = dict(dup_ref or {})
    if not ref.get("title") and ref_title_hint:
        ref["title"] = str(ref_title_hint)

    # 若还没拿到历史归档路径，先按文件指纹反查，再按同号规范标题反查（兼容「发过同名」与「发过相同视频」）
    if rec is not None and (not ref.get("moved_pkey") or not ref.get("published_at") or not ref.get("note")):
        try:
            from qe import folders
            from qe.records import file_fp, pkey
            fp = file_fp(cur_path) if (cur_path and os.path.isfile(cur_path)) else ""
            if fp and hasattr(rec, "sent_fps_by_account"):
                hit = (rec.sent_fps_by_account([account]).get(account) or {}).get(fp)
                if hit and pkey(hit.get("path") or "") != pkey(cur_path):
                    ref.setdefault("kind", "history")
                    ref.setdefault("match_by", "content")
                    ref["title"] = ref.get("title") or hit.get("title") or ""
                    ref["path"] = ref.get("path") or hit.get("path") or ""
                    ref["moved_pkey"] = ref.get("moved_pkey") or hit.get("moved_pkey") or ""
                    ref["date"] = ref.get("date") or hit.get("date") or ""
                    ref["published_at"] = ref.get("published_at") or hit.get("published_at") or ""
                    ref["note"] = ref.get("note") or hit.get("note") or ""
            if (not ref.get("moved_pkey") and not (ref.get("path") and os.path.isfile(ref.get("path")))) and hasattr(rec, "rows"):
                want_t = folders.norm_name(ref.get("title") or os.path.splitext(os.path.basename(cur_path))[0])
                if want_t:
                    for r in reversed(rec.rows(account=account)):
                        if r.get("status") != "已发":
                            continue
                        if pkey(r.get("path") or "") == pkey(cur_path):
                            continue
                        if folders.norm_name(r.get("title") or "") == want_t:
                            ref.setdefault("kind", "history")
                            ref.setdefault("match_by", "title")
                            ref["title"] = ref.get("title") or str(r.get("title") or "")
                            ref["path"] = ref.get("path") or str(r.get("path") or "")
                            ref["moved_pkey"] = ref.get("moved_pkey") or str(r.get("moved_pkey") or "")
                            ref["date"] = ref.get("date") or str(r.get("date") or "")
                            ref["published_at"] = ref.get("published_at") or str(r.get("published_at") or "")
                            ref["note"] = ref.get("note") or str(r.get("note") or "")
                            break
        except Exception:
            pass

    # 若历史原片发完已挪进归档，用 redo.locate（依赖 moved_pkey）找回实际文件位置
    rp = str(ref.get("path") or "")
    if st is not None and not (rp and os.path.isfile(rp)) and (ref.get("moved_pkey") or ref.get("title")):
        try:
            loc = redo.locate(st, {
                "account": account,
                "employee": "接口",
                "title": ref.get("title") or "",
                "date": ref.get("date") or "",
                "published_at": ref.get("published_at") or "",
                "path": rp,
                "moved_pkey": ref.get("moved_pkey") or "",
            })
            if loc and os.path.isfile(loc):
                ref["path"] = loc
        except Exception:
            pass
    ref.setdefault("kind", "history")
    return ref


def _fetch_online_cover(account: str, note: str) -> bytes:
    """本地归档已被清理时，按记录里的 article_id 只读拉取企鹅号线上封面图做预览兜底。"""
    import re
    m = re.search(r"article_id=(\w+)", str(note or ""))
    if not m or not account:
        return b""
    aid = m.group(1)
    try:
        import requests
        from qe import apiacc, omapi
        acc = next((a for a in apiacc.load() if a.get("nick") == account), None)
        if not acc or not acc.get("client_id") or not acc.get("secret"):
            return b""
        cl = omapi.Client(acc["client_id"], apiacc.unseal(acc["secret"]))
        raw = cl.article_info(aid) or {}
        info = raw.get("article_info") if isinstance(raw.get("article_info"), dict) else raw
        url = str((info or {}).get("article_imgurl") or (info or {}).get("img_url") or "").strip()
        if not url:
            return b""
        s = requests.Session()
        s.trust_env = False
        r = s.get(url, timeout=8)
        return r.content if (r.status_code == 200 and len(r.content) > 500) else b""
    except Exception:
        return b""


class _ThumbLoader(QThread):
    loaded = Signal(str, dict, list)  # side ('left'|'right'), meta, [(label, jpeg_bytes)]

    def __init__(self, left_path: str, right_path: str, right_account: str = "", right_note: str = "", parent=None):
        super().__init__(parent)
        self.left_path = left_path
        self.right_path = right_path
        self.right_account = right_account
        self.right_note = right_note

    def run(self):
        ff = vertical.ffmpeg_path()
        m_l, f_l = _grab_three_frames(self.left_path, ff)
        self.loaded.emit("left", m_l, f_l)
        m_r, f_r = _grab_three_frames(self.right_path, ff)
        if not m_r.get("exists") and self.right_note:
            cov = _fetch_online_cover(self.right_account, self.right_note)
            if cov:
                m_r["online_cover"] = True
                f_r = [("企鹅号线上封面", cov)]
        self.loaded.emit("right", m_r, f_r)


class DupCompareDialog(QDialog):
    """左右并排对比「本次待发」与「历史已发/同批另一条」的驾驶舱弹窗。"""

    def __init__(
        self,
        *,
        account: str,
        cur_title: str,
        cur_path: str,
        ref_info: dict,
        release_label: str = "不是重复，放行并直接发",
        show_trash: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.account = account
        self.cur_title = cur_title
        self.cur_path = cur_path
        self.ref_info = dict(ref_info or {})
        self.ref_path = str(self.ref_info.get("path") or "")
        self.ref_title = str(self.ref_info.get("title") or cur_title)
        self.action_result = RESULT_CANCEL

        self.setWindowTitle(f"对比原片 · {account}")
        self.resize(900, 610)
        self.setMinimumSize(780, 520)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        # 顶部驾驶舱大字结论
        hero = QLabel("对比这两条视频，看看是不是同一个")
        hero.setStyleSheet("font-size: 18px; font-weight: 700;")
        root.addWidget(hero)

        is_batch = (self.ref_info.get("kind") == "batch")
        match_by = str(self.ref_info.get("match_by") or "content")
        pub_s = str(self.ref_info.get("published_at") or self.ref_info.get("date") or "").strip()
        if is_batch:
            why_txt = "本批文件夹里有两条内容完全相同的视频；" if match_by == "content" else "本批文件夹里有两条标题相同的视频；"
        elif match_by == "title":
            why_txt = "系统检测到与以前发过的视频【标题相同】" + (f"（发于 {pub_s[:16]}）" if pub_s else "") + "；"
        else:
            why_txt = "系统检测到与以前发过的视频【文件内容指纹完全一致】" + (f"（发于 {pub_s[:16]}）" if pub_s else "") + "；"
        sub_txt = f"账号：{account} · {why_txt}肉眼确认不是同一个的话，点下方按钮放行即可。"
        sub = QLabel(sub_txt)
        sub.setObjectName("muted")
        sub.setWordWrap(True)
        root.addWidget(sub)

        # 中间左右并排对比区
        cols = QHBoxLayout()
        cols.setSpacing(14)

        left_card, self.left_meta, self.left_thumbs = self._make_side_card(
            badge="本次待发",
            badge_color="#2563eb",
            title=cur_title,
            path=cur_path,
            extra_note="",
        )
        right_badge = "本批另一条" if is_batch else (f"以前发过的 · {pub_s[:10]}" if pub_s else "以前发过的")
        right_extra = ""
        if not (self.ref_path and os.path.isfile(self.ref_path)):
            right_extra = "原视频文件已不在归档目录里（可能被移走或清理），可点下方「复制原片标题」去企鹅号后台核对。"
        right_card, self.right_meta, self.right_thumbs = self._make_side_card(
            badge=right_badge,
            badge_color="#d97706",
            title=self.ref_title,
            path=self.ref_path,
            extra_note=right_extra,
            copy_title=True,
        )
        cols.addWidget(left_card, 1)
        cols.addWidget(right_card, 1)
        root.addLayout(cols, 1)

        # 底部操作条（默认聚焦「确实重复，先不发」，防止误发）
        bar = QHBoxLayout()
        bar.setSpacing(10)
        if show_trash:
            b_tr = QPushButton("确实重复，移到重复删除")
            b_tr.setFixedHeight(36)
            b_tr.setCursor(Qt.CursorShape.PointingHandCursor)
            b_tr.clicked.connect(self._on_trash)
            bar.addWidget(b_tr)
        bar.addStretch(1)

        b_rel = QPushButton(release_label)
        b_rel.setFixedHeight(36)
        b_rel.setCursor(Qt.CursorShape.PointingHandCursor)
        b_rel.setStyleSheet(
            "QPushButton { background: #16a34a; color: #ffffff; border: none; "
            "border-radius: 6px; padding: 0 16px; font-weight: 600; }"
            "QPushButton:hover { background: #15803d; }"
        )
        b_rel.clicked.connect(self._on_release)
        bar.addWidget(b_rel)

        b_no = QPushButton("确实重复，先不发")
        b_no.setFixedHeight(36)
        b_no.setCursor(Qt.CursorShape.PointingHandCursor)
        b_no.setDefault(True)
        b_no.setAutoDefault(True)
        b_no.clicked.connect(self.reject)
        bar.addWidget(b_no)
        root.addLayout(bar)
        b_no.setFocus()

        # 后台异步抽帧，0ms 秒开弹窗不卡界面
        self._loader = _ThumbLoader(
            self.cur_path, self.ref_path,
            right_account=self.account, right_note=str(self.ref_info.get("note") or ""),
            parent=self,
        )
        self._loader.loaded.connect(self._on_loaded)
        self._loader.start()

    def _make_side_card(
        self,
        *,
        badge: str,
        badge_color: str,
        title: str,
        path: str,
        extra_note: str = "",
        copy_title: bool = False,
    ) -> tuple[QFrame, QLabel, list[tuple[QLabel, QLabel]]]:
        card = QFrame()
        card.setObjectName("card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        hdr = QLabel(
            f"<span style='background:{badge_color};color:#fff;padding:2px 8px;"
            f"border-radius:4px;font-weight:600;font-size:12px;'>{badge}</span>"
        )
        lay.addWidget(hdr)

        lb_t = QLabel(f"<b>{title or '(无标题)'}</b>")
        lb_t.setWordWrap(True)
        lb_t.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(lb_t)

        lb_meta = QLabel("正在读取时长与画面预览…" if (path and os.path.isfile(path)) else "未找到本地视频文件")
        lb_meta.setObjectName("muted")
        lb_meta.setWordWrap(True)
        lay.addWidget(lb_meta)

        if extra_note:
            lb_n = QLabel(extra_note)
            lb_n.setWordWrap(True)
            lb_n.setStyleSheet("color: #d97706; font-size: 12px;")
            lay.addWidget(lb_n)

        # 3 帧缩略图并排
        trow = QHBoxLayout()
        trow.setSpacing(8)
        thumbs: list[tuple[QLabel, QLabel]] = []
        for tag in ("开头", "中间", "结尾"):
            col = QVBoxLayout()
            col.setSpacing(4)
            img = QLabel("加载中…" if (path and os.path.isfile(path)) else "无预览")
            img.setAlignment(Qt.AlignmentFlag.AlignCenter)
            img.setFixedSize(120, 196)
            img.setStyleSheet(
                "QLabel { background: rgba(128,128,128,0.14); border: 1px solid rgba(128,128,128,0.25); "
                "border-radius: 6px; font-size: 11px; color: #888; }"
            )
            cap = QLabel(tag)
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cap.setObjectName("muted")
            cap.setStyleSheet("font-size: 11px;")
            col.addWidget(img, 0, Qt.AlignmentFlag.AlignCenter)
            col.addWidget(cap)
            trow.addLayout(col)
            thumbs.append((img, cap))
        lay.addLayout(trow)
        lay.addStretch(1)

        # 播放 / 打开所在目录 / 复制标题
        brow = QHBoxLayout()
        brow.setSpacing(8)
        has_file = bool(path and os.path.isfile(path))
        b_play = QPushButton("▶ 播放视频")
        b_play.setFixedHeight(28)
        b_play.setEnabled(has_file)
        b_play.setCursor(Qt.CursorShape.PointingHandCursor)
        b_play.clicked.connect(lambda _=False, p=path: self._open_file(p))
        brow.addWidget(b_play)

        b_dir = QPushButton("打开文件夹")
        b_dir.setFixedHeight(28)
        b_dir.setEnabled(has_file)
        b_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        b_dir.clicked.connect(lambda _=False, p=path: self._reveal_file(p))
        brow.addWidget(b_dir)

        if copy_title and title:
            b_cp = QPushButton("复制标题")
            b_cp.setFixedHeight(28)
            b_cp.setCursor(Qt.CursorShape.PointingHandCursor)
            b_cp.clicked.connect(lambda _=False, t=title, btn=b_cp: self._copy_title(t, btn))
            brow.addWidget(b_cp)
        brow.addStretch(1)
        lay.addLayout(brow)
        return card, lb_meta, thumbs

    def _on_loaded(self, side: str, meta: dict, frames: list):
        lb_meta = self.left_meta if side == "left" else self.right_meta
        thumbs = self.left_thumbs if side == "left" else self.right_thumbs
        if not meta.get("exists"):
            if meta.get("online_cover") and frames:
                lb_meta.setText("本地归档文件已被清理，已从企鹅号后台拉回线上封面供对比")
                lbl, data = frames[0]
                pm = QPixmap()
                if data and pm.loadFromData(data):
                    thumbs[0][0].setPixmap(pm.scaled(
                        thumbs[0][0].width() - 4, thumbs[0][0].height() - 4,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    ))
                    thumbs[0][1].setText(lbl)
                for img, cap in thumbs[1:]:
                    img.setText("本地已清理")
                    cap.setText("-")
                return
            lb_meta.setText("未找到本地视频文件")
            for img, _cap in thumbs:
                img.setText("无本地文件")
            return
        parts = [f"大小：{_fmt_size(int(meta.get('size') or 0))}"]
        if meta.get("dur"):
            parts.append(f"时长：{_fmt_dur(meta['dur'])}")
        if meta.get("w") and meta.get("h"):
            parts.append(f"分辨率：{meta['w']}×{meta['h']}")
        lb_meta.setText(" · ".join(parts))
        for idx, (img, cap) in enumerate(thumbs):
            if idx < len(frames):
                lbl, data = frames[idx]
                cap.setText(lbl)
                if data:
                    pm = QPixmap()
                    if pm.loadFromData(data):
                        img.setPixmap(pm.scaled(
                            img.width() - 4, img.height() - 4,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        ))
                        continue
            img.setText("截帧失败")

    @staticmethod
    def _open_file(path: str):
        if path and os.path.isfile(path):
            try:
                os.startfile(path)
            except OSError:
                pass

    @staticmethod
    def _reveal_file(path: str):
        if path and os.path.isfile(path):
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            except OSError:
                pass

    @staticmethod
    def _copy_title(title: str, btn: QPushButton):
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(title)
        btn.setText("已复制 ✓")

    def _on_release(self):
        self.action_result = RESULT_RELEASE
        self.accept()

    def _on_trash(self):
        self.action_result = RESULT_TRASH
        self.accept()

    def closeEvent(self, e):
        if getattr(self, "_loader", None) is not None and self._loader.isRunning():
            self._loader.quit()
            self._loader.wait(500)
        super().closeEvent(e)
