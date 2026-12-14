"""登录取钥匙(用户 2026-10-16:「可以做」):号的接口钥匙(client_id / client_secret)坏了,不用再开旧软件。

照旧软件「企鹅号批量发布」的做法(逆向看到的):开一个专用浏览器 → 人在里面扫码登录企鹅号 →
在已登录的页面里请求 https://om.qq.com/marticle/getOauthList → 从回话里读出 clientID / clientSecret。

**旧软件请求时带了 relogin=1,我们不带**:不知道它会不会让平台重新发一把钥匙(那样旧软件 / 别处在用的钥匙就作废了)。
只读列表,读不到就停下告诉人,不擅自重置。
- 浏览器:Edge(没有就 Chrome),每个号一个独立的登录目录(数据目录\\浏览器登录\\号名),登录一次以后再取就不用扫码。
- 只认企鹅号自己的页面(om.qq.com);读到的钥匙不打印、不写日志,直接加密存。
"""
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.request

from .cdp import CdpError, Page
from .config import data_dir

OAUTH_LIST = "https://om.qq.com/marticle/getOauthList?status=0"
LOGIN_URL = "https://om.qq.com/"
_NOWIN = 0x08000000 if os.name == "nt" else 0


def browser_path() -> str:
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"):
        if os.path.isfile(p):
            return p
    return shutil.which("msedge") or shutil.which("chrome") or ""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def profile_dir(nick: str) -> str:
    safe = re.sub(r'[<>:"/\\|?*\s]', "_", nick) or "号"
    d = data_dir() / "浏览器登录" / safe
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def close_browser(proc):
    """把开出来的专用浏览器连子进程一起关掉(Windows 上 Edge 子进程会锁着登录目录,只调 terminate 清不掉)。"""
    if proc is None:
        return
    try:
        pid = getattr(proc, "pid", None)
        if os.name == "nt" and pid:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=_NOWIN, timeout=5)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def clear_profile(nick: str) -> bool:
    """清掉这个号专用浏览器里存着的旧登录状态(换号 / 重新扫码用)。"""
    d = profile_dir(nick)
    for _ in range(4):
        try:
            shutil.rmtree(d)
            os.makedirs(d, exist_ok=True)
            return True
        except OSError:
            time.sleep(0.35)
    ok = False
    for rel in (os.path.join("Default", "Network", "Cookies"),
                os.path.join("Default", "Network", "Cookies-journal"),
                os.path.join("Default", "Cookies"),
                os.path.join("Default", "Cookies-journal"),
                os.path.join("Default", "Local Storage"),
                os.path.join("Default", "Session Storage")):
        p = os.path.join(d, rel)
        try:
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
                ok = True
            elif os.path.isfile(p):
                os.remove(p)
                ok = True
        except OSError:
            pass
    return ok


def launch(nick: str, fresh: bool = False):
    """开一个这个号专用的浏览器,打开企鹅号首页让人登录。fresh=True 时先清掉旧登录并直达扫码登录页。返回 (进程, 调试端口)。"""
    exe = browser_path()
    if not exe:
        raise RuntimeError("这台电脑上没找到 Edge / Chrome 浏览器")
    if fresh:
        clear_profile(nick)
    url = "https://om.qq.com/userAuth/index" if fresh else LOGIN_URL
    port = _free_port()
    proc = subprocess.Popen([exe, f"--remote-debugging-port={port}", f"--user-data-dir={profile_dir(nick)}",
                             "--no-first-run", "--no-default-browser-check", "--new-window", url],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=_NOWIN)
    return proc, port


def _pages(port: int) -> list[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as r:
            return [t for t in json.loads(r.read().decode("utf-8")) if t.get("type") == "page"]
    except Exception:
        return []


_ID_KEYS = ("clientid", "client_id", "appid", "app_id")
_SEC_KEYS = ("clientsecret", "client_secret", "secret", "appsecret", "app_secret")
_NAME_KEYS = ("medianame", "media_name", "nick", "nickname", "name", "sourcename", "source_name", "title")
_MID_KEYS = ("mediaid", "media_id", "sourceid", "source_id", "omid", "uin")


def extract(obj) -> list[dict]:
    """回话里找钥匙:任何一层里同时有 client id 和 secret 的那个对象。返回 [{client_id, secret, name, media_id}]。"""
    out = []

    def pick(d: dict, keys) -> str:
        low = {str(k).lower(): v for k, v in d.items()}
        for k in keys:
            if k in low and isinstance(low[k], (str, int)) and str(low[k]).strip():
                return str(low[k]).strip()
        return ""

    def walk(x, parent_name="", parent_mid=""):
        if isinstance(x, dict):
            name = pick(x, _NAME_KEYS) or parent_name
            mid = pick(x, _MID_KEYS) or parent_mid
            cid, sec = pick(x, _ID_KEYS), pick(x, _SEC_KEYS)
            if cid and sec:
                out.append({"client_id": cid, "secret": sec, "name": name, "media_id": mid})
            for v in x.values():
                walk(v, name, mid)
        elif isinstance(x, list):
            for v in x:
                walk(v, parent_name, parent_mid)
    walk(obj)
    return out


def shape(obj, depth: int = 0) -> str:
    """回话长什么样(只有字段名,没有值):读不到钥匙时写进日志给做软件的人看。"""
    if depth > 3:
        return "…"
    if isinstance(obj, dict):
        return "{" + ", ".join(f"{k}: {shape(v, depth + 1)}" for k, v in list(obj.items())[:12]) + "}"
    if isinstance(obj, list):
        return f"[{shape(obj[0], depth + 1) if obj else ''}]×{len(obj)}"
    return type(obj).__name__


def _read_target(t: dict) -> tuple[str, list[dict], str, str]:
    """在一个企鹅号页面里读一次钥匙列表。返回 (状态, 钥匙列表, 回话结构, 给人看的大白话说明)。"""
    path = ""
    try:
        from urllib.parse import urlparse
        path = urlparse(t.get("url") or "").path or "/"
    except Exception:
        path = ""
    p = None
    try:
        p = Page(t, timeout=10)
        js = ("fetch(%s, {credentials: 'include'}).then(r => r.text()).catch(e => 'ERR ' + e)" % json.dumps(OAUTH_LIST))
        txt = p.ev(js, timeout=20) or ""
    except Exception:                                # 审查 2026-10-26:CdpError 以外的(按了 F12、连接被重置)也当没页面接着等,别把线程弄死
        return "没页面", [], "", "连不上那个浏览器页面(是不是把浏览器关了?)"
    finally:
        if p:
            p.close()
    if txt.startswith("ERR"):
        return "没登录", [], "", "读钥匙的请求失败(网络不通?)"
    try:
        data = json.loads(txt)
    except ValueError:
        return "没登录", [], "", f"还停在登录 / 验证页({path}):请在刚打开的浏览器里扫码、完成验证"   # 没登录时一般回登录页 html
    keys = extract(data)
    if keys:
        return "读到了", keys, shape(data), ""
    resp = data.get("response", {}) if isinstance(data, dict) else {}
    code = str(resp.get("code", data.get("code", "")) if isinstance(data, dict) else "")
    if isinstance(data, dict) and code not in ("0", ""):
        msg = str(resp.get("msg") or data.get("msg") or "")[:40]
        return "没登录", [], shape(data), f"已经进了后台({path}),但钥匙接口回话 code={code}「{msg}」—— 可能还在选号 / 资料没填完 / 这个号没开「接口发布」"
    return "读不到", [], shape(data), ""


LAST: dict[str, str] = {"detail": ""}              # 最近一次读钥匙看到的情况(给登录窗口上写「现在卡在哪」,不再只给一条空转的进度条)


def try_read(port: int) -> tuple[str, list[dict], str]:
    """在已打开的企鹅号页面里读一次钥匙列表(遍历所有 om.qq.com 页签,优先读已经离开登录页的那个)。
    返回 (状态, 钥匙列表, 回话结构)。状态:「没页面」/「没登录」/「读到了」/「读不到」。具体卡在哪存在 LAST["detail"]。"""
    pages = [t for t in _pages(port) if "om.qq.com" in (t.get("url") or "")]
    if not pages:
        LAST["detail"] = "浏览器里还没打开企鹅号页面"
        return "没页面", [], ""
    # 优先检查已经离开 /userAuth 登录页的页签（防止扫码后新开了后台页签，旧登录页还占着 pages[0]）
    pages.sort(key=lambda t: ("/userauth" in (t.get("url") or "").lower()))
    last_res = ("没登录", [], "")
    last_detail = ""
    for t in pages:
        st, keys, shp, detail = _read_target(t)
        if st in ("读到了", "读不到"):
            LAST["detail"] = detail
            return st, keys, shp
        if not last_detail or st != "没页面":
            last_res = (st, keys, shp)
            last_detail = detail
    LAST["detail"] = last_detail
    return last_res


def guantou_try_read(nick: str) -> tuple[str, list[dict], str]:
    """同一个号如果已经在创作罐头里登录着新账号,直接从罐头里的企鹅号页面读钥匙(不用再在专用浏览器里扫码)。
    只认页面上显示的号名和 nick 对得上的那一个。没开 / 没对上返回 ("没页面", [], "")。"""
    if not nick:
        return "没页面", [], ""
    try:
        from . import cdp
        ports = cdp.find_ports()
    except Exception:
        return "没页面", [], ""
    for port in ports:
        try:
            targets = cdp.targets(port)
        except Exception:
            continue
        for t in targets:
            if t.get("type") not in ("page", "webview") or "om.qq.com" not in (t.get("url") or "") \
                    or "/userauth" in (t.get("url") or "").lower():
                continue
            pg = None
            try:
                pg = cdp.Page(t, timeout=6)
                who = (pg.ev("(document.querySelector('[class*=usernameText]')||{}).innerText||''", timeout=6) or "").strip()
            except Exception:
                continue
            finally:
                if pg:
                    pg.close()
            if who and (who == nick or nick in who or who in nick):
                st, keys, shp, _detail = _read_target(t)
                if st == "读到了":
                    return st, keys, shp
    return "没页面", [], ""


def wait_keys(port: int, stopped=None, timeout: float = 600, on_tick=None, nick: str = "", allow_guantou: bool = True) -> tuple[str, list[dict], str]:
    """等人扫码登录,登录好了就读钥匙。返回 (状态, 钥匙列表, 回话结构)。
    给了 nick 且 allow_guantou=True 时也顺手看一眼创作罐头里这个号是不是已经登录了(换号重新扫码时关掉,防止又读回罐头里的旧号)。"""
    end = time.time() + timeout
    last = ("没页面", [], "")
    n = 0
    while time.time() < end:
        if stopped and stopped():
            return "停下了", [], ""
        last = try_read(port)
        if last[0] in ("读到了", "读不到"):
            return last
        if nick and allow_guantou and n % 3 == 0:      # 罐头那边每 9 秒看一次就够了(要连好几个页面,别太勤)
            g = guantou_try_read(nick)
            if g[0] == "读到了":
                LAST["detail"] = "从创作罐头里已登录的这个号读到了"
                return g
        n += 1
        if on_tick:
            on_tick(last[0])
        time.sleep(3)
    return ("超时",) + last[1:]


def match(keys: list[dict], nick: str, source_id: str = "", old_client_id: str = "") -> dict | None:
    """一个账号下面可能有好几个号:按 client_id / 号 ID / 名字挑出要的那个;只有一个就是它。"""
    for k in keys:
        if old_client_id and k["client_id"] == old_client_id:
            return k
    for k in keys:
        if source_id and k.get("media_id") == str(source_id):
            return k
    exact = [k for k in keys if nick and str(k.get("name") or "").strip() == nick]
    if len(exact) == 1:                              # 先认名字完全一样的(审查:「国漫解说馆」会先命中「国漫解说馆z」)
        return exact[0]
    part = [k for k in keys if nick and k.get("name") and (nick in k["name"] or k["name"] in nick)]
    if len(part) == 1:
        return part[0]
    return keys[0] if len(keys) == 1 else None       # 只有一个:先给它,扫错号的由 name_ok / 登录取钥匙那边拦


def name_ok(k: dict, nick: str) -> bool:
    """读到的这把钥匙是不是这个号的:回话里没名字的没法判断(算行);有名字就要对得上(一样 / 包含)。"""
    name = str(k.get("name") or "").strip()
    return not name or name == nick or nick in name or name in nick
