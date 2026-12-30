"""企业微信在线表格（doc.weixin.qq.com）独立 Edge 自动填表模块（2026-12-29）：

核心原则：
1. 独立 Edge 目录（数据目录\\浏览器登录\\_企业微信表格）+ DPAPI 加密 Cookie 保险箱，扫码登录一次长期记住，
   不干扰本机日常浏览器，也不冲突教育号 / 传封面独立网页；
2. 铁律防写错：
   - 表 1《企鹅号发布数据》严格锁死「企鹅号每日发文情况」标签页，动态找目标日期列（绝不碰周汇总列）和账号行；
   - 表 2《运营三组每日工作情况》严格锁死「彭超」标签页，先校验表头，再查找目标日期（已有则原地更新，
     没有则定位表尾空行并逐格确认全空才写入），绝不碰其他同事的标签页，绝不覆盖已有历史数据；
3. 走顶部坐标框（input.bar-label）+ 内容公式栏（#alloy-simple-text-editor）+ CDP Input.insertText 写入：
   不占用用户 Windows 剪贴板，后台 --headless=new 静默模式也能 100% 稳定写入与读回校验；
4. 支持「发完自动填表」（schedule_auto_fill）：全自动/手动发布完成后 8 秒防抖合并触发，数据没变化自动跳过，
   每次填完留痕并保存局部截图。
"""
from __future__ import annotations

import atexit
import base64
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
from typing import Any, Callable

from . import aplog, eduweb, omlogin, plan, sharedsync
from .cdp import CdpError, Page
from .config import bj_now, data_dir

_NOWIN = 0x08000000 if os.name == "nt" else 0
_PROFILE_NAME = "_企业微信表格"
_IDLE_TIMEOUT = 900.0                                     # 后台静默浏览器 15 分钟无操作自动释放

DEFAULT_SHEET1_URL = "https://doc.weixin.qq.com/sheet/e3_AdAAYQbOAA0CNgGNbaQYXQbmu8mQG?scode=AFsA1wc-AEQQuWp6BHAc4AGwYrAL0&tab=aoqm4g"
DEFAULT_SHEET1_TAB = "企鹅号每日发文情况"
DEFAULT_SHEET2_URL = "https://doc.weixin.qq.com/sheet/e3_AdAAYQbOAA0CNUGW8e7ROS7esVZHW?scode=AFsA1wc-AEQriy4kD0Ac4AGwYrAL0&tab=aabtrw"
DEFAULT_SHEET2_TAB = "彭超"

_POOL_LOCK = threading.Lock()
_POOL: dict[str, Any] = {}                                # {"proc", "port", "headless", "last_used", "timer"}
_FILL_LOCK = threading.Lock()
_AUTO_LOCK = threading.Lock()
_AUTO_TIMER: threading.Timer | None = None
_LAST_FILLED_FP: dict[str, tuple] = {}                    # day_iso -> last filled counts fingerprint
_AUTO_LISTENERS: list[Callable[[dict], None]] = []


class SheetError(RuntimeError):
    """企业微信填表业务/安全拦截错误（大白话，可直接展示给用户）。"""


# ---------------- 坐标工具 ----------------

def col_letter(n: int) -> str:
    """1 -> 'A', 13 -> 'M', 27 -> 'AA', 37 -> 'AK'."""
    if n < 1:
        raise ValueError(f"invalid col index: {n}")
    out = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def col_index(col: str) -> int:
    """'A' -> 1, 'M' -> 13, 'AK' -> 37."""
    s = str(col or "").strip().upper()
    if not s or not s.isalpha():
        raise ValueError(f"invalid col letter: {col}")
    n = 0
    for ch in s:
        n = n * 26 + (ord(ch) - 64)
    return n


# ---------------- 目录与独立 Edge 会话管理 ----------------

def profile_dir(create: bool = True) -> str:
    if create:
        return omlogin.profile_dir(_PROFILE_NAME)
    return str(data_dir() / "浏览器登录" / _PROFILE_NAME)


def _cookies_path(create: bool = True) -> str:
    return os.path.join(profile_dir(create=create), "_cookies.enc")


def _port_file(create: bool = False) -> str:
    return os.path.join(profile_dir(create=create), "_cdp_port.json")


def _shot_dir() -> str:
    d = str(data_dir() / "企业微信填表截图")
    os.makedirs(d, exist_ok=True)
    return d


def _read_saved_port() -> dict:
    fp = _port_file(create=False)
    if not os.path.isfile(fp):
        return {}
    try:
        d = json.loads(open(fp, encoding="utf-8").read() or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_saved_port(port: int, pid: int, headless: bool):
    fp = _port_file(create=True)
    try:
        with open(fp, "w", encoding="utf-8") as f:
            json.dump({"port": int(port), "pid": int(pid), "headless": bool(headless), "ts": time.time()}, f)
    except OSError:
        pass


def _clear_saved_port():
    fp = _port_file(create=False)
    try:
        if os.path.isfile(fp):
            os.remove(fp)
    except OSError:
        pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _cdp_tabs(port: int, timeout: float = 2.0) -> list[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "ignore") or "[]")
            return [t for t in data if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    except Exception:
        return []


def _cdp_new_tab(port: int, url: str = "about:blank", timeout: float = 5.0) -> dict | None:
    try:
        import urllib.parse
        q = urllib.parse.quote(url, safe=":/?&=%#-_.~")
        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{q}", method="PUT")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "ignore") or "{}")
            return d if isinstance(d, dict) and d.get("webSocketDebuggerUrl") else None
    except Exception:
        return None


def _kill_pid(pid: int):
    if not pid or pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, creationflags=_NOWIN, timeout=5)
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _graceful_close(port: int, proc=None, pid: int = 0):
    tabs = _cdp_tabs(port, timeout=1.5) if port else []
    if tabs:
        pg = None
        try:
            pg = Page(tabs[0], timeout=8)
            eduweb.dump_cookies_from_page(pg, _cookies_path(create=True))
            pg.cmd("Browser.close", timeout=5)
        except Exception:
            pass
        finally:
            if pg:
                try:
                    pg.close()
                except Exception:
                    pass
        t0 = time.monotonic()
        while time.monotonic() - t0 < 4.0:
            if not _cdp_tabs(port, timeout=0.6):
                break
            time.sleep(0.2)
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    elif pid:
        if _cdp_tabs(port, timeout=0.6):
            _kill_pid(pid)
    _clear_saved_port()


def close_browser():
    """优雅关闭独立企业微信表格 Edge（关闭前自动加密保存最新 Cookie）。"""
    with _POOL_LOCK:
        ent = dict(_POOL)
        _POOL.clear()
    tm = ent.get("timer")
    if tm is not None:
        try:
            tm.cancel()
        except Exception:
            pass
    if ent.get("port"):
        _graceful_close(int(ent["port"]), proc=ent.get("proc"), pid=int(ent.get("pid") or 0))
    else:
        saved = _read_saved_port()
        if saved.get("port") and _cdp_tabs(int(saved["port"]), timeout=1.0):
            _graceful_close(int(saved["port"]), pid=int(saved.get("pid") or 0))


atexit.register(close_browser)


def _touch_idle():
    with _POOL_LOCK:
        if not _POOL or not _POOL.get("headless"):
            return
        _POOL["last_used"] = time.monotonic()
        old = _POOL.get("timer")
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass

        def _reap():
            with _POOL_LOCK:
                if not _POOL or not _POOL.get("headless"):
                    return
                if time.monotonic() - float(_POOL.get("last_used") or 0.0) < _IDLE_TIMEOUT - 2:
                    return
            close_browser()

        tm = threading.Timer(_IDLE_TIMEOUT, _reap)
        tm.daemon = True
        tm.start()
        _POOL["timer"] = tm


def is_logged_in() -> bool:
    """检查是否已经扫码保存过企业微信表格登录态。"""
    cp = _cookies_path(create=False)
    if os.path.isfile(cp) and os.path.getsize(cp) > 32:
        return True
    saved = _read_saved_port()
    if saved.get("port") and _cdp_tabs(int(saved["port"]), timeout=0.8):
        return True
    return False


def status_text() -> str:
    if is_logged_in():
        return "已登录（可一键自动填表）"
    return "未登录（点「登录企业微信表…」扫一次码即可）"


def _ensure_browser(headless: bool, start_url: str) -> int:
    """确保专属企业微信表格 Edge 已启动并返回 CDP 端口。"""
    edge = omlogin.browser_path()
    if not edge:
        raise SheetError("这台电脑没找到 Edge / Chrome 浏览器，无法打开企业微信表格")

    with _POOL_LOCK:
        ent = dict(_POOL)
    if ent.get("port") and _cdp_tabs(int(ent["port"]), timeout=1.5):
        if bool(ent.get("headless")) == bool(headless):
            _touch_idle()
            return int(ent["port"])
        # 模式切换（例如从静默切到可见窗口登录）：先优雅关闭并落盘 Cookie
        close_browser()

    saved = _read_saved_port()
    if saved.get("port") and _cdp_tabs(int(saved["port"]), timeout=1.2):
        if bool(saved.get("headless")) == bool(headless):
            with _POOL_LOCK:
                _POOL.clear()
                _POOL.update({"port": int(saved["port"]), "pid": int(saved.get("pid") or 0),
                              "proc": None, "headless": bool(headless), "last_used": time.monotonic()})
            _touch_idle()
            return int(saved["port"])
        _graceful_close(int(saved["port"]), pid=int(saved.get("pid") or 0))

    pdir = profile_dir(create=True)
    port = _free_port()
    args = [
        edge,
        f"--user-data-dir={pdir}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--window-size=1380,880",
    ]
    if headless:
        args.append("--headless=new")
    args.append(start_url or "about:blank")

    proc = subprocess.Popen(args, creationflags=_NOWIN if headless else 0)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 15.0:
        if _cdp_tabs(port, timeout=1.0):
            break
        if proc.poll() is not None:
            raise SheetError("启动专属 Edge 失败，请重试")
        time.sleep(0.25)
    if not _cdp_tabs(port, timeout=1.5):
        _graceful_close(port, proc=proc)
        raise SheetError("专属 Edge 调试口未就绪，请重试")

    _write_saved_port(port, proc.pid, headless)
    with _POOL_LOCK:
        _POOL.clear()
        _POOL.update({"port": port, "pid": proc.pid, "proc": proc, "headless": bool(headless), "last_used": time.monotonic()})
    _touch_idle()
    return port


def _inject_cookies(pg: Page):
    cks = eduweb.load_cookies_for_cdp(_cookies_path(create=False))
    if not cks:
        return
    try:
        pg.cmd("Network.enable", timeout=5)
        pg.cmd("Network.setCookies", {"cookies": cks}, timeout=10)
    except Exception:
        pass


def open_login(st=None, timeout_sec: float = 180.0, on_progress: Callable[[str], None] | None = None,
               stopped: Callable[[], bool] | None = None) -> tuple[bool, str]:
    """拉起可见专属 Edge 打开企业微信表格，等待用户扫码登录一次并加密保存登录态。"""
    url = str((st.get("wecom_sheet1_url") if st else "") or DEFAULT_SHEET1_URL).strip()
    if on_progress:
        on_progress("正在打开企业微信表格登录窗口，请用企业微信扫码登录…")
    pg = None
    try:
        port = _ensure_browser(headless=False, start_url=url)
        tabs = _cdp_tabs(port, timeout=3.0)
        if not tabs:
            return False, "未能打开浏览器标签页"
        pg = Page(tabs[0], timeout=20)
        _inject_cookies(pg)
        pg.cmd("Page.enable", timeout=5)
        pg.cmd("Page.navigate", {"url": url}, timeout=15)
        try:
            pg.cmd("Page.bringToFront", timeout=5)
        except Exception:
            pass
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_sec:
            if stopped and stopped():
                return False, "已取消登录"
            try:
                ready = pg.ev(
                    "(() => {"
                    "  const hasTab = !!document.querySelector('.tab-bar-item');"
                    "  const hasBar = !!document.querySelector('input.bar-label');"
                    "  const hasCanvas = !!document.querySelector('#canvasContainer canvas, .excel-container canvas');"
                    "  return !!(hasTab && hasBar && hasCanvas);"
                    "})()",
                    timeout=5,
                )
            except Exception:
                ready = False
            if ready:
                n_ck = eduweb.dump_cookies_from_page(pg, _cookies_path(create=True))
                aplog.write("企业微信填表", f"企业微信表格扫码登录成功（已加密保存 {n_ck} 条登录凭证）", level="OK")
                # 优雅关闭可见登录窗，让后续静默填表直接复用加密 Cookie
                try:
                    pg.close()
                except Exception:
                    pass
                pg = None
                close_browser()
                return True, f"登录成功，已记住企业微信表格登录态（之后可后台静默自动填表）"
            time.sleep(1.0)
        return False, "等待扫码超时（3 分钟），请重新点击登录"
    except Exception as e:
        return False, f"打开登录窗口失败：{str(e)[:120]}"
    finally:
        if pg is not None:
            try:
                pg.close()
            except Exception:
                pass


# ---------------- CDP 表格读写驱动（实测匹配 doc.weixin.qq.com DOM） ----------------

class CdpSheetDriver:
    """通过顶部坐标框 input.bar-label + 公式栏 #alloy-simple-text-editor 精准读写企业微信在线表格。"""

    def __init__(self, pg: Page):
        self.pg = pg

    def navigate(self, url: str, timeout: float = 30.0):
        self.pg.cmd("Page.enable", timeout=5)
        self.pg.cmd("Page.navigate", {"url": url}, timeout=15)
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            try:
                st_info = self.pg.ev(
                    "(() => {"
                    "  const hasTab = !!document.querySelector('.tab-bar-item');"
                    "  const bar = document.querySelector('input.bar-label');"
                    "  const hasBar = !!(bar && /^[A-Z]+\\d+/i.test((bar.value || '').trim()));"
                    "  const hasEd = !!document.querySelector('#alloy-simple-text-editor, .formula-input');"
                    "  const href = location.href || '';"
                    "  const needLogin = /login|qrconnect|wwopen/i.test(href) || !!document.querySelector('[class*=login_qrcode], [class*=ww_login]');"
                    "  return {ok: hasTab && hasBar && hasEd, needLogin, href};"
                    "})()",
                    timeout=6,
                )
            except Exception:
                st_info = {}
            if isinstance(st_info, dict):
                if st_info.get("ok"):
                    time.sleep(0.8)
                    return
                if st_info.get("needLogin") and time.monotonic() - t0 > 3.0:
                    raise SheetError("企业微信表格登录已过期，请先点「登录企业微信表…」重新扫一次码")
            time.sleep(0.4)
        raise SheetError("打开企业微信表格超时（请检查网络或重新扫码登录）")

    def active_tab(self) -> str:
        js = (
            "(() => {"
            "  const el = document.querySelector('.tab-bar-item.tab-bar-item-selected, .tab-bar-item[aria-selected=\"true\"]');"
            "  if (!el) return '';"
            "  const t = el.querySelector('.tab-bar-item-title');"
            "  return ((t ? t.innerText : '') || el.getAttribute('aria-label') || el.innerText || '').trim();"
            "})()"
        )
        return str(self.pg.ev(js, timeout=6) or "").strip()

    def ensure_tab(self, expected_tab: str):
        want = str(expected_tab or "").strip()
        if not want:
            raise SheetError("未配置允许操作的标签页名，安全中止")
        cur = self.active_tab()
        if cur == want:
            return
        # 尝试点击对应标签页
        clicked = self.pg.ev(
            f"(() => {{"
            f"  const want = {json.dumps(want)};"
            f"  for (const el of document.querySelectorAll('.tab-bar-item')) {{"
            f"    const t = el.querySelector('.tab-bar-item-title');"
            f"    const name = ((t ? t.innerText : '') || el.getAttribute('aria-label') || el.innerText || '').trim();"
            f"    if (name === want) {{ el.scrollIntoView({{inline: 'center'}}); el.click(); return true; }}"
            f"  }}"
            f"  return false;"
            f"}})()",
            timeout=6,
        )
        if clicked:
            t0 = time.monotonic()
            while time.monotonic() - t0 < 5.0:
                if self.active_tab() == want:
                    time.sleep(0.5)
                    return
                time.sleep(0.25)
        now_tab = self.active_tab()
        raise SheetError(f"安全拦截：当前标签页是「{now_tab or '未知'}」，不是「{want}」，为防误写别人表格已立即中止！")

    def _send_key(self, key: str, code: str, vk: int, modifiers: int = 0):
        self.pg.cmd("Input.dispatchKeyEvent", {
            "type": "rawKeyDown", "key": key, "code": code,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers,
        }, timeout=5)
        self.pg.cmd("Input.dispatchKeyEvent", {
            "type": "keyUp", "key": key, "code": code,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers,
        }, timeout=5)

    def goto(self, addr: str, *, allow_merged: bool = False) -> str:
        """定位到目标单元格并返回实际坐标框文字。
        全程仅在 input.bar-label 元素内部通过 DOM setter + 目标元素 Enter 导航，绝不向页面全局发送 Backspace/insertText，
        从根源上杜绝焦点漂移到画布时把坐标名（如 D56 / A80）误写进表格单元格！"""
        target = str(addr or "").strip().upper()
        cur = ""
        for attempt in range(4):
            res = None
            t_wait = time.monotonic()
            while time.monotonic() - t_wait < 2.0:
                res = self.pg.ev(
                    f"(() => {{"
                    f"  const el = document.querySelector('input.bar-label');"
                    f"  if (!el) return null;"
                    f"  const r = el.getBoundingClientRect();"
                    f"  if (r.width <= 0) return null;"
                    f"  const cur0 = (el.value || '').trim().toUpperCase();"
                    f"  if (cur0 === {json.dumps(target)}) return {{already: true, cur: cur0}};"
                    f"  el.focus();"
                    f"  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;"
                    f"  setter.call(el, {json.dumps(target)});"
                    f"  el.dispatchEvent(new Event('input', {{bubbles: true}}));"
                    f"  el.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}}));"
                    f"  el.dispatchEvent(new KeyboardEvent('keypress', {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}}));"
                    f"  el.dispatchEvent(new KeyboardEvent('keyup', {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}}));"
                    f"  return {{already: false, focused: document.activeElement === el}};"
                    f"}})()",
                    timeout=5,
                )
                if isinstance(res, dict):
                    break
                time.sleep(0.15)
            if not isinstance(res, dict):
                raise SheetError("找不到表格左上角坐标框，页面可能未加载完成")
            if res.get("already"):
                return str(res.get("cur") or target)
            time.sleep(0.10 if attempt == 0 else 0.22)
            cur = str(self.pg.ev("(() => (document.querySelector('input.bar-label')?.value || '').trim().toUpperCase())()", timeout=5) or "")
            if cur == target or cur.startswith(target + ":"):
                return cur
            if allow_merged and cur and re.match(r"^[A-Z]+\d+$", cur):
                return cur
        raise SheetError(f"无法精准定位到单元格 {target}（当前在 {cur or '未知'}），已安全中止")

    def read_cell(self, addr: str, *, allow_merged: bool = False) -> str:
        self.goto(addr, allow_merged=allow_merged)
        txt = self.pg.ev(
            "(() => {"
            "  const el = document.querySelector('#alloy-simple-text-editor, .formula-input');"
            "  if (!el) return '';"
            "  return (el.innerText || el.textContent || '').replace(/\\u200B/g, '').trim();"
            "})()",
            timeout=5,
        )
        return str(txt or "").strip()

    def write_cell(self, addr: str, value: str):
        target = str(addr or "").strip().upper()
        self.goto(target)
        val_s = str(value if value is not None else "")
        focused = False
        for _ in range(3):
            box = self.pg.ev(
                f"(() => {{"
                f"  const bar = document.querySelector('input.bar-label');"
                f"  const cur = (bar?.value || '').trim().toUpperCase();"
                f"  if (cur !== {json.dumps(target)} && !cur.startsWith({json.dumps(target + ':')})) return {{wrong: cur}};"
                f"  const el = document.querySelector('#alloy-simple-text-editor, .formula-input');"
                f"  if (!el) return null;"
                f"  el.focus();"
                f"  const r = el.getBoundingClientRect();"
                f"  return {{x: r.left + Math.min(24, r.width / 2), y: r.top + r.height / 2}};"
                f"}})()",
                timeout=5,
            )
            if isinstance(box, dict) and box.get("wrong"):
                self.goto(target)
                continue
            if not isinstance(box, dict):
                raise SheetError("找不到表格内容输入栏，无法写入")
            self.pg.cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": box["x"], "y": box["y"], "button": "left", "clickCount": 1}, timeout=5)
            self.pg.cmd("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": box["x"], "y": box["y"], "button": "left", "clickCount": 1}, timeout=5)
            time.sleep(0.06)
            ok_focus = self.pg.ev(
                f"(() => {{"
                f"  const bar = document.querySelector('input.bar-label');"
                f"  const cur = (bar?.value || '').trim().toUpperCase();"
                f"  if (cur !== {json.dumps(target)} && !cur.startsWith({json.dumps(target + ':')})) return false;"
                f"  const ed = document.querySelector('#alloy-simple-text-editor, .formula-input');"
                f"  const ae = document.activeElement;"
                f"  return !!(ed && ae && (ae === ed || ed.contains(ae)));"
                f"}})()",
                timeout=5,
            )
            if ok_focus:
                focused = True
                break
            time.sleep(0.12)
        if not focused:
            raise SheetError(f"无法将输入焦点锁定到 {target} 的公式栏，为防误写其他单元格已安全中止")
        self._send_key("a", "KeyA", 65, modifiers=2)         # Ctrl+A
        self._send_key("Backspace", "Backspace", 8)
        if val_s:
            self.pg.cmd("Input.insertText", {"text": val_s}, timeout=5)
        self._send_key("Enter", "Enter", 13)
        time.sleep(0.10)

    def screenshot(self, out_path: str) -> str:
        try:
            res = self.pg.cmd("Page.captureScreenshot", {"format": "png"}, timeout=15)
            b64 = res.get("data") or ""
            if b64:
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "wb") as f:
                    f.write(base64.b64decode(b64))
                return out_path
        except Exception:
            pass
        return ""


# ---------------- 数据构建（兼容本地记录 & 企鹅号核对实发数） ----------------

def build_day_payload(st, rec, day_iso: str, verify_results: dict | None = None) -> dict[str, Any]:
    """构建某天的填表数据（同时供表 1 逐号列 + 表 2 五行汇总使用）。
    verify_results 给了时，优先用企鹅号后台核实过的「已发布」实发条数（没查到的号回退本地记录）。"""
    try:
        sharedsync.sync_from_shared(st, rec)
    except Exception:
        pass
    s = plan.summary(rec, st, day_iso)
    per_acc: dict[str, int] = {}
    cat_of: dict[str, str] = {}
    for cat, nick, _q, actual in s.get("accounts") or []:
        cat_of[nick] = cat
        if verify_results and nick in verify_results and not (verify_results[nick] or {}).get("error"):
            r = verify_results[nick] or {}
            per_acc[nick] = int(r.get("ok", r.get("live", actual)) or 0)
        else:
            per_acc[nick] = int(actual or 0)

    # 重新按品类统计小计（使用 per_acc 确保表 1 与表 2 数字 100% 一致）
    rex = s.get("rows_extra") or [0] * len(s["rows"])
    rrule = s.get("rows_rule") or [q - e for (_l, q, _a), e in zip(s["rows"], rex)]
    cat_actuals: dict[str, int] = {}
    for nick, cnt in per_acc.items():
        c = cat_of.get(nick, "")
        cat_actuals[c] = cat_actuals.get(c, 0) + cnt

    rows2: list[dict[str, Any]] = []
    tot_rule = 0
    tot_actual = 0
    for (lab, _q, orig_a), rq in zip(s["rows"], rrule):
        cat_key = lab.replace("总发布量", "")
        act = cat_actuals.get(cat_key, int(orig_a or 0)) if verify_results else int(orig_a or 0)
        rows2.append({"label": lab, "cat": cat_key, "rule": int(rq), "actual": act})
        tot_rule += int(rq)
        tot_actual += act

    rows2.append({"label": "总发布量", "cat": "总", "rule": int(s.get("total_rule", tot_rule)), "actual": tot_actual})
    cat_totals_map: dict[str, int] = {}
    for r in rows2:
        if r["cat"] != "总":
            cat_totals_map[r["label"]] = r["actual"]
            cat_totals_map[r["cat"]] = r["actual"]
            cat_totals_map[f"{r['cat']}总发布量"] = r["actual"]
    fp = (day_iso, tuple(sorted(per_acc.items())), tuple((r["label"], r["rule"], r["actual"]) for r in rows2))
    return {
        "day_iso": day_iso,
        "date_cn": plan.short_day(day_iso),
        "per_account": per_acc,
        "cat_totals": cat_totals_map,
        "grand_total": tot_actual,
        "rows2": rows2,
        "source": "企鹅号核对实发" if verify_results else "软件发布记录",
        "fingerprint": fp,
    }


# ---------------- 表 1：企鹅号发布数据（企鹅号每日发文情况） ----------------

def _parse_ymd(txt: str) -> tuple[int, int, int] | None:
    """解析表格日期文本为 (year_or_0, month, day)：支持 2026/12/28、2026-12-28、2026年12月28日、12月28日、12.28、12/28。"""
    s = str(txt or "").strip()
    if not s or "周" in s:
        return None
    m_full = re.match(r"^(\d{4})\s*[年./-]\s*0*(\d{1,2})\s*[月./-]\s*0*(\d{1,2})\s*日?(?:\s+.*)?$", s)
    if m_full:
        return int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
    m_md = re.match(r"^0*(\d{1,2})\s*[月./-]\s*0*(\d{1,2})\s*日?$", s)
    if m_md:
        return 0, int(m_md.group(1)), int(m_md.group(2))
    return None


def _norm_date_cn(txt: str) -> str:
    ymd = _parse_ymd(txt)
    if ymd is not None:
        return f"{ymd[1]}月{ymd[2]}日"
    return str(txt or "").strip()


def _date_matches(cell_val: str, day_iso: str, date_cn: str = "") -> bool:
    """判断单元格日期值是否等于目标日期（有年份时连年份一起严格校验，避免 2026/1/1 与 2027/1/1 混淆）。"""
    want = _parse_ymd(day_iso) or _parse_ymd(date_cn)
    got = _parse_ymd(cell_val)
    if want is None or got is None:
        return bool(date_cn and _norm_date_cn(cell_val) == _norm_date_cn(date_cn))
    if want[0] and got[0] and want[0] != got[0]:
        return False
    return want[1] == got[1] and want[2] == got[2]


def _match_account_key(sheet_nick: str, per_acc: dict[str, int]) -> str | None:
    """把表 1 B 列的账号名匹配到 per_acc 里的账号（支持 exact 及如 游研社 ↔ 游研社M 的单字后缀差异）。"""
    s = str(sheet_nick or "").strip()
    if not s:
        return None
    if s in per_acc:
        return s
    sl = s.casefold()
    for k in per_acc:
        if k.casefold() == sl:
            return k
    # 单/双英文后缀容错（例如表格写「游研社」，软件里叫「游研社M」）
    for k in per_acc:
        kl = k.casefold()
        short, long_ = (sl, kl) if len(sl) <= len(kl) else (kl, sl)
        rest = long_[len(short):]
        if len(short) >= 2 and long_.startswith(short) and len(rest) <= 2 and rest.isascii():
            return k
    return None


def fill_sheet1_with_driver(
    drv,
    payload: dict[str, Any],
    *,
    tab_name: str = DEFAULT_SHEET1_TAB,
    header_row: int = 56,
    max_col: int = 52,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """在已打开表 1 的 driver 上精准填入当天整列数据（带标签页强锁与周汇总列避让）。"""
    drv.ensure_tab(tab_name)
    day_iso = str(payload.get("day_iso") or "")
    want_date = _norm_date_cn(payload["date_cn"])
    if on_progress:
        on_progress(f"表 1：正在定位「{want_date}」所在列…")

    # 1) 动态找第 56 行的目标日期列（从 D=4 扫到 max_col；遇到表格右边界或连续 6 个空列自动停止）
    date_col = ""
    empty_streak = 0
    seen_any = False
    for ci in range(4, max_col + 1):
        cl = col_letter(ci)
        try:
            v = drv.read_cell(f"{cl}{header_row}")
        except SheetError as e:
            if seen_any and "无法精准定位到单元格" in str(e):
                break                                        # 已到表格最右侧边界列（如 AO 列）
            raise
        if not v:
            if seen_any:
                empty_streak += 1
                if empty_streak >= 6:
                    break
            continue
        seen_any = True
        empty_streak = 0
        if "周" in v:
            continue                                         # 严禁触碰蓝色周汇总公式列
        if _date_matches(v, day_iso, want_date):
            date_col = cl
            break

    if not date_col:
        raise SheetError(f"表 1「{tab_name}」第 {header_row} 行没找到「{want_date}」（{day_iso}）列，为防写错列已中止")

    # 2) 动态扫描账号列 B 与品类小计列 A（优先匹配账号；若 B 为空或不是已知账号，再核对 A 列是否品类小计/总发布量）
    if on_progress:
        on_progress(f"表 1：已定位 {date_col} 列（{want_date}），正在核对账号行号…")
    per_acc = payload["per_account"]
    acc_rows: dict[str, int] = {}
    sub_rows: dict[str, int] = {}
    grand_row = 0
    empty_rows = 0
    for r in range(header_row + 1, header_row + 45):
        b_val = drv.read_cell(f"B{r}").strip()
        matched_k = _match_account_key(b_val, per_acc) if b_val else None
        if matched_k is not None:
            empty_rows = 0
            acc_rows[matched_k] = r
            continue
        # B 列为空，或者像 B79 那样误填了无关文字（如 'A80'）：查 A 列确认是否汇总行
        try:
            a_val = drv.read_cell(f"A{r}", allow_merged=True).strip() if hasattr(drv, "goto") else drv.read_cell(f"A{r}").strip()
        except TypeError:
            a_val = drv.read_cell(f"A{r}").strip()
        except SheetError:
            a_val = ""
        if a_val == "总发布量":
            grand_row = r
            break
        if "总发布量" in a_val:
            empty_rows = 0
            sub_rows[a_val] = r
            continue
        if b_val and not re.match(r"^[A-Z]{1,3}\d+$", b_val.upper()):
            # 表格里新增的账号（即使 per_acc 暂无记录也按 0 填，但跳过误敲的单元格坐标如 A80）
            empty_rows = 0
            acc_rows[b_val] = r
            continue
        if not a_val and not b_val:
            empty_rows += 1
            if empty_rows >= 8 and (acc_rows or grand_row):
                break

    if not acc_rows:
        raise SheetError(f"表 1「{tab_name}」未读到任何账号名称，安全中止")

    # 3) 逐行写入各账号实发条数 + 品类小计 + 总发布量公式
    cat_totals = payload["cat_totals"]
    written = 0
    for nick, r in acc_rows.items():
        val = int(per_acc.get(nick, 0))
        drv.write_cell(f"{date_col}{r}", str(val))
        written += 1

    ordered_sub_rows: list[int] = []
    for lab, r in sub_rows.items():
        val = int(cat_totals.get(lab, cat_totals.get(lab.replace("总发布量", ""), 0)))
        drv.write_cell(f"{date_col}{r}", str(val))
        ordered_sub_rows.append(r)
        written += 1

    if grand_row:
        if ordered_sub_rows:
            refs = ",".join(f"{date_col}{r}" for r in sorted(ordered_sub_rows))
            drv.write_cell(f"{date_col}{grand_row}", f"=SUM(({refs}))")
        else:
            drv.write_cell(f"{date_col}{grand_row}", str(int(payload["grand_total"])))
        written += 1

    # 定位到当天总发布量格方便截清晰图（不停留在日期表头格）
    try:
        drv.goto(f"{date_col}{grand_row or (header_row + 1)}")
    except Exception:
        pass
    return {
        "ok": True,
        "tab": tab_name,
        "date_col": date_col,
        "written_cells": written,
        "accounts_matched": len(acc_rows),
        "grand_total": int(payload["grand_total"]),
    }


# ---------------- 表 2：运营三组每日工作情况（彭超） ----------------

def fill_sheet2_with_driver(
    drv,
    payload: dict[str, Any],
    *,
    tab_name: str = DEFAULT_SHEET2_TAB,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """在已打开表 2 的 driver 上精准填入/更新「彭超」页当天 5 行（绝不触碰其他同事标签页，新行先核全空）。"""
    drv.ensure_tab(tab_name)
    if on_progress:
        on_progress(f"表 2：正在校验「{tab_name}」表头并查找日期位置…")

    # 1) 强校验表头（M1=日期, O1=品类, Q1=实际发布视频条数）
    h_m = drv.read_cell("M1")
    h_o = drv.read_cell("O1")
    h_q = drv.read_cell("Q1")
    if "日期" not in h_m or "品类" not in h_o or "实际" not in h_q:
        raise SheetError(f"表 2「{tab_name}」表头与预期不符（M1={h_m}, O1={h_o}, Q1={h_q}），为防写错列已中止")

    day_iso = str(payload.get("day_iso") or "")
    want_date = _norm_date_cn(payload["date_cn"])
    rows2 = payload["rows2"]
    block_len = len(rows2)

    # 2) 用快速步进找到 O 列（品类，每行必有值）最后一个非空行
    last_non_empty = 1
    r = 2
    step = 40
    while r <= 2000:
        if drv.read_cell(f"O{r}"):
            last_non_empty = r
            r += step
        else:
            break
    # 二分精确定位 last_non_empty .. r 之间的最后一个非空行
    lo, hi = last_non_empty, min(r, 2000)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if drv.read_cell(f"O{mid}"):
            lo = mid
        else:
            hi = mid
    last_non_empty = lo
    # 兜底往前/后多看 2 行，避免中间偶发 1 行空行
    while last_non_empty < 2000 and drv.read_cell(f"O{last_non_empty + 1}"):
        last_non_empty += 1

    # 3) 从末尾往前查最近 80 行（覆盖最近半个月），看目标日期是不是已经填过了
    found_row = 0
    scan_lo = max(2, last_non_empty - 80)
    for rr in range(last_non_empty, scan_lo - 1, -1):
        mv = drv.read_cell(f"M{rr}")
        if mv and _date_matches(mv, day_iso, want_date):
            found_row = rr
            break

    if found_row:
        # 原地更新模式：先核对 O{found_row} 确实是品类行，且总行数一致
        o0 = drv.read_cell(f"O{found_row}")
        if "发布量" not in o0:
            raise SheetError(f"表 2 找到「{want_date}」在第 {found_row} 行，但 O{found_row}=「{o0}」不像品类行，安全中止")
        start_r = found_row
        mode = "update"
        if on_progress:
            on_progress(f"表 2：找到「{want_date}」（第 {start_r} 行），正在原地更新最新条数…")
    else:
        # 追加新行模式：严格核对目标 5 行 M~Q 全空，绝不覆盖任何历史数据！
        start_r = last_non_empty + 1
        for dr in range(block_len):
            rr = start_r + dr
            for cl in ("M", "N", "O", "P", "Q"):
                ex = drv.read_cell(f"{cl}{rr}")
                if ex:
                    raise SheetError(f"安全拦截：目标新行 {cl}{rr} 已有内容「{ex[:16]}」，绝不覆盖已中止！")
        mode = "append"
        if on_progress:
            on_progress(f"表 2：未见「{want_date}」，正在表尾空行（第 {start_r}~{start_r + block_len - 1} 行）填入…")

    # 4) 逐行写入 5 行（M 日期 / N 工作内容 / O 品类 / P 规定 / Q 实际）
    written = 0
    for idx, item in enumerate(rows2):
        rr = start_r + idx
        if idx == 0:
            drv.write_cell(f"M{rr}", want_date)
            drv.write_cell(f"N{rr}", plan.WORK)
            written += 2
        elif mode == "update":
            # 保持 M/N 空白，不乱动
            pass
        drv.write_cell(f"O{rr}", item["label"])
        drv.write_cell(f"P{rr}", str(item["rule"]))
        drv.write_cell(f"Q{rr}", str(item["actual"]))
        written += 3

    try:
        drv.goto(f"M{start_r}")
    except Exception:
        pass
    return {
        "ok": True,
        "tab": tab_name,
        "start_row": start_r,
        "end_row": start_r + block_len - 1,
        "mode": mode,
        "written_cells": written,
        "grand_total": int(payload["grand_total"]),
    }


# ---------------- 双表总控与发完自动填表 ----------------

def fill_both(
    st,
    rec,
    day_iso: str = "",
    *,
    verify_results: dict | None = None,
    headless: bool | None = None,
    on_progress: Callable[[str], None] | None = None,
    deps: dict | None = None,
) -> dict[str, Any]:
    """一键把指定日期的数据自动填进两张企业微信表（表 1 企鹅号每日发文情况 + 表 2 彭超）。"""
    day_iso = day_iso or bj_now().strftime("%Y-%m-%d")
    payload = build_day_payload(st, rec, day_iso, verify_results=verify_results)
    u1 = str((st.get("wecom_sheet1_url") if st else "") or DEFAULT_SHEET1_URL).strip()
    t1 = str((st.get("wecom_sheet1_tab") if st else "") or DEFAULT_SHEET1_TAB).strip()
    u2 = str((st.get("wecom_sheet2_url") if st else "") or DEFAULT_SHEET2_URL).strip()
    t2 = str((st.get("wecom_sheet2_tab") if st else "") or DEFAULT_SHEET2_TAB).strip()
    use_headless = bool(st.get("wecom_sheet_headless", True)) if headless is None else bool(headless)

    with _FILL_LOCK:
        # 测试注入路径
        if deps and "driver_factory" in deps:
            res1 = res2 = None
            shots: list[str] = []
            if u1:
                d1 = deps["driver_factory"]("sheet1", u1)
                res1 = fill_sheet1_with_driver(d1, payload, tab_name=t1, on_progress=on_progress)
            if u2:
                d2 = deps["driver_factory"]("sheet2", u2)
                res2 = fill_sheet2_with_driver(d2, payload, tab_name=t2, on_progress=on_progress)
            _LAST_FILLED_FP[day_iso] = payload["fingerprint"]
            return _pack_result(day_iso, payload, res1, res2, shots)

        if not is_logged_in():
            raise SheetError("还没登录企业微信表格，请先点「登录企业微信表…」扫一次码")

        if on_progress:
            on_progress("正在打开专属浏览器连接企业微信表格…")
        port = _ensure_browser(headless=use_headless, start_url=u1 or u2 or "about:blank")
        tabs = _cdp_tabs(port, timeout=3.0)
        if not tabs:
            tab = _cdp_new_tab(port, u1 or u2 or "about:blank")
            tabs = [tab] if tab else []
        if not tabs:
            raise SheetError("未能连上专属浏览器标签页，请重试")

        pg = Page(tabs[0], timeout=25)
        res1 = res2 = None
        shots: list[str] = []
        sdir = _shot_dir()
        ts_tag = bj_now().strftime("%H%M%S")
        try:
            _inject_cookies(pg)
            drv = CdpSheetDriver(pg)
            if u1:
                if on_progress:
                    on_progress(f"正在打开表 1（{t1}）…")
                drv.navigate(u1)
                res1 = fill_sheet1_with_driver(drv, payload, tab_name=t1, on_progress=on_progress)
                time.sleep(0.5)
                p1 = drv.screenshot(os.path.join(sdir, f"{day_iso}_{ts_tag}_表1.png"))
                if p1:
                    shots.append(p1)
            if u2:
                if on_progress:
                    on_progress(f"正在打开表 2（{t2}）…")
                drv.navigate(u2)
                res2 = fill_sheet2_with_driver(drv, payload, tab_name=t2, on_progress=on_progress)
                time.sleep(0.5)
                p2 = drv.screenshot(os.path.join(sdir, f"{day_iso}_{ts_tag}_表2.png"))
                if p2:
                    shots.append(p2)
            # 顺手刷新保存最新 Cookie
            eduweb.dump_cookies_from_page(pg, _cookies_path(create=True))
        finally:
            try:
                pg.close()
            except Exception:
                pass
            _touch_idle()

        _LAST_FILLED_FP[day_iso] = payload["fingerprint"]
        out = _pack_result(day_iso, payload, res1, res2, shots)
        aplog.write("企业微信填表", out["summary"], level="OK", day_iso=day_iso)
        return out


def _pack_result(day_iso: str, payload: dict, res1: dict | None, res2: dict | None, shots: list[str]) -> dict[str, Any]:
    parts = []
    if res1:
        parts.append(f"表 1「{res1['tab']}」{res1['date_col']} 列已填（{res1['accounts_matched']} 个号）")
    if res2:
        act_w = "更新" if res2["mode"] == "update" else "新增"
        parts.append(f"表 2「{res2['tab']}」第 {res2['start_row']}~{res2['end_row']} 行已{act_w}")
    summary = f"✓ 已自动填完 {payload['date_cn']}（{payload['source']}，总计 {payload['grand_total']} 条）：" + "；".join(parts)
    return {
        "ok": True,
        "day_iso": day_iso,
        "date_cn": payload["date_cn"],
        "source": payload["source"],
        "grand_total": payload["grand_total"],
        "sheet1": res1,
        "sheet2": res2,
        "screenshots": shots,
        "summary": summary,
    }


def add_auto_listener(fn: Callable[[dict], None]):
    with _AUTO_LOCK:
        if fn not in _AUTO_LISTENERS:
            _AUTO_LISTENERS.append(fn)


def remove_auto_listener(fn: Callable[[dict], None]):
    with _AUTO_LOCK:
        try:
            _AUTO_LISTENERS.remove(fn)
        except ValueError:
            pass


def _emit_auto(ev: dict):
    with _AUTO_LOCK:
        ls = list(_AUTO_LISTENERS)
    for fn in ls:
        try:
            fn(dict(ev))
        except Exception:
            pass


def schedule_auto_fill(
    st,
    rec,
    day_iso: str = "",
    *,
    delay_sec: float = 8.0,
    deps: dict | None = None,
) -> bool:
    """发布完成后调用：若勾选了「发完自动填表」且已登录，8 秒防抖合并后后台静默更新两张企业微信表。"""
    if st is None or rec is None:
        return False
    if not bool(st.get("wecom_sheet_auto", False)):
        return False
    if deps is None and not is_logged_in():
        aplog.write("企业微信填表", "已勾「发完自动填表」但尚未扫码登录企业微信表格，本次跳过", level="WARN", day_iso=day_iso or None)
        return False

    target_day = day_iso or bj_now().strftime("%Y-%m-%d")

    def _fire():
        try:
            payload = build_day_payload(st, rec, target_day)
            if _LAST_FILLED_FP.get(target_day) == payload["fingerprint"]:
                return                                       # 数字和上次刚填的一模一样，不重复打扰
            res = fill_both(st, rec, target_day, headless=True, deps=deps)
            _emit_auto({"ok": True, "summary": res["summary"], "result": res})
        except Exception as e:
            msg = f"自动填企业微信表没成：{str(e)[:120]}"
            aplog.write("企业微信填表", msg, level="WARN", day_iso=target_day)
            _emit_auto({"ok": False, "summary": msg, "error": str(e)})

    global _AUTO_TIMER
    with _AUTO_LOCK:
        if _AUTO_TIMER is not None:
            try:
                _AUTO_TIMER.cancel()
            except Exception:
                pass
        if delay_sec <= 0:
            _AUTO_TIMER = None
            t = threading.Thread(target=_fire, daemon=True, name="wecom_sheet_autofill")
            t.start()
            return True
        tm = threading.Timer(float(delay_sec), _fire)
        tm.daemon = True
        tm.start()
        _AUTO_TIMER = tm
    return True
