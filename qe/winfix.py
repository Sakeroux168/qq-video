"""罐头窗口最小化了任务就不动(用户 2026-10-19)。

罐头是 Chrome 内核:窗口一最小化就当没人看,页面里的动画 / 计时器放慢甚至停掉,弹框、裁剪框出不来,软件就一直等。
这里:发现罐头被最小化 → 悄悄恢复成普通窗口(不抢正在用的窗口),放到所有窗口最后面。只在 Windows 上管用。"""
import ctypes
import os
import sys

EXE = "创作罐头.exe"
SW_SHOWNOACTIVATE = 4
HWND_BOTTOM = 1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _exe_of(pid: int) -> str:
    k = ctypes.windll.kernel32
    h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.c_ulong(len(buf))
        if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return os.path.basename(buf.value)
        return ""
    finally:
        k.CloseHandle(h)


def czgt_windows() -> list[int]:
    """罐头的主窗口(看得见、有标题的顶层窗口)。"""
    if sys.platform != "win32":
        return []
    from ctypes import wintypes
    u = ctypes.windll.user32
    out, exe = [], {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _lp):
        if not u.IsWindowVisible(hwnd) or u.GetWindowTextLengthW(hwnd) == 0 or u.GetWindow(hwnd, 4):   # 4 = GW_OWNER:不要弹出的小窗
            return True
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in exe:
            exe[pid.value] = _exe_of(pid.value)
        if exe[pid.value].lower() == EXE.lower():
            out.append(int(hwnd))
        return True
    u.EnumWindows(cb, 0)
    return out


def dismiss_update_modal() -> int:
    """防止创作罐头 1.8.5 后台悄悄弹出「软件更新 1.8.7」模态子窗（标题 Header，经常藏在最小化坐标 -32000,-32000）
    把主窗口 EnableWindow 锁死导致整个罐头冻住点不动。
    仅当检测到罐头主窗被禁点（IsWindowEnabled=False）且 CDP 确认存在 pages/update/index.html 更新窗时，
    直接发 WM_CLOSE 关掉该更新弹窗（绝不点「下次启动更新 / 立即更新」）并恢复主窗可点。"""
    if sys.platform != "win32" or os.environ.get("QE_NO_WINFIX"):
        return 0
    from ctypes import wintypes
    u = ctypes.windll.user32
    mains = czgt_windows()
    if not mains:
        return 0
    disabled_mains = [h for h in mains if not u.IsWindowEnabled(h)]
    if not disabled_mains:
        return 0
    # 进一步用 CDP 二次确认确实是 pages/update/index.html 更新弹窗，绝不误关登录窗或文件选择框
    has_update_page = False
    try:
        from . import cdp
        for pt in cdp.find_ports():
            for t in cdp.targets(pt):
                if "pages/update/index.html" in str(t.get("url") or ""):
                    has_update_page = True
                    break
            if has_update_page:
                break
    except Exception:
        has_update_page = False
    if not has_update_page:
        return 0

    pids = set()
    for mh in disabled_mains:
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(mh, ctypes.byref(pid))
        if pid.value:
            pids.add(int(pid.value))

    hdr_hwnds: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _lp):
        if int(hwnd) in disabled_mains or not u.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) not in pids:
            return True
        buf = ctypes.create_unicode_buffer(128)
        u.GetWindowTextW(hwnd, buf, 128)
        if buf.value.strip() == "Header":
            hdr_hwnds.append(int(hwnd))
        return True

    u.EnumWindows(cb, 0)
    WM_CLOSE = 0x0010
    closed = 0
    for h in hdr_hwnds:
        u.PostMessageW(h, WM_CLOSE, 0, 0)
        closed += 1
    if closed:
        import time
        time.sleep(0.25)
        for mh in disabled_mains:
            if not u.IsWindowEnabled(mh):
                u.EnableWindow(mh, True)
    return closed


def unminimize() -> int:
    """罐头被最小化了:恢复成普通窗口(不抢焦点),放到最后面。顺手清掉锁死主窗的隐藏更新弹窗。返回恢复了几个窗口。"""
    if sys.platform != "win32" or os.environ.get("QE_NO_WINFIX"):     # 跑测试时不动真罐头的窗口
        return 0
    dismiss_update_modal()
    u = ctypes.windll.user32
    n = 0
    for hwnd in czgt_windows():
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            u.SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
            n += 1
    return n


def bring_to_front() -> int:
    """把创作罐头窗口提到最前面(双击坏封面去罐头里搜视频时调用)。顺手解除更新弹窗冻住。"""
    if sys.platform != "win32" or os.environ.get("QE_NO_WINFIX"):
        return 0
    dismiss_update_modal()
    u = ctypes.windll.user32
    n = 0
    for hwnd in czgt_windows():
        u.ShowWindow(hwnd, 9 if u.IsIconic(hwnd) else 5)           # SW_RESTORE=9, SW_SHOW=5
        u.SetForegroundWindow(hwnd)
        n += 1
    return n
