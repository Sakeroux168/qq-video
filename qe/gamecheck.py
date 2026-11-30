"""标题像不像别的游戏(用户 2026-10-20:员工把和平精英的视频传成了 PUBG,软件全发了)。

每个游戏号对一个游戏;每个游戏一张关键词表(设置里能改:game_words)。
- 一条:标题里有别的游戏的词、又没有这个号自己游戏的词 →「标题像是《和平精英》的」,不发,人右键「是这个号的,能发」才发;
- 关键词看不出的(「哈哈哈」「G镇六个苟分点」)检查时问 AI(阿里百炼)是哪个游戏,答案记在「游戏判断.json」里,不重复花钱;
- 一个号这天有 3 条以上(或超过一成)像别的游戏 → 可能整批放错了,这个号整批先不发,人点「确认没放错」才放行(界面里管,见 api_tab)。
电竞情报馆(各种游戏的赛事)和动漫号不查。英雄联盟 / 英雄联盟手游 / 云顶之弈 算一家,互相提到不算串。"""
import json
import os
import re
import threading

from .config import data_dir

GAME_WORDS = {
    "PUBG": ["pubg", "绝地求生"],
    "和平精英": ["和平精英", "#和平", "超体", "牢九门", "和平营地"],
    "CSGO": ["csgo", "cs2", "cs:go", "反恐精英"],
    "英雄联盟": ["英雄联盟", "lol", "撸啊撸"],
    "英雄联盟手游": ["英雄联盟手游", "lolm"],
    "云顶之弈": ["云顶之弈", "云顶", "金铲铲"],
    "三角洲行动": ["三角洲"],
    "暗区突围": ["暗区突围", "暗区"],
    "DNF": ["dnf", "地下城与勇士", "地下城"],
    "QQ飞车": ["qq飞车", "飞车"],
    "光与夜之恋": ["光与夜之恋", "光与夜", "光夜"],
    "王者荣耀": ["王者荣耀", "kpl"],
    "穿越火线": ["穿越火线", "cf手游"],
    "原神": ["原神"],
    "崩坏星穹铁道": ["崩坏星穹铁道", "星穹铁道", "崩铁"],
    "绝区零": ["绝区零"],
    "鸣潮": ["鸣潮"],
    "无畏契约": ["无畏契约", "瓦罗兰特", "valorant"],
    "永劫无间": ["永劫无间"],
    "第五人格": ["第五人格"],
    "蛋仔派对": ["蛋仔派对", "蛋仔"],
    "火影忍者": ["火影忍者", "火影手游"],
    "使命召唤": ["使命召唤", "codm"],
    "逃离塔科夫": ["逃离塔科夫", "塔科夫"],
    "我的世界": ["我的世界", "minecraft"],
}
ACCOUNT_GAME = {"PUBG突围君": "PUBG", "和平精英上分君": "和平精英", "CSGO战神君": "CSGO", "DNF连招档案馆": "DNF",
                "QQ飞车漂移课堂": "QQ飞车", "LOLM峡谷日常": "英雄联盟手游", "LOL玩家聚集地": "英雄联盟",
                "三角洲密探君": "三角洲行动", "云顶上分情报局": "云顶之弈", "暗区突围情报局": "暗区突围",
                "光与夜心动剧场": "光与夜之恋"}
FAMILIES = [{"英雄联盟", "英雄联盟手游", "云顶之弈"}]
_WORDS = dict(GAME_WORDS)
_LOCK = threading.Lock()
_HITS: dict = {}                                  # 标题 → 提到了哪些游戏(列表每次刷新都要算,记着)


def configure(st) -> None:
    """设置里改过的关键词表(game_words:{游戏: [词, …]})盖到默认的上面。"""
    global _WORDS
    w = dict(GAME_WORDS)
    for g, ks in ((st.get("game_words") if hasattr(st, "get") else None) or {}).items():
        ks = [str(k).strip() for k in (ks or []) if str(k).strip()]
        if ks:
            w[str(g)] = ks
    _WORDS = w
    _HITS.clear()


def words() -> dict:
    return dict(_WORDS)


def account_game(nick: str) -> str:
    return ACCOUNT_GAME.get(nick, "")


def account_of_game(game: str) -> str:
    """根据游戏名反查对应的游戏号昵称（没有对应单游戏号返回空串）。"""
    g = (game or "").strip()
    if not g:
        return ""
    for nick, gg in ACCOUNT_GAME.items():
        if gg == g:
            return nick
    return ""


def is_batch_blocked(hit_count: int, total_count: int) -> bool:
    """判定是否达到「整批疑似放错文件夹」阈值：命中 >= 3 条，或（命中 >= 2 条且占比 >= 20%）。"""
    if hit_count >= 3:
        return True
    if hit_count >= 2 and total_count > 0 and (hit_count / total_count) >= 0.20:
        return True
    return False


def same_family(a: str, b: str) -> bool:
    return a == b or any(a in f and b in f for f in FAMILIES)


def hits(title: str) -> list[str]:
    """标题里提到了哪些游戏(按关键词;英文词要单独出现:「lol」不算「lolm」以外的词里的)。"""
    got = _HITS.get(title)
    if got is not None:
        return got
    low = str(title or "").lower()
    out = []
    for g, ks in _WORDS.items():
        for k in ks:
            k = k.lower()
            if re.fullmatch(r"[a-z0-9:]+", k):
                ok = re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", low) is not None
            else:
                ok = k in low
            if ok:
                out.append(g)
                break
    if len(_HITS) > 20000:
        _HITS.clear()
    _HITS[title] = out
    return out


def by_words(nick: str, title: str) -> tuple[str, bool]:
    """(像哪个别的游戏, 关键词看得出来吗)。不是游戏号 / 提到了自己的游戏 → ("", True)。"""
    own = account_game(nick)
    if not own:
        return "", True
    hs = hits(title)
    if not hs:
        return "", False
    if any(same_family(own, h) for h in hs):
        return "", True
    return hs[0], True


class Store:
    """AI 判断过的标题(按标题记,换号也能用)、人点过「是这个号的」(号 + 标题)、人点过「这个号这天确认没放错」(号 + 日期)。"""

    def __init__(self, path=None):
        self.path = str(path or (data_dir() / "游戏判断.json"))
        self.reload()

    def reload(self):
        with _LOCK:
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.d = json.load(f)
            except (OSError, ValueError):
                self.d = {}
            for k in (AI_KEY, "ok", "batch_ok"):
                self.d.setdefault(k, {})

    @staticmethod
    def tkey(title: str) -> str:
        from .folders import norm_name
        return norm_name(title) or str(title)

    def ai(self, title: str):
        with _LOCK:
            return self.d[AI_KEY].get(self.tkey(title))

    def ok(self, nick: str, title: str) -> bool:
        with _LOCK:
            return bool(self.d["ok"].get(f"{nick}|{self.tkey(title)}"))

    def batch_ok(self, nick: str, day: str) -> bool:
        with _LOCK:
            return bool(self.d["batch_ok"].get(f"{nick}|{day}"))

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def set_ai(self, got: dict):
        from . import lansync
        c = None if lansync.is_reloading() else lansync.active_client()
        if c is not None:
            c.store_op("gamecheck", "set_ai", got=got)
        with _LOCK:
            for t, g in got.items():
                self.d[AI_KEY][self.tkey(t)] = g
            self._save()
            if c is None:
                lansync.bump("gamecheck")

    def set_ok(self, nick: str, title: str, on: bool = True):
        from . import lansync
        c = None if lansync.is_reloading() else lansync.active_client()
        if c is not None:
            c.store_op("gamecheck", "set_ok", nick=nick, title=title, on=on)
        with _LOCK:
            k = f"{nick}|{self.tkey(title)}"
            if on:
                self.d["ok"][k] = True
            else:
                self.d["ok"].pop(k, None)
            self._save()
            if c is None:
                lansync.bump("gamecheck")

    def set_batch_ok(self, nick: str, day: str, on: bool = True):
        from . import lansync
        c = None if lansync.is_reloading() else lansync.active_client()
        if c is not None:
            c.store_op("gamecheck", "set_batch_ok", nick=nick, day=day, on=on)
        with _LOCK:
            k = f"{nick}|{day}"
            if on:
                self.d["batch_ok"][k] = True
            else:
                self.d["batch_ok"].pop(k, None)
            self._save()
            if c is None:
                lansync.bump("gamecheck")


_STORE = None
AI_KEY = "ai2"           # 第 2 版问法(要说出标题里哪个词是别的游戏独有的);第 1 版的答案(「ai」)不再用


def store() -> Store:
    global _STORE
    from . import config as _cfg
    d = str(getattr(_cfg._LOCAL_CTX, "data_dir", "") or "").strip() or os.environ.get("QE_DATA_DIR", "").strip()
    if _STORE is None or _STORE._env != d:
        _STORE = Store()
        _STORE._env = d
    return _STORE


def alien(nick: str, title: str) -> str:
    """这条标题是哪个别的游戏的(拦着不发):只认关键词 —— 标题里明明白白写了别的游戏的名字。
    人确认过是这个号的 = ""。AI 的判断不拦(用户 2026-10-22:「地铁逃生」判成暗区突围、「躲猫猫」判成蛋仔,
    射击游戏的说法太像,AI 分不清,处理了一遍又冒出一批),只当提示,见 ai_hint。"""
    own = account_game(nick)
    if not own:
        return ""
    if store().ok(nick, title):
        return ""
    return by_words(nick, title)[0]


def ai_hint(nick: str, title: str) -> str:
    """已停用 AI 看标题猜游戏（用户 2026-11-30：只由程序按标题里的明确游戏关键词识别，避免 AI 误判）。"""
    return ""


def need_ai(nick: str, title: str) -> bool:
    """已停用 AI 看标题猜游戏，始终返回 False。"""
    return False


def ask_ai(own: str, titles: list[str], key: str, model: str = "qwen-plus",
           base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1", timeout: int = 60) -> dict:
    """问 AI 这些标题各是哪个游戏。返回 {标题: 游戏名};看不出来的是 ""。出错抛 RuntimeError。
    问两遍,两遍说的一样才算(10-21 实测:同一条一遍说是别的游戏、一遍说看不出;宁可漏,别冤枉)。"""
    a = _ask_once(own, titles, key, model, base_url, timeout)
    b = _ask_once(own, titles, key, model, base_url, timeout)
    return {t: (g if g and b.get(t) == g else "") for t, g in a.items()}


def _ask_once(own: str, titles: list[str], key, model: str, base_url: str, timeout: int) -> dict:
    """key:百炼 Key 或 aiconf.AI(自己的模型,用它的地址和模型)。"""
    import requests
    from .aiconf import as_ai, clean, tokens
    ai = as_ai(key, model, base_url)
    if not ai.key:
        raise RuntimeError("要用 AI 判断游戏,先在「设置」里填阿里百炼 Key")
    names = list(_WORDS)
    lines = "\n".join(f"{k + 1}. {t}" for k, t in enumerate(titles))
    prompt = (f"下面这些短视频标题,是要发到一个《{own}》游戏号上的,默认它们就是《{own}》的。\n"
              "请只挑出明确是别的游戏的:标题里出现了别的游戏独有的东西(游戏名、英雄 / 角色名、只有那个游戏才有的地图 / 模式 / 道具名)。\n"
              f"别的游戏只能从这些里选:{'、'.join(names)}。\n"
              f"射击类游戏(《{own}》、PUBG、和平精英、三角洲行动、暗区突围、CSGO、穿越火线 …)的枪名、地图、玩法说法很多是通用的"
              "(比如 M416、VSS、海岛、雨林、冰河、无限火力、彩蛋、淘汰、苟分、跳伞、决赛圈、3v3),光凭这些不算;"
              f"《{own}》自己有的地图、模式、活动名更不算。拿不准一律写「看不出」。\n"
              '只回一个 JSON 数组,每项 {"i": 序号, "game": "游戏名或看不出", "word": "标题里证明是那个游戏的原词(看不出就空)"},不要别的字。\n\n'
              + lines)
    body = {"model": ai.model, "messages": [{"role": "user", "content": prompt}], "temperature": 0, "max_tokens": tokens(ai, 1200), **ai.extra()}
    try:
        r = requests.post(ai.url(), json=body, headers={"Authorization": f"Bearer {ai.key}", "Content-Type": "application/json"}, timeout=timeout)
    except (requests.RequestException, ValueError):      # ValueError:Key 里有中文
        raise RuntimeError(f"连不上{ai.who}(网络?)")
    try:
        raw = clean(r.json()["choices"][0]["message"]["content"])
    except Exception:
        from .aierr import why
        raise RuntimeError(why(r, ai.who) or f"{ai.who}没回话:{r.status_code} {r.text[:120]}")
    m = re.search(r"\[.*\]", raw, re.S)
    try:
        arr = json.loads(m.group(0)) if m else []
    except ValueError:
        arr = []
    out = {}
    for x in arr if isinstance(arr, list) else []:
        try:
            k = int(x.get("i")) - 1
        except (TypeError, ValueError, AttributeError):
            continue
        if 0 <= k < len(titles):
            g = str(x.get("game") or "").strip()
            w = str(x.get("word") or "").strip().lower()
            # 要说得出标题里哪个词:说不出、那个词标题里没有、或者是这个号自己游戏的词 → 不算(10-21 误判了好几条)
            ok = g in names and g != own and len(w) >= 2 and w in titles[k].lower() \
                and not any(w in k2.lower() or k2.lower() in w for k2 in _WORDS.get(own, []))
            out[titles[k]] = g if ok else ""
    if not out:
        raise RuntimeError("AI 回的读不出来,下次检查再试")
    return out
