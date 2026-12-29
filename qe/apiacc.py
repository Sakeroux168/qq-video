"""接口发的 16 个号:从旧软件「企鹅号批量发布」的数据库搬过来,存在 数据目录\\接口账号.json。

client_secret 用 Windows 自带的 DPAPI 加密(只有这台电脑、这个 Windows 用户能解开),文件里没有明文;
界面、日志里都不显示。旧软件的密码 / cookie 用不上,不搬。
"""
import base64
import ctypes
import hashlib
import hmac
import json
import os
import sqlite3
from ctypes import wintypes

from .config import data_dir

OLD_DB = r"Z:\测试\企鹅号批量发布\data\qepm.db"
CATEGORIES = {1604: "网络游戏", 1600: "手机游戏", 1605: "电竞赛事", 401: "动漫周边", 500: "明星资讯", 501: "饭拍饭制"}


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _crypt(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":                          # 测试机不是 Windows 时:不加密(只在测试里用)
        return data
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("DPAPI 加解密失败(换了电脑或 Windows 用户?16 个号请重新搬一次账号,教育号请重新「登录取钥匙」)")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


_PORT_PREFIX = "PORT1:"


def _port_key_path():
    return data_dir() / ".迁移钥匙"


def _port_key(create: bool = False) -> bytes:
    p = _port_key_path()
    if p.is_file():
        raw = p.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    if not create:
        raise OSError("找不到跨电脑账号钥匙(.迁移钥匙),16 个号请重新搬一次账号,教育号请重新「登录取钥匙」")
    k = os.urandom(32)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(k)
    os.replace(tmp, p)
    return k


def _port_stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(key + nonce + i.to_bytes(4, "big")).digest()
        i += 1
    return bytes(out[:n])


def seal_portable(s: str) -> str:
    """用数据目录下的独立钥匙(.迁移钥匙)加密保存,跨电脑 / 换 Windows 用户照样解得开。"""
    key = _port_key(create=True)
    raw = (s or "").encode("utf-8")
    nonce = os.urandom(16)
    ks = _port_stream(key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, ks))
    mac = hmac.new(key, b"PORT1" + nonce + ct, hashlib.sha256).digest()[:16]
    return _PORT_PREFIX + base64.b64encode(nonce + mac + ct).decode("ascii")


def seal(s: str) -> str:
    if _port_key_path().is_file():
        return seal_portable(s)
    return base64.b64encode(_crypt(s.encode("utf-8"), True)).decode("ascii")


def unseal(s: str) -> str:
    if not s:
        return ""
    if s.startswith(_PORT_PREFIX):
        try:
            blob = base64.b64decode(s[len(_PORT_PREFIX):])
        except Exception as e:
            raise OSError("跨电脑账号钥匙格式损坏") from e
        if len(blob) < 32:
            raise OSError("跨电脑账号钥匙格式损坏")
        key = _port_key(create=False)
        nonce, mac, ct = blob[:16], blob[16:32], blob[32:]
        want = hmac.new(key, b"PORT1" + nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(mac, want):
            raise OSError("跨电脑账号钥匙校验失败(换错 .迁移钥匙 了?)")
        ks = _port_stream(key, nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")
    return _crypt(base64.b64decode(s), False).decode("utf-8")


def store_path():
    return data_dir() / "接口账号.json"


def load() -> list[dict]:
    """[{nick, source_name, source_id, client_id, secret(加密的), category, enabled}]。
    只查不发的号(教育号,只查账号.json 里有的)不在这里出现:发布那边看不到它们(审查 2026-10-26 兜底)。"""
    try:
        data = json.loads(store_path().read_text("utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    q = {a["nick"] for a in qload()}
    return [a for a in data if isinstance(a, dict) and str(a.get("nick") or "").strip() and a["nick"] not in q]


def _sync_acc_changed():
    from . import lansync
    if lansync.is_reloading():
        return
    c = lansync.active_client()
    if c is not None:
        try:
            c.push_accounts(load(), qload())
        except Exception:
            pass
    else:
        lansync.bump("apiacc")


def _save_file(p, accs: list[dict]):
    # 写之前若旧文件账号数多于新列表（或尚无备份），自动留一份 .bak，防止误覆盖丢钥匙
    try:
        if p.is_file():
            old = json.loads(p.read_text("utf-8-sig"))
            bak = p.with_name(p.name + ".bak")
            if isinstance(old, list) and len(old) > 0 and (len(old) > len(accs) or not bak.is_file()):
                bak.write_text(p.read_text("utf-8-sig"), "utf-8")
    except Exception:
        pass
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(accs, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, p)
    _sync_acc_changed()


def save(accs: list[dict]):
    _save_file(store_path(), accs)


def qsave(accs: list[dict]):
    _save_file(qstore_path(), accs)


def migrate(db: str = OLD_DB, skip=()) -> int:
    """从旧数据库搬(只读打开)。返回搬了几个。skip = 不搬的号(教育号:只在罐头里发,绝不能进接口发布名单)。
    已经有的号:钥匙 / 开关不动(审查 2026-10-26:原来会把「登录取钥匙」换好的新钥匙改回旧库里的老钥匙),只补名字、类别这些。"""
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("select nick, source_name, source_id, client_id, client_secret, category, enabled "
                           "from accounts order by sort_order, id").fetchall()
    finally:
        con.close()
    have = {a["nick"]: a for a in load()}
    skip = set(skip) | {a["nick"] for a in qload()}
    n = 0
    for nick, sname, sid, cid, sec, cat, en in rows:
        nick = (nick or sname or "").strip()
        if not nick or not cid or not sec or nick in skip:
            continue
        a = have.get(nick)
        if a and a.get("client_id") and a.get("secret"):
            a.update({"source_name": sname or a.get("source_name", ""), "source_id": str(sid or a.get("source_id", "")),
                      "category": int(cat or a.get("category") or 0)})
        else:
            a = dict(a or {}, nick=nick, source_name=sname or "", source_id=str(sid or ""), client_id=cid,
                     secret=seal(sec), category=int(cat or 0), enabled=bool(en))
        have[nick] = a
        n += 1
    save(list(have.values()))
    return n


def set_key(nick: str, client_id: str, secret: str) -> bool:
    """换上新钥匙(登录取钥匙读到的),加密存。返回这个号在不在。
    这把钥匙是只查不发的号(教育号)的 → 不换(审查 2026-10-26:扫错号,教育号的钥匙会进发布名单)。"""
    if any(a.get("client_id") == client_id for a in qload()):
        raise ValueError("这把钥匙是教育号(只查不发)的,不能给 16 个号用")
    accs = load()
    for a in accs:
        if a.get("nick") == nick:
            a["client_id"], a["secret"] = client_id, seal(secret)
            save(accs)
            return True
    return False


def find(nick: str) -> dict | None:
    for a in load():
        if a.get("nick") == nick:
            return a
    return None


def nicks() -> list[str]:
    return [a["nick"] for a in load() if a.get("enabled", True)]


# ---------------- 只查不发的号(教育号;用户 2026-10-26:「教育用 api 查今天的真实发布数据,发布始终还是用创作罐头」) ----------------
# 单独一个文件,不进上面的名单:发布那边(load / nicks)根本看不到它们,不可能被接口发出去。只给「去企鹅号核对」用。

def qstore_path():
    return data_dir() / "只查账号.json"


def qload() -> list[dict]:
    """[{nick, client_id, secret(加密的)}]"""
    try:
        data = json.loads(qstore_path().read_text("utf-8-sig"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [a for a in data if isinstance(a, dict) and str(a.get("nick") or "").strip() and a.get("client_id")]


def set_qkey(nick: str, client_id: str, secret: str) -> None:
    if any(a.get("client_id") == client_id for a in load()):
        raise ValueError("这把钥匙是 16 个号里的,不能给教育号用")
    accs = [a for a in qload() if a.get("nick") != nick]
    accs.append({"nick": nick, "client_id": client_id, "secret": seal(secret)})
    qsave(accs)


def qfind(nick: str) -> dict | None:
    return next((a for a in qload() if a.get("nick") == nick), None)


def check_accounts() -> list[dict]:
    """「去企鹅号核对」查哪些号:16 个号(开着的)+ 只查不发的教育号(带 query_only=True)。"""
    out = [a for a in load() if a.get("enabled", True) and a.get("client_id")]
    have = {a["nick"] for a in out}
    out += [dict(a, query_only=True) for a in qload() if a["nick"] not in have]
    return out
