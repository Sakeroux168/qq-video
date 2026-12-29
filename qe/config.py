"""设置和数据放哪。

数据(设置、发布记录)放在 %LOCALAPPDATA%\\企鹅号发布助手;测试时用环境变量 QE_DATA_DIR 指到临时目录。
时间一律按北京时间算(这台电脑的 Windows 时区会自己跳成美国时间,不能信本地时间)。
"""
import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_NAME = "企鹅号发布助手"
APP_VERSION = 1
BJ = timezone(timedelta(hours=8))
_LOCAL_CTX = threading.local()


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    ctx_d = str(getattr(_LOCAL_CTX, "data_dir", "") or "").strip()
    d = ctx_d or os.environ.get("QE_DATA_DIR", "").strip()
    if d:
        p = Path(d)
    else:
        portable = app_dir() / "数据"
        p = portable if portable.is_dir() else Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def bj_now() -> datetime:
    return datetime.now(BJ)


def bj_str(dt: datetime | None = None) -> str:
    return (dt or bj_now()).strftime("%Y-%m-%d %H:%M:%S")


def model_file() -> str:
    for p in (app_dir() / "models" / "face_detection_yunet_2023mar.onnx",
              app_dir() / "_internal" / "models" / "face_detection_yunet_2023mar.onnx"):
        if p.is_file():
            return str(p)
    return ""


DEFAULTS = {
    "material_root": r"X:\知乎视频\小学生教育",
    # 一天发完挪到哪:{month} = 日期文件夹的月份(10.15 → 10)
    "archive_root": r"X:\知乎视频\内容查看\{month}月发布视频\企鹅号\教育",
    # 号 → 日期文件夹下面的缩写(10.14 叫「研习社」,10.15 叫「研习空间」)
    "accounts": [
        {"name": "家长研习空间", "aliases": ["研习空间", "研习社"]},
        {"name": "家长小天地", "aliases": ["小天地"]},
    ],
    "batch_size": 10,          # 企鹅号一次最多传 10 条
    "edu_fast_direct": True,   # 教育号极速直发（本地 0.1 秒裁 4 图 + 直调网页接口，0 弹窗/防推荐封面覆盖；关掉秒退回网页点按钮）
    "ai_key": "",              # 阿里百炼 Key(2.35:1 AI 扩图用);空着就用百家号发布助手里填的
    "last_date": "",
    # 接口发的 16 个号(游戏 / 动漫)
    "api_roots": [r"X:\知乎视频\游戏视频", r"X:\知乎视频\动漫视频"],
    "api_archive": r"X:\知乎视频\内容查看\{month}月发布视频\企鹅号\企鹅号软件发布",
    "api_cover": "原样",       # 接口发的封面:视频旁边的同名图 原样 / 裁成 3:4 … / 不传(平台自己截)
    "api_threads": 1,          # 几个号一起发(旧软件「线程 1」)
    "quota_open": False,       # 开闸:允许超过每天规定条数(用户 2026-10-20 PUBG 多发了 21 条以后定的:默认关,不能多发)
    "api_per_acc": 1,          # 同一个号一次同时传几条(用户 2026-10-19:只剩一个号时太慢;1 = 一条一条)
    "api_interval": 5,
    "api_archive_by_game": True,   # 发完挪走时按游戏分子文件夹(CSGO / DNF …,用户的习惯)         # 每条之间歇几秒(旧软件「间隔 5 秒」)
    "vertical_cq": 24,             # 转竖屏画质档位(21~24:越小越接近原片越大,越大越省体积;默认 24 肉眼无损)
    "api_picked": {},          # 手动给号选的文件夹:{日期: {号: 文件夹}}(像旧软件的「选择」)
    "topic_model": "qwen-plus",
    "sharp_check": True,       # 发布前查清晰度(只提醒,不拦发布)
    "crop_check": True,        # 发布前查字幕被裁
    "outro_check": True,       # 发布前查结尾求关注 / 别人账号 / 二维码
    "audio_check": True,       # 发布前查有没有声音(没音轨 / 整条静音;只提醒,不拦发布)
    "long_check": True,        # 发布前查超过 10 分钟的视频(标黄先不发,右键放行)
    "game_ai_check": False,    # 串游戏 AI 判断已停用（仅用程序关键词精准识别）
    "ai_cover": False,         # 已取消 AI 看封面(保留键兼容旧配置)
    "bad_cover_auto": True,    # 查出黑封面 / 模糊封面后自动从视频挑一帧清晰封面放进指定文件夹
    "bad_cover_dir": r"E:\图片\企鹅号",
    "theme": "浅色",            # 界面风格(gui/theme.py 里的名字:浅色 / 深色;用户 2026-10-18 选的「G 一键驾驶舱」)
    "splash": True,             # 打开软件先放「Hi,欢迎使用本工作台」开场动画
    "lan_role": "off",          # 多台电脑局域网互通:off(单机)/ host(主机)/ client(从机)
    "lan_port": 18620,
    "lan_host": "",             # 从机连哪台主机(如 DESKTOP-KQ0R6HN:18620)
    "lan_token": "",            # 6 位局域网配对码
    "lan_merged_at": "",
    "machine_scope_mode": "auto",  # 多机分工模式:auto(自动抢单分工)/ custom(固定划片分工)
    "machine_scope_accounts": [],  # custom 模式下本机负责的账号列表
    "machine_name": "",            # 本机自定义显示名(留空用 Windows 电脑名)
    "shared_sync_dir": "",         # 共享盘防撞车与汇总同步目录(留空自动取素材盘公共父目录/.qe_sync)
    "worker_mode": "full",         # 远程子端模式:full(转竖屏+上传发布全包) / transcode_only(仅帮转竖屏与剪片尾,上传发布留本机)
    "worker_assign": {},           # 按账号指定算力节点:{账号名: "auto" | "local" | "<子端名>"}
    "board_enabled": True,         # 组长局域网网页看板总开关(/board，对方电脑零安装)
    "board_pin": "",               # 组长看板 4~6 位访问口令(留空首次自动生成)
    "board_members": [],           # 多成员访问码列表:[{"name","pin","accounts":[...],"tools":["vertical","outro"]}]
    "wecom_sheet1_url": "https://doc.weixin.qq.com/sheet/e3_AdAAYQbOAA0CNgGNbaQYXQbmu8mQG?scode=AFsA1wc-AEQQuWp6BHAc4AGwYrAL0&tab=aoqm4g",
    "wecom_sheet1_tab": "企鹅号每日发文情况",
    "wecom_sheet2_url": "https://doc.weixin.qq.com/sheet/e3_AdAAYQbOAA0CNUGW8e7ROS7esVZHW?scode=AFsA1wc-AEQriy4kD0Ac4AGwYrAL0&tab=aabtrw",
    "wecom_sheet2_tab": "彭超",
    "wecom_sheet_auto": False,     # 发完自动把当天汇总填进两张企业微信表（需先扫码登录一次）
    "wecom_sheet_headless": True,  # 填表时默认后台静默运行（不弹浏览器窗口）
}


class Settings(dict):
    """设置。保存时只写这次改过的键,别的键以文件里最新的为准(审查:两份软件 / 别的进程写过设置,
    后保存的一方会把对方改的全冲掉)。设置文件坏了:原文件改名留着(设置.json.坏了-时间),用默认值,broken 里记着。"""

    def __init__(self, path: Path | None = None):
        super().__init__()
        self.path = Path(path) if path else data_dir() / "设置.json"
        self.broken = ""
        self._dirty: set = set()
        super().update(json.loads(json.dumps(DEFAULTS)))
        disk = self._read()
        if disk is not None:
            super().update(disk)
        self.pop("api_parallel", None)         # 早先的名字(默认 3 个号一起发),改成 api_threads 默认 1

    def _read(self):
        """读文件:没有 → None;坏了 → 改名留着,返回 None。"""
        try:
            raw = self.path.read_bytes()
        except OSError:
            return None
        try:
            d = json.loads(raw.decode("utf-8-sig"))
            if isinstance(d, dict):
                return d
        except ValueError:
            pass
        bad = self.path.with_name(f"{self.path.name}.坏了-{bj_now().strftime('%Y%m%d-%H%M%S')}")
        try:
            os.replace(self.path, bad)
            self.broken = str(bad)
        except OSError:
            pass
        return None

    def __setitem__(self, k, v):
        self._dirty.add(k)
        super().__setitem__(k, v)

    def update(self, *a, **kw):
        d = dict(*a, **kw)
        self._dirty.update(d)
        super().update(d)

    def pop(self, k, *default):
        if k in self:
            self._dirty.add(k)
        return super().pop(k, *default)

    def save(self):
        dirty = set(self._dirty)
        from . import lansync
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            disk = {}
            try:
                d = json.loads(self.path.read_text("utf-8-sig"))
                disk = d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                disk = {}
            for k in list(dirty):                  # 只把这次改过的盖上去;别人改的别的键保留
                if k in self:
                    disk[k] = self[k]
                else:
                    disk.pop(k, None)
            for k, v in disk.items():             # 内存里也跟上别人改的
                if k not in dirty:
                    super().__setitem__(k, v)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(disk, ensure_ascii=False, indent=1), "utf-8")
            os.replace(tmp, self.path)
            self._dirty.clear()
        except OSError:
            pass
        if not lansync.is_reloading():
            c = lansync.active_client()
            if c is not None:
                patch = {k: self[k] for k in dirty if k in lansync.SHARED_SETTING_KEYS and k in self}
                if patch:
                    c.push_settings(patch)
            elif dirty & lansync.SHARED_SETTING_KEYS:
                lansync.bump("settings")

    def ai_key(self) -> str:
        k = str(self.get("ai_key") or "").strip()
        if k:
            return k
        try:                                   # 百家号发布助手的设置(这台电脑上用户填过阿里百炼 Key)
            ptr = Path(os.environ.get("APPDATA") or "") / "百家号发布助手2" / "location.json"
            root = json.loads(ptr.read_text("utf-8")).get("data_root") or ""
            d = json.loads((Path(root) / "data" / "settings.json").read_text("utf-8"))
            return str(d.get("bailian_api_key") or "").strip()
        except Exception:
            return ""

    def account_names(self) -> list[str]:
        return [a["name"] for a in self.get("accounts") or [] if a.get("name")]

    def aliases_of(self, name: str) -> list[str]:
        for a in self.get("accounts") or []:
            if a.get("name") == name:
                return [name] + [x for x in a.get("aliases") or [] if x]
        return [name]
