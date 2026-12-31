"""去企鹅号核对:软件记的「已发」,企鹅号上到底有没有(用户 2026-10-23:「发完后要去企鹅号查这个号今天到底是不是发了这么多」
「看到底是哪个视频没发、但是在软件里面显示已经发了,给他拎回来重发」)。

只读:/article/clientlist(这个号的文章,一页 10 条,新的在前)+ /article/infoclient(单篇的状态)。不发、不删。
- 软件记的已发,企鹅号上「发布成功 / 审核中」且没删 → 对上了
- 企鹅号上没有 / 未发布 / 已删除 → 「没发上」,能「拎回来重发」:视频(和同名封面)从发布归档挪回原来的文件夹,记录改成「没发成」
- 企鹅号上今天有、软件没记的 → 「软件没记的」(手动发的 / 别的软件发的),只列出来
教育号:发布走创作罐头;在「登录取钥匙」里取了钥匙(只查不发,存在 只查账号.json)的,也能查,按标题对(check_edu)。
"""
import os
import re

PUBLISHED_FLAGS = ("发布成功", "已发布")
OK_FLAGS = PUBLISHED_FLAGS
# 只有真正进入企鹅号「已发布」(发布成功 / 已发布)才计入实发条数。
# 审核中 / 加工中(处理中 / 代号10) / 定时没到点 等单独记在 review，并列入明细提醒（默认不打勾，避免刚发不久误重发）。
BAD_FLAGS = ("审核不通过", "审核未通过", "未通过", "未发布", "发布失败", "已下线", "已删除", "草稿", "发布页待发布")


def _published(p: dict) -> bool:
    """这篇已真正进入企鹅号「已发布」（不含审核中 / 加工中 / 定时发布 / 审核未通过 / 已删除）。"""
    return not p.get("deleted") and p.get("flag") in PUBLISHED_FLAGS


def _on(p: dict) -> bool:
    """这篇在企鹅号上且未失败未删(含已发布、审核中、加工中、定时没到点等)。"""
    return not p.get("deleted") and bool(p.get("flag")) and p.get("flag") not in BAD_FLAGS


def _bad_kind(p: dict) -> str:
    """不在线的这篇是怎么回事:「删了」/「没发上」(未发布、发布失败)/「打回」/「认不出」(状态是空的)。"""
    if p.get("deleted"):
        return "删了"
    if p.get("flag") in ("未发布", "发布失败"):
        return "没发上"
    return "打回" if p.get("flag") else "认不出"


def _wait(p: dict) -> bool:
    """在企鹅号上,但还没真正进入「已发布」(加工中 / 处理中 / 审核中 / 定时没到点等)。"""
    return _on(p) and not _published(p)


def _wait_label(flag: str) -> str:
    """把平台状态文案统一成大白话（加工中 / 审核中 / 定时发布 / 原状态）。"""
    s = str(flag or "").strip()
    if s in ("4", "定时发布", "定时"):
        return "定时发布"
    if s in ("10", "处理中", "加工中"):
        return "加工中"
    if "审核" in s:
        return "审核中"
    return s or "未进已发布"


def _pending_why(flag: str) -> str:
    return f"企鹅号上还在「{_wait_label(flag)}」（未进入「已发布」），若卡很久没动可勾选拎回来重发"


def _aid_of(note: str) -> str:
    m = re.search(r"article_id=(\w+)", note or "")
    return m.group(1) if m else ""


def _vid_of(note: str) -> str:
    m = re.search(r"vid=(\w+)", note or "")
    return m.group(1) if m else ""


def _aid_of_item(a: dict) -> str:
    """列表里的一篇:有 article_id 用它;没有就从快报链接里拆(…/s/20170314A06ARB00 → 20170314A06ARB)。"""
    aid = str(a.get("article_id") or "")
    if aid:
        return aid
    m = re.search(r"/s/(\w+)", str(a.get("article_url") or ""))
    if not m:
        return ""
    s = m.group(1)
    return s[:-2] if len(s) > 14 and s.endswith("00") else s


def ours_on(rec, nick: str, day: str, edu: bool = False) -> list[dict]:
    """软件记的:这个号这天(2026-10-23)发出去的「已发」。16 个号 = 接口发的;edu = 教育号(罐头发的,同一个视频只算一次)。"""
    rows = [r for r in rec.rows(account=nick) if r["status"] == "已发" and ((r["employee"] != "接口") if edu else (r["employee"] == "接口"))
            and str(r.get("published_at") or "").startswith(day)]
    if edu:
        # 同一个视频只算一次:同一个文件,或者同一天同一个标题(用户 2026-10-26:找视频重发 / 标成已发来回点,
        # 一条视频记了两条,后台只有一条,另一条被当成「没发上」)
        seen, uniq = set(), []
        for r in rows:
            ks = {r.get("pkey") or r["path"], "t:" + _tkey(r["title"])}
            if not (ks & seen):
                seen |= ks
                uniq.append(r)
        rows = uniq
    for r in rows:
        r["aid"], r["vid"] = _aid_of(r.get("note")), _vid_of(r.get("note"))
    return rows


def _tkey(t: str) -> str:
    from .folders import norm_name
    return norm_name(t)


def _redone(k: str, later: list[tuple[str, str, str]]) -> tuple[str, str]:
    """later 里有标题一样 / 很像的(相似度 ≥ 0.85,而且里面的数字一样 ——「第12期」「第13期」不算)→ (那条的日期 10-23, 那条的标题);
    没有 → ("", "")。审查 2026-10-26:原来 0.75 会把同一系列的不同期认成「已经补发过了」。"""
    from difflib import SequenceMatcher
    nums = re.findall(r"\d+", k)
    for lk, when, title in later:
        if lk == k or (min(len(k), len(lk)) >= 6 and re.findall(r"\d+", lk) == nums
                       and SequenceMatcher(None, k, lk).ratio() >= 0.85):
            return when, title
    return "", ""


def _later_rows(rec, nick: str, r: dict) -> list[tuple[str, str, str]]:
    """这个号在这条之后(按发布时间,同一天晚些时候也算)又发过的:[(标题 key, 日期, 标题)]。不管是接口发的还是罐头发的。"""
    t0 = str(r.get("published_at") or "")
    return [(_tkey(x["title"]), str(x["published_at"])[5:10], x["title"]) for x in rec.rows(account=nick)
            if x["status"] == "已发" and x["id"] != r.get("id") and str(x.get("published_at") or "") > t0]


def _settle(rec, nick: str, missing: list[dict], live: list[dict], near: list[dict]) -> list[dict]:
    """没对上的最后过一遍(审查 2026-10-26:只有确定没发上的才打勾,别让人把发上去的视频再发一遍):
    ① 这天 / 前后一天企鹅号「已发布」里有同标题的 → 不算没发上(跨半夜 / 编号对不上 / 删掉的是重复的那条)
    ② 后来又发过同样 / 很像标题的 → 已经补发过了,不打勾
    ③ 加工中 / 审核中 / 打回 / 删了的 → 列出来,不打勾
    sure=None(还没定的)→ 按调用方传进来的定。"""
    on_titles = {_tkey(p["title"]): p for p in live + [p for p in near if _published(p)]}
    out = []
    for m in missing:
        k = _tkey(m["title"])
        same = on_titles.get(k)
        if same is not None and same in near:
            continue                                         # 前后一天已发布(跨半夜):就是发上了
        if same is not None:
            m["why"], m["sure"] = f"企鹅号这天「已发布」里已经有同标题的一条({same['time'][5:16]}),不用补", False
        else:
            when, title = _redone(k, _later_rows(rec, nick, m))
            if when:
                m["why"], m["sure"], m["redone"] = f"这天没进「已发布」,但 {when} 已经补发过了(「{title[:24]}」),不用再拎回来", False, True
            elif m.get("bad") == "删了":
                m["why"], m["sure"] = "在企鹅号上被删了(多半是人自己删的:重复的 / 横屏的…);真要补就自己勾上", False
            elif m.get("bad") == "认不出":
                m["why"], m["sure"] = "企鹅号上这条的状态是空的 / 认不出,看一眼再决定", False
            elif m.get("bad") == "打回":
                m["why"], m["sure"] = (f"被审核打回了(企鹅号上是「{m.get('flag')}」;再发多半还会被打回,换一条补更好;"
                                       "真要重发就自己勾上)"), False
        out.append(m)
    return out


def check_edu(cl, rec, nick: str, day: str, plat: list[dict] | None = None, near: list[dict] | None = None,
              from_web: bool | None = None) -> dict:
    """教育号(用户 2026-10-26:钥匙只用来查,发布照旧走罐头):罐头发的记录没有文章编号,按标题对。
    严格以企鹅号指定日期「已发布」为准（审核中 / 加工中不计入实发，单独列明提醒）。
    plat = 这天的后台列表,near = 前后一天的(跨半夜用);不给就先看创作罐头里是不是正登着这个号(实时),没开再读接口。"""
    if plat is None:
        plat, near, is_web = _day_and_near(cl, day, nick=nick)
    else:
        is_web = bool(from_web)
    from_web = is_web if from_web is None else bool(from_web)
    near = near or []
    ours = ours_on(rec, nick, day, edu=True)
    pub = [p for p in plat if _published(p)]
    pending_day = [p for p in plat if _wait(p)]
    pending_all = pending_day + [p for p in near if _wait(p)]
    left = list(pub)
    todo = []
    for r in ours:                                            # 第一遍:标题完全一样(仅匹配已发布)
        k = _tkey(r["title"])
        hit = next((p for p in left if _tkey(p["title"]) == k), None)
        if hit is not None:
            left.remove(hit)
        else:
            todo.append(r)
    missing = []
    for r in todo:                                            # 第二遍:一个是另一个的开头(至少 8 个字)
        k = _tkey(r["title"])
        hit = next((p for p in left if min(len(k), len(_tkey(p["title"]))) >= 8
                    and (k.startswith(_tkey(p["title"])) or _tkey(p["title"]).startswith(k))), None)
        if hit is not None:
            left.remove(hit)
            continue
        pend = next((p for p in pending_all if _tkey(p["title"]) == k or (
            min(len(k), len(_tkey(p["title"]))) >= 8
            and (k.startswith(_tkey(p["title"])) or _tkey(p["title"]).startswith(k)))), None)
        if pend is not None:
            missing.append(dict(
                r, why=_pending_why(pend["flag"]), sure=False, pending=True, flag=pend["flag"],
                remote_aid=str(pend.get("aid") or ""), remote_vid=str(pend.get("vid") or ""),
                remote_source=int(pend.get("source") or 0), remote_sub_source=int(pend.get("sub_source") or 0),
            ))
            continue
        bad = next((p for p in plat + near if _tkey(p["title"]) == k and not _on(p)), None)
        if bad is not None:
            kind = _bad_kind(bad)
            if kind == "没发上":
                missing.append(dict(r, why=f"企鹅号上是「{bad['flag']}」—— 没发上", sure=True))
            else:
                missing.append(dict(r, why="", sure=None, bad=kind, flag=bad["flag"]))
        else:
            missing.append(dict(r, why="", sure=None))
    missing = _settle(rec, nick, missing, pub, near)
    lag_miss = set() if from_web else _lag_suspects(cl, ours, missing, plat, near)
    for m in missing:
        if m["sure"] is None:
            if m.get("id") in lag_miss or (lag_miss and m.get("title") in lag_miss):
                m["why"], m["sure"], m["lag"] = (
                    "企鹅号接口列表对刚发 1~2 小时内的有延迟,先不自动打勾;开着创作罐头登着这个号再点「查」可看实时结果,或过 2 小时再核对",
                    False, True)
            elif left:
                m["why"], m["sure"] = (f"企鹅号这天「已发布」里没找到这个标题;后台有 {len(left)} 条软件没记的已发布作品,"
                                       "可能是在罐头里改了标题发的,看一眼再决定"), False
            else:
                m["why"], m["sure"] = "企鹅号这天和前后一天「已发布」里都没有这个标题,也没有别的多出来 —— 没发上", True
    return {"nick": nick, "ours": len(ours), "live": len(pub), "ok": len(pub),
            "review": len(pending_day), "missing": missing, "extra": left, "edu": True,
            "source": "web" if from_web else "api", "lag": any(m.get("lag") for m in missing)}


def _shift(day: str, n: int) -> str:
    from datetime import date, timedelta
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def _can_web() -> bool:
    return os.environ.get("QE_NO_WINFIX") != "1"


def _same_web_nick(tab_nick: str, want_nick: str) -> bool:
    t, w = (tab_nick or "").strip().casefold(), (want_nick or "").strip().casefold()
    if not t or not w:
        return False
    if t == w:
        return True
    short, long_ = (t, w) if len(t) <= len(w) else (w, t)
    rest = long_[len(short):]
    return len(short) >= 2 and long_.startswith(short) and len(rest) <= 2 and rest.isascii()


def _web_flag(a: dict, cl) -> str:
    if int(a.get("del_flag") or 0):
        return "已删除"
    rej = str(a.get("reject_reason") or a.get("standard_reject_reason") or "").strip()
    fail = str(a.get("publishFailedShow") or "0") == "1"
    st = str(a.get("status") or "")
    aid = str(a.get("article_id") or "")
    if (rej or fail or st != "1") and cl is not None and aid:
        try:
            info = (cl.article_info(aid) or {}).get("article_info") or {}
            if info.get("article_pub_flag"):
                return str(info["article_pub_flag"])
        except Exception:
            pass
    if rej:
        return "审核不通过"
    if fail:
        return "发布失败"
    if st == "4":
        return "定时发布"
    if st == "10":
        return "加工中"
    if st in ("2", "7"):
        return "审核中"
    if st and st != "1":
        return "未发布" if st == "0" else st
    dur = str(((a.get("video") or {}).get("duration")) or "")
    if a.get("v_pubunfinished") or dur == "00:00:00" or str(a.get("v_status") or "") not in ("2", ""):
        return "审核中"
    return "发布成功"


def _find_web_tab(nick: str) -> dict | None:
    """找 nick 对应的企鹅号页面：优先独立 Edge 网页（教育号），再兜底创作罐头。"""
    if not nick:
        return None
    try:
        from . import eduweb
        if eduweb.has_profile(nick):
            st_t = eduweb.find_target(nick, headless=True, verify_login=True)
            if st_t is not None:
                return st_t
    except Exception:
        pass
    try:
        from . import cdp
        ports = cdp.find_ports()
    except Exception:
        return None
    if not ports:
        return None
    tabs = []
    for port in ports:
        try:
            for t in cdp.targets(port):
                url = t.get("url") or ""
                if "om.qq.com" in url and "/userauth" not in url.lower() and t.get("type") in ("page", "webview"):
                    tabs.append(t)
        except Exception:
            continue
    nick_js = "(document.querySelector('[class*=usernameText],[class*=userName],[class*=nick],[class*=user-name],[class*=account],[class*=name]')?.innerText || '').trim()"
    pick_t = None
    for t in tabs:
        try:
            pg = cdp.Page(t, timeout=8)
        except Exception:
            continue
        try:
            tn = pg.ev(nick_js, timeout=8) or ""
            if tn.strip().casefold() == nick.strip().casefold():
                return t
            if pick_t is None and _same_web_nick(tn, nick):
                pick_t = t
        except Exception:
            continue
        finally:
            pg.close()
    return pick_t


def _open_web_tab(nick: str) -> dict | None:
    """创作罐头开着但还没点开 nick 的页签时，顺手点开它（只读不点发布），再返回该页签。
    若罐头收在系统托盘里（首页 hidden=True），Electron 不会挂载新页签，直接快速放弃不傻等 30 秒。"""
    t = _find_web_tab(nick)
    if t is not None:
        return t
    try:
        from . import cdp, prepare
        ports = cdp.find_ports()
        if not ports:
            return None
        home_t = next((x for x in cdp.targets(ports[0]) if "czgts.cn" in (x.get("url") or "") and x.get("type") == "page"), None)
        if home_t:
            hpg = cdp.Page(home_t, timeout=5)
            try:
                if hpg.ev("!!document.hidden", timeout=4):
                    return None
            finally:
                hpg.close()
        r = prepare.Runner(log=lambda _m: None)
        try:
            r.open_account(nick)
        finally:
            r.close()
    except Exception:
        return None
    return _find_web_tab(nick)


class IncompleteWebList(RuntimeError):
    """页面可用，但没有读完所需分类。"""


def web_between(nick: str, start: str, end: str, cl=None, stopped=None, max_pages: int = 200,
                include_pending: bool = True, open_if_needed: bool = False,
                include_extra: bool = False, strict: bool = False) -> list[dict] | None:
    """若独立网页或创作罐头里正登着 nick 的企鹅号页面,直接只读 /marticle/article/list 拿实时列表(没有接口 1~2 小时延迟);找不到返回 None。
    2026-12-03: 严格按「已发布」(category=published) 查指定日期实发；
    include_pending=True 时再补读少量 category=processing(加工中) 与 category=auditing(审核中) 与 schedule(定时发布)；
    2026-12-09: open_if_needed=True 时若罐头里还没点开这个号会自动顺手点开；
    include_extra=True 时额外补读草稿(draft)、全量(all, 捕未通过/发布失败)以及当前发布页上正摆着没点发布的视频。"""
    if not nick:
        return None
    try:
        from . import cdp, eduweb
        has_edu = eduweb.has_profile(nick)
        ports = cdp.find_ports()
    except Exception:
        return None
    if not ports and not has_edu:
        return None
    import json
    pick_t = _open_web_tab(nick) if open_if_needed else _find_web_tab(nick)
    if pick_t is None:
        return None
    try:
        pg = cdp.Page(pick_t, timeout=20)
    except Exception:
        return None
    try:
        out, seen = [], set()

        def _fetch_cat(category: str, fixed_flag: str | None, page_cap: int) -> bool:
            received = total = 0
            for page in range(1, page_cap + 1):
                if stopped and stopped():
                    break
                url = (f"/marticle/article/list?category={category}&ftype=&search=&startDate={start}&endDate={end}"
                       f"&num=10&index={page}&readChannel=all&source=&dstChannel=&isPartDst=0&ignoreTotal=0&relogin=1")
                js = f"(async () => {{ const r = await fetch({json.dumps(url)}, {{credentials: 'include'}}); return await r.json(); }})()"
                try:
                    j = pg.ev(js, timeout=20)
                except Exception:
                    return not strict and (category != "published" or page > 1)
                code = (j.get("response") or {}).get("code", j.get("code")) if isinstance(j, dict) else None
                if str(code) != "0":
                    return not strict and (category != "published" or page > 1)
                data = j.get("data")
                items = data.get("articles") if isinstance(data, dict) else None
                if not isinstance(items, list):
                    return False
                if strict:
                    total = max(total, int(data.get("total") or 0))
                received += len(items)
                if not items:
                    return received >= total
                for a in items:
                    pub_t = str(a.get("pub_time") or a.get("update_time") or a.get("create_time") or a.get("date") or "")
                    aid = str(a.get("article_id") or "")
                    vid = str(a.get("vid") or (a.get("video") or {}).get("vid") or (a.get("article_video_info") or {}).get("vid") or "")
                    if strict and not (aid or vid or a.get("title")):
                        return False
                    key = aid or (("v:" + vid) if vid else "")
                    if key and key in seen:
                        continue
                    if key:
                        seen.add(key)
                    deleted = bool(int(a.get("del_flag") or 0))
                    flag = "已删除" if deleted else (fixed_flag or _web_flag(a, cl))
                    out.append({
                        "aid": aid, "vid": vid, "title": str(a.get("title") or ""),
                        "flag": flag, "deleted": deleted,
                        "time": pub_t, "img": str(a.get("imgurl") or ""), "url": str(a.get("url") or ""),
                        "source": int(a.get("source") or 0) if str(a.get("source") or "").lstrip("-").isdigit() else 0,
                        "sub_source": int(a.get("sub_source") or 0) if str(a.get("sub_source") or "").lstrip("-").isdigit() else 0,
                    })
                if len(items) < 10 or (total and received >= total):
                    return received >= total
            return not strict

        categories = [("published", "发布成功", max_pages)]
        if include_pending:
            categories.extend((cat, label, min(max_pages, 20)) for cat, label in (
                ("processing", "加工中"), ("auditing", "审核中"), ("schedule", "定时发布")))
        for cat, label, limit in categories:
            if not _fetch_cat(cat, label, limit):
                if strict:
                    raise IncompleteWebList(f"未查完 {label} 列表")
                return None
        if include_extra and not (stopped and stopped()):
            extra_cap = min(max_pages, 15)
            _fetch_cat("draft", "草稿", extra_cap)
            if not (stopped and stopped()):
                # 补查全量(category=all)：把「未通过 / 发布失败」等不在上述分类里的也拉出来（已查过的靠 seen 自动去重）
                _fetch_cat("all", None, extra_cap)
            # 再顺便看一眼这个号如果正好停在「内容发布」页，上面正摆着哪些还没点发布的视频
            try:
                cur_path = pg.ev("location.pathname", timeout=5) or ""
                if "/main/creation/video" in cur_path:
                    pend_tabs = pg.ev(
                        "[...document.querySelectorAll('[class^=\"item-\"] > [class^=\"title-\"]')]"
                        ".filter(e => e.offsetParent !== null).map(e => (e.innerText || '').trim()).filter(Boolean)",
                        timeout=5,
                    ) or []
                    from .config import bj_now
                    now_s = bj_now().strftime("%Y-%m-%d %H:%M:%S")
                    for pt in pend_tabs:
                        out.append({
                            "aid": "", "vid": "", "title": str(pt),
                            "flag": "发布页待发布", "deleted": False,
                            "time": now_s, "img": "", "url": "",
                        })
            except Exception:
                pass
        return out
    except Exception as exc:
        if strict:
            raise IncompleteWebList(str(exc)) from exc
        return None
    finally:
        pg.close()


def _lag_suspects(cl, ours: list[dict], missing: list[dict], plat: list[dict], near: list[dict]) -> set:
    """OpenAPI /article/clientlist 往往落后 1~2 小时:刚发的整批一条都还没进列表时,认成「延迟」不打勾。"""
    from datetime import datetime
    from .config import bj_now
    if not missing or not ours:
        return set()
    now = bj_now().replace(tzinfo=None)
    recent_miss = []
    for m in missing:
        if m.get("sure") is not None or m.get("bad"):
            continue
        pt = str(m.get("published_at") or "")[:19]
        try:
            age = (now - datetime.strptime(pt, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except ValueError:
            continue
        if -300 <= age < 3 * 3600:
            recent_miss.append(m)
    if not recent_miss:
        return set()
    # 这一段最近时间里如果已经有部分条对上了,说明列表已经同步到这里(不用挡)
    missing_keys = {m.get("id") or _tkey(m.get("title", "")) for m in missing}
    recent_matched = [r for r in ours if (r.get("id") or _tkey(r.get("title", ""))) not in missing_keys
                      and str(r.get("published_at") or "")[:19] >= min(str(m.get("published_at") or "")[:19] for m in recent_miss)]
    if recent_matched:
        return set()
    newest = max((p.get("time") or "" for p in plat + near), default="")
    if not newest and cl is not None:
        try:
            arts = (cl.list_articles(1, 10) or {}).get("articles") or []
            newest = max((str(a.get("article_pub_time") or "") for a in arts), default="")
        except Exception:
            newest = ""
    out = set()
    for m in recent_miss:
        pt = str(m.get("published_at") or "")[:19]
        if not newest or pt > newest[:19]:
            out.add(m.get("id") if m.get("id") is not None else m.get("title"))
    return out


def _day_and_near(cl, day: str, nick: str = "", stopped=None) -> tuple[list[dict], list[dict], bool]:
    """读这天 + 前后一天的后台列表(一遍):优先读创作罐头实时网页,没有再走 OpenAPI。返回 (这天的, 前后一天的, 是否实时网页)。"""
    s, e = _shift(day, -1), _shift(day, 1)
    if nick and _can_web():
        web = web_between(nick, s, e, cl=cl, stopped=stopped)
        if web is not None:
            return [p for p in web if p["time"][:10] == day], [p for p in web if p["time"][:10] != day], True
    allp = platform_between(cl, s, e, stopped=stopped)
    return [p for p in allp if p["time"][:10] == day], [p for p in allp if p["time"][:10] != day], False


def platform_on(cl, day: str, max_pages: int = 2000) -> list[dict]:
    """企鹅号上这个号这天发的(按发布时间):[{aid, vid, title, flag, deleted, time}]。新的在前,翻到比这天早就停。"""
    return platform_between(cl, day, day, max_pages)


class ListTooLong(RuntimeError):
    """翻到页数上限还没翻到要查的日子以前:列表没读全,不能当成查完了(审查 2026-10-26)。"""


def platform_between(cl, start: str, end: str, max_pages: int = 2000, stopped=None) -> list[dict]:
    """企鹅号上这个号 start~end(含,2026-10-10 ~ 2026-10-25)发的(按发布时间)。一页 10 条,新的在前,
    连着 3 页都比 start 早才停(用户 2026-10-24:列表不一定严格按时间排,一页就停会漏)。
    用户 2026-10-26「批量查询,从 10 号查到 25 号」:一个号只翻一遍,不用一天一天地翻。stopped() 返回 True 就停。
    翻页要好几分钟,中间有新文章进来整张表会往下挪,同一篇会读到两次 → 按文章编号(没有就按视频编号)去重(审查 2026-10-26)。
    翻满 max_pages 还没翻到 start 以前 → 抛 ListTooLong(查不了),不当成读完了。"""
    out, seen = [], set()
    old_pages = 0
    done = False
    for page in range(1, max_pages + 1):
        if stopped and stopped():
            done = True
            break
        d = cl.list_articles(page, 10)
        items = d.get("articles") or []
        if not items:
            done = True
            break
        older = 0
        for a in items:
            t = str(a.get("article_pub_time") or "")
            if start <= t[:10] <= end:
                vi = a.get("article_video_info") or {}
                p = {"aid": _aid_of_item(a), "vid": str(vi.get("vid") or ""), "title": str(a.get("article_title") or ""),
                     "flag": str(a.get("article_pub_flag") or ""), "deleted": str(a.get("article_del_flag") or "") == "已删除",
                     "time": t, "img": str(a.get("article_imgurl") or ""), "url": str(a.get("article_url") or "")}
                key = p["aid"] or (("v:" + p["vid"]) if p["vid"] else "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                out.append(p)
            elif t and t[:10] < start:
                older += 1
        old_pages = old_pages + 1 if older == len(items) else 0
        if old_pages >= 3:
            done = True
            break
        try:
            if page * 10 >= int(d.get("total") or 0):
                done = True
                break
        except (TypeError, ValueError):
            pass
    if not done:
        raise ListTooLong(f"后台列表翻了 {max_pages} 页还没翻到 {start[5:]} 以前,没读全,这个号这次查不了")
    return out


def check_range(cl, rec, nick: str, days: list[str], edu: bool = False, stopped=None) -> dict:
    """一段日子(批量查询):这个号的后台列表只读一遍(多读前后各一天,跨半夜用),再一天一天对。
    返回 {day: check_account / check_edu 的结果}。"""
    s, e = _shift(days[0], -1), _shift(days[-1], 1)
    web = web_between(nick, s, e, cl=cl, stopped=stopped) if (nick and _can_web()) else None
    from_web = web is not None
    plat = web if from_web else platform_between(cl, s, e, stopped=stopped)
    out = {}
    for d in days:
        if stopped and stopped():
            break
        near_days = (_shift(d, -1), _shift(d, 1))
        one = [p for p in plat if p["time"][:10] == d]
        near = [p for p in plat if p["time"][:10] in near_days]
        out[d] = (check_edu(cl, rec, nick, d, plat=one, near=near, from_web=from_web) if edu
                  else check_account(cl, rec, nick, d, plat=one, near=near))
    return out


def check_account(cl, rec, nick: str, day: str, plat: list[dict] | None = None, near: list[dict] | None = None) -> dict:
    """一个号:{nick, ours, live(=ok,严格已发布), ok, review(加工中/审核中), missing:[记录+why], extra:[企鹅号已发布里软件没记的]}。
    plat = 已经读好的这天的后台列表、near = 前后一天的(批量查询用);不给就自己去读。"""
    if plat is None:
        plat, near, _ = _day_and_near(cl, day, nick=nick)
    near = near or []
    ours = ours_on(rec, nick, day)
    pub = [p for p in plat if _published(p)]
    pending_day = [p for p in plat if _wait(p)]
    wait_all = pending_day + [p for p in near if _wait(p)]
    aids = {p["aid"] for p in pub if p["aid"]}
    vids = {p["vid"] for p in pub if p["vid"]}
    near_pub = [p for p in near if _published(p)]
    near_ids = {p["aid"] for p in near_pub if p["aid"]} | {p["vid"] for p in near_pub if p["vid"]}
    missing = []
    found_pub = []                                         # 列表里没读到、单查是这天真正已发布的:算对上(也算进实发)
    found_wait = []                                        # 列表里没读到、单查是这天加工中/审核中的:记入 review 并列入提醒
    for r in ours:
        if (r["aid"] and r["aid"] in aids) or (r["vid"] and r["vid"] in vids):
            continue
        if (r["aid"] and r["aid"] in near_ids) or (r["vid"] and r["vid"] in near_ids):
            continue                                       # 前后一天已发布(跨半夜):发上了
        w0 = next((p for p in wait_all if (r["aid"] and p["aid"] == r["aid"]) or (r["vid"] and p["vid"] == r["vid"])), None)
        if w0 is not None:                                 # 还在加工中 / 审核中:未进已发布,列出来但不默认打勾
            missing.append(dict(
                r, why=_pending_why(w0["flag"]), sure=False, pending=True, flag=w0["flag"],
                remote_aid=str(w0.get("aid") or r.get("aid") or ""), remote_vid=str(w0.get("vid") or r.get("vid") or ""),
                remote_source=int(w0.get("source") or 0), remote_sub_source=int(w0.get("sub_source") or 0),
            ))
            continue
        p0 = next((p for p in plat + near if r["aid"] and p["aid"] == r["aid"]), None)
        if p0 is not None:                                 # 列表里有这篇,但不在线
            kind = _bad_kind(p0)
            if kind == "没发上":
                missing.append(dict(r, why=f"企鹅号上是「{p0['flag']}」—— 没发上", sure=True))
            else:
                missing.append(dict(r, why="", sure=None, bad=kind, flag=p0["flag"]))
            continue
        if r["aid"]:
            try:
                info = (cl.article_info(r["aid"]) or {}).get("article_info") or {}
                flag, dele = str(info.get("article_pub_flag") or ""), str(info.get("article_del_flag") or "") == "已删除"
                t = str(info.get("article_pub_time") or "")
                if flag in PUBLISHED_FLAGS and not dele and t[:10] == day:
                    found_pub.append({"aid": r["aid"], "flag": flag})
                    continue
                if dele:
                    missing.append(dict(r, why="", sure=None, bad="删了", flag=flag))
                elif flag in ("未发布", "发布失败"):
                    missing.append(dict(r, why=f"企鹅号上是「{flag}」—— 没发上", sure=True))
                elif flag in BAD_FLAGS:
                    missing.append(dict(r, why="", sure=None, bad="打回", flag=flag))
                elif flag and t[:10] == day:
                    found_wait.append({"aid": r["aid"], "flag": flag})
                    missing.append(dict(
                        r, why=_pending_why(flag), sure=False, pending=True, flag=flag,
                        remote_aid=str(r.get("aid") or ""), remote_vid=str(r.get("vid") or ""),
                        remote_source=0, remote_sub_source=0,
                    ))
                elif flag:
                    missing.append(dict(r, why=f"单查是「{flag}」,但发布时间是 {t[5:16] or '?'}(不是这天),看一眼再决定", sure=False))
                else:
                    missing.append(dict(r, why="企鹅号这天的「已发布」列表里没有这条,单查也没查出状态,看一眼再决定", sure=False))
            except Exception as e:
                missing.append(dict(r, why=f"企鹅号这天的「已发布」列表里没有这条,单查又没查成({str(e)[:40]}),看一眼再决定", sure=False))
        else:
            missing.append(dict(r, why="软件没记下文章编号,企鹅号这天的「已发布」列表里也没有,看一眼再决定", sure=False))
    our_aids = {r["aid"] for r in ours if r["aid"]}
    our_vids = {r["vid"] for r in ours if r["vid"]}
    extra = [p for p in pub if not ((p["aid"] and p["aid"] in our_aids) or (p["vid"] and p["vid"] in our_vids))]
    # 编号对不上的,按标题再认一遍(只对真正已发布的)
    for m in list(missing):
        k = _tkey(m["title"])
        hit = next((p for p in extra if _tkey(p["title"]) == k), None)
        if hit is not None:
            extra.remove(hit)
            missing.remove(m)
    missing = _settle(rec, nick, missing, pub, near)
    for m in missing:
        if m["sure"] is None:
            m["why"], m["sure"] = "企鹅号这天的「已发布」列表里没有这条,看一眼再决定", False
    every_pub = pub + found_pub
    every_wait = pending_day + found_wait
    return {"nick": nick, "ours": len(ours), "live": len(every_pub), "ok": len(every_pub),
            "review": len(every_wait), "missing": missing, "extra": extra}


# 导出表格的「品类」(照用户企业微信表「企鹅号每日发文情况」那页,2026-10-25 截图)
ACC_CAT = {"PUBG突围君": "PUBG", "和平精英上分君": "和平精英", "CSGO战神君": "CSGO", "DNF连招档案馆": "地下城与勇士",
           "QQ飞车漂移课堂": "QQ飞车", "LOLM峡谷日常": "LOL手游", "LOL玩家聚集地": "LOL端游", "三角洲密探君": "三角洲行动",
           "云顶上分情报局": "云顶之弈", "暗区突围情报局": "暗区突围", "光与夜心动剧场": "光与夜之恋", "电竞情报馆": "亚运会电竞赛事"}
CAT_NAME = {"教育": "小学生家长教育", "动漫": "动漫"}


def table_rows(st, rec, day: str, results: dict) -> list[tuple]:
    """导出用的行:[(品类, 号, 规定, 实发, 是不是小计)]。实发:16 个号用核对出来的(企鹅号上实发),
    没查到的(教育号没取钥匙的)用软件记录。"""
    from . import plan
    sent = rec.sent_on(day)
    out, tq, ta = [], 0, 0
    for g in plan.plan(st):
        cq = ca = 0
        for nick, q in (g.get("accounts") or {}).items():
            q = plan.quota_of(st, nick) if q else 0             # 规定写原本的(补发 / 临时多发加的不算;用户 2026-10-26「规定的 80」)
            r = results.get(nick) or {}
            a = r.get("ok", r.get("live", 0)) if (("ok" in r or "live" in r) and not r.get("error")) else sent.get(nick, 0)
            cat = ACC_CAT.get(nick) or CAT_NAME.get(g.get("cat"), g.get("cat") or "")
            out.append((cat, nick, q, a, False))
            cq, ca = cq + q, ca + a
        out.append((g.get("label") or f"{g.get('cat')}总发布量", "", cq, ca, True))
        tq, ta = tq + cq, ta + ca
    out.append(("总发布量", "", tq, ta, True))
    return out


def export_xlsx(path: str, st, rec, day: str, results: dict) -> str:
    """导出成企业微信表那个样子:品类 / 账号名称 / 规定视频条数 / 10月25日(实发)。教育、动漫的品类格子合并。返回文件路径。"""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    rows = table_rows(st, rec, day, results)
    y, m, d = (int(x) for x in day.split("-"))
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "企鹅号每日发文情况"
    thin = Side(style="thin", color="D0D4DA")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    mid = Alignment(horizontal="center", vertical="center", wrap_text=True)
    blue = Font(color="1F3A8A", bold=True)
    for c, h in enumerate(["品类", "账号名称", "规定视频条数", f"{m}月{d}日"], 1):
        x = ws.cell(1, c, h)
        x.font, x.alignment, x.border = Font(bold=True), mid, box
    r = 2
    gray = PatternFill("solid", fgColor="E7E6E6")
    unchecked = []
    for cat, nick, q, a, total in rows:
        vals = [cat, nick, q, a]
        for c, val in enumerate(vals, 1):
            x = ws.cell(r, c, val)
            x.alignment, x.border = mid, box
            x.font = Font(bold=True) if total else blue if c <= 2 else Font()
        res = results.get(nick) or {}
        if nick and not ("live" in res and not res.get("error")):   # 这个号没查成 / 没查:用的软件记录,标灰(审查 2026-10-26)
            ws.cell(r, 4).fill = gray
            unchecked.append(nick)
        if cat == "总发布量":
            ws.cell(r, 1).fill = PatternFill("solid", fgColor="8DD8F8")
        r += 1
    # 教育、动漫:同一个品类连着好几行的,品类格子合并
    k = 2
    while k < r:
        j = k
        while j + 1 < r and ws.cell(j + 1, 1).value == ws.cell(k, 1).value and ws.cell(k, 2).value and ws.cell(j + 1, 2).value:
            j += 1
        if j > k:
            ws.merge_cells(start_row=k, start_column=1, end_row=j, end_column=1)
        k = j + 1
    ws.cell(r + 1, 1, "说明:去企鹅号核对出来的指定日期「已发布」实发条数(审核中、加工中、审核不通过、删掉的不算)" +
            (f";标灰的 {len(unchecked)} 个号没查成 / 没查({'、'.join(unchecked[:6])}{'…' if len(unchecked) > 6 else ''}),"
             "用的软件记录,要核实再查一次。" if unchecked else "。")).font = Font(color="6B7280")
    for col, w in (("A", 16), ("B", 18), ("C", 14), ("D", 12)):
        ws.column_dimensions[col].width = w
    wb.save(path)
    return path


def export_range_xlsx(path: str, st, rec, days: list[str], by_day: dict) -> str:
    """批量查询导出(用户 2026-10-26:「从 10 号查到 25 号,然后导出成表格看」)。
    第一页照企业微信那张:品类 / 账号名称 / 规定视频条数 / 每天一列(企鹅号上核实的实发;没查到的号用软件记录,标灰);
    比规定少标红、多标黄,每个品类一行小计,最后总发布量。第二页:这段日子没发上的视频(哪天、哪个号、标题、原因、要不要补)。
    by_day = {号: {day: 结果}}。"""
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from . import plan
    thin = Side(style="thin", color="D0D4DA")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    mid = Alignment(horizontal="center", vertical="center", wrap_text=True)
    red, yel = PatternFill("solid", fgColor="FFC7CE"), PatternFill("solid", fgColor="FFEB9C")
    gray = PatternFill("solid", fgColor="E7E6E6")
    sent = {d: rec.sent_on(d) for d in days}
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "企鹅号每日发文情况"
    head = ["品类", "账号名称", "规定视频条数"] + [f"{int(d[5:7])}月{int(d[8:10])}日" for d in days]
    for c, h in enumerate(head, 1):
        x = ws.cell(1, c, h)
        x.font, x.alignment, x.border = Font(bold=True), mid, box
    r = 2
    grand = [0] * len(days)
    gq = 0
    for g in plan.plan(st):
        tot = [0] * len(days)
        cq = 0
        first = r
        for nick, q in (g.get("accounts") or {}).items():
            cat = ACC_CAT.get(nick) or CAT_NAME.get(g.get("cat"), g.get("cat") or "")
            vals = [cat, nick, q]
            for c, v in enumerate(vals, 1):
                x = ws.cell(r, c, v)
                x.alignment, x.border = mid, box
                x.font = Font(color="1F3A8A", bold=True) if c <= 2 else Font()
            for k, d in enumerate(days):
                res = (by_day.get(nick) or {}).get(d) or {}
                ok = ("ok" in res or "live" in res) and not res.get("error")
                a = res.get("ok", res.get("live", 0)) if ok else sent[d].get(nick, 0)
                x = ws.cell(r, 4 + k, a)
                x.alignment, x.border = mid, box
                qd = plan.quota_on(st, nick, d) if q and not plan.is_free(st, nick) else 0   # 有多少发多少的不标颜色
                if not ok:
                    x.fill = gray
                elif qd and a < qd:
                    x.fill = red
                elif qd and a > qd:
                    x.fill = yel
                tot[k] += a
            cq += q or 0
            r += 1
        k = first                                          # 只合并相邻、品类一样的(审查:游戏 12 个号的品类各不相同)
        while k < r:
            j = k
            while j + 1 < r and ws.cell(j + 1, 1).value == ws.cell(k, 1).value:
                j += 1
            if j > k:
                ws.merge_cells(start_row=k, start_column=1, end_row=j, end_column=1)
            k = j + 1
        for c, v in enumerate([g.get("label") or f"{g.get('cat')}总发布量", "", cq] + tot, 1):
            x = ws.cell(r, c, v)
            x.font, x.alignment, x.border = Font(bold=True), mid, box
        grand = [a + b for a, b in zip(grand, tot)]
        gq += cq
        r += 1
    for c, v in enumerate(["总发布量", "", gq] + grand, 1):
        x = ws.cell(r, c, v)
        x.font, x.alignment, x.border = Font(bold=True), mid, box
    ws.cell(r, 1).fill = PatternFill("solid", fgColor="8DD8F8")
    ws.cell(r + 2, 1, "说明:企鹅号上核实的指定日期「已发布」实发条数(审核中、加工中、审核不通过、删掉的不算);红 = 比规定少,黄 = 比规定多,"
                      "灰 = 这个号没查(没钥匙 / 查不了),用的软件记录。规定条数按现在设置里的算。").font = Font(color="6B7280")
    for col, w in (("A", 16), ("B", 18), ("C", 14)):
        ws.column_dimensions[col].width = w
    # 第二页:没发上的
    w2 = wb.create_sheet("没发上的视频")
    for c, h in enumerate(["日期", "账号", "标题", "原因", "要不要补"], 1):
        x = w2.cell(1, c, h)
        x.font, x.alignment, x.border = Font(bold=True), mid, box
    k = 2
    for d in days:
        for nick, per in by_day.items():
            for m in (per.get(d) or {}).get("missing") or []:
                need = "已经补发过了" if m.get("redone") else ("要补" if m.get("sure", True) else "看一眼再决定")
                for c, v in enumerate([f"{int(d[5:7])}.{int(d[8:10])}", nick, m.get("title") or "", m.get("why") or "", need], 1):
                    x = w2.cell(k, c, v)
                    x.border = box
                if need == "要补":
                    w2.cell(k, 5).fill = red
                k += 1
    if k == 2:
        w2.cell(2, 1, "这段日子软件记的已发,企鹅号上都有 ✓")
    for col, w in (("A", 8), ("B", 16), ("C", 46), ("D", 46), ("E", 14)):
        w2.column_dimensions[col].width = w
    wb.save(path)
    return path


def _same_title(keys: list[str], t: str) -> bool:
    """一样(去掉空格标点),或者一个是另一个的开头(至少 8 个字;企鹅号可能把长标题截短)。"""
    pk = _tkey(t)
    return any(k and (pk == k or (min(len(k), len(pk)) >= 8 and (k.startswith(pk) or pk.startswith(k)))) for k in keys)


def check_videos(cl, items: list[dict], today: str, stopped=None, nick: str = "",
                 open_if_needed: bool = False) -> list[dict]:
    """查选中的视频有没有上传到创作罐头 / 企鹅号后台（不管已发布、加工中、审核中、定时发布、草稿、还是正摆在发布页没点发布）。
    一个号调一次；cl 可以为 None（只要创作罐头开着就能直接实时查，不强求只查钥匙）。
    items:[{title, alts:[摆的时候改成的标题…], sent_day:"2026-11-09"(软件记的发布日子)或 ""(软件记没发), staged:bool}]。
    已发的读发布那天和前后一天,没发的读最近 3 天(定时发到以后的也算);这些日子的后台列表只翻一遍,按标题对。
    每条返回 dict(item, kind=on / wait / creating / bad / none / err, text=大白话, found=企鹅号上那篇, fix=unsend / mark / unstage / "", at=企鹅号上的发布时间)。
    fix 只是「能改」:不自动改,窗口里人自己勾。"""
    wins = []
    for it in items:
        d = it.get("sent_day") or ""
        wins.append((_shift(d, -1), _shift(d, 1)) if d else (_shift(today, -2), _shift(today, 7)))
    s = min(w[0] for w in wins) if items else today
    e = max(w[1] for w in wins) if items else today
    web = (web_between(nick, s, e, cl=cl, stopped=stopped, open_if_needed=open_if_needed, include_extra=True)
           if (items and nick and _can_web()) else None)
    if web is None and cl is None and items:
        return [dict(it, found=None, kind="err", fix="", at="",
                     text="没连上创作罐头，且这个号还没取钥匙（请先打开创作罐头并登录这个号，或去设置取只查钥匙）") for it in items]
    plat = web if web is not None else (platform_between(cl, s, e, stopped=stopped) if items else [])
    out = []
    for it, (a, b) in zip(items, wins):
        keys = [_tkey(t) for t in [it.get("title")] + list(it.get("alts") or []) if t]
        cands = [p for p in plat if _same_title(keys, p["title"])]
        inwin = [p for p in cands if not p.get("time") or (a <= p["time"][:10] <= b)]
        on = [p for p in inwin if _on(p)]
        # 优先认「已发布 / 审核中 / 加工中 / 定时发布」，其次再看「草稿 / 发布页待发布 / 未通过」
        pick = (on or inwin or [None])[0]
        sent = bool(it.get("sent_day"))
        r = dict(it, found=pick, fix="", at="")
        if pick is None:
            r["kind"] = "none"
            scope = "已发布/审核中/加工中/定时/草稿/发布页均未找到" if web is not None else "接口列表没查到(打开创作罐头可查审核中/加工中)"
            r["text"] = f"企鹅号上 {a[5:]}~{min(b, today)[5:]} 没找到这个标题（{scope}）"
            if cands:
                r["text"] += f";别的日子有 {len(cands)} 条同标题的({cands[0]['time'][5:16]})"
        elif _on(pick):
            when = pick["time"][5:16]
            if _wait(pick):
                r["kind"] = "wait"
                r["text"] = f"企鹅号上有：{_wait_label(pick['flag'])}（{when}，还没进入「已发布」）"
            else:
                r["kind"] = "on"
                r["text"] = f"企鹅号上有：{pick['flag']}（{when}）"
            if len(on) > 1:
                r["text"] += f"；同标题的有 {len(on)} 条(发重了?)"
            r["at"] = pick["time"]
        elif pick.get("flag") == "发布页待发布":
            r["kind"] = "creating"
            r["text"] = "正在创作罐头「发布页」摆着（还没点发布）"
        elif pick.get("flag") == "草稿":
            r["kind"] = "bad"
            when = (pick.get("time") or "")[5:16]
            r["text"] = f"在企鹅号「草稿箱」里（还没发布{('，' + when) if when else ''}）"
        else:
            r["kind"] = "bad"
            kind = _bad_kind(pick)
            r["text"] = {"删了": "在企鹅号上被删了", "没发上": f"企鹅号上是「{pick['flag']}」—— 没发上",
                         "打回": f"被审核打回了(企鹅号上是「{pick['flag']}」)"}.get(kind, "企鹅号上这条的状态认不出,看一眼")
        if sent and r["kind"] in ("bad", "none", "creating"):
            r["fix"] = "unsend"
        elif not sent and r["kind"] in ("on", "wait"):
            r["fix"] = "mark"
        elif it.get("staged") and r["kind"] in ("bad", "none"):
            r["fix"] = "unstage"
        out.append(r)
    return out


def _real_path(p: str) -> str:
    """记录里挪走后的位置是小写的(pkey);找回文件夹里真的那个文件名(原来那次大小写不对,G镇→g镇)。"""
    d = os.path.dirname(p)
    try:
        for n in os.listdir(d):
            if os.path.normcase(n) == os.path.normcase(os.path.basename(p)):
                return os.path.join(d, n)
    except OSError:
        pass
    return ""


def unsend(rec, row: dict, why: str = "人手动改回没发") -> str:
    """人手动把一条「已发」改回没发(用户 2026-10-24:「已发的视频不能手动改回来,应该加个按钮」):
    能找到视频就挪回原来的文件夹(和拎回来重发一样);找不到视频也把记录改成没发成(要重发得自己把视频放回去)。
    返回 ""(好了)或者一句提醒。"""
    msg = pull_back(rec, dict(row, why=why))
    if msg and msg.startswith("发布归档里找不到"):
        rec.mark_unsent(row["id"], f"({why};视频没找到,要重发得自己放回原来的文件夹)")
        return "记录改成没发了,但视频没找到(要重发得自己把视频放回原来的文件夹)"
    return msg


def pull_back(rec, row: dict) -> str:
    """拎回来重发:视频(和同名封面)从发布归档挪回原来的文件夹(原名;文件夹没了就建),记录改成「没发成」。
    返回 ""(好了)或者为什么不行。"""
    from .apicover import find
    from .plan import move_noclobber
    src = _real_path(row.get("moved_pkey") or "") if row.get("moved_pkey") else ""
    if not src and os.path.isfile(row.get("path") or ""):
        src = row["path"]                                  # 没挪走(还在原处)
    if not src:
        return "发布归档里找不到这个视频了(被挪走 / 删了?)"
    dst_dir = os.path.dirname(row["path"])
    try:
        cover = find(src)
        if os.path.normcase(src) != os.path.normcase(row["path"]):
            os.makedirs(dst_dir, exist_ok=True)
            want = os.path.join(dst_dir, os.path.basename(row["path"]))
            if os.path.exists(want):
                move_noclobber(src, dst_dir)
            else:
                os.replace(src, want)
            if cover:
                cstem, cext = os.path.splitext(os.path.basename(row["path"]))[0], os.path.splitext(cover)[1]
                cwant = os.path.join(dst_dir, cstem + cext)
                if os.path.exists(cwant):
                    move_noclobber(cover, dst_dir)
                else:
                    os.replace(cover, cwant)
            # 2026-12-10:若拎回的是归档「竖屏\」里的转好版，归档上一级对应的横屏原片一并拎回原目录上一级
            from .vertical import VERT_DIR, paired_orig
            if os.path.basename(os.path.dirname(src)) == VERT_DIR and os.path.basename(dst_dir) == VERT_DIR:
                orig_src = paired_orig(src)
                orig_dst_dir = os.path.dirname(dst_dir)
                if orig_src and os.path.isfile(orig_src) and orig_dst_dir:
                    try:
                        os.makedirs(orig_dst_dir, exist_ok=True)
                        ocov = find(orig_src)
                        owant = os.path.join(orig_dst_dir, os.path.basename(orig_src))
                        if os.path.exists(owant):
                            move_noclobber(orig_src, orig_dst_dir)
                        else:
                            os.replace(orig_src, owant)
                        if ocov:
                            move_noclobber(ocov, orig_dst_dir)
                    except OSError:
                        pass
    except OSError as e:
        return f"挪不回去:{e.strerror or e}"
    rec.mark_unsent(row["id"], f"(去企鹅号核对:{row.get('why') or '企鹅号上没有'},拎回来重发)")
    return ""
