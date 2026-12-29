"""教育号独立 Edge 网页管理（2026-12-29）：
每个教育号拥有独立的 Edge 登录目录（数据目录\\浏览器登录\\_教育_<号名>），
扫码登录一次后长期记住登录态，彻底脱离创作罐头：
- 极速直发 / 定时发 / 查状态 / 兼任接口号传封面：默认后台静默 --headless=new（0 弹窗，15 分钟空闲自动释放）；
- 手动摆稿 / 去后台看一眼：自动拉起可见 Edge 窗口，直达该教育号企鹅号后台。
"""
import atexit
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request

from . import omlogin
from .cdp import CdpError, Page

_NOWIN = 0x08000000 if os.name == "nt" else 0
_IDLE_TIMEOUT = 900.0                                     # 后台静默浏览器 15 分钟不用自动关掉省内存
_PREFIX = "_教育_"

_pool_lock = threading.Lock()
_pool: dict[str, dict] = {}                               # account -> {"proc", "port", "headless", "last_used", "timer"}
LAST_LOGIN: dict[str, str] = {"detail": ""}

LIST_JS = (
    "(async () => { try { const r = await fetch('/marticle/article/list?category=&ftype=&search=&startDate=&endDate="
    "&num=1&index=1&readChannel=all&source=&dstChannel=&isPartDst=0&ignoreTotal=1', {credentials: 'include'});"
    " return await r.text(); } catch (e) { return 'ERR ' + e; } })()"
)

NICK_JS = (
    "(() => {"
    "  const el = document.querySelector('[class*=usernameText], [class*=userName], .user-name, .om-user-name');"
    "  return el ? (el.innerText || '').trim() : '';"
    "})()"
)


# ---------------- 目录与元信息 ----------------

def profile_name(account: str) -> str:
    return f"{_PREFIX}{str(account or '').strip()}"


def profile_dir(account: str, create: bool = True) -> str:
    if create:
        return omlogin.profile_dir(profile_name(account))
    import re
    from .config import data_dir
    safe = re.sub(r'[<>:"/\\|?*\s]', "_", profile_name(account)) or "号"
    return str(data_dir() / "浏览器登录" / safe)


def _meta_path(account: str, create: bool = True) -> str:
    return os.path.join(profile_dir(account, create=create), "_edu_meta.json")


def _cookies_path(account: str, create: bool = True) -> str:
    return os.path.join(profile_dir(account, create=create), "_cookies.enc")


def _port_file(account: str, create: bool = False) -> str:
    return os.path.join(profile_dir(account, create=create), "_cdp_port.json")


def _read_saved_port(account: str) -> dict:
    fp = _port_file(account, create=False)
    if not os.path.isfile(fp):
        return {}
    try:
        d = json.loads(open(fp, encoding="utf-8").read() or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_saved_port(account: str, port: int, pid: int, headless: bool):
    fp = _port_file(account, create=True)
    try:
        with open(fp, "w", encoding="utf-8") as f:
            json.dump({"port": int(port), "pid": int(pid), "headless": bool(headless), "ts": time.time()}, f)
    except OSError:
        pass


def _clear_saved_port(account: str):
    fp = _port_file(account, create=False)
    try:
        if os.path.isfile(fp):
            os.remove(fp)
    except OSError:
        pass


def dump_cookies_from_page(pg: Page, path: str) -> int:
    """用 CDP 读取当前浏览器全部 qq.com / gtimg.com 登录 Cookie（含 HttpOnly 和会话 Cookie），
    DPAPI 加密保存到本地，彻底解决关闭浏览器 / 无头重启后会话 Cookie 丢失的问题。"""
    from . import apiacc
    try:
        res = pg.cmd("Network.getAllCookies", timeout=10)
    except Exception:
        return 0
    raw = res.get("cookies") or []
    keep = [c for c in raw if isinstance(c, dict) and any(d in str(c.get("domain") or "").lower() for d in ("qq.com", "gtimg.com"))]
    if not keep:
        return 0
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        enc = apiacc.seal(json.dumps(keep, ensure_ascii=False))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(enc)
        os.replace(tmp, path)
        return len(keep)
    except Exception:
        return 0


def load_cookies_for_cdp(path: str) -> list[dict]:
    """解密本地加密 Cookie 文件，转成 CDP Network.setCookies 所需格式。"""
    if not os.path.isfile(path):
        return []
    from . import apiacc
    try:
        enc = open(path, encoding="utf-8").read().strip()
        raw = json.loads(apiacc.unseal(enc) or "[]")
    except Exception:
        return []
    out: list[dict] = []
    for c in raw if isinstance(raw, list) else []:
        if not isinstance(c, dict) or not c.get("name") or not c.get("domain"):
            continue
        item = {
            "name": str(c["name"]),
            "value": str(c.get("value") or ""),
            "domain": str(c["domain"]),
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure")),
            "httpOnly": bool(c.get("httpOnly")),
        }
        ss = str(c.get("sameSite") or "")
        if ss in ("Strict", "Lax", "None"):
            item["sameSite"] = ss
            if ss == "None":
                item["secure"] = True
        exp = c.get("expires")
        if not c.get("session") and isinstance(exp, (int, float)) and exp > time.time():
            item["expires"] = float(exp)
        out.append(item)
    return out


def restore_cookies_to_page(pg: Page, path: str) -> int:
    cks = load_cookies_for_cdp(path)
    if not cks:
        return 0
    try:
        pg.cmd("Network.setCookies", {"cookies": cks}, timeout=12)
        return len(cks)
    except Exception:
        return 0


def graceful_close(proc, port: int = 0):
    """先发 CDP Browser.close 让 Edge 优雅刷盘退出（最多等 3 秒），退不掉再兜底 taskkill。"""
    if proc is None:
        return
    if port and proc.poll() is None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as r:
                pages = [t for t in json.loads(r.read().decode("utf-8")) if t.get("type") == "page"]
            if pages:
                pg = Page(pages[0], timeout=3)
                try:
                    pg.cmd("Browser.close", timeout=3)
                finally:
                    pg.close()
            proc.wait(timeout=3.0)
            return
        except Exception:
            pass
    omlogin.close_browser(proc)


def has_profile(account: str) -> bool:
    """该教育号是否曾成功登录过独立网页（只认有元信息或加密 Cookie，不创建空目录）。"""
    if not str(account or "").strip():
        return False
    d = profile_dir(account, create=False)
    if not os.path.isdir(d):
        return False
    return os.path.isfile(os.path.join(d, "_edu_meta.json")) or os.path.isfile(os.path.join(d, "_cookies.enc"))


def account_info(account: str) -> dict:
    """纯本地读取该教育号的独立网页登录信息（不启浏览器、不建空目录）。"""
    info = {"account": account, "configured": False, "nick": "", "logged_at": 0.0}
    if not str(account or "").strip():
        return info
    mp = _meta_path(account, create=False)
    if os.path.isfile(mp):
        try:
            d = json.loads(open(mp, encoding="utf-8").read() or "{}")
            if isinstance(d, dict):
                info["configured"] = True
                info["nick"] = str(d.get("nick") or account).strip()
                info["logged_at"] = float(d.get("logged_at") or 0.0)
                return info
        except Exception:
            pass
    if has_profile(account):
        info["configured"] = True
        info["nick"] = account
    return info


def save_meta(account: str, nick: str = ""):
    mp = _meta_path(account)
    try:
        os.makedirs(os.path.dirname(mp), exist_ok=True)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(
                {"account": account, "nick": str(nick or account).strip(), "logged_at": time.time()},
                f, ensure_ascii=False, indent=2,
            )
    except OSError:
        pass


def configured_accounts() -> list[str]:
    """扫描数据目录下所有已配置独立网页的教育号名。"""
    from .config import data_dir
    base = data_dir() / "浏览器登录"
    if not base.is_dir():
        return []
    out: list[str] = []
    for p in sorted(base.iterdir(), key=lambda x: x.name):
        if not p.is_dir() or not p.name.startswith(_PREFIX):
            continue
        mp = p / "_edu_meta.json"
        acc = ""
        if mp.is_file():
            try:
                d = json.loads(mp.read_text(encoding="utf-8") or "{}")
                acc = str(d.get("account") or "").strip()
            except Exception:
                acc = ""
        if not acc:
            if not (p / "_cookies.enc").is_file():
                continue
            acc = p.name[len(_PREFIX):]
        if acc and acc not in out:
            out.append(acc)
    return out


def has_any_profile() -> bool:
    return bool(configured_accounts())


def clear_login(account: str) -> bool:
    shutdown(account)
    for fp in (_meta_path(account, create=False), _cookies_path(account, create=False)):
        try:
            if os.path.isfile(fp):
                os.remove(fp)
        except OSError:
            pass
    return omlogin.clear_profile(profile_name(account))


# ---------------- 浏览器进程池管理 ----------------

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _port_pages(port: int) -> list[dict]:
    if not port:
        return []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2.5) as r:
            return [t for t in json.loads(r.read().decode("utf-8"))
                    if t.get("type") == "page" and "om.qq.com" in (t.get("url") or "")]
    except Exception:
        return []


def _shutdown_locked(account: str):
    ent = _pool.pop(account, None)
    saved = _read_saved_port(account)
    if not ent:
        # 如果进程池里没有，但磁盘记录着上次遗留的活端口（例如上次崩溃没关干净），也优雅关掉释放 lockfile
        sp = int(saved.get("port") or 0)
        if sp and _port_pages(sp):
            try:
                pg = Page(_port_pages(sp)[0], timeout=3)
                try:
                    pg.cmd("Browser.close", timeout=3)
                finally:
                    pg.close()
                time.sleep(0.5)
            except Exception:
                pass
        _clear_saved_port(account)
        return
    t = ent.get("timer")
    if t is not None:
        try:
            t.cancel()
        except Exception:
            pass
    proc = ent.get("proc")
    port = int(ent.get("port") or 0)
    if proc is not None:
        graceful_close(proc, port)
    _clear_saved_port(account)


def _arm_idle_locked(account: str):
    ent = _pool.get(account)
    if not ent or not ent.get("headless"):
        return
    old = ent.get("timer")
    if old is not None:
        try:
            old.cancel()
        except Exception:
            pass
        ent["timer"] = None

    def _reap():
        with _pool_lock:
            cur = _pool.get(account)
            if not cur or not cur.get("headless"):
                return
            if time.monotonic() - float(cur.get("last_used") or 0.0) >= _IDLE_TIMEOUT - 1.0:
                _shutdown_locked(account)
            else:
                _arm_idle_locked(account)

    tm = threading.Timer(_IDLE_TIMEOUT, _reap)
    tm.daemon = True
    tm.start()
    ent["timer"] = tm


def shutdown(account: str):
    with _pool_lock:
        _shutdown_locked(account)


def shutdown_all():
    with _pool_lock:
        for acc in list(_pool.keys()):
            _shutdown_locked(acc)


atexit.register(shutdown_all)


def _wait_om_ready(proc, port: int, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    last_pages: list[dict] = []
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return []
        pages = _port_pages(port)
        if pages:
            last_pages = pages
            url = (pages[0].get("url") or "").rstrip("/")
            if url != "https://om.qq.com" and url != "http://om.qq.com":
                return pages
            try:
                pg = Page(pages[0], timeout=3)
                try:
                    if pg.ev("document.readyState", timeout=3) == "complete":
                        time.sleep(0.35)
                        return _port_pages(port) or pages
                finally:
                    pg.close()
            except Exception:
                pass
        time.sleep(0.25)
    return last_pages


def ensure_port(account: str, headless: bool = True, restart: bool = False, url: str = "https://om.qq.com/") -> int:
    """确保该教育号的专属 Edge 正在运行并返回调试端口。
    - headless=True 时如果已有可见窗口开着，直接复用不打扰用户；
    - headless=False 时如果当前只有无头进程，先关掉无头再拉起可见窗口。"""
    with _pool_lock:
        ent = _pool.get(account)
        if ent and not restart:
            proc = ent.get("proc")
            port = int(ent.get("port") or 0)
            alive = port > 0 and proc is not None and proc.poll() is None and bool(_port_pages(port))
            if alive and (headless or not ent.get("headless")):
                ent["last_used"] = time.monotonic()
                _arm_idle_locked(account)
                return port
        if not restart:
            saved = _read_saved_port(account)
            sp = int(saved.get("port") or 0)
            if sp > 0 and _port_pages(sp) and (headless or not saved.get("headless")):
                return sp
        _shutdown_locked(account)

        exe = omlogin.browser_path()
        if not exe:
            return 0
        port = _free_port()
        cmd = [
            exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir(account)}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if headless:
            cmd += ["--headless=new", "--disable-gpu", "--mute-audio"]
        else:
            cmd += ["--new-window"]
        ck_path = _cookies_path(account, create=False)
        has_ck = os.path.isfile(ck_path)
        cmd.append("about:blank" if has_ck else url)
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NOWIN)
        except OSError:
            return 0

        if has_ck:
            # 先等 about:blank 就绪 → 注入加密保存的全部 Cookie（含会话 Cookie）→ 再跳企鹅号后台
            blank_page = None
            dl = time.monotonic() + 6.0
            while time.monotonic() < dl:
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as r:
                        all_p = [t for t in json.loads(r.read().decode("utf-8")) if t.get("type") == "page"]
                    if all_p:
                        blank_page = all_p[0]
                        break
                except Exception:
                    pass
                time.sleep(0.2)
            if blank_page is not None:
                pg = None
                try:
                    pg = Page(blank_page, timeout=10)
                    restore_cookies_to_page(pg, ck_path)
                    pg.cmd("Page.navigate", {"url": url or "https://om.qq.com/main"}, timeout=10)
                except Exception:
                    pass
                finally:
                    if pg:
                        pg.close()

        pages = _wait_om_ready(proc, port, timeout=10.0)
        if not pages or proc.poll() is not None:
            graceful_close(proc, port)
            return 0

        _pool[account] = {
            "proc": proc,
            "port": port,
            "headless": bool(headless),
            "last_used": time.monotonic(),
            "timer": None,
        }
        _write_saved_port(account, port, getattr(proc, "pid", 0) or 0, bool(headless))
        _arm_idle_locked(account)
        return port


# ---------------- 登录态校验 & 目标查找 ----------------

def _logged_in(p: Page) -> bool:
    try:
        j = json.loads(p.ev(LIST_JS, timeout=18) or "")
    except (CdpError, ValueError):
        return False
    return isinstance(j, dict) and str((j.get("response") or {}).get("code", j.get("code", ""))) == "0"


def _read_nick(p: Page) -> str:
    try:
        who = (p.ev(NICK_JS, timeout=6) or "").strip()
        if who:
            return who.splitlines()[0].strip()[:40]
    except Exception:
        pass
    return ""


def _nick_match(who: str, account: str) -> bool:
    w = str(who or "").strip().casefold()
    a = str(account or "").strip().casefold()
    if not w or not a:
        return True
    return w == a or a in w or w in a


def find_target(account: str, headless: bool = True, restart: bool = False, verify_login: bool = True) -> dict | None:
    """获取该教育号已登录的独立 Edge CDP 页面目标；未配置或未登录返回 None。"""
    if not has_profile(account):
        return None
    for attempt in range(2 if not restart else 1):
        port = ensure_port(account, headless=headless, restart=(restart or attempt == 1))
        if not port:
            return None
        pages = sorted(_port_pages(port), key=lambda t: "/userauth" in (t.get("url") or "").lower())
        if not pages:
            continue
        for t in pages:
            if not verify_login:
                out = dict(t)
                out["_standalone"] = True
                out["_account"] = account
                out["_port"] = port
                return out
            pg = None
            try:
                pg = Page(t, timeout=10)
                if _logged_in(pg):
                    who = _read_nick(pg)
                    if who and not _nick_match(who, account):
                        continue
                    dump_cookies_from_page(pg, _cookies_path(account, create=True))
                    if who:
                        save_meta(account, who)
                    out = dict(t)
                    out["_standalone"] = True
                    out["_account"] = account
                    out["_port"] = port
                    return out
            except Exception:
                continue
            finally:
                if pg:
                    pg.close()
        # 连通了但未登录，不需重启再试
        break
    return None


def check_account(account: str) -> dict:
    """只读检测单个教育号独立网页状态。返回 {"ok": bool, "nick": str, "reason": str}。"""
    if not has_profile(account):
        return {"ok": False, "nick": "", "reason": "尚未扫码登录独立网页"}
    t = find_target(account, headless=True, verify_login=True)
    if t is not None:
        inf = account_info(account)
        return {"ok": True, "nick": inf.get("nick") or account, "reason": ""}
    return {"ok": False, "nick": "", "reason": "独立网页登录已过期（或登录成了别的号），请重新扫码"}


def open_visible(account: str, url: str = "https://om.qq.com/") -> dict | None:
    """拉起该教育号的可见 Edge 窗口（供人工摆稿、查看作品管理或检查草稿）。"""
    port = ensure_port(account, headless=False, restart=False, url=url)
    if not port:
        return None
    pages = sorted(_port_pages(port), key=lambda t: "/userauth" in (t.get("url") or "").lower())
    if not pages:
        return None
    t = dict(pages[0])
    t["_standalone"] = True
    t["_account"] = account
    t["_port"] = port
    # 如果目标 URL 指定了具体子路径且当前不在该路径，顺手跳转过去
    if url and url.rstrip("/") != "https://om.qq.com" and url.rstrip("/") not in (t.get("url") or ""):
        pg = None
        try:
            pg = Page(t, timeout=10)
            pg.cmd("Page.navigate", {"url": url}, timeout=10)
        except Exception:
            pass
        finally:
            if pg:
                pg.close()
    return t


def any_standalone_targets(restart: bool = False) -> list[dict]:
    """返回任意已配置教育号的独立网页页面目标（供 16+ 接口号传封面复用，省去多扫一次码）。"""
    out: list[dict] = []
    for acc in configured_accounts():
        port = ensure_port(acc, headless=True, restart=restart)
        if not port:
            continue
        pages = sorted(_port_pages(port), key=lambda t: "/userauth" in (t.get("url") or "").lower())
        for p in pages:
            d = dict(p)
            d["_standalone"] = True
            d["_account"] = acc
            out.append(d)
        if out:
            break                                         # 传封面只需要一个登着的企鹅号页面即可
    return out


# ---------------- 交互式扫码登录 ----------------

def launch_login(account: str, fresh: bool = False):
    """打开该教育号专属的可见 Edge 浏览器供用户扫码登录。"""
    shutdown(account)
    LAST_LOGIN["detail"] = f"正在打开「{account}」专属浏览器…"
    return omlogin.launch(profile_name(account), fresh=fresh)


def poll_login(account: str, port: int) -> tuple[str, str]:
    """检测登录窗口是否登录完成，并防串号。返回 (状态, 昵称或提示)。
    状态：'已登录' / '串号' / '没登录' / '没页面'。"""
    pages = _port_pages(port)
    if not pages:
        LAST_LOGIN["detail"] = "浏览器里还没打开企鹅号页面"
        return "没页面", LAST_LOGIN["detail"]
    pages.sort(key=lambda t: "/userauth" in (t.get("url") or "").lower())
    for t in pages:
        pg = None
        try:
            pg = Page(t, timeout=8)
            if _logged_in(pg):
                who = _read_nick(pg)
                if who and not _nick_match(who, account):
                    LAST_LOGIN["detail"] = f"扫成了「{who}」，不是「{account}」"
                    return "串号", who
                dump_cookies_from_page(pg, _cookies_path(account, create=True))
                LAST_LOGIN["detail"] = f"已登录「{who or account}」"
                return "已登录", who or account
        except Exception:
            continue
        finally:
            if pg:
                pg.close()
    LAST_LOGIN["detail"] = f"请在弹出的浏览器里扫码登录「{account}」（滑块验证也在里面完成）"
    return "没登录", LAST_LOGIN["detail"]


def wait_login(account: str, port: int, proc=None, stopped=None, timeout: float = 600.0) -> tuple[str, str]:
    """等待用户完成该教育号扫码登录。返回 (状态, nick)。
    状态：'已登录' / '串号' / '停下了' / '关闭了' / '超时'。"""
    end = time.time() + timeout
    while time.time() < end:
        if stopped and stopped():
            return "停下了", ""
        if proc is not None and proc.poll() is not None:
            return "关闭了", ""
        st, info = poll_login(account, port)
        if st == "已登录":
            time.sleep(1.2)                               # 给 Edge 一点时间把 Cookie 刷盘
            return "已登录", info
        if st == "串号":
            return "串号", info
        time.sleep(2.0)
    return "超时", ""
