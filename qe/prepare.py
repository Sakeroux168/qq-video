"""在罐头里把一批视频(最多 10 条)摆到企鹅号发布页上,停在发布前 —— 发布由人点(「发布 → 全部发布」)。

每条走 5 步(用户 2026-10-14 定的,实机摸过):
  1. 上传视频(一次把这批全传上去,页面顶上每条一个小页签,标题自动 = 文件名)
  2. 上传封面(封面按钮 →「本地上传」→ 选图 →「下一步」)
  3. 裁剪封面(依次 3:4 / 9:16 / 2.35:1 / 公众号小图,每个框拖到人中间 →「完成」)
  4. 自主声明(「添加内容自主声明」→「无需标注」→「确认」)
  5. AI 生成声明(「进行补充>」→ 不勾 →「提交」,只提交这份声明)
分类不选。

红线:平时**绝不点 发布 / 定时发布 / 存草稿**。所有点击都过 _guard,带这些字的一律拒绝。
唯一例外:用户在界面上勾了「摆好后软件自己点全部发布」(2026-10-15 用户同意),走 publish_all —— 只在整批都摆好、
没有标黄时才点;点完弹出没见过的框就停下交给人。
"""
import os
import re
import time

from . import cover as C
from .cdp import CdpError, Page, find_ports, targets
from .config import bj_now

QE_HOST = "om.qq.com"
HOME_HOST = "czgts.cn"
CREATE_URL = "https://om.qq.com/main/creation/video"
FORBID = re.compile(r"发布|发表|定时|存草稿|投稿")


class Stop(Exception):
    pass


class PrepError(RuntimeError):
    pass


def _guard(text: str):
    if FORBID.search(text or ""):
        raise PrepError(f"软件不点「{text}」(只有人能点发布)")


# 发布页顶上每条视频一个小页签:<div class="item-xxx [active-xxx]"><div class="title-xxx">标题</div><div class="icon-xxx">…</div></div>
# (只认 item- 下面的 title-:右边「诊断助手」的 class 也带 title-)
TAB_SEL = '[class^="item-"] > [class^="title-"]'

# 页面里用的小工具:找看得见的元素、按字点按钮(带禁词检查);兼容企鹅号 2026-12 新旧两版视频发布页
_JS_LIB = r"""
window.__qe = {
  tabs: () => [...document.querySelectorAll('[class^="item-"] > [class^="title-"]')].filter(e => window.__qe.vis(e)),
  vis: e => !!(e && e.offsetParent !== null && e.getBoundingClientRect().width > 0),
  dlg: () => [...document.querySelectorAll('.omui-dialog')].filter(e => window.__qe.vis(e)).pop() || null,
  bad: t => /发布|发表|定时|存草稿|投稿/.test(t || ''),
  titleEl: () => {
    const inp = [...document.querySelectorAll('input.omui-input__inner')].find(
      e => window.__qe.vis(e) && (e.placeholder || '').includes('标题')
    );
    if (inp) return inp;
    return [...document.querySelectorAll('.omui-inputautogrowing__inner')].find(e => window.__qe.vis(e)) || null;
  },
  titleVal: e => {
    e = e || window.__qe.titleEl();
    if (!e) return '';
    return ((e.tagName === 'INPUT' || e.tagName === 'TEXTAREA') ? (e.value || '') : (e.innerText || '')).trim();
  },
  panel: () => {
    const t = window.__qe.titleEl();
    return (t && (t.closest('.omui-panel') || t.closest('.omui-form'))) || document.body;
  },
  coverEl: () => (
    [...document.querySelectorAll('[class*=coverWrapper]')].find(e => window.__qe.vis(e)) ||
    [...document.querySelectorAll('[class*=coverRight]')].find(e => window.__qe.vis(e)) ||
    null
  ),
  clickText: (root, sel, text) => {
    const els = [...(root || document).querySelectorAll(sel)].filter(e => window.__qe.vis(e) && (e.innerText || e.textContent || '').trim() === text);
    const e = els[els.length - 1];
    if (!e) return 'notfound';
    if (window.__qe.bad((e.innerText || '').trim())) return 'forbidden';
    e.scrollIntoView({block: 'center'}); e.click(); return 'ok';
  },
};
"""


class Runner:
    def __init__(self, log=lambda m: None, stopped=lambda: False, shot_dir: str = ""):
        self.log = log
        self.stopped = stopped
        self.shot_dir = shot_dir
        ports = find_ports()
        from . import eduweb
        self._has_eduweb = eduweb.has_any_profile()
        if not ports and not self._has_eduweb:
            from .cdp import no_port_reason
            raise PrepError(no_port_reason("没找到开着的创作罐头,先把创作罐头打开（或点「登录教育网页…」扫码用独立网页）"))
        self.port = ports[0] if ports else 0
        self._standalone = False
        self.page: Page | None = None
        self.account = ""
        self._covers_set: set[str] = set()               # 本轮由软件亲手设好封面的视频标题(防被企鹅号第1条自动封面误判跳过)
        self._fast_acts: dict[str, dict] = {}            # uid/vid -> 极速封面完整 payload，整批末复检防企鹅号异步推荐封面覆写
        self._awake_at = 0.0                             # 上次叫醒罐头的时间(最小化了任务不动,2026-10-19)
        self._told_min = False
        # A 放在单独的小哨兵里每秒看一次:主流程卡在「等罐头回话」时也照样能把窗口恢复
        # (2026-10-19 实测:只在等待的循环里看,第二次最小化白等了 95 秒)。摆完 close() 就停,平时你最小化罐头它不管
        import threading
        self._closed = threading.Event()
        threading.Thread(target=self._window_guard, daemon=True).start()

    # ---------------- 罐头最小化了任务不动(用户 2026-10-19) ----------------
    def awake(self, force: bool = False):
        """A:罐头被最小化 → 悄悄恢复成普通窗口(不抢焦点、放最后面);B:叫这个页面别「省电」(当成一直在前台)。
        最多 3 秒做一次;等东西的时候一直调。独立网页模式下无需碰创作罐头窗口。"""
        now = time.time()
        if not force and now - self._awake_at < 3:
            return
        self._awake_at = now
        if not getattr(self, "_standalone", False):
            self._unmin()
        if self.page:
            for method, params in (("Emulation.setFocusEmulationEnabled", {"enabled": True}),
                                   ("Page.setWebLifecycleState", {"state": "active"})):
                try:
                    self.page.cmd(method, params, timeout=5)
                except Exception:                        # 叫不醒也不耽误摆
                    pass

    # ---------------- 小工具 ----------------
    def _chk(self):
        if self.stopped():
            raise Stop()

    def sleep(self, s: float):
        end = time.time() + s
        while time.time() < end:
            self._chk()
            self.awake()
            time.sleep(min(0.25, max(0.0, end - time.time())))

    def ev(self, js: str, timeout: float = 20):
        self.page.ev(_JS_LIB, timeout)
        return self.page.ev(js, timeout)

    def wait(self, js: str, timeout: float, what: str):
        end = time.time() + timeout
        while time.time() < end:
            self._chk()
            self.awake()
            try:
                v = self.ev(js)
            except CdpError:
                v = None
            if v:
                return v
            time.sleep(0.2)
        raise PrepError(f"等不到{what}(等了 {int(timeout)} 秒)")

    def click_text(self, text: str, sel: str = "button", in_dialog: bool = False) -> None:
        _guard(text)
        r = self.ev(f"window.__qe.clickText({'window.__qe.dlg()' if in_dialog else 'document'}, {sel!r}, {text!r})")
        if r == "forbidden":
            raise PrepError(f"拒绝点「{text}」")
        if r != "ok":
            raise PrepError(f"页面上找不到「{text}」")

    def shot(self, name: str):
        if self.shot_dir and self.page:
            os.makedirs(self.shot_dir, exist_ok=True)
            self.page.shot(os.path.join(self.shot_dir, f"{bj_now().strftime('%H%M%S')}_{name}.jpg"))

    # ---------------- 找号、进发布页 ----------------
    def _home(self) -> Page:
        t = next((t for t in targets(self.port) if HOME_HOST in (t.get("url") or "") and t["type"] == "page"), None)
        if not t:
            raise PrepError("罐头首页没找到")
        return Page(t)

    def _account_pages(self, name: str, visible_only: bool = True) -> list[dict]:
        out = []
        for t in targets(self.port):
            if QE_HOST not in (t.get("url") or ""):
                continue
            p = None
            try:
                p = Page(t, timeout=8)
                who, w = p.ev("[(document.querySelector('[class*=usernameText]')||{}).innerText||'', innerWidth]") or ["", 0]
            except CdpError:
                continue
            finally:
                if p:
                    p.close()
            if who.strip() == name and (w > 0 or not visible_only):
                out.append(t)
        return out

    def open_account(self, name: str) -> None:
        """打开这个号的企鹅号页面：优先用独立 Edge 网页（无需创作罐头），否则回退到创作罐头。"""
        self._chk()
        from . import eduweb
        if eduweb.has_profile(name):
            t = eduweb.open_visible(name, url="https://om.qq.com/main")
            if t is not None:
                pg = None
                try:
                    pg = Page(t, timeout=15)
                    if eduweb._logged_in(pg):
                        if self.page:
                            self.page.close()
                        self.page = pg
                        pg = None
                        self.account = name
                        self._standalone = True
                        self.log(f"已打开「{name}」独立 Edge 网页（无需创作罐头）")
                        self.awake(force=True)
                        return
                except CdpError:
                    pass
                finally:
                    if pg:
                        pg.close()
            if not self.port:
                raise PrepError(f"「{name}」的独立网页登录过期了，请点教育页上方「登录教育网页…」重新扫一次码")
        if not self.port:
            from .cdp import no_port_reason
            raise PrepError(no_port_reason(f"「{name}」尚未登录独立网页，也没找到开着的创作罐头"))
        self._standalone = False
        self.awake(force=True)
        home = self._home()
        try:
            # 先看顶上已经开着的页签(用户在首页搜了别的号时,列表里就没有它了)
            r = home.ev("""((w) => { const t = [...document.querySelectorAll('.title-name')].find(e => (e.textContent||'').trim() === w);
                if (t) { (t.closest('.chrome-tab-content-wrapper') || t.parentElement).click(); t.click(); return 'tab'; }
                const e = [...document.querySelectorAll('div.name-UlOtte')].find(x => (x.textContent||'').trim() === w);
                if (!e) return 'notfound'; e.click(); return 'ok'; })(%r)""" % name)
            if r == "notfound":
                # 首页搜索框里有字(用户在搜别的号):清空了再找(真键盘删,罐头的搜索框认不了直接改值)
                box = home.ev("""(() => { const i = document.querySelector("input[placeholder='账号、手机号等']"); if (!i || !i.value) return null;
                    const b = i.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2, i.value]; })()""")
                if box:
                    self.log(f"罐头首页搜索框里是「{box[2]}」,清空了再找「{name}」")
                    home.click_xy(box[0], box[1])
                    home.cmd("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
                    home.cmd("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
                    home.key("Backspace", 8)
                    home.key("Enter", 13)
                    time.sleep(2.5)
                    r = home.ev("""((w) => { const e = [...document.querySelectorAll('div.name-UlOtte')].find(x => (x.textContent||'').trim() === w);
                        if (!e) return 'notfound'; e.click(); return 'ok'; })(%r)""" % name)
        finally:
            home.close()
        if r not in ("ok", "tab"):
            raise PrepError(f"罐头里找不到「{name}」这个号")
        end = time.time() + 30
        while time.time() < end:
            self.sleep(1)
            ts = self._account_pages(name)
            if len(ts) == 1:
                if self.page:
                    self.page.close()
                self.page = Page(ts[0])
                self.account = name
                self.awake(force=True)
                self.log(f"罐头里打开了「{name}」")
                return
            if len(ts) > 1:
                raise PrepError(f"罐头里「{name}」开着好几个页面,关掉多的再来")
        raise PrepError(f"罐头里点了「{name}」,但没看到它的企鹅号页面(是不是掉登录了?)")

    def ensure_visible(self):
        """罐头切到别的页签,这个号的页面就变成 0×0,鼠标拖不动 —— 切回来。"""
        try:
            w = self.page.ev("innerWidth")
        except CdpError:
            w = 0
        if not w:
            self.log("罐头切到别的页签了,切回来…")
            self.open_account(self.account)

    def pending_videos(self) -> list[str]:
        """发布页上还挂着的视频(上一批没发 / 人自己传的)。"""
        if "/main/creation/video" not in (self.page.ev("location.pathname") or ""):
            return []
        return self.ev("window.__qe.tabs().map(e => e.innerText.trim())") or []

    def go_create(self):
        pend = self.pending_videos()
        if pend:
            raise PrepError(f"「{self.account}」的发布页上还有 {len(pend)} 条没发的视频(比如「{pend[0][:20]}」)。"
                            "先在罐头里发掉或者关掉它们,再来")
        self.page.ev(f"location.href = {CREATE_URL!r}")
        self.page.close()
        self.page = None
        end = time.time() + 40
        while time.time() < end:
            self.sleep(1.5)
            ts = self._account_pages(self.account)
            if ts:
                self.page = Page(ts[0])
                try:
                    if self.ev("location.pathname.includes('/creation/video') && !!document.querySelector('input[type=file]')"):
                        return
                except CdpError:
                    pass
                self.page.close()
                self.page = None
        raise PrepError("发布页打不开")

    # ---------------- 1. 上传视频 ----------------
    def _click_continue_upload(self) -> bool:
        """视频超 500M 时企鹅号会弹提示框（「确认」会取消，必须点「继续上传」才会继续传）。"""
        r = self.ev("""(() => {
            const ds = [...document.querySelectorAll('.omui-dialog')].filter(e => window.__qe.vis(e));
            for (let i = ds.length - 1; i >= 0; i--) {
                const d = ds[i];
                const txt = d.innerText || '';
                if (!txt.includes('继续上传')) continue;
                const b = [...d.querySelectorAll('button')].find(x => window.__qe.vis(x) && (x.innerText || '').trim() === '继续上传');
                if (!b) continue;
                if (window.__qe.bad((b.innerText || '').trim())) return 'forbidden';
                b.scrollIntoView({block: 'center'});
                b.click();
                return 'clicked';
            }
            return '';
        })()""")
        return r == "clicked"

    def upload(self, videos) -> None:
        self.page.set_files("input[type=file]", [v.path for v in videos])
        want = [v.title for v in videos]
        self.log(f"传 {len(videos)} 条视频…")
        check_js = (
            "(() => { const w = %s; const have = window.__qe.tabs().map(e => (e.innerText||'').trim());"
            " return w.every(t => have.includes(t)); })()" % _js_list(want)
        )
        end = time.time() + 120
        while time.time() < end:
            self._chk()
            self.awake()
            try:
                if self._click_continue_upload():
                    self.log("检测到视频超 500M 提示，已自动点「继续上传」")
                    self.sleep(0.8)
                    continue
                if self.ev(check_js):
                    return
            except CdpError:
                pass
            time.sleep(0.5)
        raise PrepError("等不到每条视频的小页签出来(等了 120 秒)")

    def select_tab(self, title: str):
        # 页签上通常是原来的文件名;若新版随标题框改干净了(set_title),两个都认
        want = [title] + ([self._shown[title]] if title in getattr(self, "_shown", {}) else [])
        r = self.ev("""((ws) => { const e = window.__qe.tabs().find(e => ws.includes((e.innerText||'').trim())); if (!e) return false; e.click(); return true; })(%s)""" % _js_list(want))
        if not r:
            raise PrepError("顶上找不到这条的小页签")
        self.wait("((ws) => { const t = window.__qe.titleEl(); return !!t && ws.includes(window.__qe.titleVal(t)); })(%s)" % _js_list(want),
                  15, "切到这条")

    def wait_uploaded(self, title: str):
        """当前这条传完(新版「上传成功」 / 旧版「视频添加成功」)。大文件可能要好几分钟。"""
        end = time.time() + 30 * 60
        last = 0
        while time.time() < end:
            self._chk()
            self.awake()
            try:
                if self._click_continue_upload():
                    self.log("检测到视频超 500M 提示，已自动点「继续上传」")
                    self.sleep(0.8)
                    continue
            except CdpError:
                pass
            st = self.ev("""(() => { const box = window.__qe.panel();
                const t = (box || document.body).innerText || '';
                const ok = t.includes('视频添加成功') || t.includes('上传成功');
                return ok ? 'ok' : (t.includes('上传失败') || t.includes('添加失败') ? 'fail' : 'wait'); })()""")
            if st == "ok":
                return
            if st == "fail":
                raise PrepError("视频上传失败")
            if time.time() - last > 30:
                self.log(f"  「{title[:16]}」还在传…")
                last = time.time()
            time.sleep(0.7)
        raise PrepError("视频传了 30 分钟还没传完")

    # ---------------- 2+3. 封面 ----------------
    def _set_cover_fast(self, v) -> bool:
        """路子 B（极速直传）：本地按和预览完全一致的算法裁好 4 张 JPEG → 4 路并发上传企鹅号图库 →
        通过企鹅号前端官方 Redux/Dva action `creationVideo/updateVideo` 一次性写入 4 比例及
        frontFieldZoomImgs / imgurl_ext / imgurlsrc*，并严格三验（Redux + FormRef + 当前可见缩略图）。
        2026-12-08 修两处关键坑：
        1) 必须用 window.__qe.coverEl() 找「当前可见页签」的 coverWrapper（原 querySelector 会抓到第 1 个隐藏页签，导致第 2~10 条全写到第 1 条上并退回逐张裁剪）；
        2) 必须同步写入 frontFieldZoomImgs.normal/235 与 imgurl_ext 与全部 imgurlsrc*（企鹅号点发布时优先读 frontFieldZoomImgs.normal，不写的话会发回系统推荐的有字封面）。"""
        import base64
        import json
        from . import omcover
        has_store = self.ev("""(() => {
            const cw = window.__qe.coverEl();
            if (!cw) return false;
            const fk = Object.keys(cw).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
            if (!fk) return false;
            let cur = cw[fk], store = null;
            for (let i = 0; i < 60 && cur; i++) {
                const pr = cur.memoizedProps;
                if (pr && pr.value && pr.value.store && typeof pr.value.store.dispatch === 'function') { store = pr.value.store; break; }
                if (pr && pr.store && typeof pr.store.dispatch === 'function') { store = pr.store; break; }
                cur = cur.return;
            }
            if (!store) return false;
            const st = store.getState();
            const vl = st && st.creationVideo && st.creationVideo.videoInfoList;
            return Array.isArray(vl) && vl.length > 0;
        })()""")
        if not has_store:
            return False
        try:
            four = C.render_four_covers(v, log=self.log)
        except Exception as e:
            self.log(f"  (本地预裁封面失败:{e},改走页面裁剪)")
            return False
        payload = {k: base64.b64encode(b).decode("ascii") for k, b in four.items()}
        up_js = """(async (items, fields, url) => {
          const uploadOne = async ([key, b64]) => {
            const bin = atob(b64); const u8 = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
            const fd = new FormData();
            for (const k in fields) fd.append(k, fields[k]);
            fd.append('file', new Blob([u8], {type: 'image/jpeg'}), key + '.jpg');
            const r = await fetch(url, {method: 'POST', body: fd, credentials: 'include'});
            const txt = await r.text();
            if (r.status !== 200) throw new Error(key + ' HTTP ' + r.status);
            const j = JSON.parse(txt);
            if (String(j.code) !== '0') throw new Error(key + ' code ' + j.code);
            let u = (j.data && j.data.url && j.data.url.url) || '';
            if (!u || !u.startsWith('http')) throw new Error(key + ' no url');
            if (!u.endsWith('/0')) u = u + '/0';
            return [key, u];
          };
          try {
            const pairs = await Promise.all(Object.entries(items).map(uploadOne));
            const poster = Object.fromEntries(pairs);
            const cw = window.__qe.coverEl();
            const fk = cw && Object.keys(cw).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
            if (!fk) return {ok: false, err: 'no visible cover fiber'};
            let cur = cw[fk], store = null, formId = '', vidProp = '';
            for (let i = 0; i < 60 && cur; i++) {
              const pr = cur.memoizedProps;
              if (!formId && pr && pr.formId) formId = String(pr.formId);
              if (!vidProp && pr && pr.vid) vidProp = String(pr.vid);
              if (pr && pr.value && pr.value.store && typeof pr.value.store.dispatch === 'function') { store = pr.value.store; break; }
              if (pr && pr.store && typeof pr.store.dispatch === 'function') { store = pr.store; break; }
              cur = cur.return;
            }
            if (!store) return {ok: false, err: 'no store'};
            const cv = (store.getState() || {}).creationVideo || {};
            const vl = cv.videoInfoList || [];
            const curIdx = (typeof cv.currentIndex === 'number' && vl[cv.currentIndex] && !vl[cv.currentIndex].hide) ? cv.currentIndex : -1;
            const curItem = curIdx >= 0 ? vl[curIdx] : null;
            const byId = vl.find(x => !x.hide && (
              (formId && (x.uid === formId || x.formId === formId || x.vid === formId)) ||
              (vidProp && x.vid === vidProp)
            ));
            // 安全互锁：可见 DOM 对应的视频必须和 Redux 当前选中页签一致，绝不跨页签写串封面
            const item = byId || curItem;
            if (!item) return {ok: false, err: 'no video item'};
            if (byId && curItem && byId !== curItem) {
              return {ok: false, err: 'tab mismatch(dom=' + (byId.uid || byId.vid) + ',cur=' + (curItem.uid || curItem.vid) + ')'};
            }
            const isHoriz = (Number(item.width) && Number(item.height))
              ? Number(item.width) >= Number(item.height)
              : (item.layout === 'h');
            const sizeKey = isHoriz ? '640360' : '7201280';
            const extObj = {'1': poster.imgurl};
            extObj[sizeKey] = poster.imgurl;
            const act = {
              vid: item.vid || vidProp || undefined,
              uid: item.uid || formId || undefined,
              frontFieldUpdateFrom: 'coverEditor',
              imgurl: poster.imgurl,
              imgurlsrc: 'capture',
              imgurl_ext: JSON.stringify(extObj),
              imgVThreeToFour: poster.imgVThreeToFour,
              imgurlsrcVThreeToFour: 'capture',
              img235: poster.img235,
              imgurlsrc235: 'capture',
              imgSquare: poster.imgSquare,
              imgurlsrcSquare: 'capture',
              img_direct: isHoriz ? 0 : 1,
              diagnoseCover: poster.imgurl,
              frontFieldZoomImgs: {
                normal: poster.imgurl,
                '235': poster.img235,
              },
            };
            store.dispatch({type: 'creationVideo/updateVideo', payload: act});
            return {ok: true, poster, act, key: String(act.uid || act.vid || '')};
          } catch (e) {
            return {ok: false, err: String(e)};
          }
        })(%s, %s, %s)""" % (json.dumps(payload), json.dumps(omcover.FIELDS), json.dumps(omcover.UPLOAD))
        try:
            res = self.page.ev(up_js, timeout=45)
        except CdpError as e:
            self.log(f"  (极速直传封面超时/出错:{e},改走页面裁剪)")
            return False
        if not isinstance(res, dict) or not res.get("ok"):
            self.log(f"  (极速直传未生效:{(res or {}).get('err', '')},改走页面裁剪)")
            return False
        poster = res["poster"]
        act = res.get("act") or {}
        key = str(res.get("key") or "")
        self.sleep(0.35)
        verified = self.ev("""((want, targetKey) => {
            const cw = window.__qe.coverEl();
            if (!cw) return false;
            const fk = Object.keys(cw).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
            let cur = fk ? cw[fk] : null, sv = null, store = null;
            for (let i = 0; i < 60 && cur; i++) {
                const pr = cur.memoizedProps;
                if (!sv && pr && pr.FormRef && pr.FormRef.current) sv = pr.FormRef.current.submitValue;
                if (!store && pr && pr.value && pr.value.store && typeof pr.value.store.getState === 'function') store = pr.value.store;
                if (!store && pr && pr.store && typeof pr.store.getState === 'function') store = pr.store;
                if (sv && store) break;
                cur = cur.return;
            }
            if (!sv || !sv.poster || !store) return false;
            for (const [k, u] of Object.entries(want)) {
                if (sv.poster[k] !== u) return false;
            }
            const vl = ((store.getState() || {}).creationVideo || {}).videoInfoList || [];
            const it = vl.find(x => !x.hide && (x.uid === targetKey || x.vid === targetKey));
            if (!it) return false;
            if (it.imgurl !== want.imgurl || it.imgVThreeToFour !== want.imgVThreeToFour ||
                it.img235 !== want.img235 || it.imgSquare !== want.imgSquare) return false;
            if (it.imgurlsrc === 'system') return false;
            const z = it.frontFieldZoomImgs || {};
            if (z.normal !== want.imgurl || z['235'] !== want.img235) return false;
            const urls = new Set(Object.values(want));
            const shown = [...cw.querySelectorAll('img')].filter(i => window.__qe.vis(i) && urls.has(i.src)).length;
            return shown >= 4;
        })(%s, %s)""" % (json.dumps(poster), json.dumps(key)))
        if not verified:
            self.log("  (极速直传校验未通过,自动退回页面裁剪)")
            return False
        self._covers_set.add(v.title)
        if key and act:
            self.__dict__.setdefault("_fast_acts", {})[key] = act
        self.shot(f"极速封面_{v.title[:8]}")
        self.log("  封面:3:4、9:16、2.35:1、1:1 已按调整位置极速直传 ⚡")
        return True

    def _reverify_fast_covers(self) -> None:
        """整批摆完后花 ~50ms 复查所有极速直传的视频在 Redux 里的封面状态：
        若企鹅号后台异步生成的「智能推荐封面」在事后覆写了某条（imgurl / frontFieldZoomImgs / imgurlsrc 漂移），
        立刻重新写入咱们原本裁好的 4 比例封面，彻底杜绝发成系统推荐有字封面。"""
        acts = getattr(self, "_fast_acts", None)
        if not acts or not getattr(self, "page", None):
            return
        import json
        try:
            fixed = self.ev("""((acts) => {
                const cw = window.__qe.coverEl();
                if (!cw) return 0;
                const fk = Object.keys(cw).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
                let cur = fk ? cw[fk] : null, store = null;
                for (let i = 0; i < 60 && cur; i++) {
                    const pr = cur.memoizedProps;
                    if (pr && pr.value && pr.value.store && typeof pr.value.store.dispatch === 'function') { store = pr.value.store; break; }
                    if (pr && pr.store && typeof pr.store.dispatch === 'function') { store = pr.store; break; }
                    cur = cur.return;
                }
                if (!store) return 0;
                const vl = ((store.getState() || {}).creationVideo || {}).videoInfoList || [];
                let n = 0;
                for (const [k, act] of Object.entries(acts)) {
                    const it = vl.find(x => !x.hide && (x.uid === k || x.vid === k));
                    if (!it) continue;
                    const z = it.frontFieldZoomImgs || {};
                    const isHoriz = (Number(it.width) && Number(it.height))
                        ? Number(it.width) >= Number(it.height)
                        : (it.layout === 'h');
                    const sizeKey = isHoriz ? '640360' : '7201280';
                    const wantDirect = isHoriz ? 0 : 1;
                    const extObj = {'1': act.imgurl};
                    extObj[sizeKey] = act.imgurl;
                    const wantExt = JSON.stringify(extObj);
                    const ok = (
                        it.imgurl === act.imgurl &&
                        it.imgVThreeToFour === act.imgVThreeToFour &&
                        it.img235 === act.img235 &&
                        it.imgSquare === act.imgSquare &&
                        it.imgurlsrc === 'capture' &&
                        it.img_direct === wantDirect &&
                        z.normal === act.imgurl &&
                        z['235'] === act.img235
                    );
                    if (!ok) {
                        const patch = Object.assign({}, act, {
                            uid: it.uid || act.uid,
                            vid: it.vid || act.vid,
                            img_direct: wantDirect,
                            imgurl_ext: wantExt,
                        });
                        store.dispatch({type: 'creationVideo/updateVideo', payload: patch});
                        n++;
                    }
                }
                return n;
            })(%s)""" % json.dumps(acts))
            if fixed:
                self.sleep(0.35)
                self.log(f"  (整批复检发现 {fixed} 条封面被企鹅号后台异步改回推荐封面，已自动纠回自定义封面)")
        except Exception:
            pass

    def set_cover(self, v):
        if not C.exists(v.cover):
            raise PrepError("没有封面图")
        if self._cover_done(v.title):
            self.log("  封面已经设好了,跳过")
            return
        if self._set_cover_fast(v):
            return
        upfile = C.upload_file(v.cover)
        vfile = C.upload_file(v.vcover) if getattr(v, "vcover", "") and C.exists(v.vcover) else ""
        if upfile != v.cover:
            self.log("  封面图太小,放大了再传(会有点糊,最好让员工出大一点的图)")
        first = vfile or upfile                             # 竖的比例在前(3:4 先来):有竖图就先传竖图
        r = self.ev("""(() => {
            const cw = window.__qe.coverEl() || window.__qe.panel();
            const b = [...cw.querySelectorAll('button[class*=commonThumb]')].find(e => window.__qe.vis(e));
            if (b) { b.scrollIntoView({block:'center'}); b.click(); return 'ok'; }
            const rpl = [...cw.querySelectorAll('.omui-thumb__action span, button')].find(
                e => /更换|替换|修改|重新/.test((e.innerText||'').trim())
            );
            if (rpl) { rpl.scrollIntoView({block:'center'}); rpl.click(); return 'ok'; }
            return 'no';
        })()""")
        if r != "ok":
            raise PrepError("找不到封面按钮")
        self.wait("(() => { const d = window.__qe.dlg(); return d && d.innerText.includes('本地上传'); })()", 15, "封面弹框")
        self.click_text("本地上传", sel="*", in_dialog=True)
        self.wait("(() => [...document.querySelectorAll('input[type=file]')].some(i => (i.accept||'').includes('image') && i.closest('.omui-dialog') && window.__qe.vis(i.closest('.omui-dialog'))))()", 8, "封面上传框")
        idx = self.ev("""[...document.querySelectorAll('input[type=file]')].findIndex(i => (i.accept||'').includes('image') && i.closest('.omui-dialog') && window.__qe.vis(i.closest('.omui-dialog')))""")
        if idx is None or idx < 0:
            raise PrepError("封面弹框里找不到传图片的地方")
        small0 = self._small_count()
        self.page.set_files("input[type=file]", [first], index=int(idx))
        end = time.time() + 60
        while True:
            self.sleep(0.3)
            st = self.ev("""((n0) => { if ((document.body.innerText.match(/封面图尺寸过小/g) || []).length > n0) return 'small';
                const d = window.__qe.dlg(); return d && [...d.querySelectorAll('button')].some(b => window.__qe.vis(b) && b.innerText.trim() === '下一步') ? 'ok' : ''; })(%d)""" % small0)
            if st == "ok":
                break
            if st == "small":
                raise PrepError("企鹅号说封面图尺寸太小")
            if time.time() > end:
                raise PrepError("等不到封面图传上去(60 秒)")
        self.click_text("下一步", in_dialog=True)
        self.wait("(() => { const d = window.__qe.dlg(); return d && !!d.querySelector('ezimage-cropper'); })()", 20, "裁剪页")
        self.sleep(0.5)
        iw, ih = C.image_size(upfile)
        # 2.35:1 下面有「标题区域」:大头照挪框也躲不开 → 这一个比例「更换当前封面」换成专用图(脸在标题区上面),后面的比例再换回原图
        wide = ""
        if C.needs_wide(iw, ih, v.plan):
            try:
                wide = C.wide_cover(v.cover, v.plan, log=self.log)
            except Exception as e:                         # 没 Key / 接口不通:退回切头顶(能躲多少躲多少)
                self.log(f"  ⚠ AI 扩图没成({e}),2.35:1 改成切掉一点头顶")
                v.plan = dict(v.plan, no_ai=True, ai235=False)
        cur = first
        done = []
        for _step in range(8):
            self._chk()
            info = self.ev("""(() => { const c = window.__qe.dlg().querySelector('ezimage-cropper'); const s = c && c.shadowRoot; if (!s) return null;
                const on = s.querySelector('.preview__option-item.radio-checked'); const cv = s.querySelector('.canvas-container');
                const r = cv.getBoundingClientRect();
                return {tag: on ? ((on.querySelector('.preview__img-tag')||{}).innerText||'').trim() : '', label: on ? ((on.querySelector('label')||{}).innerText||'').trim() : '',
                        canvas: {left: r.left, top: r.top, width: r.width, height: r.height}}; })()""")
            if not info:
                raise PrepError("裁剪框读不出来")
            ratio = C.ratio_of(info["tag"])
            # 这个比例用哪张图:2.35:1 要专用图就用专用图;竖的比例有竖图用竖图;别的用横图
            if ratio >= 2 and wide:
                want, plan = wide, None
            elif ratio < 1 and vfile:
                want, plan = vfile, v.vplan
            else:
                want, plan = upfile, v.plan
            if want != cur:
                # 「更换当前封面」只换这一个比例;企鹅号会把后面的比例「优先同步最新更换的封面图」,所以 cur 跟着变
                self._replace_current(want)
                cur = want
                self.log("  2.35:1:换成 AI 扩的专用图(脸在标题区上面)" if want == wide else
                         ("  竖的比例换成竖屏图" if want == vfile else "  换回横图"))
                info["canvas"] = self.ev("""(() => { const r = window.__qe.dlg().querySelector('ezimage-cropper').shadowRoot.querySelector('.canvas-container').getBoundingClientRect();
                    return {left: r.left, top: r.top, width: r.width, height: r.height}; })()""")
            if want != wide:                                   # 专用图就是 2.35:1,框正好是整张图,不用拖
                iw, ih = C.image_size(want)
                x0, y0, x1, y1 = C.box_drag(info["canvas"], iw, ih, ratio, plan)
                if abs(x1 - x0) > 1 or abs(y1 - y0) > 1:
                    self.page.drag(x0, y0, x1, y1)
                    self.sleep(0.25)
            done.append(info["tag"] or "?")
            self.shot(f"裁剪_{info['tag'].replace(':', 'x')}_{v.title[:8]}")
            last = self.ev("(() => [...window.__qe.dlg().querySelectorAll('button')].some(b => window.__qe.vis(b) && b.innerText.trim() === '完成'))()")
            if last:
                self.click_text("完成", in_dialog=True)
                break
            self.click_text("下一步", in_dialog=True)
            self.wait("((t) => { const s = window.__qe.dlg().querySelector('ezimage-cropper').shadowRoot; const on = s.querySelector('.preview__option-item.radio-checked');"
                      " return on && ((on.querySelector('.preview__img-tag')||{}).innerText||'').trim() !== t; })(%r)" % info["tag"], 10, "下一个比例")
            self.sleep(0.35)
        else:
            raise PrepError("裁剪一直没到「完成」")
        self.wait("!window.__qe.dlg()", 90, "封面裁好(弹框关掉)")
        # 每个号裁剪的比例不一样多(测试号只有 3:4、9:16;家长研习空间还有 2.35:1、公众号小图):裁过的比例都要在封面那一栏里出现
        self.wait("((tags) => { const p = window.__qe.panel(); const t = (p || document.body).innerText || '';"
                  " return tags.every(x => !x || t.includes(x)); })(%s)"
                  % _js_list([x for x in done if x != "?"]), 30, "封面出现在页面上")
        self._covers_set.add(v.title)
        self.log(f"  封面:{'竖的比例用竖屏图,' if vfile else ''}{'、'.join(done)} 都对好了")

    def _replace_current(self, file: str):
        """裁剪页上「更换当前封面」:只给当前这个比例换一张图(本地上传 → 下一步 → 回到裁剪页)。
        弹出来的是另一个封面框(它和裁剪框同时开着,用「没有裁剪器、有本地上传」认它)。
        第二次换的时候「本地上传」里还留着上次那张图、没有上传框:鼠标悬停在图上点「移除」图标再传。"""
        NEST = ("[...document.querySelectorAll('.omui-dialog')].filter(e => window.__qe.vis(e) && !e.querySelector('ezimage-cropper')"
                " && (e.innerText||'').includes('本地上传')).pop()")
        r = self.ev("""(() => { const s = window.__qe.dlg().querySelector('ezimage-cropper').shadowRoot;
            const b = [...s.querySelectorAll('button')].find(b => b.innerText.trim() === '更换当前封面'); if (!b) return 'no'; b.click(); return 'ok'; })()""")
        if r != "ok":
            raise PrepError("裁剪页上找不到「更换当前封面」")
        self.wait(f"!!({NEST})", 20, "换封面的弹框")
        self.ev(f"""(() => {{ const d = {NEST}; const t = [...d.querySelectorAll('li,div,span')].find(e => e.children.length === 0 && e.textContent.trim() === '本地上传'); if (t) t.click(); }})()""")
        self.sleep(1.2)
        has_input = f"(() => {{ const d = {NEST}; return !!d && [...d.querySelectorAll('input[type=file]')].some(i => (i.accept||'').includes('image')); }})()"
        if not self.ev(has_input):
            pt = self.ev(f"""(() => {{ const d = {NEST}; const i = [...d.querySelectorAll('img')].filter(e => window.__qe.vis(e)).pop(); if (!i) return null;
                const b = i.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; }})()""")
            if pt:
                self.page.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pt[0], "y": pt[1]})
                self.sleep(0.6)
            ic = self.ev(f"""(() => {{ const d = {NEST}; const x = [...d.querySelectorAll('.omui-icon-remove')].filter(e => window.__qe.vis(e)).pop();
                if (!x) return null; const b = x.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; }})()""")
            if not ic:
                raise PrepError("换封面时上一张图移除不掉(找不到移除图标)")
            self.page.click_xy(ic[0], ic[1])                   # 只认真鼠标点(JS 点没反应)
            self.wait(has_input, 10, "上一张图移除掉")
        idx = self.ev(f"""(() => {{ const d = {NEST}; return [...document.querySelectorAll('input[type=file]')].findIndex(i => (i.accept||'').includes('image') && d.contains(i)); }})()""")
        if idx is None or idx < 0:
            raise PrepError("换封面的弹框里找不到传图片的地方")
        small0 = self._small_count()
        self.page.set_files("input[type=file]", [file], index=int(idx))
        end = time.time() + 60
        while True:
            self.sleep(0.6)
            st = self.ev(f"""(() => {{ if ((document.body.innerText.match(/封面图尺寸过小/g) || []).length > {small0}) return 'small'; const d = {NEST};
                return d && !d.innerText.includes('上传图片') && [...d.querySelectorAll('button')].some(b => window.__qe.vis(b) && b.innerText.trim() === '下一步') ? 'ok' : ''; }})()""")
            if st == "ok":
                break
            if st == "small":
                raise PrepError("企鹅号说换的封面图尺寸太小")
            if time.time() > end:
                raise PrepError("换的封面图 60 秒没传上去")
        self.ev(f"""(() => {{ const d = {NEST}; [...d.querySelectorAll('button')].find(b => window.__qe.vis(b) && b.innerText.trim() === '下一步').click(); }})()""")
        self.wait(f"!({NEST}) && !!window.__qe.dlg() && !!window.__qe.dlg().querySelector('ezimage-cropper')", 20, "回到裁剪页")
        self.sleep(1.2)

    def _small_count(self) -> int:
        """页面上现在有几条「封面图尺寸过小」(提示会留一会儿:只认传完以后新冒出来的)。"""
        return int(self.ev("(document.body.innerText.match(/封面图尺寸过小/g) || []).length") or 0)

    def _cover_done(self, title: str = "") -> bool:
        """这条的封面已经由咱们设过了(防止第 1 条被企鹅号「智能推荐封面图」塞入同一张默认帧而误判跳过)。"""
        if title and title in self._covers_set:
            return True
        return bool(self.ev("""(() => {
            const cw = window.__qe.coverEl(); if (!cw) return false;
            const plus = [...cw.querySelectorAll('button[class*=commonThumb]')].some(
              e => window.__qe.vis(e) && (e.classList.contains('omui-button--add') || !e.querySelector('img'))
            );
            if (plus || !(cw.innerText || '').includes('3:4')) return false;
            const uniq = new Set([...cw.querySelectorAll('img')].filter(i => window.__qe.vis(i) && /^https?:/.test(i.src || '')).map(i => i.src));
            // 企鹅号「智能推荐封面图」会把 4 个框全填成同一个 URL(uniq.size <= 1)，这种绝不算已设好！
            return uniq.size >= 2;
        })()"""))

    # ---------------- 4. 自主声明 ----------------
    def _has_inline_decl(self) -> bool:
        return bool(self.ev("""(() => {
            const p = window.__qe.panel();
            return [...p.querySelectorAll('[role="radiogroup"] [role="radio"]')].some(
              e => window.__qe.vis(e) && (e.innerText || '').trim() === '无需标注'
            );
        })()"""))

    def set_declaration(self):
        # 2026-12 新版企鹅号：自主声明（含AI生成内容选项）已直接平铺在表单内，无需弹窗
        if self._has_inline_decl():
            done = self.ev("""(() => {
                const p = window.__qe.panel();
                const el = [...p.querySelectorAll('[role="radiogroup"] [role="radio"]')].find(
                  e => window.__qe.vis(e) && (e.innerText || '').trim() === '无需标注'
                );
                if (!el) return 'no';
                if (el.getAttribute('aria-checked') === 'true') return 'ok';
                el.scrollIntoView({block: 'center'});
                el.click();
                return 'clicked';
            })()""")
            if done == "ok":
                return
            if done != "clicked":
                raise PrepError("页内自主声明里找不到「无需标注」")
            self.sleep(0.3)
            ok = self.ev("""(() => {
                const p = window.__qe.panel();
                const el = [...p.querySelectorAll('[role="radiogroup"] [role="radio"]')].find(
                  e => window.__qe.vis(e) && (e.innerText || '').trim() === '无需标注'
                );
                return !!(el && el.getAttribute('aria-checked') === 'true');
            })()""")
            if not ok:
                raise PrepError("页内自主声明「无需标注」没选上")
            return
        if self._form_text_has("作者声明：无需标注"):
            return
        self.click_text("添加内容自主声明")
        self.wait("(() => { const d = window.__qe.dlg(); return d && d.innerText.includes('发布内容自主声明') && d.innerText.includes('个人观点'); })()",
                  20, "自主声明弹框里的选项")        # 选项是后加载的,弹框先出来、选项转一会儿圈
        r = self.ev("""(() => { const d = window.__qe.dlg(); const l = [...d.querySelectorAll('label,span,div')].reverse().find(e => (e.innerText||'').trim() === '无需标注');
            if (!l) return 'no'; l.click(); return 'ok'; })()""")
        if r != "ok":
            raise PrepError("自主声明里找不到「无需标注」")
        self.sleep(0.4)
        self.click_text("确认", in_dialog=True)
        self.wait("!window.__qe.dlg()", 10, "自主声明弹框关掉")
        if not self._form_text_has("作者声明：无需标注"):
            raise PrepError("自主声明没设上")

    # ---------------- 5. AI 生成声明 ----------------
    def set_ai_declaration(self):
        if self._form_text_has("已完成AI生成素材声明"):
            return
        # 2026-12 新版企鹅号：「含AI生成内容」已并入页内自主声明单选组，选了「无需标注」即代表非 AI，不再有「进行补充」弹窗
        if self._has_inline_decl():
            return
        r = self.ev("""(() => { const a = [...document.querySelectorAll('a')].find(e => window.__qe.vis(e) && (e.innerText||'').trim().startsWith('进行补充'));
            if (!a) return 'no'; a.scrollIntoView({block:'center'}); a.click(); return 'ok'; })()""")
        if r != "ok":
            self.log("  (这条没有「AI生成声明」要补)")
            return
        self.wait("(() => { const d = window.__qe.dlg(); return d && d.innerText.startsWith('AI生成声明'); })()", 10, "AI生成声明弹框")
        # 弹框里的「提交」只提交这份声明(不勾 = 没有 AI 生成的素材),不是发布
        r = self.ev("""(() => { const d = window.__qe.dlg(); if (!d.innerText.startsWith('AI生成声明')) return 'wrong';
            const b = [...d.querySelectorAll('button')].find(b => window.__qe.vis(b) && b.innerText.trim() === '提交'); if (!b) return 'no'; b.click(); return 'ok'; })()""")
        if r != "ok":
            raise PrepError("AI生成声明弹框里找不到「提交」")
        self.wait("!window.__qe.dlg()", 10, "AI生成声明弹框关掉")
        self.wait("(() => document.body.innerText.includes('已完成AI生成素材声明'))()", 10, "AI生成声明完成")

    def _form_text_has(self, s: str) -> bool:
        return bool(self.ev("""((s) => [...document.querySelectorAll('*')].some(e => window.__qe.vis(e) && e.children.length === 0 && (e.innerText||'').includes(s)))(%r)""" % s))

    # ---------------- 一批 ----------------
    def set_title(self, new: str, orig: str = "") -> None:
        """把当前这条的标题改成 new(兼容新版 <input> 和旧版 contenteditable:真鼠标点进去、Ctrl+A、打字)。
        用户 2026-10-18:标题里的乱码尾巴 / @ 那段删掉再发(教育号不改员工的文件名,在罐头里改)。"""
        xy = self.ev("""(() => { const t = window.__qe.titleEl();
            if (!t || !(t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return null;
            t.scrollIntoView({block: 'center'}); const b = t.getBoundingClientRect();
            return [b.left + Math.min(20, b.width / 2), b.top + b.height / 2]; })()""")
        if not xy:
            raise PrepError("找不到标题框")
        self.page.click_xy(*xy)
        self.sleep(0.15)
        for typ in ("keyDown", "keyUp"):
            self.page.cmd("Input.dispatchKeyEvent", {"type": typ, "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
        self.page.cmd("Input.insertText", {"text": new})
        self.sleep(0.2)
        self.page.key("Tab", 9)                          # 离开标题框,让页面记下来
        self.sleep(0.2)
        got = self.ev("window.__qe.titleVal()")
        if got != new:
            raise PrepError(f"标题没改上(要「{new}」,框里是「{got}」)")
        if orig:
            self.__dict__.setdefault("_shown", {})[orig] = new     # 页签上还是原名,select_tab 要认新标题

    def _prepare_one(self, v) -> tuple[bool, str]:
        """这条:切过去、(按需等传完)、封面、自主声明、AI 声明。返回 (成没成, 说明)。"""
        self._chk()
        self.ensure_visible()
        self.log(f"「{v.title[:24]}」")
        try:
            if getattr(self, "page", None) is not None:
                try:
                    if self._click_continue_upload():
                        self.log("检测到视频超 500M 提示，已自动点「继续上传」")
                        self.sleep(0.5)
                except CdpError:
                    pass
            self.select_tab(v.title)
            if not getattr(self, "_skip_upload_wait", False):
                self.wait_uploaded(v.title)
            elif getattr(self, "page", None) is not None:
                # 边传视频边提前填封面：只等封面区域挂出来即可（一般 <0.2 秒），不傻等视频 100% 传完
                self.wait("!!window.__qe.coverEl()", 10, "封面区加载")
        except Stop:
            raise
        except (PrepError, CdpError) as e:
            self.shot(f"出错_{v.title[:8]}")
            self._close_dialog()
            self.log(f"  ✘ {e}")
            return False, str(e)
        # 用户:封面没传上去时以前把后面的自主声明、AI 补充也跳过了 —— 每一步各管各的,前面不成后面照样做
        errs = []
        from .titleclean import clean
        new = clean(v.title)                            # 乱码尾巴 / @ 那段:罐头里删掉(文件名不动)
        steps = ([("标题", lambda: self.set_title(new, v.title))] if new else []) + [
            ("封面", lambda: self.set_cover(v)), ("自主声明", self.set_declaration), ("AI生成声明", self.set_ai_declaration)]
        for what, step in steps:
            try:
                step()
            except Stop:
                raise
            except (PrepError, CdpError) as e:
                self.shot(f"出错_{what}_{v.title[:8]}")
                self._close_dialog()
                errs.append(f"{what}:{e}")
                self.log(f"  ✘ {what}:{e}")
        if errs:
            return False, ";".join(errs) + "。没弄好的那几步在罐头里手动补一下"
        self.log("  封面与声明已先填好（等视频传完）" if getattr(self, "_skip_upload_wait", False) else "  摆好了")
        return True, ""

    def _wait_one_uploaded(self, v) -> tuple[bool, str]:
        """第 2 轮收尾：切回这条确认视频真正「上传成功」。返回 (成没成, 说明)。"""
        self._chk()
        self.ensure_visible()
        try:
            self.select_tab(v.title)
            self.wait_uploaded(v.title)
            self.log(f"「{v.title[:24]}」视频传完，摆好了")
            return True, ""
        except Stop:
            raise
        except (PrepError, CdpError) as e:
            self.shot(f"出错_上传_{v.title[:8]}")
            self._close_dialog()
            self.log(f"  ✘ 「{v.title[:24]}」{e}")
            return False, str(e)

    def prepare_batch(self, account: str, videos, on_one=lambda v, ok, why: None, retry: bool = False) -> list[tuple]:
        """把这批摆到「account」的发布页上。每条做完调 on_one(视频, 成没成, 说明)。返回 [(视频, 成没成, 说明)]。
        2026-12-09 并行加速：真机页面下先趁视频后台上传时一口气把所有条的标题/封面/自主声明提前填好，
        再统一等所有视频「上传成功」，最后复检全部极速封面（防上传完成瞬间企鹅号推荐封面顶掉）。
        retry = 没摆好的整批弄完以后原地再弄一次(定时发布没人看着,2026-10-17 用户定:再试一次,还不行就跳过)。"""
        self.open_account(account)
        pend = self.pending_videos()
        if pend and sorted(pend) == sorted(v.title for v in videos):
            self.log("发布页上已经传着这一批,接着往下做(不重新传)")
        else:
            self.go_create()
            self.upload(videos)
        self._fast_acts = {}
        res = {}
        parallel_fill = getattr(self, "page", None) is not None
        if parallel_fill:
            # 第 1 轮：趁视频正在后台上传，提前把每条的标题/封面/自主声明都填好
            self._skip_upload_wait = True
            try:
                for v in videos:
                    res[id(v)] = self._prepare_one(v)
            finally:
                self._skip_upload_wait = False
            # 第 2 轮：确认每条视频都真正「上传成功」（第 1 轮已填好的条，上传完后才报 on_one 成功）
            for v in videos:
                ok1, why1 = res[id(v)]
                if ok1:
                    ok2, why2 = self._wait_one_uploaded(v)
                    res[id(v)] = (ok2, why2)
                    if ok2 or not retry:
                        on_one(v, ok2, why2)
                else:
                    if not retry:
                        on_one(v, ok1, why1)
        else:
            for v in videos:
                ok, why = self._prepare_one(v)
                res[id(v)] = (ok, why)
                if ok or not retry:
                    on_one(v, ok, why)
        if retry:
            for v in videos:
                if not res[id(v)][0]:
                    self.log(f"「{v.title[:24]}」没摆好,再试一次…")
                    res[id(v)] = self._prepare_one(v)
                    on_one(v, *res[id(v)])
        if parallel_fill and getattr(self, "_fast_acts", None):
            self.sleep(0.5)
        self._reverify_fast_covers()
        return [(v, *res[id(v)]) for v in videos]

    # ---------------- 定时发布:没摆好的关掉(页签 × →「放弃编辑」),不发它 ----------------
    def discard(self, titles: list[str]) -> None:
        """这几条的小页签关掉、在罐头弹的框里点「放弃编辑」:不发、视频文件不动(下次还能再摆)。
        页签上的 × 要真鼠标点(JS click 不认)。关不掉就抛 PrepError(这时候不能点「全部发布」,不然会把半成品发出去)。"""
        for t in titles:
            self._chk()
            self.ensure_visible()
            if t not in self.pending_videos():
                continue
            # 只有选中的那个页签才显示 ×(.omui-icon-close),2026-12 新版还要求鼠标悬停到页签上才把绿勾切换成 × → 先切过去、移开再悬停
            self.select_tab(t)
            self.page.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 10, "y": 10})
            self.sleep(0.15)
            tab_xy = self.ev("""((w) => { const e = window.__qe.tabs().find(e => (e.innerText||'').trim() === w); if (!e) return null;
                const it = e.parentElement; it.scrollIntoView({block: 'nearest', inline: 'nearest'});
                const r = it.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })(%r)""" % t)
            if tab_xy:
                self.page.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": tab_xy[0], "y": tab_xy[1]})
                self.sleep(0.3)
            xy = self.ev("""((w) => { const e = window.__qe.tabs().find(e => (e.innerText||'').trim() === w); if (!e) return null;
                const it = e.parentElement; it.scrollIntoView({block: 'nearest', inline: 'nearest'});
                const x = it.querySelector('.omui-icon-close'); if (!x || !window.__qe.vis(x)) return null;
                const r = x.getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })(%r)""" % t)
            if not xy:
                raise PrepError(f"「{t[:20]}」的小页签上找不到关掉的 ×")
            self.page.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": xy[0], "y": xy[1]})
            self.sleep(0.25)
            self.page.click_xy(xy[0], xy[1])
            # 兼容旧版(「放弃编辑」+标题+「确认」)与 2026-12 新版(「操作提示」+「当前视频未保存为草稿，是否确认删除？」+「确认/存草稿」)
            # (都不动硬盘上的视频文件，绝不点「存草稿」)。认准对话框才点「确认」
            self.wait("((w) => { const d = window.__qe.dlg(); const s = d ? (d.innerText || '') : ''; return (s.includes('放弃编辑') && s.includes(w)) || (s.includes('未保存为草稿') && s.includes('确认删除')); })(%r)" % t,
                      10, "放弃编辑/删除确认框")
            r = self.ev("""((w) => { const d = window.__qe.dlg(); const s = d.innerText || '';
                const h = ((d.querySelector('.omui-dialog-header') || {}).innerText || '').trim();
                const okOld = h === '放弃编辑' && s.includes(w);
                const okNew = s.includes('未保存为草稿') && s.includes('确认删除');
                if (!okOld && !okNew) return 'wrong';
                const b = [...d.querySelectorAll('button')].find(b => window.__qe.vis(b) && (b.innerText||'').trim() === '确认');
                if (!b) return 'no'; b.click(); return 'ok'; })(%r)""" % t)
            if r != "ok":
                self._close_dialog()
                raise PrepError(f"关「{t[:20]}」的确认框不对劲({r}),没点")
            self.wait("((w) => !window.__qe.tabs().some(e => (e.innerText||'').trim() === w))(%r)" % t, 15, f"「{t[:20]}」的页签关掉")
            self.log(f"  没摆好的「{t[:20]}」关掉了(放弃编辑,没发)")

    # ---------------- 软件自己点「全部发布」(用户 2026-10-15 同意,要在界面上勾选才会做) ----------------
    def publish_all(self, titles: list[str]) -> str:
        """这批都摆好了:鼠标移到「发布」上 → 弹出「全部发布 / 单条发布」→ 点「全部发布」(只有一条时没有菜单,直接点「发布」)。
        点完等发布页上这批视频的小页签都没了 = 发出去了。返回 "ok";
        弹出没见过的框 / 报错 / 等不到结果:抛 PrepError(一个字都不再点,交给人看)。"""
        self.ensure_visible()
        pend = self.pending_videos()
        if sorted(pend) != sorted(titles):
            raise PrepError(f"发布页上的视频和这批对不上(页面上 {len(pend)} 条,这批 {len(titles)} 条),不敢点发布")
        if self.ev("!!window.__qe.dlg()"):
            raise PrepError("发布页上还开着弹框,不敢点发布")
        btn = self.ev("""(() => { const b = [...document.querySelectorAll('button')].filter(e => window.__qe.vis(e) && e.innerText.trim() === '发布').pop();
            if (!b) return null; b.scrollIntoView({block: 'nearest'}); const x = b.getBoundingClientRect(); return [x.left + x.width / 2, x.top + x.height / 2]; })()""")
        if not btn:
            raise PrepError("找不到「发布」按钮")
        for dx in (-30, -10, 0):                        # 鼠标慢慢移上去,菜单才弹出来
            self.page.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": btn[0] + dx, "y": btn[1]})
            self.sleep(0.15)
        self.sleep(0.4)
        menu = self.ev("""(() => { const b = [...document.querySelectorAll('button.tool_batch_publish,button')].find(e => window.__qe.vis(e) && e.innerText.trim() === '全部发布');
            if (!b) return null; const x = b.getBoundingClientRect(); return [x.left + x.width / 2, x.top + x.height / 2]; })()""")
        if len(titles) > 1 and not menu:
            raise PrepError("鼠标移到「发布」上没弹出「全部发布」")
        n_msg0 = len(self.ev("document.body.innerText") or "")
        if menu:
            self.log(f"点「全部发布」({len(titles)} 条)")
            self.page.click_xy(menu[0], menu[1])
        else:
            self.log("只有 1 条:点「发布」")
            self.page.click_xy(btn[0], btn[1])
        end = time.time() + 180
        while time.time() < end:
            self.sleep(1.5)
            try:
                left = self.pending_videos()
                path = self.page.ev("location.pathname")
                dlg = self.ev("(() => { const d = window.__qe.dlg(); return d ? (d.innerText || '').replace(/\\s+/g, ' ').slice(0, 120) : ''; })()")
                err = self.ev("""[...document.querySelectorAll('[class*=message],[class*=toast],[class*=notice]')].filter(e => window.__qe.vis(e))
                    .map(e => (e.innerText || '').trim()).filter(t => /失败|错误|不能|未通过|请/.test(t)).slice(0, 2).join(' / ')""")
            except CdpError:
                continue                                # 页面在跳转
            if dlg:
                raise PrepError(f"点完发布弹出了一个框,软件不认识,停下来了(请你看一眼):{dlg}")
            if err:
                raise PrepError(f"点完发布页面上提示:{err}")
            if "login" in (path or "").lower() or "passport" in (path or "").lower():
                raise PrepError("点完发布页面跳到了登录页(掉登录了?),不知道发没发出去,请你去后台看一眼")
            if not left or "/creation/video" not in (path or ""):
                self.log("这批发出去了")
                return "ok"
        raise PrepError("点完发布 3 分钟还没看到发出去(发布页上视频还在),请你看一眼")

    # ---------------- 软件自己点「全部定时发布」(用户 2026-10-17 同意:摆好一批就定时,到点企鹅号自己发,电脑能关) ----------------
    def schedule_all(self, titles: list[str], when, confirm: bool = True) -> str:
        """这批都摆好了:鼠标移到「定时发布」上 →「全部定时发布」(只有一条时直接点「定时发布」)→ 选时间 →
        核对框里「本文章将于 X年X月X日 X时X分 发布」和要的一样 → 点「确定」→ 等发布页上这批的小页签都没了。返回 "ok"。
        when = 北京时间的 datetime(企鹅号把定时框里的时间当北京时间,不换算,见 sched_local)。
        confirm=False:填好、核对完点「取消」(测试用,什么都不会发)。对不上 / 弹出不认识的框:点「取消」抛 PrepError。"""
        from datetime import timedelta
        if when <= bj_now().replace(tzinfo=None) + timedelta(minutes=10):   # 定在过去 / 太近:企鹅号会一定上就直接发(2026-10-17 吃过亏)
            raise PrepError(f"定时 {when:%m-%d %H:%M}(北京时间)离现在不到 10 分钟或者已经过了,不定(不然会马上发出去)")
        self.ensure_visible()
        pend = self.pending_videos()
        if sorted(pend) != sorted(titles):
            raise PrepError(f"发布页上的视频和这批对不上(页面上 {len(pend)} 条,这批 {len(titles)} 条),不敢点定时发布")
        if self.ev("!!window.__qe.dlg()"):
            raise PrepError("发布页上还开着弹框,不敢点定时发布")
        btn = self.ev("""(() => { const b = [...document.querySelectorAll('button')].filter(e => window.__qe.vis(e) && e.innerText.trim() === '定时发布').pop();
            if (!b) return null; b.scrollIntoView({block: 'nearest'}); const x = b.getBoundingClientRect(); return [x.left + x.width / 2, x.top + x.height / 2]; })()""")
        if not btn:
            if self._has_inline_sched():
                return self._schedule_all_inline(titles, when, confirm=confirm)
            raise PrepError("找不到「定时发布」按钮或开关")
        for dx in (-30, -10, 0):                        # 鼠标慢慢移上去,菜单才弹出来(和「发布」一样)
            self.page.cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": btn[0] + dx, "y": btn[1]})
            self.sleep(0.3)
        self.sleep(0.8)
        menu = self.ev("""(() => { const b = [...document.querySelectorAll('button')].find(e => window.__qe.vis(e) && e.innerText.trim() === '全部定时发布');
            if (!b) return null; const x = b.getBoundingClientRect(); return [x.left + x.width / 2, x.top + x.height / 2]; })()""")
        if len(titles) > 1 and not menu:
            raise PrepError("鼠标移到「定时发布」上没弹出「全部定时发布」")
        self.page.click_xy(*(menu or btn))
        self.wait("(() => { const d = window.__qe.dlg(); return d && (d.querySelector('.omui-dialog-header') || {}).innerText === '定时发布' "
                  "&& d.innerText.includes('选择发布时间'); })()", 10, "「定时发布」选时间的框")
        try:
            self._set_sched_time(when)
            want = when.strftime("%Y-%m-%d %H:%M")
            got, desc = self.ev("""(() => { const d = window.__qe.dlg(); const i = d.querySelector('.omui-datepicker-input input');
                const s = [...d.querySelectorAll('div')].find(e => window.__qe.vis(e) && e.children.length === 0 && (e.innerText||'').startsWith('本文章将于'));
                return [i ? i.value : '', s ? s.innerText.trim() : '']; })()""") or ["", ""]
            nums = [int(x) for x in re.findall(r"\d+", desc)]
            if got != want or nums != [when.year, when.month, when.day, when.hour, when.minute]:
                raise PrepError(f"定时时间没填对(要 {want},框里是「{got}」「{desc}」)")
            self.log(f"定时时间填好了:{desc}")
        except Exception:
            self._cancel_sched()
            raise
        if not confirm:
            self._cancel_sched()
            return "checked"
        r = self.ev("""(() => { const d = window.__qe.dlg(); if ((d.querySelector('.omui-dialog-header') || {}).innerText !== '定时发布') return 'wrong';
            const b = [...d.querySelectorAll('button.omui-button--primary')].find(b => window.__qe.vis(b) && b.innerText.trim() === '确定' && !b.classList.contains('omui-time-confirm'));
            if (!b) return 'no'; b.click(); return 'ok'; })()""")
        if r != "ok":
            self._cancel_sched()
            raise PrepError("定时发布的框里找不到「确定」")
        self.log(f"点了「{'全部定时发布' if menu else '定时发布'}」的确定({len(titles)} 条,{want})")
        t0 = time.time()
        end, back = t0 + 180, False
        while time.time() < end:
            time.sleep(1.5)                             # 已经点了确定:这时候点「停」也等它定完(不然定上了却没记,下次会再摆一遍)
            # 用户 2026-10-17:点完确定「定时发布」按钮会一直转圈,其实等 10 秒点罐头左上角的 ← 回退就定上了 →
            # 等 12 秒还在发布页就回退(history.back() = 点 ←;页面里那个「返回」链接页面滚下去就看不见了,不靠它)
            if not back and time.time() - t0 > 12:
                try:
                    if "/creation/video" in (self.page.ev("location.pathname") or ""):
                        self.log("定时发布一直在转圈,等了 12 秒,点 ← 回退")
                        self.page.ev("history.back()")
                        back = True
                        continue
                except CdpError:
                    pass
            try:
                left = self.pending_videos()
                path = self.page.ev("location.pathname")
                dlg = self.ev("(() => { const d = window.__qe.dlg(); return d ? (d.innerText || '').replace(/\\s+/g, ' ').slice(0, 120) : ''; })()")
                err = self.ev("""[...document.querySelectorAll('[class*=message],[class*=toast],[class*=notice]')].filter(e => window.__qe.vis(e))
                    .map(e => (e.innerText || '').trim()).filter(t => /失败|错误|不能|未通过|请/.test(t)).slice(0, 2).join(' / ')""")
            except CdpError:
                continue
            if dlg:
                raise PrepError(f"点完定时发布弹出了一个框,软件不认识,停下来了(请你看一眼):{dlg}")
            if err:
                raise PrepError(f"点完定时发布页面上提示:{err}")
            if "login" in (path or "").lower() or "passport" in (path or "").lower():
                raise PrepError("点完定时发布页面跳到了登录页(掉登录了?),不知道定上没有,请你去后台看一眼")
            if not left or "/creation/video" not in (path or ""):
                self.log("这批定时发布定好了")
                return "ok"
        raise PrepError("点完定时发布 3 分钟还没看到结果(发布页上视频还在),请你看一眼")

    def _has_inline_sched(self) -> bool:
        return bool(self.ev("""(() => {
            const p = window.__qe.panel();
            return [...p.querySelectorAll('.omui-form__group')].some(
              e => window.__qe.vis(e) && (e.innerText || '').trim().startsWith('定时发布') && !!e.querySelector('.omui-switch')
            );
        })()"""))

    def _toggle_inline_sched(self, want_on: bool) -> None:
        r = self.ev(f"""(() => {{
            const p = window.__qe.panel();
            const g = [...p.querySelectorAll('.omui-form__group')].find(
              e => window.__qe.vis(e) && (e.innerText || '').trim().startsWith('定时发布')
            );
            const sw = g && g.querySelector('.omui-switch');
            if (!sw) return 'no';
            sw.scrollIntoView({{block: 'center'}});
            const on = sw.className.includes('is--active') || sw.className.includes('checked');
            if (on === {'true' if want_on else 'false'}) return 'ok';
            sw.click();
            return 'clicked';
        }})()""")
        if r == "no":
            raise PrepError("表单里找不到「定时发布」开关")
        if r == "clicked":
            self.sleep(0.25)

    def _schedule_all_inline(self, titles: list[str], when, confirm: bool = True) -> str:
        """2026-12 新版企鹅号定时发布：每条视频各自在「更多设置 → 定时发布」打开开关并选定同一时间，
        逐条核对准确无误后，再点底部「发布 → 全部发布」一起提交定时。"""
        want = when.strftime("%Y-%m-%d %H:%M")
        touched: list[str] = []
        try:
            for t in titles:
                self._chk()
                self.ensure_visible()
                self.select_tab(t)
                self._toggle_inline_sched(True)
                touched.append(t)
                self.wait("""(() => {
                    const p = window.__qe.panel();
                    const g = [...p.querySelectorAll('.omui-form__group')].find(
                      e => window.__qe.vis(e) && (e.innerText || '').trim().startsWith('定时发布')
                    );
                    return !!(g && g.querySelector('.omui-datepicker-input input'));
                })()""", 8, "「定时发布」时间输入框")
                self._set_sched_time(when, in_dialog=False)
                got = self.ev("""(() => {
                    const p = window.__qe.panel();
                    const g = [...p.querySelectorAll('.omui-form__group')].find(
                      e => window.__qe.vis(e) && (e.innerText || '').trim().startsWith('定时发布')
                    );
                    const i = g && g.querySelector('.omui-datepicker-input input');
                    return i ? (i.value || '').trim() : '';
                })()""")
                if got != want:
                    raise PrepError(f"「{t[:18]}」定时时间没填对(要 {want},框里是「{got}」)")
            self.log(f"这批 {len(titles)} 条的定时时间都已填好并核对无误:{want}")
        except Exception:
            for t in touched:
                try:
                    self.select_tab(t)
                    self._toggle_inline_sched(False)
                except Exception:
                    pass
            raise
        if not confirm:
            for t in touched:
                try:
                    self.select_tab(t)
                    self._toggle_inline_sched(False)
                except Exception:
                    pass
            return "checked"
        # 二次核对：确保最后切回提交前无弹框，再走底部「发布 → 全部发布」提交本批定时
        return self.publish_all(titles)

    def _set_sched_time(self, when, in_dialog: bool = True):
        """在「定时发布」框(或新版页内开关)里选日期、选时间(2026-10-17 / 2026-12-07 实测):
        点时间输入框 → 弹出选时间的小框(日历 + 时:分 +「清空 / 确定」),常开在窗口下边看不见 →
        小框里的东西都用网页里的点击(不用真鼠标)。点日期会把时间变回 00:00,所以先点日期;
        再点「时:分」弹出两列:小时 00~23、分钟 00/05/…/55(5 分钟一档),选好点它的「确定」,最后点小框的「确定」。"""
        if when.minute % 5:
            raise PrepError(f"定时只能选 5 分钟一档(00、05 … 55),{when.strftime('%H:%M')} 不行")
        panel = "[...document.querySelectorAll('.omui-datepicker-input-ragePanelWrap')].find(e => window.__qe.vis(e))"

        def tap(js_el: str, what: str):
            """在小框里找元素(js_el 里能用 w = 小框),发 mousedown / mouseup / click。"""
            r = self.ev(f"""(() => {{ const w = {panel}; if (!w) return 'closed'; const e = ({js_el}); if (!e) return 'no';
                for (const t of ['mousedown', 'mouseup', 'click']) e.dispatchEvent(new MouseEvent(t, {{bubbles: true, cancelable: true, view: window}}));
                return 'ok'; }})()""")
            if r != "ok":
                raise PrepError(f"选时间的小框{'关了' if r == 'closed' else '里找不到' + what}")
            self.sleep(0.18)

        if in_dialog:
            inp_js = """(() => { const i = window.__qe.dlg().querySelector('.omui-datepicker-input input'); if (!i) return null;
                const b = i.getBoundingClientRect(); return [b.left + b.width / 2, b.top + b.height / 2]; })()"""
        else:
            inp_js = """(() => {
                const p = window.__qe.panel();
                const g = [...p.querySelectorAll('.omui-form__group')].find(
                  e => window.__qe.vis(e) && (e.innerText || '').trim().startsWith('定时发布')
                );
                const i = g && g.querySelector('.omui-datepicker-input input');
                if (!i) return null;
                i.scrollIntoView({block: 'center'});
                const b = i.getBoundingClientRect();
                return [b.left + b.width / 2, b.top + b.height / 2];
            })()"""
        inp = self.ev(inp_js)
        if not inp:
            raise PrepError("定时发布里找不到时间输入框")
        self.page.click_xy(*inp)
        self.wait(f"!!{panel}", 5, "选时间的小框")
        self.sleep(0.3)
        for _ in range(3):                              # 翻到要的月份(只能选 7 天以内,最多翻一次)
            ym = self.ev(f"(() => {{ const w = {panel}; return w ? ((w.querySelector('.curr-date') || {{}}).innerText || '') : ''; }})()") or ""
            n = [int(x) for x in re.findall(r"\d+", ym)]
            if n == [when.year, when.month]:
                break
            nav = "next-m" if (n and (n[0], n[1]) < (when.year, when.month)) else "prev-m"
            tap(f"w.querySelector('.omui-calendar-nav.{nav}')", "翻月份的箭头")
        else:
            raise PrepError(f"选时间的小框翻不到 {when.year}年{when.month}月")
        # 日期(7 天以内,同一个数字在日历上不会有两个能点的:上个月的都过去了)
        tap(f"""[...w.querySelectorAll('.omui-calendar-table tbody td span')]
            .find(s => (s.innerText || '').trim() === '{when.day}' && !s.classList.contains('no-drop'))""", f" {when.month}月{when.day}日(只能选 7 天以内)")
        want_d = when.strftime("%Y-%m-%d")
        got_d = self.ev(f"(() => {{ const w = {panel}; const i = w && w.querySelector('.omui-time-precision-item__date input'); return i ? i.value : ''; }})()")
        if got_d != want_d:
            raise PrepError(f"日历里点了 {when.day} 号,日期是「{got_d}」不是 {want_d}")
        # 时:分
        tap("w.querySelector('.omui-timepicker-input')", "「时:分」")
        tp = "[...document.querySelectorAll('.omui-timepicker-panel')].find(e => window.__qe.vis(e))"
        self.wait(f"!!{tp}", 5, "选小时分钟的下拉")
        for col, val in ((0, f"{when.hour:02d}"), (1, f"{when.minute:02d}")):
            r = self.ev(f"""(() => {{ const p = {tp}; const sel = p.querySelectorAll('.omui-timepicker-panel-select')[{col}]; if (!sel) return 'nocol';
                const o = [...sel.querySelectorAll('li, [class*=option]')].find(e => e.children.length === 0 && (e.innerText || '').trim() === '{val}');
                if (!o) return 'no'; o.scrollIntoView({{block: 'nearest'}});
                for (const t of ['mousedown', 'mouseup', 'click']) o.dispatchEvent(new MouseEvent(t, {{bubbles: true, cancelable: true, view: window}}));
                return 'ok'; }})()""")
            if r != "ok":
                raise PrepError(f"选{'小时' if col == 0 else '分钟'}的那列里找不到「{val}」")
            self.sleep(0.3)
        r = self.ev(f"""(() => {{ const p = {tp}; const b = p && p.querySelector('.omui-timepicker-panel-confirm'); if (!b) return 'no';
            const x = b.querySelector('button, a, span') || b; if ((b.innerText || '').trim() !== '确定') return 'text';
            for (const t of ['mousedown', 'mouseup', 'click']) x.dispatchEvent(new MouseEvent(t, {{bubbles: true, cancelable: true, view: window}}));
            return 'ok'; }})()""")
        if r != "ok":
            raise PrepError("选小时分钟的下拉里找不到「确定」")
        self.sleep(0.5)
        hm = when.strftime("%H:%M")
        got = self.ev(f"(() => {{ const w = {panel}; const i = w && w.querySelector('.omui-timepicker-input'); return i ? i.value : 'closed'; }})()")
        if got != hm:
            raise PrepError(f"「时:分」没选上(要 {hm},是 {got})")
        # 小框自己的「确定」(只是把时间填进框里,不是定时发布框的确定)
        tap("[...w.querySelectorAll('button.omui-time-confirm')].find(b => (b.innerText || '').trim() === '确定')", "「确定」")
        self.sleep(0.4)

    def _cancel_sched(self):
        """定时发布的框:关掉选时间的小框,点「取消」。"""
        try:
            self.page.key("Escape", 27)
            self.sleep(0.4)
            self.ev("""(() => { const d = window.__qe.dlg(); if (!d) return;
                const b = [...d.querySelectorAll('button')].find(b => window.__qe.vis(b) && b.innerText.trim() === '取消'); if (b) b.click(); })()""")
            self.sleep(0.6)
        except Exception:
            pass

    def _close_dialog(self):
        """出错时把开着的弹框都关掉(点「取消」或右上角 ×,不点别的按钮)。换封面框和裁剪框可能同时开着,一个个关。"""
        for _ in range(4):
            try:
                left = self.ev("""(() => { const ds = [...document.querySelectorAll('.omui-dialog')].filter(e => window.__qe.vis(e)); if (!ds.length) return 0;
                    const d = ds.find(e => !e.querySelector('ezimage-cropper')) || ds[ds.length - 1];
                    const b = [...d.querySelectorAll('button')].find(b => window.__qe.vis(b) && b.innerText.trim() === '取消');
                    if (b) b.click(); else { const x = d.querySelector('.omui-dialog__close,[class*=close]'); if (x) x.click(); }
                    return ds.length; })()""")
            except Exception:
                return
            if not left:
                return
            self.sleep(0.8)

    def _unmin(self):
        try:
            from .winfix import unminimize
            if unminimize() and not self._told_min:
                self._told_min = True
                self.log("罐头被最小化了(最小化会让它停住),软件把它恢复了,放在别的窗口后面,不挡你")
        except Exception:
            pass

    def _window_guard(self):
        while not self._closed.wait(1.0):
            self._unmin()

    def close(self):
        closed = getattr(self, "_closed", None)
        if closed is not None:
            closed.set()                                 # 哨兵收工
        if self.page:
            self.page.close()
            self.page = None


def sched_local(bj: str):
    """「2026-10-18 09:00」(北京时间)→ 填进罐头定时框的时间:**就是北京时间,不换算**。
    2026-10-17 教训:以为定时框按电脑时钟(这台电脑是美国时间),把北京 10-18 09:00 换成了 10-17 18:00 去填,
    企鹅号把 18:00 当北京时间、已经过了 → 一定上就直接发了(后台显示「发布于 10-17 18:00:00」)。
    定时框的默认值 / 日历是按电脑时钟画的,但企鹅号收到的时间是当北京时间算的。"""
    from datetime import datetime
    return datetime.strptime(bj, "%Y-%m-%d %H:%M")


def _js_list(items) -> str:
    import json
    return json.dumps(list(items), ensure_ascii=False)
