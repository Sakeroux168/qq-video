"""账号管理(用户 2026-11-03:新增 6 个号 —— 4 个教育、2 个游戏,又要加 4 个影视;「做一个新增账号并分组的功能」)。

一个号的东西原来散在三处,这里一起改,免得漏:
- 每天规定几条 + 分组:设置里的 daily_plan(游戏 / 教育 / 动漫 / 影视 一组一组);
- 接口发的号(游戏 / 动漫):接口账号.json(钥匙另外「登录取钥匙」扫码取,没取到钥匙的不发);
- 罐头发的号(教育 / 影视):设置里的 accounts —— 教育号 = 日期文件夹下面的缩写,影视号 = 自己的文件夹(下面是日期)。
"""
import copy

from . import apiacc
from . import plan as P

CATS = ("游戏", "动漫", "娱乐", "教育", "影视")
# 游戏 / 动漫 / 娱乐号默认的视频分类(接口要):游戏 = 网络游戏,动漫 = 动漫周边,娱乐 = 明星资讯
DEFAULT_CATEGORY = {"游戏": 1604, "动漫": 401, "娱乐": 500}


def czgt(cat: str) -> bool:
    """这个品类在创作罐头里发(教育 / 影视)。"""
    return cat in P.CZGT_CATS


def rows(st) -> list[dict]:
    """表里一行一个号:{nick, cat, quota, folder, key}。key:接口号有没有钥匙(罐头号 None)。"""
    api = {a["nick"]: a for a in apiacc.load()}
    edu = {a["name"]: a for a in st.get("accounts") or [] if a.get("name")}
    out, seen = [], set()
    for g in P.plan(st):
        cat = g.get("cat") or ""
        for nick, q in (g.get("accounts") or {}).items():
            if nick in seen:
                continue
            seen.add(nick)
            if czgt(cat):
                a = edu.get(nick) or {}
                folder = a.get("dir") or "、".join(a.get("aliases") or [])
                key = None
            else:
                a = api.get(nick) or {}
                folder = a.get("source_name") or ""
                key = bool(a.get("client_id") and a.get("secret"))
            out.append({"nick": nick, "cat": cat, "quota": int(q or 0), "folder": folder, "key": key})
    return out


def _plan_copy(st) -> list[dict]:
    p = copy.deepcopy(P.plan(st))
    for g in p:
        g.pop("total", None)                         # 品类合计跟着各号加起来算
    return p


def _group(p: list[dict], cat: str) -> dict:
    for g in p:
        if g.get("cat") == cat:
            return g
    g = {"cat": cat, "label": f"{cat}总发布量", "accounts": {}}
    p.append(g)
    return g


def add(st, nick: str, cat: str, quota: int, folder: str = "", category: int | None = None) -> None:
    """新增一个号。folder:游戏 / 动漫 = 游戏名(素材文件夹「游戏名--号名」、发完按它分子文件夹);
    教育 = 日期文件夹下面的缩写(几个用顿号隔开);影视 = 这个号自己的文件夹(下面是日期)。出错抛 ValueError。"""
    nick = (nick or "").strip()
    if not nick:
        raise ValueError("号名没填")
    if cat not in CATS:
        raise ValueError(f"分组不对:{cat}")
    if any(r["nick"] == nick for r in rows(st)) or apiacc.find(nick) or nick in st.account_names():
        raise ValueError(f"「{nick}」已经有了")
    folder = (folder or "").strip()
    if cat == "影视" and not folder:
        raise ValueError("影视号要选它的素材文件夹(下面是 11.3 这种日期文件夹的那个)")
    p = _plan_copy(st)
    _group(p, cat)["accounts"][nick] = max(0, int(quota or 0))
    if czgt(cat):
        accs = list(st.get("accounts") or [])
        if cat == "影视":
            accs.append({"name": nick, "aliases": [], "dir": folder})
        else:
            al = [x.strip() for x in folder.replace(",", "、").replace("，", "、").split("、") if x.strip()]
            accs.append({"name": nick, "aliases": al})
        st["accounts"] = accs
    else:
        accs = apiacc.load()
        accs.append({"nick": nick, "source_name": folder, "source_id": "", "client_id": "", "secret": "",
                     "category": int(category or DEFAULT_CATEGORY[cat]), "enabled": True})
        apiacc.save(accs)
    st["daily_plan"] = p
    st.save()


def set_cat(st, nick: str, cat: str) -> None:
    """改分组。游戏 ↔ 动漫、教育 ↔ 影视 能直接改;接口发的和罐头发的不能互换(发法不一样,要去掉再新增)。"""
    if cat not in CATS:
        raise ValueError(f"分组不对:{cat}")
    p = _plan_copy(st)
    old = next((g for g in p if nick in (g.get("accounts") or {})), None)
    if old is None:
        raise ValueError(f"没有「{nick}」这个号")
    if old.get("cat") == cat:
        return
    if czgt(old.get("cat") or "") != czgt(cat):
        raise ValueError(f"「{nick}」是{'罐头' if czgt(old.get('cat') or '') else '接口'}发的,不能改成{cat}(发法不一样)。"
                         "真要改:先去掉这个号,再按新的分组新增")
    if cat == "影视" and not any(a.get("name") == nick and a.get("dir") for a in st.get("accounts") or []):
        raise ValueError("教育号的文件夹是「日期\\缩写」放法,影视号是「号文件夹\\日期」放法,不能直接改 —— 去掉再按影视新增")
    if old.get("cat") == "影视":
        raise ValueError("影视号的文件夹放法和教育号不一样,不能直接改成教育 —— 去掉再按教育新增")
    q = old["accounts"].pop(nick)
    _group(p, cat)["accounts"][nick] = q
    st["daily_plan"] = p
    st.save()


def rename(st, old: str, new: str) -> str:
    """改号名(用户 2026-11-03:新增时号名打错了,「双击可编辑名称,我懒得删了再重新添加」)。
    每天规定、分组、罐头号名单、接口账号、有多少发多少、手选的文件夹都跟着改;钥匙不动。
    以前的发布记录还记在旧名字下面(不改记录库)。出错抛 ValueError。"""
    new = (new or "").strip()
    if not new:
        raise ValueError("号名没填")
    if new == old:
        return
    if any(r["nick"] == new for r in rows(st)) or apiacc.find(new) or new in st.account_names():
        raise ValueError(f"「{new}」已经有了")
    p = _plan_copy(st)
    hit = False
    for g in p:
        accs = g.get("accounts") or {}
        if old in accs:
            g["accounts"] = {(new if k == old else k): v for k, v in accs.items()}     # 顺序不变
            hit = True
    if not hit:
        raise ValueError(f"没有「{old}」这个号")
    st["daily_plan"] = p
    st["accounts"] = [dict(a, name=new) if a.get("name") == old else a for a in st.get("accounts") or []]
    if old in P.free_list(st):
        st["quota_free"] = [new if n == old else n for n in P.free_list(st)]
    picked = st.get("api_picked") or {}
    if any(old in (v or {}) for v in picked.values()):
        st["api_picked"] = {d: {(new if k == old else k): f for k, f in (v or {}).items()} for d, v in picked.items()}
    al = apiacc.load()
    if any(a.get("nick") == old for a in al):
        apiacc.save([dict(a, nick=new) if a.get("nick") == old else a for a in al])
    st.save()
    return _move_login(old, new)


def _move_login(old: str, new: str) -> str:
    """改号名时「登录取钥匙」的浏览器登录目录跟着改名(用户 2026-11-09:号名写错了,「不会还要再重新登录一次吧」)。
    返回 ""(好了 / 本来就没有)或者一句提醒(浏览器开着挪不动:下次取钥匙要重新扫码)。"""
    import os
    import re
    from .config import data_dir
    src = data_dir() / "浏览器登录" / (re.sub(r'[<>:"/\\|?*\s]', "_", old) or "号")
    if not src.is_dir():
        return ""
    dst = data_dir() / "浏览器登录" / (re.sub(r'[<>:"/\\|?*\s]', "_", new) or "号")
    if dst.exists() and any(dst.iterdir()):
        return f"「{new}」已经有一个浏览器登录了,原来「{old}」的登录没挪(下次取钥匙用的是「{new}」那个)"
    try:
        if dst.exists():
            dst.rmdir()                                   # 空的(之前点过一下没登录):去掉再挪
        os.replace(src, dst)
    except OSError:
        return f"「{old}」的登录浏览器还开着,登录没跟着改名 —— 把那个浏览器窗口关掉再改一次名(先改回「{old}」再改成「{new}」),就不用重新扫码"
    return ""


def set_folder(st, nick: str, folder: str) -> None:
    """改素材文件夹那一格:游戏 / 动漫 = 游戏名(或者完整的素材文件夹名);教育 = 缩写;影视 = 号自己的文件夹。"""
    folder = (folder or "").strip()
    cat = next((r["cat"] for r in rows(st) if r["nick"] == nick), "")
    if not cat:
        raise ValueError(f"没有「{nick}」这个号")
    if czgt(cat):
        if cat == "影视" and not folder:
            raise ValueError("影视号要有素材文件夹")
        al = [x.strip() for x in folder.replace(",", "、").replace("，", "、").split("、") if x.strip()]
        st["accounts"] = [(dict(a, dir=folder) if cat == "影视" else dict(a, aliases=al)) if a.get("name") == nick else a
                          for a in st.get("accounts") or []]
        st.save()
    else:
        apiacc.save([dict(a, source_name=folder) if a.get("nick") == nick else a for a in apiacc.load()])


def remove(st, nick: str) -> None:
    """软件里不再管这个号:从每天规定、分组、罐头号名单里去掉;接口号的钥匙也删掉(以后要再加就重新扫码)。
    企鹅号平台上的东西、素材文件夹都不动。"""
    p = _plan_copy(st)
    for g in p:
        (g.get("accounts") or {}).pop(nick, None)
    st["daily_plan"] = p
    st["accounts"] = [a for a in st.get("accounts") or [] if a.get("name") != nick]
    accs = apiacc.load()
    if any(a.get("nick") == nick for a in accs):
        apiacc.save([a for a in accs if a.get("nick") != nick])
    st.save()
