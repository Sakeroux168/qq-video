"""教育号极速直发引擎（用户 2026-12-15，2026-12-16 改为纯网页 Vup 通道）：
在创作罐头已登录的真实企鹅号页面里，直接调企鹅号网页版自己的 Vup 视频上传、图片上传与视频发布接口：
  1. 视频只走网页版原装 Vup 多线程分片直传（omPrepareUpload -> uploadpart -> finishupload -> omFinishUpload），
     绝不混用 OpenAPI 上传的 vid（2026-12-16 实测：OpenAPI vid 交网页 batchPublish 永远收不到转码回调，会死卡「审核中 / 0:00:00」）；
  2. 本地 0.1 秒严格按 cover.crop_rect（含去黑边 + 人脸居中 + 2.35:1 躲标题区 + 用户「封面预览」手调位置）
     一次裁好 4 张封面（9:16 主图、3:4、2.35:1、1:1）并并发上传；
  3. 4 张封面全部成功才调网页版接口（存草稿 batchSave / 立即发布 batchPublish / 定时发布 batchPublish+scheduleTime）；
  4. 明确拿到 code=0 且有真实 articleId 才算成功；遇掉登录 / 疑似接口改版 / 连续报错立即熔断停批，
     用户可在设置里一键关掉「教育号极速直发」，秒退回传统网页点按钮兜底。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable

import cv2
import requests

from . import cdp, cover as C, titleclean, vertical
from .config import BJ, bj_now

_VUP_HOSTS = ("https://videotranspond.3g.qq.com", "https://videotranspondplus.3g.qq.com")
_VUP_CHUNK = 2 * 1024 * 1024


class DirectStop(Exception):
    pass


class DirectError(RuntimeError):
    def __init__(self, msg: str, *, fatal: bool = False):
        super().__init__(msg)
        self.fatal = fatal


# 企鹅号网页版 4 比例封面上传参数（2026-12-15 实查自 om.gtimg.cn 前端模块 44490）
_COVER_SPECS_V = (
    ("main",   9 / 16, 720, 1280, {"opCode": 169}),
    ("v34",    3 / 4,  720,  960, {"appid": "Jhh9CgObP7wPsuKGJ948Cp1ViqkNK4Q9", "opCode": 0}),
    ("w235",   2.35,   752,  320, {"appid": "Jhh9CgObP7wPsuKGJ948Cp1ViqkNK4Q9", "opCode": 1025}),
    ("square", 1.0,    720,  720, {"appid": "Jhh9CgObP7wPsuKGJ948Cp1ViqkNK4Q9", "opCode": 1025}),
)
_COVER_SPECS_H = (
    ("main",   16 / 9, 1280, 720, {"opCode": 157}),
    ("v34",    3 / 4,   720, 960, {"appid": "Jhh9CgObP7wPsuKGJ948Cp1ViqkNK4Q9", "opCode": 0}),
    ("w235",   2.35,    752, 320, {"appid": "Jhh9CgObP7wPsuKGJ948Cp1ViqkNK4Q9", "opCode": 1025}),
    ("square", 1.0,     720, 720, {"appid": "Jhh9CgObP7wPsuKGJ948Cp1ViqkNK4Q9", "opCode": 1025}),
)


def _crop_one(img_path: str, ratio: float, out_w: int, out_h: int, plan: dict) -> bytes:
    """严格按 cover.crop_rect(w, h, ratio, plan) 裁剪并缩放到企鹅号目标像素，返回 JPEG 字节。"""
    im = C.read_image(img_path)
    if im is None:
        raise DirectError(f"读不到封面图:{os.path.basename(img_path)}")
    ih, iw = im.shape[:2]
    rx, ry, rw, rh = C.crop_rect(iw, ih, ratio, plan or {})
    x0 = max(0, min(iw - 1, int(round(rx))))
    y0 = max(0, min(ih - 1, int(round(ry))))
    x1 = max(x0 + 1, min(iw, int(round(rx + rw))))
    y1 = max(y0 + 1, min(ih, int(round(ry + rh))))
    sub = im[y0:y1, x0:x1]
    if sub.shape[1] != out_w or sub.shape[0] != out_h:
        interp = cv2.INTER_AREA if (sub.shape[1] > out_w or sub.shape[0] > out_h) else cv2.INTER_LANCZOS4
        sub = cv2.resize(sub, (out_w, out_h), interpolation=interp)
    ok, buf = cv2.imencode(".jpg", sub, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok:
        raise DirectError("封面图编码 JPEG 失败")
    return buf.tobytes()


def crop_four_covers(v, is_horiz: bool = False) -> dict[str, tuple[bytes, dict]]:
    """把一条教育视频的封面按 4 个比例精准裁好（完全遵守 v.cover / v.plan / 手动预览微调 / 竖屏专图 v.vcover）。
    返回 {key: (jpeg_bytes, extra_upload_params)}。"""
    main_img = getattr(v, "cover", "") or ""
    if not main_img or not os.path.isfile(main_img):
        raise DirectError("没有可用的无字封面(.png)，已拦截不发")
    main_plan = getattr(v, "plan", None) or {}
    v_img = getattr(v, "vcover", "") or ""
    v_plan = getattr(v, "vplan", None) or {}
    use_v = bool(v_img and os.path.isfile(v_img))

    specs = _COVER_SPECS_H if is_horiz else _COVER_SPECS_V
    out: dict[str, tuple[bytes, dict]] = {}
    for key, ratio, ow, oh, extra in specs:
        # 3:4 与 9:16 竖框优先用同事专做的竖屏无字图(如果有)
        if use_v and ratio < 1.0:
            src_p, src_pl = v_img, v_plan
        else:
            src_p, src_pl = main_img, main_plan
        out[key] = (_crop_one(src_p, ratio, ow, oh, src_pl), dict(extra))
    return out


def find_edu_target(account: str, restart: bool = False) -> dict:
    """找到这个教育号已登录的 om.qq.com 页面：
    1. 优先使用软件自带的独立 Edge 网页（后台静默，彻底摆脱创作罐头）；
    2. 兜底使用创作罐头里已登录的 om.qq.com 页面（只认非登录页且昵称对得上的）。"""
    from . import eduweb
    had_standalone = eduweb.has_profile(account)
    if had_standalone:
        st_t = eduweb.find_target(account, headless=True, restart=restart, verify_login=True)
        if st_t is not None:
            return st_t

    ports = cdp.find_ports()
    if not ports:
        if had_standalone:
            raise DirectError(f"「{account}」的独立网页登录过期了，请点教育页上方「登录教育网页…」重新扫一次码", fatal=True)
        base = cdp.no_port_reason(f"「{account}」尚未登录独立网页，也未检测到创作罐头")
        raise DirectError(f"{base}\n\n建议直接点教育页上方「登录教育网页…」给「{account}」扫一次码，以后彻底不用开创作罐头。", fatal=True)
    found_any_om = False
    for port in ports:
        try:
            ts = cdp.targets(port)
        except Exception:
            continue
        for t in ts:
            url = t.get("url") or ""
            if t.get("type") not in ("page", "webview") or "om.qq.com" not in url:
                continue
            found_any_om = True
            if "/userauth" in url.lower():
                continue
            pg = None
            try:
                pg = cdp.Page(t, timeout=8)
                who = (pg.ev("(document.querySelector('[class*=usernameText]')||{}).innerText||''", timeout=6) or "").strip()
            except Exception:
                continue
            finally:
                if pg:
                    pg.close()
            if who and (who == account or account in who or who in account):
                return t
    if had_standalone:
        raise DirectError(f"「{account}」的独立网页登录过期了，且创作罐头里也未登录该号，请点「登录教育网页…」重新扫码", fatal=True)
    if not found_any_om:
        raise DirectError(f"「{account}」尚未登录独立网页，创作罐头里也没打开它的企鹅号页面（点「登录教育网页…」扫一次码即可）", fatal=True)
    raise DirectError(f"找不到已登录的「{account}」（可能掉登录了，请点「登录教育网页…」或在罐头里重新登录）", fatal=True)


def upload_four_covers(page: cdp.Page, crops: dict[str, tuple[bytes, dict]], is_horiz: bool = False) -> dict[str, str]:
    """在已登录的企鹅号页面里并发上传 4 张封面，全部成功才返回 URL 字典；任一张失败立刻抛 DirectError。"""
    items = [
        {"key": k, "b64": base64.b64encode(raw).decode("ascii"), "extra": extra}
        for k, (raw, extra) in crops.items()
    ]
    js = r"""(async (items, isHoriz) => {
        const u = await window.System.import('@om-mixin/utility');
        if (!u || !u.imageService || !u.imageService.uploadImageCommon) {
            return {__err: '页面缺少 imageService(企鹅号前端可能改版)', __fatal: true};
        }
        const jobs = items.map(async (it) => {
            const bin = atob(it.b64);
            const u8 = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
            const file = new File([u8], 'cover.jpg', {type: 'image/jpeg'});
            const params = Object.assign({}, u.imageService.defaultParams, it.extra, {file});
            const res = await u.imageService.uploadImageCommon(4, params);
            return {key: it.key, res};
        });
        const settled = await Promise.all(jobs);
        const out = {};
        for (const s of settled) {
            const r = s.res || {};
            const code = r.code ?? (r.response && r.response.code);
            if (Number(code) !== 0) {
                const msg = r.msg || (r.response && r.response.msg) || JSON.stringify(r).slice(0, 120);
                return {__err: `封面(${s.key})上传失败: code=${code} ${msg}`, __fatal: String(code) === '-10403' || String(code) === '401'};
            }
            const uo = (r.data && r.data.url) || {};
            let url = '';
            if (s.key === 'main') url = uo[isHoriz ? '640360' : '7201280'] || uo['1'] || (uo.url ? uo.url + '/0' : '');
            else if (s.key === 'w235') url = uo['752320'] || uo['1'] || (uo.url ? uo.url + '/0' : '');
            else url = uo['1'] || (uo.url ? uo.url + '/0' : '');
            if (!url || !/^https?:\/\//.test(url)) {
                return {__err: `封面(${s.key})未返回有效地址`, __fatal: true};
            }
            out[s.key] = url;
        }
        return {ok: true, urls: out};
    })(%s, %s)""" % (json.dumps(items), "true" if is_horiz else "false")
    try:
        res = page.ev(js, timeout=45)
    except Exception as e:
        raise DirectError(f"上传封面时页面连接失败:{e}", fatal=True)
    if not isinstance(res, dict) or not res.get("ok"):
        err = (res or {}).get("__err") if isinstance(res, dict) else f"上传封面返回异常:{str(res)[:100]}"
        fatal = bool((res or {}).get("__fatal")) if isinstance(res, dict) else True
        raise DirectError(str(err), fatal=fatal)
    urls = res.get("urls") or {}
    for req_k in ("main", "v34", "w235", "square"):
        if not urls.get(req_k):
            raise DirectError(f"缺少封面({req_k})地址，已拦截不发", fatal=True)
    return urls


def parse_sched_bj(sched_at: str) -> tuple[str, str]:
    """校验北京时间 'YYYY-MM-DD HH:MM'（必须在未来 30 分钟 ~ 7 天内），返回 (unix秒字符串, 'YYYY-MM-DD HH:MM:00')。"""
    s = (sched_at or "").strip()
    if len(s) == 16:
        s_full = s + ":00"
    elif len(s) == 19:
        s_full = s
    else:
        raise DirectError(f"定时时间格式不对:{sched_at!r}")
    dt = datetime.strptime(s_full, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ)
    now = bj_now()
    if dt <= now + timedelta(minutes=30):
        raise DirectError(f"定时时间 {s_full} 离现在不足 30 分钟（企鹅号要求至少提前 30 分钟），已拦截不发")
    if dt > now + timedelta(days=7):
        raise DirectError(f"定时时间 {s_full} 超过 7 天上限，已拦截不发")
    return str(int(dt.timestamp())), s_full


def build_payload(
    title: str,
    vid: str,
    dur_hms: str,
    cover_urls: dict[str, str],
    *,
    is_horiz: bool = False,
    sched_at: str = "",
) -> dict:
    """组装与企鹅号前端 4664 + 78671 完全一致的 batchSave / batchPublish 请求体。"""
    clean_t = (title or "").strip()
    if not clean_t:
        raise DirectError("视频标题为空")
    if not vid:
        raise DirectError("缺少视频 vid")
    for k in ("main", "v34", "w235", "square"):
        if not cover_urls.get(k):
            raise DirectError(f"缺少 {k} 封面地址")

    size_key = "640360" if is_horiz else "7201280"
    layout = "h" if is_horiz else "v"
    ext_base = json.dumps({
        "plugin_cover": cover_urls["w235"],
        "plugin_cover_imgurlsrc": "custom",
        "plugin_cover_square": cover_urls["square"],
        "plugin_cover_square_imgurlsrc": "custom",
        "plugin_cover_vertical": cover_urls["v34"],
        "plugin_cover_vertical_imgurlsrc": "custom",
        "video_content_customization_checked": False,
    }, ensure_ascii=False)
    imgurl_ext = json.dumps({"1": cover_urls["main"], size_key: cover_urls["main"], "layout": layout}, ensure_ascii=False)
    self_declare = json.dumps({"id": 0, "desc": "作者声明：无需标注"}, ensure_ascii=False)
    aigc_info = json.dumps({
        vid: {"id": vid, "resource_type": "video", "can_modify": 1, "aigc_user_statement": 2},
    }, ensure_ascii=False)
    content_html = (
        f'<p><iframe allowfullscreen="" f="no" frameborder="0" height="270" '
        f'src="//v.qq.com/iframe/preview.html?vid={vid}&amp;width=480&amp;height=270&amp;auto=0" '
        f'type="video" width="480"></iframe></p>'
    )
    video_json = json.dumps(
        {"vid": vid, "desc": "", "title": clean_t, "type": "video", "duration": dur_hms or "00:00:00", "img": {}},
        ensure_ascii=False,
    )

    vid_item = {
        "title": clean_t, "desc": "", "tags": "", "newcat": "", "newsubcat": "",
        "user_original": 0, "om_activity_id": "", "event_id": "", "event_name": "",
        "activity_scene_id": 0, "hotBreak": False, "isHowto": "0", "howtoInfo": "",
        "public_benefit_flag": 0, "public_benefit_title": "", "public_benefit_link": "",
        "commercialization_source": "", "ext_base": ext_base,
        "caimaiInfo": "", "payInfo": "", "daihuoInfo": "",
        "self_declare": self_declare, "resource_aigc_mark_info": aigc_info,
        "parent_article_id": "", "vid": vid,
        "imgurlsrc": "custom", "imgurl": cover_urls["main"], "imgurl_ext": imgurl_ext,
        "img_ext": "", "needpub": 1, "source": 0, "sub_source": 0,
    }
    art_item = dict(vid_item)
    art_item.update({
        "type": "56", "atype": 56, "articleId": "",
        "content": content_html, "video": video_json,
    })
    if sched_at:
        ts_str, fmt_str = parse_sched_bj(sched_at)
        art_item["scheduleTime"] = ts_str
        art_item["schedulePublishTime"] = fmt_str

    return {
        "title": "", "title2": "", "tag": "", "video": "", "cover_type": 1,
        "imgurl_ext": "[]", "category_id": "", "content": "", "orignal": 0,
        "user_original": 0, "music": "", "activity": "",
        "apply_olympic_flag": 0, "apply_push_flag": 0, "apply_reward_flag": 0,
        "reward_flag": 0, "survey_id": "", "survey_name": "",
        "type": "56", "videos": [vid_item], "articles": [art_item],
    }


def _extract_article_id(data: Any, vid: str = "") -> str:
    """从 batchSave / batchPublish 返回的 data 字段里稳妥提取真实 articleId。"""
    if isinstance(data, str):
        s = data.strip()
        if s.startswith(("{", "[")):
            try:
                data = json.loads(s)
            except ValueError:
                pass
    if isinstance(data, dict):
        if vid and isinstance(data.get(vid), str) and data.get(vid):
            return data[vid]
        for k in ("articleId", "article_id"):
            if isinstance(data.get(k), str) and data[k].strip():
                return data[k].strip()
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                for k in ("articleId", "article_id"):
                    if isinstance(item.get(k), str) and item[k].strip():
                        return item[k].strip()
    return ""


def submit_one(page: cdp.Page, payload: dict, mode: str = "draft") -> str:
    """在企鹅号页面内调 publishService.batchSave（存草稿）或 batchPublish（立即/定时发布）。
    只有明确收到 response.code === 0 且拿到真实 articleId 才返回 articleId，否则一律抛 DirectError。"""
    if mode not in ("draft", "publish", "schedule"):
        raise DirectError(f"未知提交模式:{mode}", fatal=True)
    if mode == "schedule":
        art0 = (payload.get("articles") or [{}])[0]
        if not art0.get("scheduleTime") or not art0.get("schedulePublishTime"):
            raise DirectError("定时发布缺少 scheduleTime，已拦截不发", fatal=True)
    method = "batchSave" if mode == "draft" else "batchPublish"
    js = """(async (payload, method) => {
        const u = await window.System.import('@om-mixin/utility');
        if (!u || !u.publishService || typeof u.publishService[method] !== 'function') {
            return {__err: '页面缺少 publishService.' + method + '(企鹅号前端可能改版)', __fatal: true};
        }
        return await u.publishService[method](payload);
    })(%s, %s)""" % (json.dumps(payload, ensure_ascii=False), json.dumps(method))
    try:
        res = page.ev(js, timeout=45)
    except Exception as e:
        raise DirectError(f"提交接口调用失败:{e}", fatal=True)
    if not isinstance(res, dict):
        raise DirectError(f"接口返回异常(企鹅号可能改版):{str(res)[:100]}", fatal=True)
    if res.get("__err"):
        raise DirectError(str(res["__err"]), fatal=bool(res.get("__fatal", True)))
    resp = res.get("response") if isinstance(res.get("response"), dict) else {}
    code = resp.get("code", res.get("code"))
    if code is None or str(code) != "0":
        msg = str(resp.get("msg") or res.get("msg") or "")[:120]
        s_code = str(code)
        # 登录失效 / 接口变更 / 每日上限 → 致命熔断整批，绝不继续盲试
        fatal = s_code in ("-10403", "401", "403", "12000", "None") or ("登录" in msg) or ("上限" in msg)
        raise DirectError(f"企鹅号拒绝提交(code={s_code}):{msg or '未知错误'}", fatal=fatal)
    vid = ((payload.get("videos") or [{}])[0]).get("vid") or ""
    aid = _extract_article_id(res.get("data"), vid=vid)
    if not aid:
        raise DirectError(f"接口返回成功但未拿到 articleId(疑似接口改版)，已停下:{str(res.get('data'))[:120]}", fatal=True)
    return aid


def _is_cdp_conn_err(e: BaseException) -> bool:
    """判断是否是创作罐头调试口断线/超时（如罐头最小化、页面重载、websocket 断开）。"""
    if isinstance(e, (cdp.CdpError, OSError)):
        return True
    s = str(e)
    return any(k in s for k in ("调试口没回话", "调试口断开", "调试口超时", "页面关掉了", "页面连接失败", "初始化连接失败"))


def _vup_upload_video(
    page_box: list,
    cdp_lock: threading.Lock,
    video_path: str,
    chunk_sem: threading.Semaphore,
    stopped: Callable[[], bool],
    tripped: threading.Event,
    sess: requests.Session | None = None,
    host_loads: dict[str, int] | None = None,
    host_lock: threading.Lock | None = None,
    reconnect_fn: Callable[[], Any] | None = None,
) -> str:
    """走企鹅号网页版原装腾讯云 Vup 多线程分片通道上传视频，直接拿到网页版原生 vid：
    1) /marticlepublish/upload/omPrepareUpload（免 OpenAPI 钥匙，只要罐头登着就行）
    2) 多分片并发直传 videotranspond.3g.qq.com / videotranspondplus.3g.qq.com（按负载动态选节点，边读边算 sha1）
    3) /v2/upload/finishupload + /marticlepublish/upload/omFinishUpload（秒拿 vid，且会正常触发腾讯云转码与审核回调）"""
    fsize = os.path.getsize(video_path)
    fname = os.path.basename(video_path)
    seq = uuid.uuid4().hex

    def _ev_safe(js: str, timeout: float, label: str):
        """在 cdp_lock 下执行幂等的页面 JS 请求；若调试口瞬间断线/超时，自动唤醒罐头+重连调试口并重试 1 次。"""
        with cdp_lock:
            for attempt in range(2):
                if stopped() or tripped.is_set():
                    raise DirectStop()
                try:
                    return page_box[0].ev(js, timeout=timeout)
                except Exception as e:
                    if attempt == 0 and reconnect_fn is not None and _is_cdp_conn_err(e):
                        try:
                            reconnect_fn()
                            continue
                        except Exception as re_err:
                            raise DirectError(f"{label}连接失败(重连仍失败):{re_err}", fatal=True)
                    raise DirectError(f"{label}连接失败:{e}", fatal=True)

    prep = _ev_safe(
        """(async (p) => {
            const u = await window.System.import('@om-mixin/utility');
            if (!u || !u.request) return {__err: '页面缺少 u.request(企鹅号前端可能改版)', __fatal: true};
            return await u.request({url: '/marticlepublish/upload/omPrepareUpload', data: p});
        })(%s)""" % json.dumps({"seq": seq, "source": 10, "fileName": fname, "fileSize": fsize}, ensure_ascii=False),
        timeout=35,
        label="视频上传初始化",
    )
    if not isinstance(prep, dict) or prep.get("__err"):
        raise DirectError(str((prep or {}).get("__err") or f"omPrepareUpload 异常:{str(prep)[:100]}"), fatal=True)
    resp = prep.get("response") if isinstance(prep.get("response"), dict) else {}
    if str(resp.get("code", "")) != "0" or not isinstance(prep.get("data"), dict):
        msg = str(resp.get("msg") or "")[:100]
        raise DirectError(f"视频上传初始化失败(code={resp.get('code')}):{msg}", fatal=str(resp.get("code")) in ("-10403", "401", "None"))
    d = prep["data"]
    sid_raw = str(d.get("uploadSID") or "")
    if sid_raw.startswith("{"):
        sj = json.loads(sid_raw)
        upload_sid = f"{sj.get('modid', '')}:{sj.get('cmdid', '')}"
    else:
        upload_sid = sid_raw
    auth = {
        "seq": seq,
        "fileId": d["fileID"],
        "videoid": d["videoID"],
        "ukey": d["uKey"],
        "uploadSid": upload_sid,
        "token": d["token"],
        "extFields": d.get("extFields") or {},
        "svrToken": d.get("svrToken") or "",
        "bizId": d.get("bizid") or d.get("bizId") or "",
    }

    own_sess = sess is None
    if own_sess:
        sess = requests.Session()
        sess.trust_env = False
        adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("https://", adapter)
    if host_loads is None:
        host_loads = {h: 0 for h in _VUP_HOSTS}
    if host_lock is None:
        host_lock = threading.Lock()

    def _pick_host(exclude: str = "") -> str:
        with host_lock:
            cands = [h for h in _VUP_HOSTS if h != exclude] or list(_VUP_HOSTS)
            best = min(cands, key=lambda h: host_loads.get(h, 0))
            host_loads[best] = host_loads.get(best, 0) + 1
            return best

    def _free_host(h: str) -> None:
        with host_lock:
            host_loads[h] = max(0, host_loads.get(h, 1) - 1)

    def _post_chunk(pnum: int, data: bytes) -> dict:
        if stopped() or tripped.is_set():
            raise DirectStop()
        with chunk_sem:
            if stopped() or tripped.is_set():
                raise DirectStop()
            hdrs = {
                "Seq": auth["seq"],
                "Video-Token": auth["token"],
                "Upload-Sid": auth["uploadSid"],
                "Content-Type": "application/octet-stream",
            }
            if auth["svrToken"]:
                hdrs["Svr-Token"] = auth["svrToken"]
            qs = {"filename": auth["fileId"], "ukey": auth["ukey"], "partnum": pnum}
            last_err = None
            prev_host = ""
            for attempt in range(3):
                if stopped() or tripped.is_set():
                    raise DirectStop()
                host = _pick_host(exclude=prev_host if attempt > 0 else "")
                prev_host = host
                try:
                    r = sess.post(host + "/v2/upload/uploadpart", params=qs, headers=hdrs, data=data, timeout=120)
                    j = r.json()
                    if j.get("code") == 0 and j.get("partSha"):
                        return {"partNum": pnum, "partSha": j["partSha"]}
                    last_err = DirectError(f"分片 {pnum} 上传失败(code={j.get('code')}):{j.get('msg')}")
                except DirectStop:
                    raise
                except Exception as e:
                    last_err = DirectError(f"分片 {pnum} 网络异常:{e}")
                finally:
                    _free_host(host)
                time.sleep(0.5 * (attempt + 1))
            raise last_err or DirectError(f"分片 {pnum} 上传失败")

    h_sha1 = hashlib.sha1()
    parts_meta: list[dict] = []
    # 对齐企鹅号官方 VUP 参数（FileParallelLimit=2, ChunkParallelLimit=12）：单文件最多 6 路并发分片
    per_file_workers = 6 if fsize >= 10 * 1024 * 1024 else 3
    try:
        with ThreadPoolExecutor(per_file_workers) as cex:
            with open(video_path, "rb") as f:
                pnum = 0
                in_flight = []
                while True:
                    if stopped() or tripped.is_set():
                        raise DirectStop()
                    buf = f.read(_VUP_CHUNK)
                    if not buf:
                        break
                    h_sha1.update(buf)
                    pnum += 1
                    in_flight.append(cex.submit(_post_chunk, pnum, buf))
                    if len(in_flight) >= per_file_workers * 2:
                        parts_meta.append(in_flight.pop(0).result())
                for ft in in_flight:
                    parts_meta.append(ft.result())

        if stopped() or tripped.is_set():
            raise DirectStop()
        parts_meta.sort(key=lambda x: x["partNum"])
        hdrs_fin = {
            "Seq": auth["seq"],
            "Video-Token": auth["token"],
            "Upload-Sid": auth["uploadSid"],
            "Content-Type": "application/json;charset=utf-8",
        }
        if auth["svrToken"]:
            hdrs_fin["Svr-Token"] = auth["svrToken"]
        body_fin = {
            "bizId": auth["bizId"], "fileName": auth["fileId"],
            "uKey": auth["ukey"], "finishParts": parts_meta, "skipAudit": 1,
        }
        fin_host = _pick_host()
        try:
            r_fin = sess.post(fin_host + "/v2/upload/finishupload", headers=hdrs_fin, json=body_fin, timeout=30).json()
        finally:
            _free_host(fin_host)
        if r_fin.get("code") != 0:
            raise DirectError(f"Vup 合并分片失败(code={r_fin.get('code')}):{r_fin.get('msg')}")
    finally:
        if own_sess:
            sess.close()

    fin_om = _ev_safe(
        """(async (u_data) => {
            const u = await window.System.import('@om-mixin/utility');
            return await u.request({url: '/marticlepublish/upload/omFinishUpload', data: u_data});
        })(%s)""" % json.dumps({
            "videoID": auth["videoid"], "fileSHA": h_sha1.hexdigest(),
            "fileID": auth["fileId"], "extFields": auth["extFields"],
        }, ensure_ascii=False),
        timeout=35,
        label="视频上传完成确认(omFinishUpload)",
    )
    fresp = fin_om.get("response") if isinstance(fin_om, dict) and isinstance(fin_om.get("response"), dict) else {}
    fdata = fin_om.get("data") if isinstance(fin_om, dict) and isinstance(fin_om.get("data"), dict) else {}
    vid = str(fdata.get("vid") or "")
    if str(fresp.get("code", "")) != "0" or not vid:
        raise DirectError(f"omFinishUpload 失败(code={fresp.get('code')}):{fresp.get('msg')}")
    return vid


def run_batch(
    account: str,
    videos: list,
    *,
    mode: str = "draft",
    sched_at: str = "",
    max_workers: int = 2,
    on_one: Callable[[Any, bool, str, str], None] | None = None,
    log: Callable[[str], None] = lambda m: None,
    stopped: Callable[[], bool] = lambda: False,
    st=None,
    deps: dict | None = None,
) -> list[tuple[Any, bool, str, str]]:
    """极速直发/存草稿一批教育号视频（高考模式 + 纯正网页 Vup 多线程分片 + 大文件优先排前）：
    全程只走企鹅号网页版原装 Vup 通道（对齐官方 FileParallelLimit=2 / ChunkParallelLimit=12），
    绝不混用 OpenAPI 上传的 vid，传完 1 条立刻裁 4 图 + 提交 1 条。
    返回 [(v, ok, article_id_or_error, vid), ...]。
    熔断机制：遇掉登录 / 接口改版(fatal=True) / 连续 2 条提交失败 → 立刻停掉该批剩余视频。"""
    deps = deps or {}
    if not videos:
        return []
    if mode == "schedule":
        parse_sched_bj(sched_at)                     # 发之前先校验定时时间，不合法一条都不传

    find_target_fn = deps.get("find_target_fn", find_edu_target)
    open_page_fn = deps.get("open_page_fn", lambda t: cdp.Page(t, timeout=25))
    upload_covers_fn = deps.get("upload_covers_fn", upload_four_covers)
    submit_fn = deps.get("submit_fn", submit_one)
    probe_fn = deps.get("probe_fn", vertical.probe)
    crop_fn = deps.get("crop_fn", crop_four_covers)
    upload_video_fn = deps.get("upload_video_fn")
    auto_prep = bool(st is not None or deps.get("auto_prep"))
    ff = str(deps.get("ffmpeg_path") or (vertical.ffmpeg_path() if auto_prep else "") or "")
    pwords = st.get("api_platform_words") if st is not None else None
    text_ai = None
    vis_ai = None
    if st is not None:
        from . import aiconf
        text_ai = aiconf.text(st, str(st.get("topic_model") or "qwen-plus"))
        vis_ai = aiconf.vision(st)
    if deps.get("text_ai") is not None:
        text_ai = deps["text_ai"]
    if deps.get("vis_ai") is not None:
        vis_ai = deps["vis_ai"]

    unmin_fn = deps.get("unminimize_fn")
    if unmin_fn is None:
        from .winfix import unminimize as _unmin
        unmin_fn = _unmin

    told_min = [False]
    is_standalone = [False]

    def _wake_czgt():
        if is_standalone[0]:
            return
        try:
            if unmin_fn() and not told_min[0]:
                told_min[0] = True
                log("检测到创作罐头被最小化（最小化会让网页调试口休眠卡死），已悄悄恢复到后台窗口")
        except Exception:
            pass

    target = find_target_fn(account)
    is_standalone[0] = bool(isinstance(target, dict) and target.get("_standalone"))
    _wake_czgt()
    page_box = [open_page_fn(target)]

    def _reconnect_page():
        """在 cdp_lock 内部调用：关闭失效的调试口连接，悄悄唤醒罐头（或重启独立无头 Edge）并重新建立连接。"""
        _wake_czgt()
        try:
            page_box[0].close()
        except Exception:
            pass
        if is_standalone[0] and find_target_fn is find_edu_target:
            new_t = find_edu_target(account, restart=True)
        else:
            new_t = find_target_fn(account)
        is_standalone[0] = bool(isinstance(new_t, dict) and new_t.get("_standalone"))
        page_box[0] = open_page_fn(new_t)
        via = "独立网页" if is_standalone[0] else "创作罐头"
        log(f"  ↻ {via}调试口已自动重连（「{account}」）")
        return page_box[0]

    mode_cn = {"draft": "存草稿", "publish": "立即发布", "schedule": f"定时发布({sched_at})"}[mode]
    via_cn = "独立网页后台静默" if is_standalone[0] else "创作罐头网页"
    log(f"「{account}」极速模式开始{mode_cn}（共 {len(videos)} 条，{via_cn} + 大文件优先 + 网页 Vup 原装通道）…")

    # 按文件大小从大到小排队，防止最后一条大视频独自拖尾干等；结果按原顺序返回
    def _sz(v):
        try:
            return os.path.getsize(v.path)
        except OSError:
            return 0
    order = sorted(range(len(videos)), key=lambda i: _sz(videos[i]), reverse=True)

    chunk_sem = threading.Semaphore(12)              # 对齐企鹅号官方 ChunkParallelLimit=12
    cdp_lock = threading.Lock()
    state_lock = threading.Lock()
    host_lock = threading.Lock()
    host_loads = {h: 0 for h in _VUP_HOSTS}
    shared_sess = requests.Session()
    shared_sess.trust_env = False
    shared_sess.mount("https://", requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16))
    tripped = threading.Event()
    trip_reason = [""]
    consec_fail = [0]
    done_cnt = [0]
    results: dict[int, tuple[Any, bool, str, str]] = {}

    def _do_one(idx: int, v):
        if stopped():
            results[idx] = (v, False, "已停止", "")
            return
        if tripped.is_set():
            results[idx] = (v, False, f"前条异常已熔断停批:{trip_reason[0]}", "")
            return
        t0 = time.perf_counter()
        vid = ""
        try:
            # 0) 同步成员在看板里刚保存的 封面调整.json（含 9:16 自动联动的 3:4 与 1:1）
            if auto_prep and not deps.get("skip_reload_adjust"):
                try:
                    from .adjust import Adjustments
                    adj_now = Adjustments()
                    if getattr(v, "cover", "") and os.path.isfile(v.cover):
                        man_m = adj_now.manual(v.path, v.cover, v.title)
                        if man_m:
                            pl = dict(getattr(v, "plan", None) or {})
                            pl["manual"] = man_m
                            v.plan = pl
                    if getattr(v, "vcover", "") and os.path.isfile(v.vcover):
                        man_v = adj_now.manual(v.path, v.vcover, v.title)
                        if man_v:
                            vpl = dict(getattr(v, "vplan", None) or {})
                            vpl["manual"] = man_v
                            v.vplan = vpl
                except Exception:
                    pass

            # 1) 探测画幅并自动补齐漏做步骤（不多做一步、也不少做一步：已竖屏跳过、已查/已剪片尾跳过）
            info = probe_fn(v.path)
            if auto_prep and info.get("w") and info.get("h"):
                from . import dimcache, outrocheck, wmstore, worker_hub
                w0, h0 = int(info["w"]), int(info["h"])
                dur_f = float(info.get("dur") or 0.0)
                whub = deps.get("worker_hub") or worker_hub.active_hub()

                # 1a) 若仍是横屏/偏方，自动补转标准竖屏（已竖屏则直接跳过）
                if vertical.is_landscape(info) or vertical.is_squarish(info):
                    vert_fn = deps.get("vertical_fn")
                    cq = vertical.clamp_cq(st.get("vertical_cq", vertical.DEFAULT_CQ)) if st is not None else vertical.DEFAULT_CQ
                    new_vp = ""
                    if vert_fn is not None:
                        new_vp, _orig = vert_fn(v.path, ff, stop=stopped, keep_orig=False, cq=cq)
                    else:
                        if whub is not None:
                            wid = whub.pick_worker(account, "vertical", st)
                            if wid:
                                try:
                                    new_vp, _orig = whub.run_vertical(
                                        st, v.path, account=account, title=v.title,
                                        keep_orig=False, cq=cq, worker_id=wid,
                                    )
                                except Exception:
                                    new_vp = ""
                        if not new_vp and ff:
                            new_vp, _orig = vertical.to_vertical(v.path, ff, stop=stopped, keep_orig=False, cq=cq)
                    if new_vp and os.path.isfile(new_vp):
                        v.path = new_vp
                        dimcache.put(new_vp, 1080, 1920, dur=dur_f)
                        dimcache.save()
                        info = dict(info, w=1080, h=1920)
                        log(f"  ↻ 补转标准竖屏（{w0}×{h0} → 1080×1920）：《{v.title[:24]}》")

                # 1b) 片尾求关注：已查干净或已剪直接跳过；未查先查，命中则自动补剪（原片备份进 结尾原片/）
                if st is None or st.get("outro_check", True):
                    ou = wmstore.OUTRO.get(v.path)
                    ou_chk_fn = deps.get("outro_check_fn")
                    if ou is None and (ou_chk_fn is not None or (vis_ai is not None and getattr(vis_ai, "key", "") and ff)):
                        try:
                            if ou_chk_fn is not None:
                                ou = ou_chk_fn(v.path, ff, dur_f or 1.0, vis_ai)
                            else:
                                pre_o = None
                                if whub is not None:
                                    wid = whub.pick_worker(account, "extract_frames", st)
                                    if wid:
                                        try:
                                            _d_o, pre_o = whub.run_extract_frames(
                                                st, v.path, mode="outro", dur=dur_f or 1.0,
                                                account=account, title=v.title, worker_id=wid,
                                            )
                                        except Exception:
                                            pre_o = None
                                ou = outrocheck.check(v.path, ff, dur_f or 1.0, vis_ai, pre_frames=pre_o)
                            if ou is not None:
                                wmstore.OUTRO.put(v.path, ou)
                        except Exception:
                            ou = None
                    if ou is not None and wmstore.blocks(ou):
                        h_ou = outrocheck.hit_info(ou) or {}
                        start_s = float(h_ou.get("start") or 0.0)
                        if start_s > 0.5:
                            cut_fn = deps.get("outro_cut_fn")
                            new_cp = ""
                            new_dur = start_s
                            if cut_fn is not None:
                                new_cp, _bk, new_dur = cut_fn(v.path, start_s, ff)
                            else:
                                if whub is not None:
                                    wid = whub.pick_worker(account, "cut_outro", st)
                                    if wid:
                                        try:
                                            new_cp, _bk, new_dur = whub.run_cut_outro(
                                                st, v.path, start=start_s, account=account, title=v.title, worker_id=wid,
                                            )
                                        except Exception:
                                            new_cp = ""
                                if not new_cp and ff:
                                    new_cp, _bk, new_dur = outrocheck.cut(v.path, start_s, ff)
                            if new_cp and os.path.isfile(new_cp):
                                v.path = new_cp
                                wmstore.OUTRO.put(new_cp, {"hits": [], "cut_from": start_s})
                                dur_f = float(new_dur or start_s)
                                info = dict(info, dur=dur_f)
                                dimcache.put(new_cp, int(info.get("w") or 1080), int(info.get("h") or 1920), dur=dur_f)
                                dimcache.save()
                                log(f"  ✂ 补剪片尾求关注（从 {start_s:.1f}s 处剪，原片已留底）：《{v.title[:24]}》")

            is_horiz = bool(info.get("w") and info.get("h") and info["w"] > info["h"])
            dur_s = int(round(float(info.get("dur") or 0)))
            dur_hms = f"{dur_s // 3600:02d}:{(dur_s % 3600) // 60:02d}:{dur_s % 60:02d}"
            crops = crop_fn(v, is_horiz)

            if stopped() or tripped.is_set():
                raise DirectStop()

            # 2) 上传视频拿 vid（一律走网页版原装 Vup 通道，确保企鹅号转码与审核回调正常）
            if upload_video_fn is not None:
                vid = upload_video_fn(v.path)
            else:
                vid = _vup_upload_video(
                    page_box, cdp_lock, v.path, chunk_sem, stopped, tripped,
                    sess=shared_sess, host_loads=host_loads, host_lock=host_lock,
                    reconnect_fn=_reconnect_page,
                )

            if stopped() or tripped.is_set():
                raise DirectStop()

            # 3) 教育号标题规范补齐：已达标（无乱码/无 #话题/无外站词/≤44字）直接原样发出，否则自动整理
            if titleclean.edu_title_problems(v.title, words=pwords):
                send_title, _edu_rsns = titleclean.clean_edu_title(
                    v.title,
                    ai=text_ai,
                    words=pwords,
                    rewrite_fn=deps.get("rewrite_platform_fn"),
                    shorten_fn=deps.get("shorten_fn"),
                )
                if send_title != v.title:
                    log(f"  ✨ 补齐教育标题规范：《{v.title[:24]}》→《{send_title[:24]}》")
            else:
                send_title = v.title
            with cdp_lock:
                if stopped() or tripped.is_set():
                    raise DirectStop()
                _wake_czgt()
                # 传 4 张封面是纯幂等操作：若调试口瞬间断线/超时，自动重连一次再传（绝不重试 submit_one 以免重复发文）
                try:
                    cover_urls = upload_covers_fn(page_box[0], crops, is_horiz)
                except Exception as ce:
                    if _is_cdp_conn_err(ce):
                        _reconnect_page()
                        cover_urls = upload_covers_fn(page_box[0], crops, is_horiz)
                    else:
                        raise
                payload = build_payload(
                    send_title, vid, dur_hms, cover_urls,
                    is_horiz=is_horiz, sched_at=(sched_at if mode == "schedule" else ""),
                )
                aid = submit_fn(page_box[0], payload, mode=mode)

            with state_lock:
                consec_fail[0] = 0
                done_cnt[0] += 1
                dn = done_cnt[0]
            dt = time.perf_counter() - t0
            log(f"  ✓ [{dn}/{len(videos)}] {mode_cn}成功({dt:.1f}s)：《{send_title[:24]}》({aid})")
            results[idx] = (v, True, aid, vid)
            if on_one:
                on_one(v, True, aid, vid)
        except DirectStop:
            why = f"前条异常已熔断停批:{trip_reason[0]}" if tripped.is_set() else "已停止"
            results[idx] = (v, False, why, vid)
            if on_one:
                on_one(v, False, why, vid)
        except Exception as e:
            why = str(e)
            is_fatal = bool(getattr(e, "fatal", False))
            with state_lock:
                consec_fail[0] += 1
                if is_fatal or consec_fail[0] >= 2:
                    if not trip_reason[0]:
                        trip_reason[0] = why
                    tripped.set()
            log(f"  ✘ {mode_cn}失败：《{v.title[:24]}》—— {why}")
            if tripped.is_set():
                log(f"  ⚠ 已触发安全熔断，停止本批后续提交（原因：{trip_reason[0]}）。如企鹅号改版，请在设置里关掉「教育号极速直发」切回网页点按钮。")
            results[idx] = (v, False, why, vid)
            if on_one:
                on_one(v, False, why, vid)

    try:
        workers = max(1, min(int(max_workers or 2), 3, len(videos)))
        with ThreadPoolExecutor(workers) as ex:
            futs = [ex.submit(_do_one, i, videos[i]) for i in order]
            for f in futs:
                f.result()
    finally:
        try:
            shared_sess.close()
        except Exception:
            pass
        try:
            page_box[0].close()
        except Exception:
            pass

    return [results[i] for i in range(len(videos))]
