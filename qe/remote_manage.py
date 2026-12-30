"""企鹅号后台作品查询与安全删稿（支持 16+ 接口号与教育号）。

设计原则（2026-12-23 与用户对齐）：
1. 全账号覆盖：
   - 16+ 接口号：优先读创作罐头实时网页（若正好开着），否则走官方 OpenAPI `/article/clientlist`
     并补查本地 SQLite 该时间段已发但列表还没刷出来的记录（`/article/infoclient`），消除 1~2 小时延迟；
     删稿直接走官方 OpenAPI `POST /article/deleteclient`（不开罐头也能删）。
   - 教育号（家长小天地 / 家长研习空间等）：读创作罐头登录态实时网页 `/marticle/article/list`，
     删稿走网页端官方两步协议（若有 vid 先 `/VideoManager/DeleteVideo`，再 `POST /marticlepublish/deleteV2` + `x-csrf-token`）。
2. 安全红线：
   - 只有在企鹅号平台删稿明确返回成功后，才按用户勾选决定是否释放本地已发记录 / 挪回今日文件夹重发；
     平台删稿失败时绝不改动本地记录和归档文件。
   - 每次成功删稿均记入留痕日志（aplog）。
"""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

from . import apiacc, aplog, folders, omapi, redo, verify
from .config import bj_now

DEFAULT_EDU_ACCOUNTS = ("家长小天地", "家长研习空间")

STATUS_GROUPS = (
    ("all", "全部"),
    ("processing", "加工中"),
    ("auditing", "审核中"),
    ("schedule", "定时发布"),
    ("published", "已发布"),
    ("other", "草稿与未通过"),
)


def _aid_of(note: str) -> str:
    m = re.search(r"article_id=(\w+)", note or "")
    return m.group(1) if m else ""


def _tkey(title: str) -> str:
    return folders.norm_name(title or "")


def normalize_status(flag: str) -> tuple[str, str]:
    """把平台状态文案归类为 (status_group, 中文胶囊标签)。"""
    s = str(flag or "").strip()
    if s in ("发布成功", "已发布"):
        return "published", "已发布"
    if s in ("加工中", "处理中", "转码中", "10") or "加工" in s or "转码" in s:
        return "processing", "加工中"
    if s in ("定时发布", "定时", "4") or "定时" in s:
        return "schedule", "定时发布"
    if any(k in s for k in ("不通过", "未通过", "打回", "失败", "下线", "草稿", "待发布", "未发布", "已删除")):
        if "不通过" in s or "未通过" in s:
            return "other", "审核未通过"
        return "other", s
    if s in ("审核中", "2", "7") or "审核" in s:
        return "auditing", "审核中"
    return "other", (s or "其他")


def all_accounts(st=None, rec=None) -> list[dict]:
    """列出全部可管理账号：[{nick, kind: 'api'|'edu'|'film', has_api: bool, acc: dict|None}]。"""
    out: list[dict] = []
    seen: set[str] = set()

    # 1) 16+ 接口号
    for a in apiacc.load() or []:
        nick = str(a.get("nick") or "").strip()
        if not nick or nick in seen:
            continue
        seen.add(nick)
        out.append({"nick": nick, "kind": "api", "has_api": True, "acc": a})

    # 2) 教育号（默认两个 + 设置/记录里出现过的非接口号）
    edu_cands: list[str] = list(DEFAULT_EDU_ACCOUNTS)
    if st is not None:
        for k in ("edu_accounts", "accounts"):
            vals = st.get(k)
            if isinstance(vals, (list, tuple)):
                for v in vals:
                    s = str(v or "").strip()
                    if s and s not in edu_cands:
                        edu_cands.append(s)
    film_map = folders.film_accounts(st) if st is not None else {}
    for nick in edu_cands:
        if nick in seen or nick in film_map:
            continue
        seen.add(nick)
        out.append({"nick": nick, "kind": "edu", "has_api": False, "acc": None})

    # 3) 影视号（如有）
    for nick in film_map:
        nick = str(nick or "").strip()
        if not nick or nick in seen:
            continue
        seen.add(nick)
        out.append({"nick": nick, "kind": "film", "has_api": False, "acc": None})

    return out


def account_info(nick: str, st=None) -> dict:
    """按昵称查账号元信息；没在列表里时按非接口号处理。"""
    for a in all_accounts(st):
        if a["nick"] == nick:
            return a
    return {"nick": nick, "kind": "edu", "has_api": False, "acc": None}


def _make_api_client(acc: dict, deps: dict | None = None):
    if deps and "api_client" in deps:
        return deps["api_client"](acc)
    return omapi.Client(acc["client_id"], apiacc.unseal(acc["secret"]))


def _index_local_rows(rec, nick: str) -> dict:
    """把某个号在本地 SQLite 的记录建一次内存索引，避免 N 次查库。"""
    by_aid: dict[str, list[dict]] = {}
    by_title: dict[str, list[dict]] = {}
    all_rows: list[dict] = []
    if rec is None:
        return {"by_aid": by_aid, "by_title": by_title, "rows": all_rows}
    try:
        rows = rec.rows(account=nick) or []
    except Exception:
        rows = []
    for r in rows:
        if r.get("status") == "作废":
            continue
        all_rows.append(r)
        aid = _aid_of(r.get("note") or "")
        if aid:
            by_aid.setdefault(aid, []).append(r)
        tk = _tkey(r.get("title") or "")
        if tk:
            by_title.setdefault(tk, []).append(r)
    return {"by_aid": by_aid, "by_title": by_title, "rows": all_rows}


def _pick_best_local(cands: list[dict], day_hint: str) -> dict | None:
    if not cands:
        return None

    def _score(r: dict):
        st = r.get("status") or ""
        is_sent = 1 if st == "已发" else 0
        same_day = 1 if (day_hint and str(r.get("published_at") or "").startswith(day_hint[:10])) else 0
        return (is_sent, same_day, str(r.get("published_at") or ""), int(r.get("id") or 0))

    return max(cands, key=_score)


def match_local_row(idx: dict, aid: str, title: str, time_str: str = "") -> dict | None:
    day_hint = (time_str or "")[:10]
    if aid and aid in idx["by_aid"]:
        return _pick_best_local(idx["by_aid"][aid], day_hint)
    tk = _tkey(title)
    if tk and tk in idx["by_title"]:
        return _pick_best_local(idx["by_title"][tk], day_hint)
    return None


def _enrich_item(st, acc_meta: dict, raw: dict, idx: dict, fetch_via: str) -> dict:
    nick = acc_meta["nick"]
    kind = acc_meta["kind"]
    aid = str(raw.get("aid") or "").strip()
    vid = str(raw.get("vid") or "").strip()
    title = str(raw.get("title") or "").strip()
    flag = str(raw.get("flag") or "").strip()
    tstr = str(raw.get("time") or "").strip()
    group, label = normalize_status(flag)

    local_row = match_local_row(idx, aid, title, tstr)
    local_id = int(local_row.get("id") or 0) if local_row else 0
    local_status = str(local_row.get("status") or "") if local_row else ""
    local_path = ""
    can_pull = False
    if local_row is not None:
        try:
            local_path = redo.locate(st, local_row) if st is not None else (local_row.get("path") or "")
        except Exception:
            local_path = local_row.get("path") or ""
        if not local_path:
            local_path = local_row.get("path") or ""
        can_pull = bool(local_path and os.path.isfile(local_path) and not redo.why_not_movable(local_row))

    if flag == "发布页待发布":
        deletable, delete_via = False, ""
    elif acc_meta["has_api"] and aid:
        deletable, delete_via = True, "api"
    elif aid:
        deletable, delete_via = True, "web"
    else:
        deletable, delete_via = False, ""

    return {
        "nick": nick,
        "account_kind": kind,
        "aid": aid,
        "vid": vid,
        "title": title,
        "flag": flag,
        "status_group": group,
        "status_label": label,
        "time": tstr,
        "img": str(raw.get("img") or "").strip(),
        "url": str(raw.get("url") or "").strip(),
        "source": int(raw.get("source") or 0),
        "sub_source": int(raw.get("sub_source") or 0),
        "fetch_via": fetch_via,
        "deletable": deletable,
        "delete_via": delete_via,
        "local_row": local_row,
        "local_row_id": local_id,
        "local_status": local_status,
        "local_path": local_path,
        "can_pull_back": can_pull,
    }


def fetch_account_items(
    st,
    rec,
    nick: str,
    start_day: str,
    end_day: str,
    *,
    pending_only: bool = False,
    open_web: bool = False,
    stopped=None,
    deps: dict | None = None,
) -> dict:
    """拉取单个账号在 [start_day, end_day] 内的企鹅号后台作品列表（只读）。"""
    meta = account_info(nick, st)
    acc = meta.get("acc")
    idx = _index_local_rows(rec, nick)
    cl = None
    if acc is not None:
        try:
            cl = _make_api_client(acc, deps)
        except Exception as e:
            return {"nick": nick, "kind": meta["kind"], "items": [], "source": "none",
                    "error": f"接口凭证初始化失败：{e}", "note": ""}

    raw_items: list[dict] | None = None
    fetch_via = "none"
    note = ""

    # 1) 优先尝试创作罐头实时网页（0 延迟，且能拿到加工中 / 审核中 / 定时 / 草稿）
    web_fn = (deps or {}).get("web_between") or (verify.web_between if verify._can_web() else None)
    if web_fn is not None and not (stopped and stopped()):
        try:
            # 接口号平时不用为了查列表主动弹罐头页签；教育号且 open_web=True 时可自动打开
            want_open = bool(open_web and not meta["has_api"])
            web_res = web_fn(
                nick,
                start_day,
                end_day,
                cl=cl,
                stopped=stopped,
                max_pages=60,
                include_pending=True,
                open_if_needed=want_open,
                include_extra=True,
            )
            if web_res is not None:
                raw_items = web_res
                fetch_via = "web"
        except Exception:
            raw_items = None

    # 2) 罐头没开这个号时，接口号走 OpenAPI + 本地最近记录单篇补查（解决 1~2 小时列表延迟）
    if raw_items is None and cl is not None and not (stopped and stopped()):
        plat_fn = (deps or {}).get("platform_between") or verify.platform_between
        try:
            raw_items = list(plat_fn(cl, start_day, end_day, max_pages=120, stopped=stopped) or [])
            fetch_via = "api"
        except Exception as e:
            return {"nick": nick, "kind": meta["kind"], "items": [], "source": "none",
                    "error": f"读取企鹅号列表失败：{e}", "note": ""}

        seen_aids = {str(x.get("aid") or "") for x in raw_items if x.get("aid")}
        # 补查该时间段内本地已发但 OpenAPI 列表尚未刷出来的记录（最多补查最新 40 条）
        recent_missing = [
            r for r in idx["rows"]
            if r.get("status") == "已发"
            and start_day <= str(r.get("published_at") or "")[:10] <= end_day
            and _aid_of(r.get("note") or "")
            and _aid_of(r.get("note") or "") not in seen_aids
        ]
        recent_missing.sort(key=lambda r: str(r.get("published_at") or ""), reverse=True)
        supplemented = 0
        for r in recent_missing[:40]:
            if stopped and stopped():
                break
            aid = _aid_of(r.get("note") or "")
            try:
                info = (cl.article_info(aid) or {}).get("article_info") or {}
            except Exception:
                continue
            if not info:
                continue
            deleted = str(info.get("article_del_flag") or "") == "已删除"
            if deleted:
                continue
            vi = info.get("article_video_info") or {}
            tstr = str(info.get("article_pub_time") or r.get("published_at") or "")
            raw_items.append({
                "aid": aid,
                "vid": str(vi.get("vid") or ""),
                "title": str(info.get("article_title") or r.get("title") or ""),
                "flag": str(info.get("article_pub_flag") or "审核中"),
                "deleted": False,
                "time": tstr,
                "img": str(info.get("article_imgurl") or ""),
                "url": str(info.get("article_url") or ""),
            })
            seen_aids.add(aid)
            supplemented += 1
        if supplemented:
            fetch_via = "api+local"

    if raw_items is None:
        note = (f"创作罐头里没打开「{nick}」的企鹅号页面，暂时读不到实时列表"
                "（打开创作罐头点开这个号，或勾选「未开时自动在罐头打开教育号」再查）")
        return {"nick": nick, "kind": meta["kind"], "items": [], "source": "none", "error": "", "note": note}

    items: list[dict] = []
    seen_keys: set[str] = set()
    for raw in raw_items:
        if raw.get("deleted"):
            continue
        tstr = str(raw.get("time") or "")
        # 网页 list 有时返回跨日或空时间；空时间保留（如草稿/刚提交加工中），有日期则严格按范围筛
        if len(tstr) >= 10 and not (start_day <= tstr[:10] <= end_day):
            continue
        item = _enrich_item(st, meta, raw, idx, fetch_via)
        if pending_only and item["status_group"] not in ("processing", "auditing"):
            continue
        k = item["aid"] or (f"v:{item['vid']}" if item["vid"] else f"t:{item['title']}:{item['time']}")
        if k in seen_keys:
            continue
        seen_keys.add(k)
        items.append(item)

    items.sort(key=lambda x: (x.get("time") or "", x.get("aid") or ""), reverse=True)
    return {"nick": nick, "kind": meta["kind"], "items": items, "source": fetch_via, "error": "", "note": note}


def fetch_batch(
    st,
    rec,
    nicks: list[str],
    start_day: str,
    end_day: str,
    *,
    pending_only: bool = False,
    open_web: bool = False,
    stopped=None,
    on_progress=None,
    deps: dict | None = None,
) -> dict:
    """批量拉取多个账号的作品列表：接口号并发加速，教育/网页号串行防抢罐头页签。"""
    total = len(nicks)
    items: list[dict] = []
    errors: list[str] = []
    notes: list[str] = []
    done = 0

    api_nicks = []
    web_nicks = []
    for n in nicks:
        if account_info(n, st)["has_api"]:
            api_nicks.append(n)
        else:
            web_nicks.append(n)

    def _consume(res: dict):
        nonlocal done
        done += 1
        items.extend(res.get("items") or [])
        if res.get("error"):
            errors.append(f"{res['nick']}：{res['error']}")
        if res.get("note"):
            notes.append(res["note"])
        if on_progress:
            on_progress(done, total, res["nick"], len(res.get("items") or []))

    # 1) 教育号/网页号串行查（涉及 CDP 页签切换）
    for n in web_nicks:
        if stopped and stopped():
            break
        res = fetch_account_items(
            st, rec, n, start_day, end_day,
            pending_only=pending_only, open_web=open_web, stopped=stopped, deps=deps,
        )
        _consume(res)

    # 2) 16+ 接口号并发查（最多 4 并发，避免触发 Qiehao QPS 限制）
    if api_nicks and not (stopped and stopped()):
        workers = min(4, len(api_nicks))
        if workers <= 1 or deps is not None:
            for n in api_nicks:
                if stopped and stopped():
                    break
                res = fetch_account_items(
                    st, rec, n, start_day, end_day,
                    pending_only=pending_only, open_web=False, stopped=stopped, deps=deps,
                )
                _consume(res)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {
                    ex.submit(
                        fetch_account_items, st, rec, n, start_day, end_day,
                        pending_only=pending_only, open_web=False, stopped=stopped, deps=deps,
                    ): n
                    for n in api_nicks
                }
                for fut in as_completed(futs):
                    try:
                        _consume(fut.result())
                    except Exception as e:
                        done += 1
                        errors.append(f"{futs[fut]}：{e}")

    items.sort(key=lambda x: (x.get("time") or "", x.get("nick") or ""), reverse=True)
    counts = {k: 0 for k, _ in STATUS_GROUPS}
    counts["all"] = len(items)
    for it in items:
        g = it.get("status_group") or "other"
        counts[g] = counts.get(g, 0) + 1
    return {"items": items, "errors": errors, "notes": notes, "counts": counts}


def _build_web_delete_js(aid: str, vid: str, source: int, sub_source: int) -> str:
    """生成在企鹅号网页登录态下执行的官方两步删稿脚本（与 om.qq.com 前端 9470.om_mixin_main 完全一致）。"""
    payload = json.dumps({
        "articleId": aid,
        "operation": "user_self_deleted",
        "reason": "全平台分发文章删除",
        "source": int(source or 0),
        "subSource": int(sub_source or 0),
        "relogin": 1,
    }, ensure_ascii=False)
    vid_js = json.dumps(vid or "")
    src_js = int(source or 0)
    return f"""(async () => {{
  const getCsrf = () => {{
    const m = document.cookie.match(/(?:^|;\\s*)csrfToken=([^;]+)/);
    if (m) return decodeURIComponent(m[1]);
    const t = 'csrf-' + Date.now();
    document.cookie = 'csrfToken=' + t + '; path=/; domain=.om.qq.com';
    return t;
  }};
  const csrf = getCsrf();
  const vid = {vid_js};
  let videoRes = null;
  if (vid && {src_js} !== 20) {{
    try {{
      const r0 = await fetch('/VideoManager/DeleteVideo', {{
        method: 'POST',
        credentials: 'include',
        headers: {{
          'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
          'x-csrf-token': csrf,
        }},
        body: 'vid=' + encodeURIComponent(vid),
      }});
      videoRes = await r0.json();
    }} catch (e) {{
      videoRes = {{ error: String(e) }};
    }}
  }}
  const r1 = await fetch('/marticlepublish/deleteV2', {{
    method: 'POST',
    credentials: 'include',
    headers: {{
      'Content-Type': 'application/json',
      'x-csrf-token': csrf,
    }},
    body: {json.dumps(payload)},
  }});
  const delRes = await r1.json();
  return {{ videoRes, delRes }};
}})()"""


def delete_via_web(nick: str, item: dict, *, open_web: bool = True, deps: dict | None = None) -> tuple[bool, str]:
    """通过创作罐头登录态网页删稿（教育号主力路径）。返回 (成功与否, 中文说明)。"""
    aid = str(item.get("aid") or "").strip()
    vid = str(item.get("vid") or "").strip()
    source = int(item.get("source") or 0)
    sub_source = int(item.get("sub_source") or 0)
    if not aid:
        return False, "缺少文章编号（article_id），无法在网页端删除"

    js = _build_web_delete_js(aid, vid, source, sub_source)

    if deps and "web_eval" in deps:
        try:
            res = deps["web_eval"](nick, js, item)
        except Exception as e:
            return False, f"网页端删稿异常：{e}"
    else:
        if not verify._can_web():
            return False, "当前环境禁止连接创作罐头网页"
        tab = verify._open_web_tab(nick) if open_web else verify._find_web_tab(nick)
        if tab is None:
            return False, f"没找到「{nick}」已登录的企鹅号网页（请先点「登录教育网页…」或打开创作罐头 1.8.5 再删）"
        from . import cdp
        pg = cdp.Page(tab, timeout=25)
        try:
            res = pg.ev(js, timeout=25)
        except Exception as e:
            return False, f"网页端删稿请求失败：{e}"
        finally:
            pg.close()

    if not isinstance(res, dict):
        return False, f"企鹅号返回格式异常：{res}"
    del_res = res.get("delRes") if isinstance(res.get("delRes"), dict) else res
    resp = del_res.get("response") if isinstance(del_res.get("response"), dict) else del_res
    code = resp.get("code")
    msg = str(resp.get("msg") or del_res.get("msg") or "").strip()
    if str(code) == "0":
        return True, "已在企鹅号删除"
    if str(code) == "-501236":
        return True, "已提交删除（该作品已大量推荐，企鹅号将在 24 小时后自动删除）"
    if str(code) == "-10403":
        return False, f"「{nick}」在创作罐头里的登录已过期，请重新登录后再删"
    return False, f"企鹅号删稿失败（code={code}）：{msg or '未知原因'}"


def delete_pending_row(st, row: dict, *, deps: dict | None = None) -> tuple[bool, str]:
    """核对窗口拎回「加工中 / 审核中」条目时，先自动删除企鹅号后台对应那条，防止重发后平台出现重复视频。
    - 16+ 接口号：走官方 OpenAPI delete_article（无需开浏览器）；
    - 教育号：走独立 Edge 网页（或创作罐头 1.8.5）delete_via_web。
    返回 (成功与否, 中文说明)。"""
    nick = str(row.get("account") or row.get("nick") or "").strip()
    title = str(row.get("title") or "").strip()
    aid = str(row.get("remote_aid") or row.get("aid") or _aid_of(row.get("note") or "")).strip()
    vid = str(row.get("remote_vid") or row.get("vid") or "").strip()
    source = int(row.get("remote_source") or row.get("source") or 0)
    sub_source = int(row.get("remote_sub_source") or row.get("sub_source") or 0)
    flag = str(row.get("flag") or "审核/加工中").strip()

    if not nick:
        return False, "缺少账号名，无法定位后台作品"
    if not aid:
        return False, "没拿到后台文章编号（article_id），无法自动删除（请点「查」用实时网页再核对一次，或去「后台管理」手动删）"

    meta = account_info(nick, st)
    if meta.get("has_api") and meta.get("acc"):
        try:
            cl = _make_api_client(meta["acc"], deps)
            cl.delete_article(aid)
            ok, msg = True, "已在企鹅号删除（接口）"
        except Exception as e:
            ok, msg = False, f"企鹅号接口删稿失败：{str(e)[:80]}"
    else:
        item = {"nick": nick, "aid": aid, "vid": vid, "source": source, "sub_source": sub_source, "title": title}
        ok, msg = delete_via_web(nick, item, open_web=True, deps=deps)

    if ok:
        try:
            aplog.write("后台删稿", f"[{nick}] 拎回重发前自动删除后台《{title[:40]}》({flag}, aid={aid}) -> {msg}")
        except Exception:
            pass
    if not ok:
        return False, msg
    try:
        from . import leader_board
        leader_board.clear_deleted_anomaly(
            str(row.get("published_at") or "")[:10],
            aid=aid,
            nick=nick,
            title=title,
        )
    except Exception:
        pass
    return True, msg


def delete_row_for_redo(st, row: dict, *, deps: dict | None = None) -> tuple[bool, str]:
    """「找视频重发」一键删后台并挪回重发时调用：
    - 16+ 接口号（带 article_id）：直接走 OpenAPI delete_article；
    - 教育号（已登独立网页 / 罐头）：若记录里带 article_id 直接删；没记 article_id 则按发布日期去网页精准按标题查到 aid 再删。
    找不到唯一匹配绝不乱删，返回 (成功与否, 中文说明)。"""
    nick = str(row.get("account") or row.get("nick") or "").strip()
    title = str(row.get("title") or "").strip()
    aid = str(row.get("remote_aid") or row.get("aid") or _aid_of(row.get("note") or "")).strip()
    if aid:
        return delete_pending_row(st, dict(row, flag="找视频重发"), deps=deps)

    meta = account_info(nick, st)
    if meta.get("has_api"):
        return False, "软件没记下这条的文章编号（article_id），无法自动删后台，请先去企鹅号后台手动删，再点「仅挪回本地」"

    # 教育号：没记下 article_id 时，按发布日期通过独立网页 / 罐头按标题精确匹配一次
    pub_day = str(row.get("published_at") or row.get("prepared_at") or "")[:10]
    if not pub_day or len(pub_day) != 10:
        pub_day = bj_now().strftime("%Y-%m-%d")
    web_fn = (deps or {}).get("web_between") or (verify.web_between if verify._can_web() else None)
    if web_fn is None:
        return False, "请先登录教育号独立网页（或打开创作罐头 1.8.5）后再删后台，或手动删完点「仅挪回本地」"
    try:
        items = web_fn(
            nick, pub_day, pub_day,
            max_pages=20, include_pending=True, open_if_needed=True, include_extra=True,
        ) or []
    except Exception as e:
        return False, f"查询企鹅号后台失败：{str(e)[:80]}"
    tk = _tkey(title)
    hits = [it for it in items if _tkey(str(it.get("title") or "")) == tk and str(it.get("aid") or "").strip()]
    if not hits:
        return False, f"在企鹅号后台（{pub_day}）没找到《{title[:24]}》（可能已经删掉了；如确认已删可点「仅挪回本地」）"
    if len(hits) > 1:
        return False, f"后台同天查到 {len(hits)} 条同名作品《{title[:20]}》，为防删错请去「后台管理」手动勾选删除"
    h0 = hits[0]
    enriched = dict(
        row,
        remote_aid=str(h0.get("aid") or ""),
        remote_vid=str(h0.get("vid") or ""),
        remote_source=int(h0.get("source") or 0),
        remote_sub_source=int(h0.get("sub_source") or 0),
        flag=str(h0.get("flag") or "找视频重发"),
    )
    return delete_pending_row(st, enriched, deps=deps)


def delete_remote_items(
    st,
    rec,
    items: list[dict],
    *,
    void_local: bool = True,
    pull_back: bool = False,
    md: str = "",
    stopped=None,
    on_progress=None,
    deps: dict | None = None,
) -> dict:
    """批量安全删稿（逐条执行，平台删成功后才按勾选同步本地记录/归档文件）。"""
    if not md:
        now = bj_now()
        md = f"{now.month}.{now.day}"

    acc_map = {a["nick"]: a for a in all_accounts(st)}
    clients: dict[str, object] = {}
    results: list[dict] = []
    ok_n = 0
    fail_n = 0
    total = len(items)

    for idx_i, item in enumerate(items, 1):
        if stopped and stopped():
            break
        nick = str(item.get("nick") or "")
        aid = str(item.get("aid") or "").strip()
        title = str(item.get("title") or "")
        meta = acc_map.get(nick) or account_info(nick, st)

        if not item.get("deletable", True):
            ok, msg = False, "这条在发布页待发布（尚未生成文章），请去创作罐头发布页清空"
        elif (item.get("delete_via") == "api" or (meta["has_api"] and item.get("delete_via") != "web")) and aid:
            try:
                if nick not in clients:
                    clients[nick] = _make_api_client(meta["acc"], deps)
                clients[nick].delete_article(aid)
                ok, msg = True, "已在企鹅号删除（接口）"
            except Exception as e:
                ok, msg = False, f"企鹅号接口删稿失败：{str(e)[:80]}"
        else:
            ok, msg = delete_via_web(nick, item, open_web=True, deps=deps)

        local_action = ""
        local_warn = ""
        if ok:
            ok_n += 1
            lrow = item.get("local_row")
            if lrow is None and rec is not None:
                lidx = _index_local_rows(rec, nick)
                lrow = match_local_row(lidx, aid, title, str(item.get("time") or ""))
            if lrow is not None and rec is not None:
                if pull_back:
                    p_out: dict = {}
                    new_p, why = redo.pull_back(st, rec, lrow, md, out=p_out)
                    if new_p:
                        local_action = f"已挪回 {md} 文件夹重发"
                        if p_out.get("warn"):
                            local_warn = "；".join(p_out["warn"][:2])
                    else:
                        local_warn = f"未能挪回原片（{why}）"
                        if void_local:
                            n_void = rec.void_sent_by_id(lrow["id"], "(后台管理:已在企鹅号删除并释放额度)")
                            local_action = "已释放本地记录与今日额度" if n_void else "本地记录已非已发状态"
                elif void_local:
                    n_void = rec.void_sent_by_id(lrow["id"], "(后台管理:已在企鹅号删除并释放额度)")
                    local_action = "已释放本地记录与今日额度" if n_void else "本地记录已非已发状态"
                else:
                    local_action = "未动本地记录"
            else:
                local_action = "本地无关联记录"

            try:
                from . import leader_board
                leader_board.clear_deleted_anomaly(
                    str(item.get("time") or "")[:10],
                    aid=aid,
                    nick=nick,
                    title=title,
                )
            except Exception:
                pass
            try:
                aplog.write(
                    "后台删稿",
                    f"[{nick}] 《{title[:40]}》({item.get('status_label') or item.get('flag') or ''}) -> {msg}；{local_action}",
                )
            except Exception:
                pass
        else:
            fail_n += 1

        row_res = {
            "nick": nick,
            "aid": aid,
            "title": title,
            "ok": ok,
            "msg": msg,
            "local_action": local_action,
            "local_warn": local_warn,
        }
        results.append(row_res)
        if on_progress:
            on_progress(idx_i, total, row_res)
        if deps is None and idx_i < total and not (stopped and stopped()):
            time.sleep(0.35)

    return {"ok": ok_n, "fail": fail_n, "results": results}


def item_from_local_row(st, rec, row: dict, *, nick_fallback: str = "") -> dict:
    """把本地 SQLite 行或留痕账本条目转成可用于右键直接删稿的 item 对象。"""
    nick = str(row.get("account") or nick_fallback or "").strip()
    meta = account_info(nick, st)
    aid = str(row.get("aid") or _aid_of(row.get("note") or "")).strip()
    vid = str(row.get("vid") or "").strip()
    title = str(row.get("title") or "").strip()
    tstr = str(row.get("published_at") or row.get("time") or "").strip()

    local_row = row if row.get("id") else None
    if local_row is None and rec is not None and nick:
        idx = _index_local_rows(rec, nick)
        local_row = match_local_row(idx, aid, title, tstr)
        if local_row is not None and not aid:
            aid = _aid_of(local_row.get("note") or "")
        if local_row is not None and not tstr:
            tstr = str(local_row.get("published_at") or "")

    raw = {
        "aid": aid,
        "vid": vid,
        "title": title,
        "flag": str(row.get("flag") or "已发布"),
        "time": tstr,
        "img": str(row.get("img") or ""),
        "url": str(row.get("url") or ""),
        "source": int(row.get("source") or 0),
        "sub_source": int(row.get("sub_source") or 0),
    }
    idx = {"by_aid": {aid: [local_row]} if (aid and local_row) else {},
           "by_title": {_tkey(title): [local_row]} if local_row else {},
           "rows": [local_row] if local_row else []}
    return _enrich_item(st, meta, raw, idx, "local")


def date_preset_range(preset: str) -> tuple[str, str]:
    """常用时间预设 -> (start_day, end_day) YYYY-MM-DD。"""
    today = bj_now().date()
    if preset == "today":
        s = today.isoformat()
        return s, s
    if preset == "3d":
        return (today - timedelta(days=2)).isoformat(), today.isoformat()
    if preset == "7d":
        return (today - timedelta(days=6)).isoformat(), today.isoformat()
    if preset == "14d":
        return (today - timedelta(days=13)).isoformat(), today.isoformat()
    return today.isoformat(), today.isoformat()
