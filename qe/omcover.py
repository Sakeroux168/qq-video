"""接口发布带封面(2026-10-16,旧软件 1.21 加了同样的功能,我们照着做的;2026-12-29 支持独立网页传封面,彻底摆脱创作罐头):
① 封面图用企鹅号网页后台自己的传图接口(image.om.qq.com/cpom_pimage/ArchacaleUploadViaFile,要登录的 Cookie)
   传上去,拿到图片地址(data.url.url,inews.gtimg.com/om_bt/...);
② 发布时把地址当 cover_pic 交给 clientpubvideo(文档没写,但平台收:坏地址报
   「ClientPubVideoReq.CoverPic: value must be absolute」,好地址过了这一关)。

为什么不用官方的 /video/clientvideopic:16 个号都报 41012 empty_upload_uin(见 omapi.cover)。
登录通道优先级:
1. 独立网页(Edge 专用目录 数据目录\\浏览器登录\\_封面专用,平时后台静默 --headless=new 复用,15 分钟空闲自动收起);
   随便登一个企鹅号,所有 16+ 个接口号全部通用(传完拿到的是公共腾讯图床地址 inews.gtimg.com/om_bt/...)。
2. 创作罐头兜底(罐头开着且有登录着的 om.qq.com 页面时也能直接借用)。
"""
import atexit
import base64
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request

from . import omlogin
from .cdp import CdpError, Page, czgt_probe, find_ports, targets

UPLOAD = "https://image.om.qq.com/cpom_pimage/ArchacaleUploadViaFile"
FIELDS = {"appid": "LA6zXi1lWzAioIzdiAD6iM10aHarlHF6", "isUpOrg": 1, "endpoint": 1, "isRetImgAttr": 1, "opCode": 151}
MAX_BYTES = 10 * 1024 * 1024
COVER_PROFILE = "_封面专用"
_NOWIN = 0x08000000 if os.name == "nt" else 0
_IDLE_TIMEOUT = 900.0                                     # 后台静默浏览器 15 分钟不用自动关掉省内存

_lock = threading.Lock()
_hl_lock = threading.Lock()
_hl = {"proc": None, "port": 0, "last_used": 0.0, "timer": None}
_good = {"id": None}                                      # 上次传成功的页面
LAST_LOGIN: dict[str, str] = {"detail": ""}

NO_CZGT = "还没登录独立传封面网页（也没开可用的创作罐头）"
NO_LOGIN = "还没登录独立传封面网页，创作罐头里的企鹅号也没登录"
NO_STANDALONE_EXPIRED = "独立传封面网页登录过期了（点「登录独立网页」重新扫一次码就行）"


class CoverError(Exception):
    pass


# ---------------- 独立网页登录状态 & 元信息 ----------------

def standalone_profile_dir(create: bool = True) -> str:
    if create:
        return omlogin.profile_dir(COVER_PROFILE)
    import re
    from .config import data_dir
    safe = re.sub(r'[<>:"/\\|?*\s]', "_", COVER_PROFILE) or "号"
    return str(data_dir() / "浏览器登录" / safe)


def _meta_path(create: bool = True) -> str:
    return os.path.join(standalone_profile_dir(create=create), "_cover_meta.json")


def _cookies_path(create: bool = True) -> str:
    return os.path.join(standalone_profile_dir(create=create), "_cookies.enc")


def has_standalone_profile() -> bool:
    """是否曾经通过「独立网页」登录过（有元信息文件或加密 Cookie，不建空目录）。"""
    d = standalone_profile_dir(create=False)
    if not os.path.isdir(d):
        return False
    return os.path.isfile(os.path.join(d, "_cover_meta.json")) or os.path.isfile(os.path.join(d, "_cookies.enc"))


def standalone_info() -> dict:
    """读取独立传封面网页的登录元信息（纯本地读文件，不启浏览器、不建空目录）。"""
    info = {"configured": False, "nick": "", "logged_at": 0.0}
    mp = _meta_path(create=False)
    if os.path.isfile(mp):
        try:
            d = json.loads(open(mp, encoding="utf-8").read() or "{}")
            if isinstance(d, dict):
                info["configured"] = True
                info["nick"] = str(d.get("nick") or "").strip()
                info["logged_at"] = float(d.get("logged_at") or 0.0)
                return info
        except Exception:
            pass
    if has_standalone_profile():
        info["configured"] = True
    return info


def save_standalone_meta(nick: str = ""):
    mp = _meta_path()
    try:
        os.makedirs(os.path.dirname(mp), exist_ok=True)
        with open(mp, "w", encoding="utf-8") as f:
            json.dump({"nick": str(nick or "").strip(), "logged_at": time.time(), "mode": "standalone"}, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def clear_standalone_login() -> bool:
    """清掉独立传封面网页的登录状态。"""
    shutdown_standalone()
    for fp in (_meta_path(create=False), _cookies_path(create=False)):
        try:
            if os.path.isfile(fp):
                os.remove(fp)
        except OSError:
            pass
    return omlogin.clear_profile(COVER_PROFILE)


# ---------------- 后台静默 Edge 浏览器管理 ----------------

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


def _arm_idle_timer_locked():
    t = _hl.get("timer")
    if t is not None:
        try:
            t.cancel()
        except Exception:
            pass
        _hl["timer"] = None
    if _hl.get("proc") is None:
        return

    def _reap():
        with _hl_lock:
            if _hl.get("proc") is None:
                return
            if time.monotonic() - float(_hl.get("last_used") or 0.0) >= _IDLE_TIMEOUT - 1.0:
                _shutdown_standalone_locked()
            else:
                _arm_idle_timer_locked()

    tm = threading.Timer(_IDLE_TIMEOUT, _reap)
    tm.daemon = True
    tm.start()
    _hl["timer"] = tm


def _shutdown_standalone_locked():
    t = _hl.get("timer")
    if t is not None:
        try:
            t.cancel()
        except Exception:
            pass
        _hl["timer"] = None
    proc = _hl.get("proc")
    port = int(_hl.get("port") or 0)
    _hl["proc"] = None
    _hl["port"] = 0
    _hl["last_used"] = 0.0
    if proc is not None:
        from . import eduweb
        eduweb.graceful_close(proc, port)


def shutdown_standalone():
    """关掉后台静默传封面浏览器（退出软件、重新扫码登录前调用）。"""
    with _hl_lock:
        _shutdown_standalone_locked()
    _good["id"] = None


atexit.register(shutdown_standalone)


def _ensure_standalone_port(restart: bool = False) -> int:
    """确保后台静默 Edge 正在运行并返回其调试端口；未找到浏览器或启动失败返回 0。"""
    with _hl_lock:
        if restart:
            _shutdown_standalone_locked()
        port = int(_hl.get("port") or 0)
        proc = _hl.get("proc")
        if port and proc is not None and proc.poll() is None and _port_pages(port):
            _hl["last_used"] = time.monotonic()
            _arm_idle_timer_locked()
            return port
        _shutdown_standalone_locked()
        exe = omlogin.browser_path()
        if not exe:
            return 0
        port = _free_port()
        from . import eduweb
        ck_path = _cookies_path(create=False)
        has_ck = os.path.isfile(ck_path)
        cmd = [
            exe,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={standalone_profile_dir()}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--mute-audio",
            "about:blank" if has_ck else "https://om.qq.com/",
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NOWIN)
        except OSError:
            return 0
        _hl["proc"] = proc
        _hl["port"] = port
        _hl["last_used"] = time.monotonic()

        if has_ck:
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
                    eduweb.restore_cookies_to_page(pg, ck_path)
                    pg.cmd("Page.navigate", {"url": "https://om.qq.com/main"}, timeout=10)
                except Exception:
                    pass
                finally:
                    if pg:
                        pg.close()

        # 等待页面加载到 om.qq.com 并走完首页跳转（最多 8 秒）
        deadline = time.monotonic() + 8.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            pages = _port_pages(port)
            if pages:
                url = (pages[0].get("url") or "").rstrip("/")
                ready = True
                # 如果已经跳出裸域名（进了 /main 或 /userAuth），说明跳转完毕可以立刻用
                if url != "https://om.qq.com" and url != "http://om.qq.com":
                    break
                # 裸域名时试探 document.readyState，避免跳转中途执行 fetch 报 context destroyed
                try:
                    pg = Page(pages[0], timeout=3)
                    try:
                        st = pg.ev("document.readyState", timeout=3)
                        if st == "complete":
                            time.sleep(0.35)
                            break
                    finally:
                        pg.close()
                except Exception:
                    pass
            time.sleep(0.25)

        if not ready or proc.poll() is not None:
            _shutdown_standalone_locked()
            return 0
        _hl["last_used"] = time.monotonic()
        _arm_idle_timer_locked()
        return port


def _standalone_targets(restart: bool = False) -> list[dict]:
    if not has_standalone_profile():
        return []
    port = _ensure_standalone_port(restart=restart)
    if not port:
        return []
    pages = _port_pages(port)
    return sorted(pages, key=lambda t: "/userauth" in (t.get("url") or "").lower())


# ---------------- 交互式扫码登录独立网页 ----------------

def launch_standalone_login(fresh: bool = False):
    """打开可见的专属 Edge 浏览器供用户扫码登录任意一个企鹅号（用于全部接口号传封面）。"""
    shutdown_standalone()
    LAST_LOGIN["detail"] = "正在打开专属浏览器…"
    return omlogin.launch(COVER_PROFILE, fresh=fresh)


NICK_JS = (
    "(() => {"
    "  const el = document.querySelector('[class*=usernameText], [class*=userName], .user-name, .om-user-name');"
    "  return el ? (el.innerText || '').trim() : '';"
    "})()"
)


def _read_nick(p: Page) -> str:
    try:
        who = (p.ev(NICK_JS, timeout=6) or "").strip()
        if who:
            return who.splitlines()[0].strip()[:40]
    except Exception:
        pass
    return ""


def poll_standalone_login(port: int) -> tuple[str, str]:
    """检测交互式登录窗口里的企鹅号是否已登录。返回 (状态, 账号名或进度说明)。
    状态：'已登录' / '没登录' / '没页面'。"""
    pages = _port_pages(port)
    if not pages:
        LAST_LOGIN["detail"] = "浏览器里还没打开企鹅号页面"
        return "没页面", LAST_LOGIN["detail"]
    pages.sort(key=lambda t: "/userauth" in (t.get("url") or "").lower())
    for t in pages:
        p = None
        try:
            p = Page(t, timeout=8)
            if _logged_in(p):
                from . import eduweb
                eduweb.dump_cookies_from_page(p, _cookies_path(create=True))
                nick = _read_nick(p)
                LAST_LOGIN["detail"] = f"已登录（{nick or '企鹅号'}）"
                return "已登录", nick
        except Exception:
            continue
        finally:
            if p:
                p.close()
    url = pages[0].get("url") or ""
    LAST_LOGIN["detail"] = "请用任意一个企鹅号扫码登录（遇到滑块也在浏览器里完成）"
    if "/userauth" not in url.lower() and url.rstrip("/") != "https://om.qq.com":
        LAST_LOGIN["detail"] = "页面加载中，请稍候…"
    return "没登录", LAST_LOGIN["detail"]


def wait_standalone_login(port: int, proc=None, stopped=None, timeout: float = 600.0) -> tuple[str, str]:
    """循环等待用户扫码登录独立传封面网页。返回 (状态, nick)。
    状态：'已登录' / '停下了' / '关闭了' / '超时'。"""
    end = time.time() + timeout
    while time.time() < end:
        if stopped and stopped():
            return "停下了", ""
        if proc is not None and proc.poll() is not None:
            return "关闭了", ""
        st, info = poll_standalone_login(port)
        if st == "已登录":
            time.sleep(1.2)                               # 给 Edge 一点时间把 Cookie 刷盘
            return "已登录", info
        time.sleep(2.0)
    return "超时", ""


# ---------------- 创作罐头兜底目标 ----------------

def _czgt_targets() -> list[dict]:
    """罐头里开着的 om.qq.com 页面。登录页(/userAuth)排到最后。"""
    out = []
    for port in find_ports():
        try:
            ts = targets(port)
        except Exception:
            continue
        out += [t for t in ts if "om.qq.com" in (t.get("url") or "") and t.get("type") in ("page", "webview")]
    return sorted(out, key=lambda t: "/userauth" in (t.get("url") or "").lower())


def _targets() -> list[dict]:
    """兼容旧调用：先独立网页（若已配置），再创作罐头兜底。"""
    return _standalone_targets() + _czgt_targets()


LIST_JS = ("(async () => { try { const r = await fetch('/marticle/article/list?category=&ftype=&search=&startDate=&endDate="
           "&num=1&index=1&readChannel=all&source=&dstChannel=&isPartDst=0&ignoreTotal=1', {credentials: 'include'});"
           " return await r.text(); } catch (e) { return 'ERR ' + e; } })()")


def _logged_in(p: Page) -> bool:
    """这个页面登没登着:读一条作品列表(只读),回 JSON 且 code 0 就是登着;回登录页 html 就是没登。"""
    try:
        j = json.loads(p.ev(LIST_JS, timeout=20) or "")
    except (CdpError, ValueError):
        return False
    return isinstance(j, dict) and str((j.get("response") or {}).get("code", j.get("code", ""))) == "0"


def _failure_reason(had_standalone: bool, had_czgt: bool) -> str:
    if had_standalone:
        return NO_STANDALONE_EXPIRED
    if had_czgt:
        return NO_LOGIN
    return NO_CZGT


def _failure_hint() -> str:
    info = czgt_probe()
    if info.get("running"):
        ver = info.get("version") or "新版"
        return f"（检测到创作罐头 {ver} 已关闭调试口，直接用「登录独立网页」扫一次码即可通用）"
    return ""


def _edu_fallback_targets(restart: bool = False) -> list[dict]:
    """如果用户已经登录了教育号独立网页，也可以顺带复用它给 16+ 个接口号传封面（省去多扫一次码）。"""
    try:
        from . import eduweb
        if eduweb.has_any_profile():
            return eduweb.any_standalone_targets(restart=restart)
    except Exception:
        pass
    return []


def check_detail() -> dict:
    """详细检查传封面通道（只读）。返回 {"ok": bool, "source": "standalone"|"eduweb"|"czgt"|"", "nick": str, "reason": str, "hint": str}。"""
    had_standalone = has_standalone_profile()
    # 1. 优先查独立传封面网页
    if had_standalone:
        for attempt in range(2):
            ts = _standalone_targets(restart=(attempt == 1))
            for t in ts:
                try:
                    p = Page(t, timeout=10)
                except (CdpError, OSError):
                    continue
                try:
                    if _logged_in(p):
                        from . import eduweb
                        eduweb.dump_cookies_from_page(p, _cookies_path(create=True))
                        nick = _read_nick(p) or standalone_info().get("nick") or ""
                        if nick:
                            save_standalone_meta(nick)
                        return {"ok": True, "source": "standalone", "nick": nick, "reason": "", "hint": ""}
                finally:
                    p.close()
            if ts:
                break                                     # 页面连通了但确实未登录，无需重启再试
    # 2. 顺带复用已登录的教育号独立网页
    for t in _edu_fallback_targets(restart=False):
        try:
            p = Page(t, timeout=10)
        except (CdpError, OSError):
            continue
        try:
            if _logged_in(p):
                nick = _read_nick(p) or str(t.get("_account") or "")
                return {"ok": True, "source": "eduweb", "nick": nick, "reason": "", "hint": ""}
        finally:
            p.close()
    # 3. 兜底查创作罐头
    cz_ts = _czgt_targets()
    for t in cz_ts:
        try:
            p = Page(t, timeout=10)
        except (CdpError, OSError):
            continue
        try:
            if _logged_in(p):
                nick = _read_nick(p)
                return {"ok": True, "source": "czgt", "nick": nick, "reason": "", "hint": ""}
        finally:
            p.close()
    return {"ok": False, "source": "", "nick": "", "reason": _failure_reason(had_standalone, bool(cz_ts)), "hint": _failure_hint()}


def check() -> str:
    """发之前看一眼封面传不传得上:独立网页或罐头里有登录着的企鹅号 → 返回 "";没有 → 返回原因。只读。"""
    d = check_detail()
    return "" if d["ok"] else d["reason"]


def _upload_via_targets(ts: list[dict], js: str) -> tuple[str, CoverError | None, bool]:
    """在给定页面列表里依次尝试传图。返回 (url, last_err, had_cdp_err)。"""
    ts = list(ts)
    ts.sort(key=lambda t: t.get("id") != _good["id"])     # 上次传成的那个页面先试
    err: CoverError | None = None
    had_cdp = False
    for t in ts:
        try:
            p = Page(t, timeout=20)
        except (CdpError, OSError) as e:
            err = CoverError(f"传封面时连不上页面:{e}")
            had_cdp = True
            continue
        try:
            txt = p.ev(js, timeout=120) or ""
        except CdpError as e:
            err = CoverError(f"传封面时页面出错:{e}")
            had_cdp = True
            continue
        finally:
            p.close()
        try:
            url = _parse(txt)
        except CoverError as e:
            err = e
            continue                                      # 这个页面没登录 / 过期了:换下一个页面
        _good["id"] = t.get("id")
        return url, None, False
    return "", err, had_cdp


def upload(img: str) -> str:
    """传一张封面图,返回图片地址。优先用独立网页，失败时自动兜底创作罐头；出错抛 CoverError。"""
    with open(img, "rb") as f:
        data = f.read()
    if len(data) > MAX_BYTES:
        raise CoverError("封面图太大(超过 10MB)")
    ext = os.path.splitext(img)[1].lower()
    mime = "image/png" if ext == ".png" else "image/webp" if ext == ".webp" else "image/jpeg"
    js = """(async (b64, mime, fields, url) => {
      const bin = atob(b64); const u8 = new Uint8Array(bin.length); for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
      const fd = new FormData(); for (const k in fields) fd.append(k, fields[k]);
      fd.append('file', new Blob([u8], {type: mime}), 'cover' + (mime === 'image/png' ? '.png' : '.jpg'));
      try { const r = await fetch(url, {method: 'POST', body: fd, credentials: 'include'}); return r.status + ' ' + await r.text(); }
      catch (e) { return 'ERR ' + e; } })(%s, %s, %s, %s)""" % (json.dumps(base64.b64encode(data).decode()), json.dumps(mime),
                                                                json.dumps(FIELDS), json.dumps(UPLOAD))
    with _lock:
        last_err: CoverError | None = None
        had_standalone = has_standalone_profile()
        # 1. 优先独立网页（静默 Edge；遇 CDP 断连自动重启一次重试）
        if had_standalone:
            ts = _standalone_targets(restart=False)
            if ts:
                url, err, had_cdp = _upload_via_targets(ts, js)
                if url:
                    return url
                last_err = err
                if had_cdp:
                    ts2 = _standalone_targets(restart=True)
                    if ts2:
                        url2, err2, _ = _upload_via_targets(ts2, js)
                        if url2:
                            return url2
                        last_err = err2 or last_err
        # 2. 顺带复用已登录的教育号独立网页（CDP 断连自动重启一次重试）
        edu_ts = _edu_fallback_targets(restart=False)
        if edu_ts:
            url, err, had_cdp = _upload_via_targets(edu_ts, js)
            if url:
                return url
            last_err = err or last_err
            if had_cdp:
                edu_ts2 = _edu_fallback_targets(restart=True)
                if edu_ts2:
                    url2, err2, _ = _upload_via_targets(edu_ts2, js)
                    if url2:
                        return url2
                    last_err = err2 or last_err
        # 3. 兜底创作罐头
        cz_ts = _czgt_targets()
        if cz_ts:
            url, err, _ = _upload_via_targets(cz_ts, js)
            if url:
                return url
            last_err = err or last_err
        raise last_err or CoverError(f"传封面失败:{_failure_reason(had_standalone, bool(cz_ts))}")


def _parse(txt: str) -> str:
    """传图接口的回话 → 图片地址;没登录 / 出错抛 CoverError。"""
    if txt.startswith("ERR"):
        raise CoverError(f"传封面失败:{txt[4:120]}")
    status, _, body = txt.partition(" ")
    try:
        j = json.loads(body)
    except ValueError:
        raise CoverError(f"传封面失败:HTTP {status}(企鹅号没登录?)")
    if not isinstance(j, dict) or str(j.get("code")) != "0":
        j = j if isinstance(j, dict) else {}
        raise CoverError(f"传封面失败:{j.get('message') or j.get('msg') or j.get('code')}(企鹅号登录过期了?)")
    u = ((j.get("data") or {}).get("url") or {})
    url = u.get("url") if isinstance(u, dict) else ""
    if not url or not str(url).startswith("http"):
        raise CoverError("传封面:企鹅号没回图片地址")
    return str(url)
