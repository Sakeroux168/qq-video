"""算力节点管理驾驶舱弹窗（用户 2026-12-19）：
查看局域网纯后台子端状态、远程暂停/恢复/退出、按账号手动指派或自动分摊、一键生成子端部署包。"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame, QGroupBox,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from qe import apiacc, lansync, vertical, worker_hub
from qe.config import app_dir


def find_worker_exe() -> str:
    """找 Nuitka 编译好的纯后台子端 exe（pronporm.exe，兼容旧名 minecraft.exe / 算力子端.exe）。"""
    return worker_hub.find_worker_exe()


def _unc_of_path(path: str) -> str:
    """把 Windows 映射盘路径（如 X:\\2企鹅号视频）解析为真实 UNC（如 \\\\10.1.16.9\\文化8t2\\2企鹅号视频）。"""
    if os.name != "nt" or not path:
        return ""
    drv, rest = os.path.splitdrive(os.path.normpath(path))
    if not drv or drv.startswith("\\\\"):
        return path if drv.startswith("\\\\") else ""
    try:
        import ctypes
        buf_len = ctypes.c_ulong(512)
        buf = ctypes.create_unicode_buffer(512)
        rc = ctypes.windll.mpr.WNetGetConnectionW(drv, buf, ctypes.byref(buf_len))
        if rc == 0 and buf.value:
            return os.path.normpath(buf.value.rstrip("\\") + rest)
    except Exception:
        pass
    return ""


def export_worker_bundle(
    st,
    dst_dir: str,
    *,
    worker_name: str = "空置电脑",
    share_root: str = "",
    max_vert: int = 3,
    max_pub: int = 0,
    max_check: int = 4,
    low_priority: bool = False,
) -> tuple[str, list[str]]:
    """一键生成绿色免安装子端目录（pronporm.exe + ffmpeg.exe + config.json + 一键本地静默安装自启脚本）。
    返回 (目标目录, 提醒列表)。"""
    warns: list[str] = []
    out = Path(dst_dir)
    out.mkdir(parents=True, exist_ok=True)

    # 确保本机已开启局域网主机配对码
    token = str(st.get("lan_token") or "").strip()
    if not token:
        token = lansync.gen_pin()
        st["lan_token"] = token
        st.save()
    port = int(st.get("lan_port") or lansync.DEFAULT_PORT)
    _host, ips = lansync.host_info()
    master_ip = ips[0] if ips else "127.0.0.1"
    master_addr = f"{master_ip}:{port}"
    sr = (share_root or worker_hub.common_share_root(st) or r"X:\2企鹅号视频").strip()

    # 1) 拷贝 Nuitka 编译后的纯 FFmpeg 子端（pronporm.exe）
    exe_p = find_worker_exe()
    if exe_p:
        ep = Path(exe_p)
        if ep.parent.name.endswith(".dist") or (ep.parent / "python314.dll").is_file():
            for item in ep.parent.iterdir():
                tgt = out / item.name
                if item.is_dir():
                    if tgt.exists():
                        shutil.rmtree(tgt, ignore_errors=True)
                    shutil.copytree(item, tgt)
                else:
                    shutil.copy2(item, tgt)
        else:
            shutil.copy2(ep, out / "pronporm.exe")
    else:
        warns.append("未找到编译好的「pronporm.exe」，已先生成配置与启动脚本")

    # 2) 拷贝 ffmpeg.exe（供子端显卡转竖屏 / 剪片尾 / 检音抽帧使用）
    ff = vertical.ffmpeg_path()
    if ff and os.path.isfile(ff):
        shutil.copy2(ff, out / "ffmpeg.exe")
    else:
        warns.append("未找到 ffmpeg.exe，请手动拷一份 ffmpeg.exe 放进子端目录")

    # 3) 写入极简 config.json（纯局域网参数，不含任何业务或账号信息）
    share_unc = _unc_of_path(sr)
    cfg = {
        "master": master_addr,
        "token": token,
        "name": worker_name.strip() or "空置电脑",
        "share_root": sr,
        "share_unc": share_unc,
        "max_vert": max(1, min(5, int(max_vert))),
        "max_check": max(1, min(8, int(max_check))),
        "low_priority": bool(low_priority),
    }
    (out / "config.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    # 4) 生成「run.bat」（自动静默安装到本机 %LOCALAPPDATA%\pronporm 并开启开机自启；支持直接从共享盘双击，免手动拷本地）
    bat_on = (
        "@echo off\r\n"
        "set \"SRC=%~dp0\"\r\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -Command \""
        "$s = $env:SRC.TrimEnd('\\');"
        "$srcExe = Join-Path $s 'pronporm.exe';"
        "if (-not (Test-Path $srcExe)) { Write-Host 'ERROR: pronporm.exe not found (please extract zip first):' $srcExe -ForegroundColor Red; exit 1 };"
        "$dst = Join-Path $env:LOCALAPPDATA 'pronporm';"
        "New-Item -ItemType Directory -Force -Path $dst | Out-Null;"
        "$oldProc = ([string][char]0x7B97+[char]0x529B+[char]0x5B50+[char]0x7AEF);"
        "Get-Process -Name 'pronporm','minecraft',$oldProc -ErrorAction SilentlyContinue | Stop-Process -Force;"
        "Start-Sleep -Milliseconds 400;"
        "foreach ($f in @('pronporm.exe','ffmpeg.exe','config.json','uninstall.bat')) {"
        "  $p = Join-Path $s $f;"
        "  if (Test-Path $p) { Copy-Item -Force -LiteralPath $p -Destination (Join-Path $dst $f) }"
        "};"
        "$exe = Join-Path $dst 'pronporm.exe';"
        "$startup = [Environment]::GetFolderPath('Startup');"
        "$oldLnk1 = Join-Path $startup 'minecraft.lnk';"
        "$oldLnk2 = Join-Path $startup ([string][char]0x4F01+[char]0x9E45+[char]0x7B97+[char]0x529B+[char]0x5B50+[char]0x7AEF+'.lnk');"
        "foreach ($o in @($oldLnk1, $oldLnk2)) { if (Test-Path $o) { Remove-Item -Force $o } };"
        "$lnk = Join-Path $startup 'pronporm.lnk';"
        "$ws = New-Object -ComObject WScript.Shell;"
        "$sc = $ws.CreateShortcut($lnk);"
        "$sc.TargetPath = $exe;"
        "$sc.WorkingDirectory = $dst;"
        "$sc.Description = 'pronporm';"
        "$sc.Save();"
        "Start-Process -FilePath $exe -WorkingDirectory $dst -WindowStyle Hidden;"
        "Write-Host ('OK -> installed to ' + $dst) -ForegroundColor Green;"
        "Write-Host ('OK -> startup ' + $lnk) -ForegroundColor Green;"
        "\"\r\n"
        "if errorlevel 1 (\r\n"
        "  echo.\r\n"
        "  echo FAILED! Make sure you extracted the folder before running.\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        "echo.\r\n"
        "echo Done! Installed locally, auto-start enabled and running in background.\r\n"
        "pause\r\n"
    )
    (out / "run.bat").write_text(bat_on, encoding="ascii")

    bat_off = (
        "@echo off\r\n"
        "powershell -NoProfile -ExecutionPolicy Bypass -Command \""
        "$startup = [Environment]::GetFolderPath('Startup');"
        "$lnk = Join-Path $startup 'pronporm.lnk';"
        "$oldLnk1 = Join-Path $startup 'minecraft.lnk';"
        "$oldLnk2 = Join-Path $startup ([string][char]0x4F01+[char]0x9E45+[char]0x7B97+[char]0x529B+[char]0x5B50+[char]0x7AEF+'.lnk');"
        "$removed = $false;"
        "foreach ($p in @($lnk, $oldLnk1, $oldLnk2)) { if (Test-Path $p) { Remove-Item -Force $p; Write-Host ('Removed -> ' + $p) -ForegroundColor Yellow; $removed = $true } };"
        "if (-not $removed) { Write-Host 'No auto-start shortcut found.' };"
        "$oldProc = ([string][char]0x7B97+[char]0x529B+[char]0x5B50+[char]0x7AEF);"
        "Get-Process -Name 'pronporm','minecraft',$oldProc -ErrorAction SilentlyContinue | Stop-Process -Force;"
        "Start-Sleep -Milliseconds 400;"
        "$dst = Join-Path $env:LOCALAPPDATA 'pronporm';"
        "if (Test-Path $dst) { Remove-Item -Recurse -Force $dst -ErrorAction SilentlyContinue; Write-Host ('Cleaned -> ' + $dst) -ForegroundColor Yellow };"
        "Write-Host 'Stopped and cleaned.' -ForegroundColor Green;"
        "\"\r\n"
        "echo.\r\n"
        "pause\r\n"
    )
    (out / "uninstall.bat").write_text(bat_off, encoding="ascii")

    # 5) 写一份精简中性说明（不含业务字眼）
    readme = (
        f"pronporm ({cfg['name']})\n\n"
        f"1. 支持直接放在共享盘：在任意电脑上打开本目录，双击「run.bat」即自动静默安装到该电脑本地 %LOCALAPPDATA%\\pronporm，开启开机自启并在后台运行。\n"
        f"2. 停用并彻底清理：双击「uninstall.bat」，自动停止进程、删除开机自启并清空本地安装目录。\n"
        f"3. 盘符不一致会自动扫描 D:~Z:，也可在 config.json 中修改 share_root。\n"
    )
    (out / "README.txt").write_text(readme, encoding="utf-8")
    return str(out), warns


class _UplinkTestThread(QThread):
    prog = Signal(int, str)
    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, hub, worker_id: str):
        super().__init__()
        self.hub = hub
        self.worker_id = worker_id
        self._stop_flag = False

    def stop(self):
        self._stop_flag = True

    def run(self):
        try:
            res = self.hub.test_uplink_isolation(
                self.worker_id,
                duration=12.0,
                threads=16,
                on_progress=lambda step, msg: self.prog.emit(step, msg),
                stopped=lambda: self._stop_flag,
            )
            self.done.emit(res)
        except Exception as e:
            self.failed.emit(str(e))


class UplinkTestDialog(QDialog):
    """主机 vs 指定子端 · 三轮上行宽带实测弹窗（测完一键复制结果）。"""

    def __init__(self, hub, worker_id: str, worker_name: str, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.worker_id = worker_id
        self.worker_name = worker_name
        self._report_text = ""

        self.setWindowTitle(f"测上行宽带 · 主机 vs {worker_name}")
        self.resize(680, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        self.lab_title = QLabel(f"正在测「主机」与「{worker_name}」是否共用上行宽带…")
        self.lab_title.setStyleSheet("font-size:16px;font-weight:700;")
        self.lab_title.setWordWrap(True)
        root.addWidget(self.lab_title)

        self.lab_step = QLabel("一共跑 3 轮（主机单跑 12 秒 → 子端单跑 12 秒 → 同秒同跑 12 秒），总计约 38 秒，请稍等…")
        self.lab_step.setObjectName("muted")
        self.lab_step.setWordWrap(True)
        root.addWidget(self.lab_step)

        self.pbar = QProgressBar()
        self.pbar.setRange(0, 3)
        self.pbar.setValue(0)
        self.pbar.setFixedHeight(14)
        self.pbar.setTextVisible(False)
        root.addWidget(self.pbar)

        self.txt_report = QPlainTextEdit()
        self.txt_report.setReadOnly(True)
        self.txt_report.setPlaceholderText("测速完成后，这里会显示三轮完整数据与出口 IP 对比，点右下角可直接复制。")
        self.txt_report.setStyleSheet("font-family:'Consolas','Microsoft YaHei UI';font-size:12px;")
        root.addWidget(self.txt_report, 1)

        bot = QHBoxLayout()
        bot.setSpacing(8)
        self.b_retry = QPushButton("再测一次")
        self.b_retry.setVisible(False)
        self.b_retry.clicked.connect(self._start)
        bot.addWidget(self.b_retry)
        bot.addStretch(1)

        self.b_copy = QPushButton("一键复制结果")
        self.b_copy.setObjectName("primary")
        self.b_copy.setEnabled(False)
        self.b_copy.clicked.connect(self._copy)
        bot.addWidget(self.b_copy)

        self.b_close = QPushButton("取消")
        self.b_close.clicked.connect(self._on_close)
        bot.addWidget(self.b_close)
        root.addLayout(bot)

        self._wk: _UplinkTestThread | None = None
        self._start()

    def _start(self):
        self._report_text = ""
        self.txt_report.clear()
        self.b_copy.setEnabled(False)
        self.b_retry.setVisible(False)
        self.b_close.setText("取消")
        self.pbar.setRange(0, 3)
        self.pbar.setValue(0)
        self.lab_title.setStyleSheet("font-size:16px;font-weight:700;")
        self.lab_title.setText(f"正在测「主机」与「{self.worker_name}」是否共用上行宽带…")
        self.lab_step.setText("准备第 1/3 轮…")

        wk = _UplinkTestThread(self.hub, self.worker_id)
        self._wk = wk
        wk.prog.connect(self._on_prog)
        wk.done.connect(self._on_done)
        wk.failed.connect(self._on_fail)
        wk.start()

    def _on_prog(self, step: int, msg: str):
        self.pbar.setValue(max(0, min(3, step - 1)))
        self.lab_step.setText(msg)
        self.txt_report.appendPlainText(msg)

    def _on_done(self, res: dict):
        self._wk = None
        self.pbar.setValue(3)
        self._report_text = res.get("report") or ""
        kind = res.get("verdict_kind") or "shared"
        col = "#16a34a" if kind == "independent" else ("#d97706" if kind == "partial" else "#64748b")
        self.lab_title.setStyleSheet(f"font-size:16px;font-weight:700;color:{col};")
        self.lab_title.setText(res.get("verdict_short") or "测速完成")
        self.lab_step.setText("测速完成！点右下角「一键复制结果」就能直接发给我看。")
        self.txt_report.setPlainText(self._report_text)
        self.b_copy.setEnabled(True)
        self.b_retry.setVisible(True)
        self.b_close.setText("关闭")

    def _on_fail(self, err: str):
        self._wk = None
        self.lab_title.setStyleSheet("font-size:16px;font-weight:700;color:#dc2626;")
        self.lab_title.setText("上行测速未完成")
        self.lab_step.setText(err)
        self.txt_report.appendPlainText(f"\n失败：{err}")
        self.b_retry.setVisible(True)
        self.b_close.setText("关闭")

    def _copy(self):
        if self._report_text:
            QApplication.clipboard().setText(self._report_text)
            self.lab_step.setText("已复制到剪贴板！直接 Ctrl+V 粘贴给我就行。")

    def _on_close(self):
        if self._wk and self._wk.isRunning():
            self._wk.stop()
            self.lab_step.setText("正在停止当前测速轮次…")
            self._wk.wait(3000)
        self.accept()

    def closeEvent(self, ev):
        if self._wk and self._wk.isRunning():
            self._wk.stop()
            self._wk.wait(3000)
        super().closeEvent(ev)


class _NameLabel(QLabel):
    """支持双击改名的节点标题标签。"""
    doubleClicked = Signal()

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("双击可修改这台电脑的备注名（重连与更新后自动记住）")

    def mouseDoubleClickEvent(self, ev):
        self.doubleClicked.emit()
        super().mouseDoubleClickEvent(ev)


class WorkerDialog(QDialog):
    """驾驶舱风 · 算力节点管理弹窗。"""

    def __init__(self, st, parent=None, on_saved=None):
        super().__init__(parent)
        self.st = st
        self.on_saved = on_saved
        self.setWindowTitle("算力节点 · 局域网子端派单")
        self.resize(720, 600)

        root = QVBoxLayout(self)
        root.setSpacing(12)

        # 顶部驾驶舱结论条 + 主按钮
        top = QFrame()
        top.setObjectName("card")
        tl = QVBoxLayout(top)
        tl.setSpacing(6)
        row1 = QHBoxLayout()
        self.lab_hero = QLabel("正在读取算力节点…")
        self.lab_hero.setStyleSheet("font-size:17px;font-weight:700;")
        row1.addWidget(self.lab_hero, 1)
        self.b_update_all = QPushButton("更新子端")
        self.b_update_all.setObjectName("primary")
        self.b_update_all.setMinimumHeight(34)
        self.b_update_all.clicked.connect(self._update_all_workers)
        self.b_update_all.setVisible(False)
        row1.addWidget(self.b_update_all)
        self.b_export = QPushButton("一键生成子端包…")
        self.b_export.setObjectName("primary")
        self.b_export.setMinimumHeight(34)
        self.b_export.clicked.connect(self._export_bundle)
        row1.addWidget(self.b_export)
        tl.addLayout(row1)

        self.lab_conn = QLabel("")
        self.lab_conn.setObjectName("muted")
        self.lab_conn.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        tl.addWidget(self.lab_conn)
        root.addWidget(top)

        # 模式与操作条
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("子端分工模式："))
        self.c_mode = QComboBox()
        self.c_mode.addItem("转竖屏 + 上传发布全包（推荐，网速/显卡全翻倍）", worker_hub.MODE_FULL)
        self.c_mode.addItem("仅帮转竖屏，本机统一上传（公司共享总宽带时选这个）", worker_hub.MODE_TRANSCODE_ONLY)
        cur_m = str(self.st.get("worker_mode") or worker_hub.MODE_FULL)
        idx = self.c_mode.findData(cur_m)
        if idx >= 0:
            self.c_mode.setCurrentIndex(idx)
        self.c_mode.currentIndexChanged.connect(self._save_mode)
        mrow.addWidget(self.c_mode, 1)
        self.b_refresh = QPushButton("刷新状态")
        self.b_refresh.clicked.connect(self._refresh)
        mrow.addWidget(self.b_refresh)
        root.addLayout(mrow)

        # 智能加速开关条：4K大胖子瘦身 + 闲时自动预热
        opt_row = QHBoxLayout()
        opt_row.setSpacing(12)
        self.chk_slim = QCheckBox("4K / 高码率竖屏自动瘦身（省约 40% 上传时间，小视频不动）")
        self.chk_slim.setChecked(bool(self.st.get("enable_slim_vertical", True)))
        self.chk_slim.toggled.connect(self._save_accel_opts)
        opt_row.addWidget(self.chk_slim)

        self.chk_preheat = QCheckBox("闲时自动预热新目录")
        self.chk_preheat.setToolTip("主机空闲且有子端在线时，每隔 3 分钟悄悄让子端提前转竖屏和瘦身（绝不改标题不发稿）")
        self.chk_preheat.setChecked(bool(self.st.get("worker_preheat", True)))
        self.chk_preheat.toggled.connect(self._save_accel_opts)
        opt_row.addWidget(self.chk_preheat)

        opt_row.addStretch(1)
        self.b_preheat_now = QPushButton("立刻预热一次")
        self.b_preheat_now.setToolTip("立即让空闲子端提前预处理今天共享盘里已落稳的新视频（不发稿）")
        self.b_preheat_now.clicked.connect(self._run_preheat_now)
        opt_row.addWidget(self.b_preheat_now)
        root.addLayout(opt_row)

        # 在线与已记住子端卡片区
        g_nodes = QGroupBox("已记住的算力子端（双击名字可改名 · 平时停用点「待机」，随时一键「启动」）")
        nl = QVBoxLayout(g_nodes)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.nodes_box = QWidget()
        self.nodes_lay = QVBoxLayout(self.nodes_box)
        self.nodes_lay.setSpacing(8)
        self.nodes_lay.addStretch(1)
        self.scroll.setWidget(self.nodes_box)
        nl.addWidget(self.scroll)
        root.addWidget(g_nodes, 2)

        # 可展开的「按账号指定节点」设置
        g_as = QGroupBox("按账号手动指定节点（默认全自动分摊给空闲显卡，想固定派给某台再改）")
        al = QVBoxLayout(g_as)
        self.assign_scroll = QScrollArea()
        self.assign_scroll.setWidgetResizable(True)
        self.assign_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.assign_scroll.setMaximumHeight(165)
        self.assign_box = QWidget()
        self.assign_form = QFormLayout(self.assign_box)
        self.assign_combos: dict[str, QComboBox] = {}
        self.assign_scroll.setWidget(self.assign_box)
        al.addWidget(self.assign_scroll)
        ar = QHBoxLayout()
        b_all_auto = QPushButton("全部恢复自动分摊")
        b_all_auto.clicked.connect(self._reset_assign)
        ar.addWidget(b_all_auto)
        ar.addStretch(1)
        al.addLayout(ar)
        root.addWidget(g_as, 1)

        # 底部关闭
        bot = QHBoxLayout()
        bot.addStretch(1)
        b_ok = QPushButton("关闭")
        b_ok.clicked.connect(self.accept)
        bot.addWidget(b_ok)
        root.addLayout(bot)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(2000)
        self._refresh()

    def _ensure_host_hint(self) -> tuple[bool, str]:
        h = lansync.active_host()
        _hn, ips = lansync.host_info()
        ip = ips[0] if ips else "127.0.0.1"
        port = (h.bound_port if h else int(self.st.get("lan_port") or lansync.DEFAULT_PORT))
        tok = (h.token if h else str(self.st.get("lan_token") or ""))
        if h is not None:
            return True, f"主控监听中：{ip}:{port}  ·  配对码：{tok or '(未设)'}  ·  子端只领临时通行证，不存任何账号永久密钥"
        return False, f"提示：当前未开启「局域网主机」模式（设置 → 局域网互通 切为「主机」即可接子端；地址 {ip}:{port}）"

    def _clear_lay(self, lay):
        while lay.count():
            it = lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

    def _refresh(self):
        host_ok, hint = self._ensure_host_hint()
        self.lab_conn.setText(hint)
        hub = worker_hub.active_hub()
        ws = hub.list_workers() if hub else []
        online = [w for w in ws if w["online"]]
        idle = [w for w in online if not w["paused"] and not w["busy_tasks"] and not w.get("updating")]
        upd_cands = [w for w in online if w.get("update_available") and w.get("can_update") and not w.get("updating")]
        updating_n = sum(1 for w in ws if w.get("updating"))
        self.b_update_all.setVisible(bool(upd_cands))
        if upd_cands:
            self.b_update_all.setText(f"远程更新子端 ({len(upd_cands)})")
        if self._timer.interval() != (1000 if updating_n else 2000):
            self._timer.setInterval(1000 if updating_n else 2000)
        if not host_ok:
            self.lab_hero.setText("主控局域网服务未开启（去左下角「设置 → 局域网」选主机模式）")
        elif updating_n:
            self.lab_hero.setText(f"正在后台静默更新 {updating_n} 台子端（对方屏幕无弹窗，完成后自动重连）")
        elif not online:
            self.lab_hero.setText("目前仅本机干活 · 还没有算力子端连进来")
        elif upd_cands:
            self.lab_hero.setText(f"{len(online)} 台算力子端在线 · 有 {len(upd_cands)} 台可一键远程更新")
        else:
            self.lab_hero.setText(f"{len(online)} 台算力子端在线（{len(idle)} 台空闲）· AI 助手会自动派单分担")

        self._clear_lay(self.nodes_lay)
        if not ws:
            empty = QLabel("把「一键生成子端包」放到共享盘，在空置电脑上双击「run.bat」即自动装到本地盘并静默上线。")
            empty.setObjectName("muted")
            empty.setWordWrap(True)
            self.nodes_lay.addWidget(empty)
        else:
            for w in ws:
                card = QFrame()
                card.setObjectName("card")
                cl = QHBoxLayout(card)
                info_col = QVBoxLayout()
                st_str = w["state"]
                share_ok = bool(w.get("share_ok", True))
                updating = bool(w.get("updating", False))
                color = "#3b82f6" if updating else (
                    "#16a34a" if (w["online"] and not w["paused"] and share_ok) else (
                        "#dc2626" if (w["online"] and (not share_ok or w.get("last_error"))) else (
                            "#d97706" if w["paused"] else "#94a3b8"
                        )
                    )
                )
                ver_badge = ""
                if updating:
                    ver_badge = "  <span style='color:#3b82f6;font-size:12px;'>[更新中]</span>"
                elif w.get("up_to_date"):
                    ver_badge = "  <span style='color:#16a34a;font-size:12px;'>[最新]</span>"
                elif w.get("update_available"):
                    ver_badge = "  <span style='color:#d97706;font-size:12px;'>[有新版]</span>"
                title = _NameLabel(
                    f"<b>{w['name']}</b>  <span style='color:{color};font-weight:600;'>● {st_str}</span>"
                    f"{ver_badge}  <span style='color:#888;'>({w['ip'] or '未记录IP'})</span>"
                )
                wid = w["worker_id"]
                title.doubleClicked.connect(lambda _id=wid, _n=w["name"]: self._rename_worker(_id, _n))
                info_col.addWidget(title)
                s = w["stats"]
                sub_txt = (
                    f"显卡：{w['gpu'] or '未知'} · 共享盘：{w['share_root'] or '-'} · "
                    f"已帮转 {s.get('vert_ok', 0)} / 帮查 {s.get('check_ok', 0)} / 帮发 {s.get('pub_ok', 0)}"
                )
                if updating:
                    sub_txt += f"\n静默更新：{w.get('update_state') or '正在后台处理…'}（子端不弹任何窗口）"
                elif not w["online"]:
                    ls = float(w.get("last_seen") or 0.0)
                    ls_str = time.strftime("%m-%d %H:%M", time.localtime(ls)) if ls > 0 else "未知"
                    sub_txt += f"\n上次在线：{ls_str} · 若已配开机自启，重启电脑会自动上线；若被彻底退出需手动再开"
                elif w.get("last_error"):
                    sub_txt += f"\n异常：{w['last_error']}"
                elif w["online"] and not share_ok:
                    sub_txt += "\n异常：该电脑找不到共享盘目录，请检查共享盘是否已映射或在 config.json 里修改 share_root"
                elif w["paused"]:
                    sub_txt += "\n已待机（0% 显卡/CPU 占用），随时点右侧「启动」立刻恢复干活"
                elif w["busy_tasks"]:
                    t0 = w["busy_tasks"][0]
                    sub_txt += f"\n当前：[{t0['account']}] {t0['stage']} · {t0['title'][:22]}"
                sub = QLabel(sub_txt)
                sub.setWordWrap(True)
                sub.setObjectName("muted")
                info_col.addWidget(sub)
                cl.addLayout(info_col, 1)

                if updating:
                    b_u = QPushButton("更新中…")
                    b_u.setEnabled(False)
                    cl.addWidget(b_u)
                elif w["online"]:
                    if w.get("update_available"):
                        b_u = QPushButton("远程更新")
                        if w.get("can_update"):
                            b_u.setObjectName("primary")
                            b_u.clicked.connect(lambda _=False, _id=wid, _n=w["name"]: self._update_worker(_id, _n))
                        else:
                            b_u.setEnabled(False)
                            b_u.setToolTip("旧版子端不支持远程更新，请最后一次手动替换为新版 pronporm.exe")
                        cl.addWidget(b_u)
                    b_spd = QPushButton("测上行宽带")
                    b_spd.setToolTip("3 轮对照实测（约 38 秒）：检查这台电脑和主机是否共用同一条上行宽带")
                    b_spd.clicked.connect(lambda _=False, _id=wid, _n=w["name"]: self._test_uplink(_id, _n))
                    cl.addWidget(b_spd)
                    if w["master_paused"] or w["paused"]:
                        b_p = QPushButton("启动")
                        b_p.setObjectName("primary")
                        b_p.setToolTip("1 秒唤醒这台电脑恢复接单")
                        b_p.clicked.connect(lambda _=False, _id=wid: self._toggle_pause(_id, False))
                    else:
                        b_p = QPushButton("待机")
                        b_p.setToolTip("停止派单并保持后台休眠（0% 显卡/CPU），随时可再点「启动」")
                        b_p.clicked.connect(lambda _=False, _id=wid: self._toggle_pause(_id, True))
                    cl.addWidget(b_p)
                    b_q = QPushButton("彻底退出")
                    b_q.setToolTip("完全关闭对方电脑上的后台程序（关闭后无法隔空拉起）")
                    b_q.clicked.connect(lambda _=False, _id=wid, _n=w["name"]: self._shutdown_worker(_id, _n))
                    cl.addWidget(b_q)
                else:
                    b_rn = QPushButton("改名")
                    b_rn.clicked.connect(lambda _=False, _id=wid, _n=w["name"]: self._rename_worker(_id, _n))
                    cl.addWidget(b_rn)
                    b_rm = QPushButton("移除")
                    b_rm.clicked.connect(lambda _=False, _id=wid: self._remove_offline(_id))
                    cl.addWidget(b_rm)
                self.nodes_lay.addWidget(card)
        self.nodes_lay.addStretch(1)
        self._rebuild_assign(ws)

    def _rebuild_assign(self, ws: list[dict]):
        # 只在账号或子端名集合变化时重建下拉框，避免刷新打断用户操作
        nicks = apiacc.nicks()
        wnames = [w["name"] for w in ws if w.get("name")]
        sig = (tuple(nicks), tuple(wnames))
        if getattr(self, "_assign_sig", None) == sig:
            return
        self._assign_sig = sig
        while self.assign_form.rowCount():
            self.assign_form.removeRow(0)
        self.assign_combos.clear()
        cur_map = dict(self.st.get("worker_assign") or {})
        for nk in nicks:
            cb = QComboBox()
            cb.addItem("自动分摊（空闲显卡自动领单）", "auto")
            cb.addItem("仅本机", "local")
            seen = {"auto", "local"}
            for wn in wnames:
                if wn not in seen:
                    cb.addItem(f"优先派给：{wn}", wn)
                    seen.add(wn)
            cur = str(cur_map.get(nk) or "auto")
            if cur not in seen:
                cb.addItem(f"优先派给：{cur}（离线）", cur)
            ix = cb.findData(cur)
            if ix >= 0:
                cb.setCurrentIndex(ix)
            cb.currentIndexChanged.connect(lambda _=0, _nk=nk, _cb=cb: self._save_assign(_nk, str(_cb.currentData() or "auto")))
            self.assign_combos[nk] = cb
            self.assign_form.addRow(nk, cb)

    def _save_mode(self):
        self.st["worker_mode"] = str(self.c_mode.currentData() or worker_hub.MODE_FULL)
        self.st.save()
        if self.on_saved:
            self.on_saved()

    def _save_accel_opts(self):
        self.st["enable_slim_vertical"] = self.chk_slim.isChecked()
        self.st["worker_preheat"] = self.chk_preheat.isChecked()
        self.st.save()

    def _run_preheat_now(self):
        hub = worker_hub.active_hub()
        if not hub or hub.remote_vert_capacity() <= 0:
            QMessageBox.information(self, "闲时预热", "当前没有在线空闲的算力子端，等子端上线后再试。")
            return
        w = self.parent()
        ctrl = getattr(w, "preheat_ctrl", None)
        if ctrl is None:
            from qe import preheat
            ctrl = preheat.PreheatController(self.st, getattr(w, "rec", None), is_busy=lambda: False)
        if ctrl.is_running():
            QMessageBox.information(self, "闲时预热", "子端正在后台预热中，请稍候。")
            return
        started = ctrl.trigger_async(force=True)
        if started:
            self.lab_hero.setText("已派出子端在后台预热今天的新素材（只转竖屏/瘦身，绝不发稿）")
        else:
            QMessageBox.information(self, "闲时预热", "主机当前正在执行正式任务，等空闲后再预热。")

    def _save_assign(self, nick: str, val: str):
        m = dict(self.st.get("worker_assign") or {})
        if val == "auto":
            m.pop(nick, None)
        else:
            m[nick] = val
        self.st["worker_assign"] = m
        self.st.save()

    def _reset_assign(self):
        self.st["worker_assign"] = {}
        self.st.save()
        self._assign_sig = None
        self._refresh()

    def _toggle_pause(self, wid: str, paused: bool):
        hub = worker_hub.active_hub()
        if hub:
            hub.set_master_pause(wid, paused)
        self._refresh()

    def _test_uplink(self, wid: str, name: str):
        hub = worker_hub.active_hub()
        if not hub:
            return
        w = next((x for x in hub.list_workers() if x["worker_id"] == wid), None)
        if not w or not w.get("online"):
            QMessageBox.warning(self, "无法测速", f"「{name}」当前不在线。")
            return
        if w.get("paused"):
            QMessageBox.information(self, "请先启动子端", f"「{name}」现在处于待机状态，请先点「启动」再测上行宽带。")
            return
        if w.get("update_available") and w.get("can_update"):
            if QMessageBox.question(
                self, "子端有新版（含测速功能）",
                f"「{name}」当前还是旧版子端，需要先远程静默更新（约 8 秒）才能测上行宽带。\n\n"
                "现在先给它一键远程更新吗？（更完自动重连后，再点「测上行宽带」即可）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            ) == QMessageBox.StandardButton.Yes:
                ok, msg = hub.request_update(wid)
                if not ok:
                    QMessageBox.warning(self, "无法更新", msg)
                self._refresh()
            return
        dlg = UplinkTestDialog(hub, wid, name, parent=self)
        dlg.exec()

    def _update_worker(self, wid: str, name: str):
        if QMessageBox.question(
            self, "远程静默更新子端",
            f"确定让「{name}」在后台静默更新到最新版 pronporm.exe 吗？\n\n"
            f"· 正在跑的转码会先做完，不中断当前任务；\n"
            f"· 若对方原先跑在共享盘或旧名下，更新后会自动迁到本地盘并更新开机自启，约 8 秒重新上线，对方屏幕不弹任何窗口。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        ) != QMessageBox.StandardButton.Yes:
            return
        hub = worker_hub.active_hub()
        if not hub:
            return
        ok, msg = hub.request_update(wid)
        if not ok:
            QMessageBox.warning(self, "无法更新", msg)
        self._refresh()

    def _update_all_workers(self):
        hub = worker_hub.active_hub()
        if not hub:
            return
        cands = [w for w in hub.list_workers() if w["online"] and w.get("update_available") and w.get("can_update") and not w.get("updating")]
        if not cands:
            return
        names = "、".join(w["name"] for w in cands)
        if QMessageBox.question(
            self, "批量远程静默更新",
            f"确定让以下 {len(cands)} 台子端后台静默更新到最新版吗？\n{names}\n\n"
            f"正在跑的转码会先做完，约 8 秒自动重新上线，对方屏幕不弹任何窗口。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        ) != QMessageBox.StandardButton.Yes:
            return
        errs = []
        for w in cands:
            ok, msg = hub.request_update(w["worker_id"])
            if not ok:
                errs.append(f"{w['name']}：{msg}")
        if errs:
            QMessageBox.warning(self, "部分未发起更新", "\n".join(errs))
        self._refresh()

    def _rename_worker(self, wid: str, cur_name: str):
        new_name, ok = QInputDialog.getText(
            self, "给子端起个备注名",
            "输入好认的名字（如 靠窗2060 / 2号空置机；留空可恢复默认名）：",
            text=cur_name,
        )
        if not ok:
            return
        hub = worker_hub.active_hub()
        if not hub:
            return
        ok_r, res = hub.rename_worker(wid, new_name, st=self.st)
        if not ok_r:
            QMessageBox.warning(self, "改名失败", res)
            return
        self._assign_sig = None
        self._refresh()

    def _shutdown_worker(self, wid: str, name: str):
        if QMessageBox.question(
            self, "彻底退出子端",
            f"确定彻底关闭「{name}」后台程序吗？\n\n"
            f"· 彻底退出后程序不再运行，主机无法隔空再次启动（需等该电脑重启开机自启，或手动点开 run.bat）；\n"
            f"· 如果只是暂时停用、以后想一键启动，建议点「No」改用「待机」。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        hub = worker_hub.active_hub()
        if hub:
            hub.request_shutdown(wid)
        self._refresh()

    def _remove_offline(self, wid: str):
        hub = worker_hub.active_hub()
        if hub:
            hub.remove_offline(wid)
        self._refresh()

    def _export_bundle(self):
        name, ok = QInputDialog.getText(self, "生成子端部署包", "给这台子端起个好认的名字（如 空置电脑 / 同事A）：", text="空置电脑")
        if not ok or not name.strip():
            return
        d = QFileDialog.getExistingDirectory(self, "选一个文件夹放子端包（可直接选桌面或 U 盘 / 共享盘）")
        if not d:
            return
        target = os.path.join(d, "pronporm")
        try:
            out_dir, warns = export_worker_bundle(self.st, target, worker_name=name.strip())
        except Exception as e:
            QMessageBox.warning(self, "生成失败", f"生成子端包失败：{e}")
            return
        msg = f"已生成纯后台子端包：\n{out_dir}\n\n放到共享盘后，在「{name.strip()}」上双击「run.bat」即自动装到对方本地盘、开启开机自启并静默上线。"
        if warns:
            msg += "\n\n注意：\n· " + "\n· ".join(warns)
        QMessageBox.information(self, "生成完成", msg)
        try:
            os.startfile(out_dir)
        except OSError:
            pass
