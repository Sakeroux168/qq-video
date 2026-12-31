"""核查结果不明的视频。自动复查只认精确编号，查询不全或同名冲突时继续等待。"""
import re
from datetime import datetime, timedelta

WAIT_MIN = 15                                    # 发出去过了这么久后台还没有 → 多半没发上
SYNC_PROOF_MIN = 5                               # 后台已同步出更新的文章时，满 5 分钟查无此条即可确认没发上
WEB_CONFIRM_MIN = 3                              # 实时网页（创作罐头）无延迟，满 3 分钟查无此条即可确认没发上
MISSING_NOTE = "(软件去企鹅号查过:后台一直没有这条,多半没发上)"
AUTO_RETRY_TAG = "(AI助手查后台无此条，自动重发)"
_FAIL_FLAGS = ("未发布", "发布失败", "草稿")
_REJECT_FLAGS = ("审核不通过", "审核未通过", "未通过", "已下线", "已删除")


def _vid(note: str) -> str:
    m = re.search(r"vid=([\w-]+)", note or "")
    return m.group(1) if m else ""


def _key(t: str) -> str:
    from .folders import norm_name
    return norm_name(t)


def _t(s: str) -> datetime | None:
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def elapsed_min(row: dict, now: datetime) -> float:
    """这条开始发到现在几分钟了(北京时间,不带时区的比)。"""
    t0 = _t(row.get("prepared_at") or row.get("published_at") or "")
    return (now - t0).total_seconds() / 60 if t0 else 0.0


def _flag_label(flag: str) -> str:
    s = str(flag or "").strip()
    if s in ("发布成功", "已发布"):
        return "已发布"
    if s in ("10", "处理中", "加工中"):
        return "加工中"
    if s in ("4", "定时发布", "定时"):
        return "定时发布"
    if "审核" in s and "不通过" not in s and "未通过" not in s:
        return "审核中"
    return s or "已发布"


def _classify_match(aid: str, vid: str, pub_time: str, flag: str, deleted: bool, article: dict) -> dict:
    if deleted or flag in _REJECT_FLAGS:
        why = "已删除" if deleted else flag
        return {
            "outcome": "found_rejected",
            "article": article,
            "flag": why,
            "flag_label": why,
            "aid": aid,
            "vid": vid,
            "pub_time": pub_time,
            "reason": f"后台显示「{why}」，不自动重发",
        }
    if flag in _FAIL_FLAGS:
        return {
            "outcome": "confirmed_missing",
            "article": article,
            "flag": flag,
            "flag_label": flag,
            "aid": aid,
            "vid": vid,
            "pub_time": pub_time,
            "reason": f"后台显示「{flag}」，确认未发成功",
        }
    lbl = _flag_label(flag)
    return {
        "outcome": "found_on",
        "article": article,
        "flag": flag,
        "flag_label": lbl,
        "aid": aid,
        "vid": vid,
        "pub_time": pub_time,
        "reason": f"后台已找到（状态：{lbl}）",
    }


def probe_status(
    cl,
    row: dict,
    *,
    nick: str = "",
    now: datetime | None = None,
    use_web: bool = True,
    max_pages: int = 20,
    web_fn=None,
) -> dict:
    """去企鹅号后台核查一条「结果不明 / 发布中」视频的真实状态（含 加工中/审核中/已发布/发布失败/查无此条）：
    返回 {'outcome': 'found_on'|'confirmed_missing'|'found_rejected'|'wait'|'error', ...}。
    绝不盲目重发：只有「实时网页满 3 分钟无此条」或「接口列表已同步出更新文章且满 5 分钟无此条」或「满 15 分钟无此条」才返回 confirmed_missing。"""
    from .config import bj_now
    now_dt = now or bj_now().replace(tzinfo=None)
    age_m = elapsed_min(row, now_dt)
    if age_m < 2.0:
        return {
            "outcome": "wait", "article": None, "flag": "", "flag_label": "",
            "aid": "", "vid": "", "pub_time": "",
            "reason": f"刚发起不到 2 分钟（{age_m:.1f}m），先等平台同步",
        }

    vid, k = _vid(row.get("note")), _key(row.get("title") or "")
    t0 = _t(row.get("prepared_at") or row.get("published_at") or "")
    lo = (t0 - timedelta(minutes=10)) if t0 else None
    stop = (t0 - timedelta(days=1)) if t0 else None

    def pending(reason):
        return {"outcome": "wait", "vid": vid, "aid": "", "pub_time": "", "article": None,
                "flag": "", "flag_label": "", "reason": reason}

    incomplete = False
    ambiguous = False
    # 1) 若创作罐头打开了该号网页，优先走实时网页（0 延迟，能立刻看到 加工中 / 审核中 / 已发布）
    if use_web and nick:
        try:
            from . import verify
            w_fn = web_fn or (verify.web_between if verify._can_web() else None)
            if w_fn is not None and t0 is not None:
                s_day = (t0 - timedelta(days=1)).strftime("%Y-%m-%d")
                e_day = (now_dt + timedelta(days=1)).strftime("%Y-%m-%d")
                web_items = w_fn(nick, s_day, e_day, cl=cl, **({"strict": True} if w_fn is verify.web_between else {}))
                if web_items is not None:
                    if not isinstance(web_items, list):
                        raise ValueError("网页列表无效")
                    for p in web_items:
                        pv = str(p.get("vid") or "")
                        pt = _t(p.get("time") or "")
                        if k and _key(p.get("title") or "") == k and (lo is None or pt is None or pt >= lo):
                            ambiguous = True
                        if vid and pv == vid:
                            return _classify_match(
                                str(p.get("aid") or ""), pv or vid, str(p.get("time") or ""),
                                str(p.get("flag") or ""), bool(p.get("deleted")), p,
                            )
                    if ambiguous or not vid:
                        return pending("缺少匹配的视频编号，请人工确认")
                    if age_m >= WEB_CONFIRM_MIN:
                        return {
                            "outcome": "confirmed_missing", "article": None, "flag": "", "flag_label": "",
                            "aid": "", "vid": vid, "pub_time": "",
                            "reason": f"实时后台查无此条（已过 {int(age_m)} 分钟，既不在加工/审核也未发布）",
                        }
                    return {
                        "outcome": "wait", "article": None, "flag": "", "flag_label": "",
                        "aid": "", "vid": vid, "pub_time": "",
                        "reason": f"实时后台暂未见，满 {WEB_CONFIRM_MIN} 分钟再确认",
                    }
        except Exception:
            incomplete = True

    # 2) OpenAPI /article/clientlist（实测包含 加工中=10、审核中、发布成功）
    newest_pt: datetime | None = None
    try:
        seen = total = 0
        for page in range(1, max_pages + 1):
            data = cl.list_articles(page, 10)
            arts = data.get("articles")
            if not isinstance(arts, list):
                raise ValueError("后台未返回文章列表")
            total = max(total, int(data.get("total") or 0))
            seen += len(arts)
            if not arts:
                incomplete |= seen < total
                break
            older = 0
            for a in arts:
                v = str((a.get("article_video_info") or {}).get("vid") or "")
                pt = _t(a.get("article_pub_time") or "")
                if pt is not None and (newest_pt is None or pt > newest_pt):
                    newest_pt = pt
                if not (a.get("article_id") or v or a.get("article_title")):
                    incomplete = True
                if k and _key(a.get("article_title") or "") == k and (lo is None or pt is None or pt >= lo):
                    ambiguous = True
                if vid and v == vid:
                    aid = str(a.get("article_id") or "")
                    flag = str(a.get("article_pub_flag") or "")
                    deleted = str(a.get("article_del_flag") or "") == "已删除"
                    return _classify_match(aid, v or vid, str(a.get("article_pub_time") or ""), flag, deleted, a)
                if stop and pt and pt < stop:
                    older += 1
            if older == len(arts) or (total and seen >= total):
                break
        else:
            incomplete = True
        if incomplete or ambiguous or not vid:
            return pending("列表不完整或编号未核实，等待复查")
    except Exception as e:
        return {
            "outcome": "error", "article": None, "flag": "", "flag_label": "",
            "aid": "", "vid": vid, "pub_time": "",
            "reason": f"查企鹅号后台出错：{str(e)[:60]}",
        }

    # 后台没找到：判断是否有足够把握确认真没发上去
    has_newer_sync = (t0 is not None and newest_pt is not None and newest_pt >= t0 + timedelta(minutes=1))
    if age_m >= WAIT_MIN:
        return {
            "outcome": "confirmed_missing", "article": None, "flag": "", "flag_label": "",
            "aid": "", "vid": vid, "pub_time": "",
            "reason": f"已过 {int(age_m)} 分钟，企鹅号后台仍查无此条（既不在加工/审核也未发布）",
        }
    if age_m >= SYNC_PROOF_MIN and has_newer_sync:
        return {
            "outcome": "confirmed_missing", "article": None, "flag": "", "flag_label": "",
            "aid": "", "vid": vid, "pub_time": "",
            "reason": f"已过 {int(age_m)} 分钟且后台已同步出更新的视频，仍查无此条（确认未发上）",
        }
    return {
        "outcome": "wait", "article": None, "flag": "", "flag_label": "",
        "aid": "", "vid": vid, "pub_time": "",
        "reason": f"发出去才 {int(age_m)} 分钟，后台暂未见，下轮巡检再复查",
    }


def find(cl, row: dict, max_pages: int = 30) -> dict | None:
    """企鹅号上找这条:视频编号一样的,或者标题一样、发布时间不早于开始发前 10 分钟的。新的在前,翻到比这条早一天的就停。"""
    vid, k = _vid(row.get("note")), _key(row.get("title") or "")
    t0 = _t(row.get("prepared_at") or "")
    lo = (t0 - timedelta(minutes=10)) if t0 else None
    stop = (t0 - timedelta(days=1)) if t0 else None
    for page in range(1, max_pages + 1):
        arts = cl.list_articles(page, 10).get("articles") or []
        if not arts:
            return None
        older = 0
        for a in arts:
            v = str((a.get("article_video_info") or {}).get("vid") or "")
            pt = _t(a.get("article_pub_time") or "")
            if vid and v == vid:
                return a
            if not vid and k and _key(a.get("article_title") or "") == k and (lo is None or pt is None or pt >= lo):
                return a
            if stop and pt and pt < stop:
                older += 1
        if older == len(arts):
            return None
    return None
