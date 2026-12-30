"""标题清理(用户 2026-10-18 / 2026-11-17):
1. 「@某某 / @某平台」那段删掉再发(不是不发);
2. 莫名其妙的一长串乱码(数字、英文、符号混在一起,比如「今天三角洲打大坝#443241gfsdfq123@!#!%$#fa」)、
   转义残片(u003eu003c / u003c / u200b / &nbsp;)、换行丢失留下的孤立 n 删掉;
3. 括号 / 结尾里的联系人、残留署名标签((yc老师：) / (yc老师 ) / (wx:xxx) / (文案来源：) / yc： / 原创：)删掉;
4. 标题里有广告词 → 视频里八成也有广告,要人工剪:标出来不让发,人剪好了右键「剪好了」才能发(记在 标题广告处理过.json)。
正常的话题(#英雄联盟、#LOL、#S14)、正常的英文数字(iPhone16、AK-12)、「第n次」「n卡」「（陆沉免答）」「【沧元图逐帧解析：】」不动。
"""
import json
import os
import re
import threading

from .config import data_dir

# 一段连着的英文 / 数字 / 符号(可以带开头的 #),没有中文
_RUN = re.compile(r"[#＃]?[\x21-\x7e]{6,}")
_SYM = re.compile(r"[^A-Za-z0-9\-_.#]")
# @ 后面要真有字;@ 前面紧挨着英文数字的(邮箱 a@b.com)不算
_AT = re.compile(r"(?<![A-Za-z0-9])[@＠]\s*[^\s@＠#＃，,。！!？?、；;：:）)】」]+")
# 网页 / JSON 转义丢了反斜杠的残片(u003eu003c / u003c / u200b / &nbsp;)
_UESC = re.compile(r"(?<![A-Za-z0-9])(?:\\?u[0-9a-fA-F]{4})+(?![A-Za-z0-9])")
_HENT = re.compile(r"&(?:nbsp|amp|lt|gt|quot|apos|#\d{1,5}|#x[0-9a-fA-F]{1,5});", re.I)

# 联系人 / 残留署名标签
_CONTACT_KW = (r"(?:联系(?:方式|人|我|我们)?|咨询|客服|商务(?:合作)?|加微|加[vV]|\+[vV]|"
               r"微信(?:号)?|[vV]信|威信|[vwVW][xX]|QQ|qq|Q群|qq群|企鹅号?|扣扣|粉丝群|交流群|社群|公众号|邮箱|电话|手机)")
_CONTACT_COLON_KW = r"(?:合作|投稿|约稿)"
_ATTR_KW = r"(?:(?:文案|思路|图|视频|素材)?来源|出处|灵感|原创(?:借鉴)?|作者|授权|搬运|剪辑|摄影|后期|配音|cr|CR)"
_BRACKET = re.compile(r"([（(\[【])([^（）()\[\]【】]{1,45})([）)\]】])")
_UNCLOSED_CONTACT = re.compile(
    rf"[（(\[][^）)\]】#＃]{{0,30}}(?:老师|(?:文案|思路|图|视频|素材)?来源|出处|灵感|原创|作者|{_CONTACT_KW}|[A-Za-z]{{1,6}})"
    r"\s*[:：][^）)\]】#＃]*?(?=[#＃]|$)"
)
_BARE_CONTACT = re.compile(
    r"(?<![A-Za-z0-9\u4e00-\u9fff])(?:"
    r"(?:联系方式|联系人|联系我|客服|微信号?|威信|[vV]信|[vV][xX]|[wW][xX]|QQ|qq|Q群|qq群|企鹅号?|扣扣|[+＋][vV])\s*[:：]\s*[A-Za-z0-9_\-.@+]*|"
    r"(?:联系|合作|咨询|商务|投稿|约稿)\s*[:：]\s*(?:[A-Za-z0-9_\-.@+]+|(?=[#＃\s]|$)))"
)
_BARE_ATTR_EMPTY = re.compile(
    rf"(?:(?<![A-Za-z0-9\u4e00-\u9fff])|(?<=[\u4e00-\u9fff]n))"
    rf"(?:n+(?={_ATTR_KW}|[A-Za-z0-9_.\-]{{1,8}}老师))?(?:{_ATTR_KW}|[A-Za-z0-9_.\-]{{1,8}}老师|[A-Za-z]{{1,5}})\s*[:：]"
    r"(?=\s+(?:[^0-9]|$)|[#＃]|$)"
)

# 换行 \n 丢了反斜杠留下的孤立 n(避开「第n次 / 第n个 / n卡 / n个 / 英文单词」)
_ZH_Q = r"次个遍章回节季期天日周月年时分秒刻倍种样类多"
_ZH_Q_MID = _ZH_Q + r"小款项条根张片块把支辆架台部篇首句段行字号名位员家户套份场局盘战杀排连线星级阶步点选合卡版代式型重维向站几"
_N_TRAIL = re.compile(r"(?<=[\u4e00-\u9fff\"”’'。！？，、；：~～…）】」』》!?.\-])(?<!第)(?:\s*n+)+(?=\s*(?:$|[#＃]))")
_N_AFTER_PUNCT = re.compile(rf"(?<=[\"”’。！？，、；：~～…）】」』》!?])(?:\s*n+)+(?![A-Za-z0-9{_ZH_Q}])")
_N_SPACED = re.compile(rf"(?<=[\u4e00-\u9fff\"”’。！？，、；：~～…）】」』》!?])(?<!第)(?:\s+n+)+(?=\s+[^\sA-Za-z0-9{_ZH_Q}])")
_N_BEFORE_PUNCT = re.compile(r"(?<=[\u4e00-\u9fff\"”’。！？~～…）】」』》])(?<!第)n+(?=[，。！？、；：~～…）】」』》])")
_N_BETWEEN_ZH = re.compile(rf"(?<=[\u4e00-\u9fff])(?<![第这那每好])n+(?=[\u4e00-\u9fff\"“‘（(【「])(?![{_ZH_Q_MID}])")

# 标题里出现就当视频里有广告(比口播判断严:标题里「评论区」「关注我」很常见,不算)
from .ads import STRONG as _STRONG               # noqa: E402
TITLE_AD_WORDS = sorted(_STRONG | {"淘宝", "拼多多", "京东", "优惠", "折扣", "私信领", "领取"}, key=len, reverse=True)


def _is_junk(s: str) -> bool:
    body = s.lstrip("#＃")
    if len(body) < 6:
        return False
    d = sum(c.isdigit() for c in body)
    a = sum(c.isalpha() for c in body)
    sym = len(_SYM.findall(body))
    return sym >= 3 or (d >= 4 and a >= 4 and len(body) >= 10)


def _is_contact_bracket(open_b: str, inner: str) -> bool:
    s = inner.strip()
    if not s:
        return True
    if re.search(rf"{_CONTACT_KW}\s*(?:[:：]|$|[A-Za-z0-9_@+])", s):
        return True
    if re.search(rf"{_CONTACT_COLON_KW}\s*[:：]", s):
        return True
    if re.search(r"老师\s*[:：]", s) or re.search(r"(?:联系|找|咨询|加|私信).*?老师", s):
        return True
    if re.match(r"^[A-Za-z0-9_.\-]{1,12}[\u4e00-\u9fff]{0,8}老师$", s):
        return True
    if re.search(r"[:：]\s*$", s):
        if re.search(rf"(?:老师|{_ATTR_KW}|{_CONTACT_KW}|{_CONTACT_COLON_KW})\s*[:：]\s*$", s):
            return True
        if open_b != "【" and re.match(r"^[A-Za-z0-9_.\-]{1,10}\s*[:：]\s*$", s):
            return True
    return False


def junk_runs(title: str) -> list[str]:
    return [m.group(0) for m in _RUN.finditer(str(title or "")) if _is_junk(m.group(0))]


def esc_runs(title: str) -> list[str]:
    """u003eu003c / u003c / &nbsp; 这类转义残片。"""
    s = str(title or "")
    out = [m.group(0) for m in _UESC.finditer(s) if any(c.isdigit() for c in m.group(0))]
    out += [m.group(0) for m in _HENT.finditer(s)]
    return out


# 剪辑师写在标题里的备注(用户 2026-11-21:「(1分44s；2分14)【三角洲行动】…」「(广告)10人口混战…」「(1min06s处脏话)贪吃的老叔子…」)。
# 只认两种,别的圆括号(「（暴力出弯）保姆级教学」「（3分钟学会）」「（22660分）」)是正常标题,不动:
#   ① 括号里只有时间点(1分44s；2分14 / 1:06 / 30秒),任何位置;
#   ② 标题开头的括号,里面有「广告 / 脏话 …」,而且(有时间点 或 去掉这个词只剩 ≤3 个字:「(广告)」「(有广告)」「(1min06s处脏话)」)
_PAREN = re.compile(r"([（(])([^（）()]{1,40})([）)])")
_REMARK_KW = ("广告", "脏话", "粗口", "敏感", "违规", "违禁")
_REMARK_TIME = re.compile(r"\d+\s*分\s*\d|\d+\s*(?:秒|min|MIN|Min|[sS](?![A-Za-z]))|\d+[:：]\d")
_REMARK_TIME_ONLY = re.compile(r"(?:\d+\s*(?:分|秒|min|MIN|Min|[smSM:：'′])?\s*[;；,，、/\-~～到至和与及]*\s*)+")


def _is_remark(lead: bool, inner: str) -> bool:
    s = inner.strip()
    if not s:
        return False
    if _REMARK_TIME.search(s) and _REMARK_TIME_ONLY.fullmatch(s):
        return True
    if lead:
        hit = next((k for k in _REMARK_KW if k in s), "")
        if hit:
            rest = re.sub(r"[\s,，;；、:：]", "", s.replace(hit, ""))
            return bool(_REMARK_TIME.search(s)) or len(rest) <= 3
    return False


def remark_runs(title: str) -> list[str]:
    """标题里剪辑师写的备注括号(时间点 / 开头的「广告」「脏话」)。"""
    t = str(title or "")
    lead_at = len(t) - len(t.lstrip())
    return [m.group(0) for m in _PAREN.finditer(t) if _is_remark(m.start() == lead_at, m.group(2))]


def contact_runs(title: str) -> list[str]:
    """括号或结尾里的联系人、老师署名残片、空署名冒号、剪辑备注。"""
    t = str(title or "")
    out = [m.group(0) for m in _BRACKET.finditer(t) if _is_contact_bracket(m.group(1), m.group(2))]
    out += [x for x in remark_runs(t) if x not in out]
    left = t
    for x in out:
        left = left.replace(x, " ")
    for pat in (_UNCLOSED_CONTACT, _BARE_CONTACT, _BARE_ATTR_EMPTY):
        for m in pat.finditer(left):
            s = m.group(0).strip()
            if s:
                out.append(s)
    return out


def n_runs(title: str) -> list[str]:
    """换行 \\n 丢了反斜杠留下的孤立 n。"""
    t = str(title or "")
    out = []
    for pat in (_N_TRAIL, _N_SPACED, _N_AFTER_PUNCT, _N_BEFORE_PUNCT, _N_BETWEEN_ZH):
        for m in pat.finditer(t):
            s = m.group(0).strip() or "n"
            if s not in out:
                out.append(s)
    return out


def at_runs(title: str) -> list[str]:
    return [m.group(0).strip() for m in _AT.finditer(str(title or ""))]


# 标题引流尾巴(用户 2026-12-16:「当面退弹这一块. 需要代剪的老板看主页」等引流分句直接整句删掉再发):
# 1) Layer 1 强特征组合规则(0ms, 4.5万历史标题实测 0 误杀): 命中独立分句直接切掉,保留正文与 #话题;
# 2) Layer 2 AI 兜底: 仅对清完后仍含疑似引流触发词的极少数标题(约 0.03%)问一次文本 AI,结果持久化缓存到 标题引流判断.json。
_PROMO_CLAUSE_RE = re.compile(
    r"(?:"
    r"(?:看|进|点|戳|去|在|移步|点击|关注)(?:我|我们|的|一下)?主页|"
    r"主页(?:有|见|领|自取|群|粉丝群|交流群|链接|联系|看|可|置顶|找)|"
    r"(?:接|需要|承接|找我)(?:代剪|代打|代练|剪辑|配音|后期)|"
    r"(?:接广|接商务|商务合作|合作私信|私信合作|投稿联系|私信我|私信给我|私聊我|滴滴我|可私|找我买|找我领|找我拿|私我领|私我拿)|"
    r"(?:要图|要资料|要视频|要资源|要源码|要素材|领资料|领图|自取|改枪码|无水印).{0,8}(?:进群|加群|粉丝群|交流群|Q群|qq群|企鹅群|私信|私聊|私我|主页)|"
    r"(?:进群|加群|粉丝群|交流群|Q群|qq群|企鹅群)\s*[:：]?\s*\d{6,}|"
    r"(?:进群|加群|主页群|粉丝群|交流群)自取|"
    r"(?:看|在|去|见|戳)(?:简介|置顶评论|橱窗)|"
    r"(?:某音|某红书|小绿书|小红书|抖音号?|快手号?|微信号?|公众号)\s*(?:搜|同款|同名|找|加|[:：])"
    r")",
    re.I,
)
# 分句切分：标点/空白，或紧跟在书名号/方括号结束符(》】」』)后面的新分句（如「《沙二单人…》更多道具技巧在主页wo~」）
_PROMO_SEP_RE = re.compile(r"([。！？!?;；\n\r]+|(?:\s*[，,]\s*)|(?:\s+)|(?<=[》】」』])(?=[^\s，,。！？!?;；#＃]))")

# Layer 2 疑似引流触发词（避开「直接单」「快手早餐」等常见误伤）
_PROMO_SUSPECT_RE = re.compile(
    r"(?:"
    r"主页|私信|私聊|私我|滴滴我|来找我|找我(?:买|领|拿|剪|打|聊|约)|"
    r"(?<!直)接单|代剪|接广|商务合作|自取|"
    r"进群|加群|交流群|Q群|qq群|企鹅群|裙号|"
    r"加微|加[vV](?![pP])|\+[vV](?![pP])|[vwVW][xX]\s*[:：]|微信号|"
    r"某音|某红书|小绿书|橱窗|看简介|置顶评论|"
    r"免费领|领资料|拿资源|领同款"
    r")",
    re.I,
)


def promo_runs(title: str) -> list[str]:
    """标题里命中强引流规则的分句列表（保留 #话题，不切正常正文）。"""
    t = str(title or "")
    parts = _PROMO_SEP_RE.split(t)
    out: list[str] = []
    i = 0
    while i < len(parts):
        seg = parts[i]
        m_tag = re.search(r"([#＃].*)$", seg)
        body_seg = seg[:m_tag.start()] if m_tag else seg
        if body_seg and _PROMO_CLAUSE_RE.search(body_seg):
            s = body_seg.strip()
            if s and s not in out:
                out.append(s)
        i += 2
    return out


def _strip_promo(t: str) -> tuple[str, list[str]]:
    """把命中的引流分句整句去掉，保留正文和 #话题，返回 (新串, 删掉的分句列表)。"""
    parts = _PROMO_SEP_RE.split(t)
    removed: list[str] = []
    kept: list[str] = []
    i = 0
    while i < len(parts):
        seg = parts[i]
        sep = parts[i + 1] if i + 1 < len(parts) else ""
        m_tag = re.search(r"([#＃].*)$", seg)
        body_seg = seg[:m_tag.start()] if m_tag else seg
        tag_seg = m_tag.group(1) if m_tag else ""
        if body_seg and _PROMO_CLAUSE_RE.search(body_seg):
            removed.append(body_seg.strip())
            if tag_seg:
                kept.append(" " + tag_seg)
                if sep:
                    kept.append(sep)
        else:
            kept.append(seg)
            if sep:
                kept.append(sep)
        i += 2
    if not removed:
        return t, []
    return "".join(kept), removed


def is_promo_suspect(title: str) -> bool:
    """经过 Layer 1 清理后，标题里是否还带着疑似引流词（仅约 0.03% 标题会触发 AI 兜底）。"""
    t = str(title or "")
    # 去掉 #话题 再看正文
    body = re.sub(r"[#＃][^\s#＃]+", " ", t)
    return bool(_PROMO_SUSPECT_RE.search(body))


def ad_words(title: str) -> list[str]:
    t, out = str(title or ""), []
    for w in TITLE_AD_WORDS:
        if w in t and not any(w in x for x in out):
            out.append(w)
    return out


def _strip_n(t: str) -> tuple[str, list[str]]:
    """去掉标题里孤立的换行残片 n,返回 (改后的, 删掉的片段)。"""
    removed = []
    for _ in range(3):
        t0 = t
        for pat, rep in ((_N_TRAIL, ""), (_N_SPACED, " "),
                         (_N_AFTER_PUNCT, lambda m: " " if m.group(0)[0].isspace() else ""),
                         (_N_BEFORE_PUNCT, ""), (_N_BETWEEN_ZH, "")):
            for m in pat.finditer(t):
                removed.append(m.group(0).strip() or "n")
            t = pat.sub(rep, t)
        if t == t0:
            break
    return t, removed


def clean(title: str) -> str | None:
    """删掉乱码尾巴 / @ / 转义残片 / 联系人署名 / 引流分句 / 孤立 n;没东西可删或删掉部分含硬广告词 → None。"""
    t = str(title or "")
    removed = []
    promo_removed = []
    t, p_rem = _strip_promo(t)
    promo_removed.extend(p_rem)
    for fn in (contact_runs, at_runs, esc_runs, junk_runs):
        hits = fn(t)
        for r in hits:
            if r in t:
                t = t.replace(r, " ")
                removed.append(r)
    t, ns = _strip_n(t)
    removed += ns
    # _strip_n 清掉前面贴着的 n 之后再扫一遍裸联系人/空署名
    for pat in (_BARE_CONTACT, _BARE_ATTR_EMPTY):
        for m in list(pat.finditer(t)):
            r = m.group(0)
            t = t.replace(r, " ", 1)
            removed.append(r.strip())
    t, ns2 = _strip_n(t)
    removed += ns2
    if (not removed and not promo_removed) or any(ad_words(r) for r in removed):
        return None
    t = re.sub(r"[（(\[【]\s*[）)\]】]", " ", t)
    t = re.sub(r"\s{2,}", " ", t)
    # 删掉引流分句后紧贴在 #话题 或句尾的孤立逗号/句点（如「没人喜欢小正太吗， #话题」「当面退弹这一块.」）
    if promo_removed:
        t = re.sub(r"[,，、;；:：]\s*(?=[#＃]|$)", " ", t)
        t = re.sub(r"(?<=[\u4e00-\u9fff])\.(?=\s*(?:[#＃]|$))", "", t)
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"\s+([#＃])", r" \1", t).strip(" -_|·,，")
    t = re.sub(r"[#＃]+\s*$", "", t).strip()
    body_only = re.sub(r"[#＃][^\s#＃]+", "", t)
    min_len = 3 if promo_removed else 2
    if len(re.sub(r"[\s\W_]", "", body_only)) < min_len or t == str(title or "").strip():
        return None
    return t


def dirty(title: str) -> list[str]:
    """标题里要删的(去重按顺序,给界面看)。"""
    t = str(title or "")
    seen, out = set(), []
    for fn in (promo_runs, contact_runs, at_runs, esc_runs, junk_runs, n_runs):
        for x in fn(t):
            k = x.strip()
            if k and k not in seen:
                seen.add(k)
                out.append(k)
    return out


# ---------------- 标题广告词:人剪好了 / 不是广告 ----------------
_LOCK = threading.RLock()


class AdOk:
    """人在列表里点了「剪好了 / 不是广告」的:号 + 标题(去空格标点)。视频剪过文件会变,所以不按文件认。"""

    def __init__(self, path=None):
        self.path = str(path or (data_dir() / "标题广告处理过.json"))
        fn = os.path.basename(self.path)
        self._kind = ("titledate" if "日期" in fn else
                      "longcheck" if "超长" in fn else
                      "titleclean" if "广告" in fn else "")
        self.reload()

    def reload(self):
        with _LOCK:
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.d = json.load(f)
            except (OSError, ValueError):
                self.d = {}

    @staticmethod
    def key(account: str, title: str) -> str:
        from .folders import norm_name
        return f"{account}|{norm_name(title) or title}"

    def ok(self, account: str, title: str) -> bool:
        with _LOCK:
            return bool(self.d.get(self.key(account, title)))

    def set(self, account: str, title: str, on: bool = True):
        from . import lansync
        c = None if (not self._kind or lansync.is_reloading()) else lansync.active_client()
        if c is not None:
            c.store_op(self._kind, "set", account=account, title=title, on=on)
        with _LOCK:
            k = self.key(account, title)
            if on:
                self.d[k] = True
            else:
                self.d.pop(k, None)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            if self._kind and c is None:
                lansync.bump(self._kind)


_STORE = None


def store() -> AdOk:
    global _STORE
    if _STORE is None or _STORE.path != str(data_dir() / "标题广告处理过.json"):
        _STORE = AdOk()
    return _STORE


def ad_problem(account: str, title: str) -> str:
    """标题有广告词、人还没说剪好了 → 一句话;否则 ""。"""
    ws = ad_words(title)
    if not ws or store().ok(account, title):
        return ""
    return f"标题有广告词「{'、'.join(ws[:2])}」:视频里八成也有广告,要人工剪(剪好了右键「剪好了」)"


# ---------------- 同事写在标题括号里的问题备注(绝不能自动删掉就发出去,硬拦下来等人核查/改名) ----------------
# 2026-12-14 事故:(移动水印)我的哥是有搞笑天赋在的哈哈哈#成毅.mp4 混进了「可以发」,以前只认广告/脏话没拦住。
# 43,226 条历史已发标题实测 0 误杀;命中后「整理标题」不会自动删它,必须人看过视频后改掉标题或删掉视频。
_WARN_BRACKET = re.compile(r"([（(\[【])([^（）()\[\]【】]{1,20})([）)\]】])")
_WARN_EXACT = {
    "水印", "移动水印", "有水印", "含水印", "带水印", "去水印", "水印太大",
    "后面有水印", "前面有水印", "左上水印", "右上水印", "左下水印", "右下水印",
    "logo", "台标", "有台标", "综艺logo", "节目logo", "平台logo",
    "重复", "重复视频", "重复片", "已发", "发过",
    "无标题", "没标题", "缺标题", "换标题", "改标题", "标题需要换", "需改标题", "重起标题",
    "视频调性", "视频调性一般", "调性一般", "调性不符", "调性不对", "制作格式", "格式不对", "格式问题",
    "待审", "待审核", "未审", "未审核", "不能发", "不能用", "不可发", "别发", "不发", "禁发", "废片", "弃用", "跳过",
    "模糊", "画质模糊", "画质差", "不清晰", "糊", "太糊",
    "无声", "没声音", "无声音", "静音", "音画不同步", "杂音", "有杂音",
    "黑屏", "花屏", "卡顿", "跳帧", "字幕被裁", "字幕遮挡", "画面裁切",
    "侵权", "限流", "敏感", "违规", "违禁", "搬运",
}
_WARN_SUB = (
    "水印", "台标", "logo", "调性", "待审", "不能发", "不能用", "不可发", "别发",
    "无标题", "没标题", "换标题", "标题需要换", "制作格式", "字幕被裁", "音画不同步",
    "画质模糊", "画质差", "废片",
)
_WARN_OK_WORDS = ("教程", "方法", "技巧", "教学", "神器", "软件", "免费", "一键", "如何", "怎么", "教你")


def warn_remark(title: str) -> str:
    """返回标题里同事标的问题括号备注(如「(移动水印)」「(综艺logo)」「（重复）」),没有返回 ""。"""
    for m in _WARN_BRACKET.finditer(str(title or "")):
        inner = m.group(2).strip()
        if not inner:
            continue
        low = inner.lower()
        if low in _WARN_EXACT:
            return m.group(0)
        if len(inner) <= 10:
            for kw in _WARN_SUB:
                if kw in low and not any(ok in low for ok in _WARN_OK_WORDS):
                    return m.group(0)
    return ""


def warn_remark_problem(title: str) -> str:
    """标题里带着同事标的问题备注(如 (移动水印)) → 硬拦说明;否则 ""。"""
    tag = warn_remark(title)
    if not tag:
        return ""
    return f"标题带问题备注「{tag}」:疑似同事标的问题片,已拦截不发(确认没问题后改掉标题再发)"


# ---------------- Layer 2: 疑似引流擦边标题 AI 兜底(仅约 0.03% 标题触发, 持久化缓存不重复问) ----------------
_PROMO_CACHE_LOCK = threading.RLock()
_PROMO_CACHE: dict[str, dict] | None = None
_PROMO_CACHE_PATH: str = ""


def _load_promo_cache(path: str | None = None) -> tuple[dict[str, dict], str]:
    global _PROMO_CACHE, _PROMO_CACHE_PATH
    p = str(path or (data_dir() / "标题引流判断.json"))
    with _PROMO_CACHE_LOCK:
        if _PROMO_CACHE is not None and _PROMO_CACHE_PATH == p:
            return _PROMO_CACHE, p
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            _PROMO_CACHE = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _PROMO_CACHE = {}
        _PROMO_CACHE_PATH = p
        return _PROMO_CACHE, p


def _save_promo_cache(d: dict[str, dict], path: str) -> None:
    with _PROMO_CACHE_LOCK:
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError:
            pass


def _validate_ai_promo_clean(orig: str, cand: str) -> str | None:
    """严校验 AI 返回的去引流标题：只能删引流段，不能胡编新词、不能丢 #话题、不能删到没字。"""
    orig_s = str(orig or "").strip()
    cand_s = str(cand or "").strip()
    if not cand_s or cand_s == orig_s:
        return None
    # 1) 保留原句所有 #话题（若 AI 漏掉则自动补回）
    orig_tags = re.findall(r"[#＃][^\s#＃]+", orig_s)
    cand_tags_low = {t.lower() for t in re.findall(r"[#＃][^\s#＃]+", cand_s)}
    missing_tags = [t for t in orig_tags if t.lower() not in cand_tags_low]
    if missing_tags:
        cand_s = (cand_s.rstrip() + " " + " ".join(missing_tags)).strip()
    # 2) 清理收尾标点与多余空格
    cand_s = re.sub(r"[,，、;；:：]\s*(?=[#＃]|$)", " ", cand_s)
    cand_s = re.sub(r"(?<=[\u4e00-\u9fff])\.(?=\s*(?:[#＃]|$))", "", cand_s)
    cand_s = re.sub(r"\s{2,}", " ", cand_s)
    cand_s = re.sub(r"\s+([#＃])", r" \1", cand_s).strip(" -_|·,，")
    if not cand_s or cand_s == orig_s or len(cand_s) >= len(orig_s):
        return None
    # 3) 正文至少保留 3 个有效字
    body_only = re.sub(r"[#＃][^\s#＃]+", "", cand_s)
    if len(re.sub(r"[\s\W_]", "", body_only)) < 3:
        return None
    # 4) 反幻觉校验：AI 留下的每段连续汉字(>=2字)都必须在原标题里出现过，绝不允许 AI 改写/编造标题
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", body_only):
        if seg not in orig_s:
            return None
    return cand_s


def ai_clean_promo(
    title: str,
    ai,
    *,
    cache_path: str | None = None,
    post=None,
) -> tuple[str | None, str]:
    """用文本 AI 兜底判断疑似引流标题（仅当 is_promo_suspect(title) 为 True 时才应调用）。
    返回 (清理后的新标题, 删掉的引流内容)；若判定不是引流 / AI 不可用 / 输出不合规，返回 (None, "")。"""
    t = str(title or "").strip()
    if not t or not is_promo_suspect(t):
        return None, ""
    from . import aiconf
    ai_obj = aiconf.as_ai(ai, aiconf.TEXT_MODEL)
    if post is None and not ai_obj.key:
        return None, ""

    cache, cpath = _load_promo_cache(cache_path)
    with _PROMO_CACHE_LOCK:
        hit = cache.get(t)
    if isinstance(hit, dict):
        if hit.get("promo") and hit.get("clean"):
            v = _validate_ai_promo_clean(t, hit["clean"])
            return (v, str(hit.get("removed") or "")) if v else (None, "")
        return None, ""

    prompt = (
        "你是短视频审核助手。请判断下面这条视频标题里，是否夹带了【站外/个人引流或接单广告】（例如让观众看主页、私信/私聊/找我接单代剪代打、进群/粉丝群自取资源、加微/QQ、去其他平台搜等）。\n"
        "注意严格区分：\n"
        "· 真正的引流（has_promo=true）：如「当面退弹这一块 需要代剪的老板看主页」「剪辑小白初创，有素材的朋友可以私信给我练练手」「绝地求生练枪图推荐 地图获取看我主页」「改枪码主页粉丝群！#三角洲行动」。\n"
        "· 正常游戏/动漫/娱乐/生活标题（has_promo=false，绝不能改）：如「萧老板你反思下」「AG老板发声」「小吕布粉丝群立下军令状」「和平精英透烟技巧，误封了别来找我」「别在私信骂我了」「打开设置主页只显示背景」「快手营养早餐」「免费领取活动武器」。\n"
        "要求：\n"
        "1. 只有确实是引流时 has_promo 才为 true；拿不准就填 false。\n"
        "2. 若 has_promo=true，只能把引流的那一小句删掉，保留原汁原味的正文和所有 #话题，绝对不要改写或编造任何新词。\n"
        "3. 只返回一行合法 JSON，不要多余解释：{\"has_promo\": true/false, \"clean_title\": \"清理后标题\", \"removed\": \"删掉的引流段\"}\n\n"
        f"标题：{t}"
    )
    try:
        fn = post or aiconf._post
        raw = str(fn(ai_obj, prompt, 240, 25) or "").strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None, ""
        obj = json.loads(m.group(0))
        if not isinstance(obj, dict):
            return None, ""
    except Exception:
        return None, ""

    has_p = bool(obj.get("has_promo"))
    cand = str(obj.get("clean_title") or "").strip() if has_p else ""
    rem = str(obj.get("removed") or "").strip() if has_p else ""
    valid = _validate_ai_promo_clean(t, cand) if has_p else None

    with _PROMO_CACHE_LOCK:
        cache[t] = {"promo": bool(valid), "clean": valid or "", "removed": rem if valid else ""}
    _save_promo_cache(cache, cpath)
    return (valid, rem) if valid else (None, "")


# ---------------- 含站外平台词清理（2026-12-29）：话题里含平台词直接删话题；正文里含平台词用 AI 照原意改写去掉平台名 ----------------
_PLAT_TAG_RE = re.compile(r"(?:^|\s*)[#＃]+\s*([^\s#＃]+)")
_PLAT_CACHE_LOCK = threading.RLock()
_PLAT_CACHE: dict[str, dict] | None = None
_PLAT_CACHE_PATH: str = ""


def strip_platform_tags(title: str, words=None) -> tuple[str, list[str]]:
    """删掉标题里含站外平台词的 #话题（如 #我在抖音看动漫），保留正文与其它干净话题。
    返回 (清理后的标题, 删掉的话题列表)。"""
    from . import checks
    t = str(title or "")
    if not t:
        return t, []
    removed: list[str] = []

    def _repl(m: re.Match) -> str:
        tag_text = m.group(1)
        if checks.platform_hits(tag_text, words):
            removed.append("#" + tag_text)
            return " "
        return m.group(0)

    out = _PLAT_TAG_RE.sub(_repl, t)
    if not removed:
        return t, []
    out = re.sub(r"\s{2,}", " ", out)
    out = re.sub(r"\s+([#＃])", r" \1", out).strip()
    out = re.sub(r"(?<![A-Za-z0-9+#＃])[#＃]+\s*$", "", out).strip()
    return (out or t), removed


def body_platform_hits(title: str, words=None) -> list[str]:
    """仅检查标题正文（去掉所有 #话题 之后）是否含站外平台词。"""
    from . import checks, topic
    t = str(title or "")
    p = topic.split_topics(t)
    body = re.sub(r"[#＃]+\s*[^\s#＃]+", " ", p["body"])
    return checks.platform_hits(body, words)


def _load_plat_cache(path: str | None = None) -> tuple[dict[str, dict], str]:
    global _PLAT_CACHE, _PLAT_CACHE_PATH
    p = str(path or (data_dir() / "标题去平台改写.json"))
    with _PLAT_CACHE_LOCK:
        if _PLAT_CACHE is not None and _PLAT_CACHE_PATH == p:
            return _PLAT_CACHE, p
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            _PLAT_CACHE = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            _PLAT_CACHE = {}
        _PLAT_CACHE_PATH = p
        return _PLAT_CACHE, p


def _save_plat_cache(d: dict[str, dict], path: str) -> None:
    with _PLAT_CACHE_LOCK:
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except OSError:
            pass


def ai_rewrite_platform_body(
    title: str,
    ai,
    *,
    words=None,
    cache_path: str | None = None,
    post=None,
) -> tuple[str | None, list[str]]:
    """清理标题中的站外平台词：
    1. #话题 里含平台词 → 直接删掉该话题（不用 AI）；
    2. 标题正文里含平台词 → 调文本 AI 照原标题意思改写去掉平台名，保留干净 #话题。
    返回 (清理后的完整标题或 None, 处理掉的平台词/话题列表)。
    """
    from . import aiconf, checks, topic
    orig = str(title or "").strip()
    if not orig:
        return None, []
    t1, rem_tags = strip_platform_tags(orig, words)
    p = topic.split_topics(t1)
    body = p["body"].strip()
    body_hits = checks.platform_hits(body, words)
    if not body_hits:
        return (t1 if t1 != orig else None), rem_tags

    ai_obj = aiconf.as_ai(ai, aiconf.TEXT_MODEL)
    if post is None and not ai_obj.key:
        return None, []

    cache, cpath = _load_plat_cache(cache_path)
    ckey = f"{body}|{'/'.join(sorted(body_hits))}"
    with _PLAT_CACHE_LOCK:
        hit = cache.get(ckey)

    new_body = ""
    if isinstance(hit, dict) and hit.get("clean_body"):
        cand = str(hit.get("clean_body") or "").strip()
        if cand and not checks.platform_hits(cand, words) and len(re.sub(r"[\s\W_]", "", cand)) >= 3:
            new_body = cand

    if not new_body:
        prompt = (
            f"你是短视频标题编辑。下面这条视频标题的正文里带有站外平台名（{'、'.join(body_hits)}），"
            "请照着原标题的意思和语气自然改写，去掉平台名。\n"
            "要求：\n"
            "1. 保留原标题的核心意思、情绪和信息，不要编造原视频没有的内容，也不要生硬挖空留病句。\n"
            "2. 绝对不能再出现任何站外平台名（如 抖音、快手、B站、哔哩哔哩、小红书、西瓜视频、今日头条、头条号、知乎、微博、YouTube、TikTok、dy、ks 等）。\n"
            "3. 长度和原正文相近，不要加 #话题，不要加多余书名号或引号。\n"
            "4. 只返回一行合法 JSON：{\"clean_body\": \"改写后的正文\"}\n\n"
            f"原正文：{body}"
        )
        try:
            fn = post or aiconf._post
            raw = str(fn(ai_obj, prompt, 200, 25) or "").strip()
            m = re.search(r"\{.*\}", raw, re.S)
            if not m:
                return None, []
            obj = json.loads(m.group(0))
            cand = str((obj or {}).get("clean_body") or "").strip()
        except Exception:
            return None, []
        # 清理可能误带回的 #话题 和非法文件名字符
        cand = re.sub(r"[#＃][^\s#＃]+", "", cand).strip()
        cand = topic.sanitize(cand)
        if not cand or checks.platform_hits(cand, words) or len(re.sub(r"[\s\W_]", "", cand)) < 3:
            return None, []
        new_body = cand
        with _PLAT_CACHE_LOCK:
            cache[ckey] = {"clean_body": new_body, "hits": body_hits}
        _save_plat_cache(cache, cpath)

    # 拼回干净的 #话题
    clean_tags = [tg for tg in p["tags"] if not checks.platform_hits(tg, words)]
    if clean_tags:
        sep = p["sep"] if p["sep"] else " "
        full = topic.sanitize(f"{new_body}{sep}" + " ".join(f"#{tg}" for tg in clean_tags))
    else:
        full = topic.sanitize(new_body)
    if not full or checks.platform_hits(full, words):
        return None, []
    return (full if full != orig else None), rem_tags + body_hits


def strip_platform_words_direct(title: str, words=None) -> tuple[str, list[str]]:
    """兜底硬删：先删含平台词的 #话题，再把正文里命中的平台词直接删掉并收拾空格/标点。绝不留平台词。"""
    from . import checks, topic
    orig = str(title or "").strip()
    if not orig:
        return orig, []
    t1, rem_tags = strip_platform_tags(orig, words)
    p = topic.split_topics(t1)
    body = p["body"]
    hits = checks.platform_hits(body, words)
    if not hits:
        return (topic.sanitize(t1) or orig), rem_tags
    # 按词长从长到短删，避免先删短词留残片（如先删「抖音号」再删「抖音」）
    out_body = body
    for w in sorted(hits, key=len, reverse=True):
        wl = w.lower()
        if wl in checks._SHORT:
            out_body = re.sub(rf"(?<![A-Za-z]){re.escape(w)}(?![A-Za-z])", "", out_body, flags=re.I)
        else:
            out_body = re.sub(re.escape(w), "", out_body, flags=re.I)
    out_body = re.sub(r"[ \t]{2,}", " ", out_body)
    out_body = re.sub(r"([（(\[【])\s*([）)\]】])", "", out_body)
    out_body = re.sub(r"^[，,、；;：:\s]+|[，,、；;：:\s]+$", "", out_body).strip()
    clean_tags = [tg for tg in p["tags"] if not checks.platform_hits(tg, words)]
    if clean_tags:
        sep = p["sep"] if p["sep"] else " "
        full = topic.sanitize(f"{out_body}{sep}" + " ".join(f"#{tg}" for tg in clean_tags))
    else:
        full = topic.sanitize(out_body)
    return (full or topic.sanitize(t1) or orig), rem_tags + hits


def resolve_platform_title(
    title: str,
    ai=None,
    *,
    words=None,
    cache_path: str | None = None,
    post=None,
) -> tuple[str, list[str], bool]:
    """全自动处理标题里的外站平台词（绝不拦停视频）：
    1. 含平台词的 #话题（如 #我在抖音看动漫）：直接删掉该话题；
    2. 正文命中平台词表（如 抖音 / 快手 / 虎牙 / 斗鱼 / 皮皮虾 / 西瓜视频）：
       - 有 AI 时先判别是不是真的在指站外视频/直播平台：
         * 若只是普通词/游戏物品/外貌（如「小虎牙」「虎牙武器」「斗鱼观赏鱼」「皮皮虾海鲜」「快手菜」）→ 保留原词不动，直接放行；
         * 若确实指站外平台（如「抖音热梗」「虎牙直播」「B站UP主」）→ 照原意改写去掉平台名；
       - 若没配 AI 或 AI 没改干净 → 直接删掉命中的平台词兜底，照常发布不停下来。
    返回 (最终标题, 去掉的词/话题列表, 是否识别为非平台普通词而保留)。"""
    from . import aiconf, checks, topic
    orig = str(title or "").strip()
    if not orig:
        return orig, [], False
    t1, rem_tags = strip_platform_tags(orig, words)
    p = topic.split_topics(t1)
    body = p["body"].strip()
    body_hits = checks.platform_hits(body, words)
    if not body_hits:
        return (topic.sanitize(t1) or orig), rem_tags, False

    ai_obj = aiconf.as_ai(ai, aiconf.TEXT_MODEL) if ai is not None else aiconf.as_ai("", aiconf.TEXT_MODEL)
    has_ai = (post is not None) or bool(ai_obj.key)
    if has_ai:
        cache, cpath = _load_plat_cache(cache_path)
        ckey = f"v2|{body}|{'/'.join(sorted(body_hits))}"
        with _PLAT_CACHE_LOCK:
            hit = cache.get(ckey)

        if isinstance(hit, dict):
            if hit.get("is_platform") is False:
                return (topic.sanitize(t1) or orig), rem_tags, True
            cand = str(hit.get("clean_body") or "").strip()
            if cand and not checks.platform_hits(cand, words) and len(re.sub(r"[\s\W_]", "", cand)) >= 2:
                clean_tags = [tg for tg in p["tags"] if not checks.platform_hits(tg, words)]
                sep = p["sep"] if p["sep"] else " "
                full = topic.sanitize(f"{cand}{sep}" + " ".join(f"#{tg}" for tg in clean_tags)) if clean_tags else topic.sanitize(cand)
                if full and not checks.platform_hits(full, words):
                    return full, rem_tags + body_hits, False

        prompt = (
            f"你是短视频标题审核与编辑。下面这条视频标题的正文里出现了敏感词「{'、'.join(body_hits)}」。\n"
            "请先判断它在当前语境里【到底是不是指站外视频/直播/社交平台】：\n"
            "- 如果不是指平台，而是普通词汇、外貌特征、食物、动植物或游戏里的道具/技能/名词"
            "（例如：「小虎牙/露出虎牙/游戏里的虎牙」「观赏斗鱼」「吃皮皮虾」「做快手菜」「吃西瓜」），"
            "请返回：{\"is_platform\": false, \"clean_body\": \"\"}\n"
            "- 如果确实是在指站外平台（例如：「抖音热梗」「快手主播」「虎牙直播」「B站UP主」「小红书爆款」「在抖音刷到」），"
            "请照原意自然改写去掉平台名，不要加 #话题、不要加书名号或引号，返回：{\"is_platform\": true, \"clean_body\": \"改写后的正文\"}\n"
            "只返回一行合法 JSON。\n\n"
            f"原正文：{body}"
        )
        try:
            fn = post or aiconf._post
            raw = str(fn(ai_obj, prompt, 200, 25) or "").strip()
            m = re.search(r"\{.*\}", raw, re.S)
            if m:
                obj = json.loads(m.group(0)) or {}
                if obj.get("is_platform") is False:
                    with _PLAT_CACHE_LOCK:
                        cache[ckey] = {"is_platform": False, "hits": body_hits}
                    _save_plat_cache(cache, cpath)
                    return (topic.sanitize(t1) or orig), rem_tags, True
                cand = topic.sanitize(re.sub(r"[#＃][^\s#＃]+", "", str(obj.get("clean_body") or "").strip()).strip())
                if cand and not checks.platform_hits(cand, words) and len(re.sub(r"[\s\W_]", "", cand)) >= 2:
                    with _PLAT_CACHE_LOCK:
                        cache[ckey] = {"is_platform": True, "clean_body": cand, "hits": body_hits}
                    _save_plat_cache(cache, cpath)
                    clean_tags = [tg for tg in p["tags"] if not checks.platform_hits(tg, words)]
                    sep = p["sep"] if p["sep"] else " "
                    full = topic.sanitize(f"{cand}{sep}" + " ".join(f"#{tg}" for tg in clean_tags)) if clean_tags else topic.sanitize(cand)
                    if full and not checks.platform_hits(full, words):
                        return full, rem_tags + body_hits, False
        except Exception:
            pass

    # 兜底：没配 AI 或 AI 未能改写干净时，直接删掉平台词照常发布，绝不拦截停发
    direct_t, direct_hits = strip_platform_words_direct(t1, words)
    return direct_t, direct_hits, False


# ---------------- 教育号专用标题规范（不能带 #话题，标题严格 ≤ 44 字） ----------------
EDU_TITLE_MAX_LEN = 44
_EDU_SHORT_CACHE_LOCK = threading.Lock()


def strip_all_topics(title: str) -> str:
    """教育号不能带 #话题：把结尾与正文里的所有 #话题 / ＃话题（含 # 话题）全部去掉并收尾。"""
    from . import topic
    s = str(title or "").strip()
    if not s:
        return ""
    # 1) 先去掉结尾整串话题
    p = topic.split_topics(s)
    s = (p["body"] or "").strip()
    # 2) 再清掉正文中间残留的 #话题 / ＃话题（避开 C# / F# 这类紧跟字母的写法）
    s = re.sub(r"(?<![A-Za-z0-9+])[#＃]+\s*[^\s#＃]+", " ", s)
    s = re.sub(r"(?<![A-Za-z0-9+])[#＃]+", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s).strip()
    s = re.sub(r"[，,、；;：:\s]+$", "", s).strip()
    return topic.sanitize(s)


def truncate_title(title: str, max_len: int = EDU_TITLE_MAX_LEN) -> str:
    """无 AI 或 AI 不可用时的保底截断：优先按自然句末/逗号截在 max_len 以内，去掉末尾悬挂标点。"""
    s = str(title or "").strip()
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    # 若前 60%~100% 位置有自然断句标点，优先在那停住更顺口
    min_keep = max(12, int(max_len * 0.6))
    best = -1
    for ch in ("。", "！", "？", "!", "?", "；", ";", "，", ",", "、", " "):
        idx = cut.rfind(ch)
        if idx >= min_keep and idx > best:
            best = idx
    if best >= min_keep:
        out = cut[:best + (0 if cut[best] in ("，", ",", "、", "；", ";", " ") else 1)].strip()
    else:
        out = cut.rstrip("，,、；;：:·—- ")
    return out[:max_len].strip()


def edu_title_problems(title: str, words=None) -> list[str]:
    """检查教育号标题是否违反规范（乱码/@/备注/引流、含 #话题、含外站平台词、超过 44 字）。空列表 = 已完全达标。"""
    s0 = str(title or "").strip()
    reasons: list[str] = []
    if not s0:
        return reasons
    c1 = clean(s0)
    s1 = c1 if c1 is not None else s0
    if s1 != s0:
        reasons.append("清乱码/@/备注/引流")
    s2 = strip_all_topics(s1)
    if s2 != s1:
        reasons.append("去掉#话题")
    if body_platform_hits(s2, words):
        reasons.append("去正文平台词")
    if len(s2) > EDU_TITLE_MAX_LEN:
        reasons.append(f"超{EDU_TITLE_MAX_LEN}字({len(s2)}→≤{EDU_TITLE_MAX_LEN})")
    return reasons


def ai_shorten_edu_title(title: str, ai, *, max_len: int = EDU_TITLE_MAX_LEN, words=None, post=None) -> str | None:
    """用文本 AI 把超长教育号标题精简到 max_len 字以内（保留核心意思、不带 #话题、不带外站平台名）。"""
    from . import aiconf, checks, topic
    s = strip_all_topics(title)
    if not s or len(s) <= max_len:
        return s
    ai_obj = aiconf.as_ai(ai, aiconf.TEXT_MODEL)
    if post is None and not ai_obj.key:
        return None
    prompt = (
        f"你是教育类短视频标题编辑。请把下面这条超过 {max_len} 字的标题精简成一条自然、完整、通顺的中文标题。\n"
        "严格要求：\n"
        f"1. 总字数必须严格控制在 {max_len} 个字以内（包含标点符号），尽量在 20~{max_len} 字之间。\n"
        "2. 完整保留原标题的核心意思、情绪和重点，不要编造原视频没有的内容。\n"
        "3. 绝对不能包含任何 #话题 标签，不要加书名号或首尾引号。\n"
        "4. 绝对不能包含任何站外平台名（如 抖音、快手、小红书、B站、知乎、微博 等）。\n"
        "5. 只返回一行合法 JSON：{\"title\": \"精简后的标题\"}\n\n"
        f"原标题（{len(s)} 字）：{s}"
    )
    try:
        fn = post or aiconf._post
        raw = str(fn(ai_obj, prompt, 200, 25) or "").strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        obj = json.loads(m.group(0))
        cand = str((obj or {}).get("title") or "").strip().strip("《》\"'“”")
    except Exception:
        return None
    cand = strip_all_topics(cand)
    cand = topic.sanitize(cand)
    if not cand or len(cand) < 4:
        return None
    if checks.platform_hits(cand, words):
        return None
    if len(cand) > max_len:
        cand = truncate_title(cand, max_len)
    return cand


def clean_edu_title(
    title: str,
    ai=None,
    *,
    words=None,
    max_len: int = EDU_TITLE_MAX_LEN,
    rewrite_fn=None,
    shorten_fn=None,
    post=None,
) -> tuple[str, list[str]]:
    """按教育号专用规范一键整理标题：清乱码/@/备注/引流 + 去掉全部 #话题 + 去外站平台词 + 精简到 44 字以内。
    若原标题已完全达标，直接原样返回且不调 AI。返回 (新标题, 修改原因列表)。"""
    from . import topic
    orig = str(title or "").strip()
    if not orig:
        return orig, []
    reasons: list[str] = []

    # 1) 基础清杂
    c1 = clean(orig)
    s = c1 if c1 is not None else orig
    if s != orig:
        reasons.append("清乱码/@/备注/引流")

    # 2) 去掉所有 #话题（教育号不允许带话题）
    s_notopic = strip_all_topics(s)
    if s_notopic != s:
        s = s_notopic
        reasons.append("去掉#话题")

    # 3) 正文含站外平台词 -> AI 区分真平台与普通词（如虎牙），真平台改写或直接删除，绝不拦截
    if body_platform_hits(s, words):
        if rewrite_fn is not None:
            try:
                rew, _h = rewrite_fn(s, ai, words=words)
                if rew:
                    s = strip_all_topics(rew)
                    reasons.append("去正文平台词")
            except Exception:
                pass
        else:
            res_t, rm_h, kept_non_plat = resolve_platform_title(s, ai, words=words, post=post)
            if not kept_non_plat and res_t and res_t != s:
                s = strip_all_topics(res_t)
                reasons.append("去正文平台词")

    # 4) 超过 44 字 -> 优先 AI 自然精简到 44 字以内，无 Key 或失败保底自然断句截断
    if len(s) > max_len:
        shortened = None
        has_key = bool(getattr(ai, "key", "")) if ai is not None else False
        if shorten_fn is not None:
            try:
                shortened = shorten_fn(s, max_len)
            except Exception:
                shortened = None
        elif post is not None or has_key:
            shortened = ai_shorten_edu_title(s, ai, max_len=max_len, words=words, post=post)
        if shortened:
            s = strip_all_topics(shortened)
        if len(s) > max_len:
            s = truncate_title(s, max_len)
        reasons.append(f"精简至≤{max_len}字")

    final = topic.sanitize(s) or orig
    if len(final) > max_len:
        final = truncate_title(final, max_len)
    return final, reasons
