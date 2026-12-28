import base64
import json
import os
import queue
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, Error as BrowserError, TimeoutError as BrowserTimeout

URLS = {
    "douyin": "https://creator.douyin.com/creator-micro/content/upload",
    "xhs": "https://creator.xiaohongshu.com/publish/publish?target=video",
}
IMAGE_URLS = {
    "xhs": "https://creator.xiaohongshu.com/publish/publish?target=image",
}
CHALLENGE = 'iframe[src*="captcha" i],iframe[src*="verify" i],[id*="captcha" i],[class*="captcha" i],[class*="geetest" i],[class*="verify-slider" i]'
LOGIN = re.compile("扫码登录|登录后使用|手机号登录|短信登录|登录已失效|请先登录|^登录$")
PUBLISH_RE = re.compile(r"^发\s*布$")
GUIDE_BTN_RE = re.compile(r"^(我知道了|知道了|跳过|稍后再说|暂不开启|下一步)$")
DANGER_DIALOG_RE = re.compile(r"离开|放弃|删除|暂存|取消发布|退出登录|确定发布")
BUSY_STATUS_RE = re.compile(r"^(正在)?(视频)?(上传中|转码中|处理中|解析中|校验中)(\.{0,3}|\s*\d{1,3}%)?$")


class Stop(Exception):
    pass


def normalize_text(text):
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    return "\n".join(line.rstrip() for line in text.strip().split("\n")).strip()


def save_debug_screenshot(page, info, tag="error"):
    debug_dir = info.get("debug_dir")
    if not debug_dir:
        return ""
    try:
        folder = Path(debug_dir)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        safe_tag = re.sub(r"[^a-z0-9_-]+", "_", str(tag).lower()).strip("_") or "error"
        name = f"{safe_tag}_{int(time.time())}.png"
        target = folder / name
        page.screenshot(path=str(target), timeout=3000)
        info["screenshot"] = name
        # Keep only the latest 30 debug screenshots to avoid unbounded disk growth.
        existing = sorted(folder.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in existing[30:]:
            stale.unlink(missing_ok=True)
        return name
    except Exception:
        return ""


def visible(locator):
    try:
        return locator.filter(visible=True).first.is_visible()
    except BrowserError as exc:
        if "Frame was detached" in str(exc):
            return False
        raise


def dismiss_guides(page):
    """Safely dismiss creator onboarding tooltips/popovers without touching dangerous dialogs."""
    try:
        candidates = page.locator("button:visible, [role=button]:visible, .d-button:visible, .semi-button:visible")
        for i in range(min(candidates.count(), 40)):
            btn = candidates.nth(i)
            try:
                if not btn.is_visible():
                    continue
                text = (btn.inner_text(timeout=300) or "").strip()
                if not GUIDE_BTN_RE.fullmatch(text):
                    continue
                container_text = btn.evaluate("""e => {
                    let cur = e.parentElement;
                    for (let i = 0; i < 5 && cur; i++, cur = cur.parentElement) {
                        const cls = String(cur.className || '');
                        if (/popover|modal|dialog|guide|tour|tooltip|tip|popup|pk/i.test(cls) || cur.getAttribute('role') === 'dialog') {
                            return (cur.innerText || '').slice(0, 300);
                        }
                    }
                    return (e.parentElement?.innerText || '').slice(0, 200);
                }""")
                if DANGER_DIALOG_RE.search(container_text or ""):
                    continue
                btn.click(timeout=1000)
                page.wait_for_timeout(200)
            except BrowserError:
                continue
    except BrowserError:
        pass


def dismiss_topic_popup(page, editor=None):
    """Close hashtag autocomplete dropdowns so they do not cover the publish bar or settings."""
    try:
        page.keyboard.press("Escape")
    except BrowserError:
        pass
    try:
        if editor is not None and editor.count() == 1:
            editor.evaluate("e => e.blur && e.blur()")
        page.evaluate("() => document.activeElement && document.activeElement.blur && document.activeElement.blur()")
    except BrowserError:
        pass
    # Click an inert whitespace coordinate near top-left if safe, avoiding interactive elements.
    try:
        safe = page.evaluate("""() => {
            for (const [x, y] of [[240, 20], [10, 10], [720, 16]]) {
                const el = document.elementFromPoint(x, y);
                if (el && !el.closest('a,button,input,textarea,[role=button],[contenteditable=true]')) {
                    return [x, y];
                }
            }
            return null;
        }""")
        if safe:
            page.mouse.click(safe[0], safe[1])
    except BrowserError:
        pass


def find_busy_upload_text(page):
    """Return visible active upload/transcode status text, ignoring hidden DOM and advisory tooltips."""
    try:
        texts = page.evaluate("""() => {
            const out = [];
            for (const el of document.querySelectorAll('*')) {
                if (el.children.length > 1) continue;
                const t = (el.innerText || '').trim();
                if (!t || t.length > 40) continue;
                if (!/(上传中|转码中|处理中|解析中|校验中)/.test(t)) continue;
                const s = getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) continue;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                // Exclude advisory/instructional popovers (e.g. Douyin's permanent "如作品还在上传中，请勿关闭页面").
                const parentText = (el.parentElement?.innerText || '').trim();
                if (/如作品还在上传中|请勿关闭页面|点击发布后/.test(t) || /如作品还在上传中|请勿关闭页面|点击发布后/.test(parentText)) continue;
                out.push(t);
            }
            return out;
        }""")
        for item in texts or []:
            if BUSY_STATUS_RE.fullmatch(item) or (
                len(item) <= 20
                and re.search(r"(正在)?(视频)?(上传中|转码中|处理中|解析中|校验中)", item)
                and not re.search(r"如果|如作品|请勿|建议|说明", item)
            ):
                return item
    except BrowserError:
        pass
    return ""


def _cdp_find_xhs_publish_button(page):
    """Locate the XHS closed-shadow-DOM publish button via CDP DOM inspection."""
    host = page.locator("xhs-publish-btn").first
    if not host.count():
        return None
    try:
        host_info = host.evaluate("""e => {
            const r = e.getBoundingClientRect();
            const s = getComputedStyle(e);
            return {
                visible: r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden',
                isPublish: e.getAttribute('is-publish'),
                submitText: (e.getAttribute('submit-text') || '').trim(),
                submitDisabled: e.getAttribute('submit-disabled'),
                submitLoading: e.getAttribute('submit-loading'),
            };
        }""")
    except BrowserError:
        return None
    if not host_info or not host_info.get("visible"):
        return dict(mode="xhs-shadow", count=1, visible=False, enabled=False, box=None)
    if host_info.get("isPublish") == "false":
        return dict(mode="xhs-shadow", count=0, visible=False, enabled=False, box=None)
    if host_info.get("submitText") and not PUBLISH_RE.fullmatch(host_info["submitText"]):
        return dict(mode="xhs-shadow", count=0, visible=False, enabled=False, box=None)
    host_enabled = host_info.get("submitDisabled") != "true" and host_info.get("submitLoading") != "true"

    # Inspect closed shadow root via CDP to get the exact inner <button> box and enabled state.
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        doc = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})

        def find_host(node):
            if node.get("nodeName") == "XHS-PUBLISH-BTN":
                return node
            for k in ("children", "shadowRoots"):
                for ch in node.get(k, []):
                    got = find_host(ch)
                    if got:
                        return got
            return None

        def collect_text(node):
            if node.get("nodeType") == 3:
                return node.get("nodeValue") or ""
            parts = []
            for k in ("children", "shadowRoots"):
                for ch in node.get(k, []):
                    parts.append(collect_text(ch))
            return "".join(parts)

        def find_buttons(node, acc):
            if node.get("nodeName") == "BUTTON":
                text = collect_text(node).strip()
                if PUBLISH_RE.fullmatch(text):
                    acc.append(node)
            for k in ("children", "shadowRoots"):
                for ch in node.get(k, []):
                    find_buttons(ch, acc)

        host_node = find_host(doc["root"])
        if not host_node:
            return dict(mode="xhs-shadow", count=0, visible=False, enabled=False, box=None)
        matches = []
        find_buttons(host_node, matches)
        if len(matches) != 1:
            return dict(mode="xhs-shadow", count=len(matches), visible=False, enabled=False, box=None)
        btn = matches[0]
        raw_attrs = btn.get("attributes") or []
        attrs = dict(zip(raw_attrs[0::2], raw_attrs[1::2]))
        btn_disabled = (
            "disabled" in attrs
            or attrs.get("aria-disabled") == "true"
            or attrs.get("aria-busy") == "true"
            or "disabled" in attrs.get("class", "")
        )
        bm = cdp.send("DOM.getBoxModel", {"backendNodeId": btn["backendNodeId"]})
        border = bm["model"]["border"]
        xs = border[0::2]
        ys = border[1::2]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        w, h = x1 - x0, y1 - y0
        return dict(
            mode="xhs-shadow",
            count=1,
            visible=w > 0 and h > 0,
            enabled=host_enabled and not btn_disabled,
            box=(x0, y0, w, h),
        )
    except Exception:
        return dict(mode="xhs-shadow", count=0, visible=False, enabled=False, box=None)
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass


def locate_publish_button(page):
    """Locate publish button across regular DOM (Douyin/tests) and XHS closed shadow DOM."""
    role_btn = page.get_by_role("button", name=PUBLISH_RE)
    count = role_btn.count()
    if count == 1:
        vis = role_btn.is_visible()
        en = role_btn.is_enabled() if vis else False
        return dict(mode="role", count=1, visible=vis, enabled=en, locator=role_btn, box=None)
    if count > 1:
        vis_btns = role_btn.filter(visible=True)
        vc = vis_btns.count()
        if vc == 1:
            b = vis_btns.first
            return dict(mode="role", count=1, visible=True, enabled=b.is_enabled(), locator=b, box=None)
        return dict(mode="role", count=count, visible=vc > 0, enabled=False, locator=None, box=None)
    shadow = _cdp_find_xhs_publish_button(page)
    if shadow is not None:
        return shadow
    return dict(mode="role", count=0, visible=False, enabled=False, locator=None, box=None)


def click_publish_button(page):
    info = locate_publish_button(page)
    if info["count"] != 1 or not info["visible"] or not info["enabled"]:
        raise Stop(
            f"发布按钮不可点击 [mode={info['mode']},count={info['count']},vis={info['visible']},en={info['enabled']}]"
        )
    if info["mode"] == "role":
        info["locator"].scroll_into_view_if_needed(timeout=2000)
        info["locator"].click(timeout=5000)
        return
    # XHS closed shadow DOM button: scroll host into view, re-measure box, verify unoccluded, then mouse click.
    page.locator("xhs-publish-btn").first.scroll_into_view_if_needed(timeout=2000)
    page.wait_for_timeout(150)
    refreshed = _cdp_find_xhs_publish_button(page)
    if not refreshed or not refreshed["visible"] or not refreshed["enabled"] or not refreshed["box"]:
        raise Stop("小红书发布按钮坐标刷新失败，未点击")
    x, y, w, h = refreshed["box"]
    cx, cy = x + w / 2, y + h / 2
    hit_tag = page.evaluate("([cx, cy]) => document.elementFromPoint(cx, cy)?.tagName || ''", [cx, cy])
    if hit_tag != "XHS-PUBLISH-BTN":
        dismiss_guides(page)
        dismiss_topic_popup(page)
        page.wait_for_timeout(200)
        hit_tag = page.evaluate("([cx, cy]) => document.elementFromPoint(cx, cy)?.tagName || ''", [cx, cy])
        if hit_tag != "XHS-PUBLISH-BTN":
            raise Stop(f"发布按钮被浮层遮挡 ({hit_tag or 'none'})，未点击")
    page.mouse.click(cx, cy)


def guard(page, signing_in=False):
    if re.search(r"/(captcha|verify)(/|$)", urlsplit(page.url).path, re.I):
        raise Stop("出现人机验证，已停止")
    for frame in page.frames:
        if visible(frame.locator(CHALLENGE)) or visible(
            frame.get_by_text(re.compile("拖动滑块|安全验证|人机验证|请完成验证|请输入验证码|拼图验证"))
        ):
            raise Stop("出现人机验证，已停止")
        if not signing_in and visible(frame.get_by_text(LOGIN)):
            raise Stop("登录失效，请重新扫码")
    if not signing_in and "/login" in urlsplit(page.url).path:
        raise Stop("登录失效，请重新扫码")


def wait(page, predicate, reason, seconds=45):
    deadline = time.monotonic() + seconds
    while True:
        guard(page)
        if predicate():
            return
        if time.monotonic() >= deadline:
            msg = reason() if callable(reason) else reason
            raise Stop(msg)
        page.wait_for_timeout(300)


POST_SCAN_VERIFY_RE = re.compile(
    r"身份验证|二次验证|安全校验|为了你的账号安全|为了保障账号安全|需要验证你的身份|账号保护|"
    r"验证手机号|短信校验|接收短信验证码|发送短信验证码|绑定手机号|新设备登录|账号存在风险|"
    r"选择要登录的账号|手机刷脸验证|刷脸验证|验证登录密码|登录密码验证|验证身份|扫码验证"
)
ALLOWED_VERIFY_KEYS = {"Enter", "Backspace", "Escape", "Tab", "ArrowLeft", "ArrowRight"}
DOUYIN_AUTH_COOKIES = {"sessionid", "sessionid_ss", "uid_tt", "uid_tt_ss"}
XHS_AUTH_COOKIES = {"galaxy_creator_session_id", "creator_session", "customer-sso-sid"}


def has_auth_cookies(page, platform):
    """Check whether authenticated session cookies are already present in the browser context."""
    try:
        cookies = page.context.cookies()
    except Exception:
        return False
    if platform == "douyin":
        return any(
            c.get("name") in DOUYIN_AUTH_COOKIES
            and bool(str(c.get("value") or "").strip())
            and "douyin.com" in str(c.get("domain") or "")
            for c in cookies
        )
    if platform == "xhs":
        return any(
            c.get("name") in XHS_AUTH_COOKIES
            and bool(str(c.get("value") or "").strip())
            and "xiaohongshu.com" in str(c.get("domain") or "")
            for c in cookies
        )
    return False


def parse_qr_poll_json(url, payload):
    """Parse Douyin/XHS QR polling JSON responses to detect confirmation, cancellation, expiry, or 2FA."""
    if not isinstance(payload, dict):
        return {}
    u = str(url or "")
    out = {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        data = {}

    # Check explicit secondary verification / risk challenge payloads
    verify_keys = ("verify_center_decision_conf", "verify_decision", "verify_ticket", "shark_ticket")
    if any(data.get(k) or payload.get(k) for k in verify_keys):
        desc = str(data.get("description") or payload.get("description") or payload.get("message") or "").strip()
        out["qr_verify"] = desc or "平台要求二次安全验证（短信/滑块/身份核验），已停止等待并保存现场截图"
        return out

    next_url = str(data.get("redirect_url") or data.get("next_url") or "")
    if next_url and re.search(r"verify|captcha|security|bind_mobile", next_url, re.I):
        out["qr_verify"] = "手机确认后平台跳转二次安全验证，已停止等待并保存现场截图"
        return out

    if "check_qrconnect" in u or "qrconnect" in u:
        status = str(data.get("status") or "").strip().lower()
        err_code = data.get("error_code") or payload.get("error_code")
        desc = str(data.get("description") or payload.get("description") or "").strip()
        if status in ("2", "scanned"):
            out["qr_state"] = "scanned"
        elif status in ("3", "confirmed"):
            out["qr_state"] = "confirmed"
        elif status in ("4", "refused", "canceled", "cancelled"):
            out["qr_error"] = "手机端已取消登录，请重新扫码"
        elif status in ("5", "expired"):
            out["qr_error"] = "二维码已过期，请重新获取"
        elif err_code and str(err_code) not in ("0", "None"):
            if re.search(r"验证|风险|安全|手机|短信|身份", desc):
                out["qr_verify"] = f"平台触发二次验证：{desc}"
            elif desc:
                out["qr_error"] = f"扫码登录受阻：{desc}"
    return out


def attach_qr_listener(page, info):
    """Listen to QR polling responses so confirmation/expiry/2FA are caught immediately."""
    def on_response(resp):
        try:
            u = resp.url
            if not any(frag in u for frag in ("check_qrconnect", "qrconnect", "/qrcode/status", "/qrcode/userinfo")):
                return
            if resp.status != 200:
                return
            ct = (resp.headers.get("content-type") or "").lower()
            if "json" not in ct:
                return
            parsed = parse_qr_poll_json(u, resp.json())
            if parsed:
                info.update(parsed)
        except Exception:
            pass

    page.on("response", on_response)


def extract_page_hint(page):
    """Extract a short human-readable hint from any visible modal/dialog or page heading."""
    try:
        hint = page.evaluate("""() => {
            const modal = [...document.querySelectorAll('[role=dialog],.semi-modal,.semi-modal-content,[class*="verify" i],[class*="modal" i]')]
                .find(e => {
                    const r = e.getBoundingClientRect();
                    const s = getComputedStyle(e);
                    return r.width > 120 && r.height > 60 && s.display !== 'none' && s.visibility !== 'hidden' && (e.innerText || '').trim();
                });
            const raw = modal ? modal.innerText : (document.body?.innerText || '');
            return raw.replace(/\\s+/g, ' ').trim().slice(0, 140);
        }""")
        return str(hint or "").strip()
    except Exception:
        return ""


def detect_post_scan_challenge(page, text):
    """Detect visible post-scan secondary verification (SMS/2FA/identity/captcha iframe) without false positives."""
    m = POST_SCAN_VERIFY_RE.search(text or "")
    if m:
        return f"手机确认后页面出现二次验证提示（{m.group(0)}）"
    try:
        vis_iframe = page.evaluate("""() => {
            for (const f of document.querySelectorAll('iframe[src*="verify" i],iframe[src*="captcha" i]')) {
                const r = f.getBoundingClientRect();
                const s = getComputedStyle(f);
                if (r.width > 60 && r.height > 60 && s.display !== 'none' && s.visibility !== 'hidden') {
                    return f.src || 'verify-iframe';
                }
            }
            return '';
        }""")
        if vis_iframe:
            return "手机确认后页面弹出安全验证窗口"
    except Exception:
        pass
    return ""


def _same_root_domain(host_a, host_b):
    if not host_a or not host_b:
        return False
    if host_a == host_b:
        return True
    pa = host_a.split(".")
    pb = host_b.split(".")
    return len(pa) >= 2 and len(pb) >= 2 and pa[-2:] == pb[-2:]


def extract_profile_from_json(url, payload):
    """Parse real creator nickname (actual) and avatar URL from Douyin/XHS read-only API JSON."""
    if not isinstance(payload, dict):
        return {}
    out = {}
    u = str(url or "")
    if "douyin.com" in u or "douyin_user_verify_info" in payload or isinstance(payload.get("user"), dict):
        verify = payload.get("douyin_user_verify_info")
        if isinstance(verify, dict):
            nick = str(verify.get("nick_name") or verify.get("nickname") or "").strip()
            av = str(verify.get("avatar_url") or "").strip()
            if nick and len(nick) <= 80:
                out["actual"] = nick
            if av.startswith("https://"):
                out["avatar"] = av
        user = payload.get("user")
        if isinstance(user, dict):
            nick = str(user.get("nickname") or user.get("nick_name") or user.get("screen_name") or "").strip()
            if nick and len(nick) <= 80 and "actual" not in out:
                out["actual"] = nick
            if "avatar" not in out:
                for key in ("avatar_thumb", "avatar_medium", "avatar_larger"):
                    av_obj = user.get(key)
                    if isinstance(av_obj, dict):
                        urls = av_obj.get("url_list") or []
                        if urls and isinstance(urls[0], str) and urls[0].startswith("https://"):
                            out["avatar"] = urls[0]
                            break
    if "xiaohongshu.com" in u or isinstance(payload.get("data"), dict):
        data = payload.get("data")
        if isinstance(data, dict):
            for node in (data, data.get("user_info"), data.get("user")):
                if not isinstance(node, dict):
                    continue
                nick = str(node.get("nickname") or node.get("nick_name") or node.get("user_name") or "").strip()
                if nick and len(nick) <= 80 and "actual" not in out:
                    out["actual"] = nick
                av = str(node.get("avatar") or node.get("imageb") or node.get("images") or "").strip()
                if av.startswith("https://") and "avatar" not in out:
                    out["avatar"] = av
    return out


def attach_profile_listener(page, info):
    """Passively capture real creator nickname/avatar from official read-only user info responses."""
    def on_response(resp):
        try:
            u = resp.url
            if not any(
                frag in u
                for frag in (
                    "/aweme/v1/creator/user/info",
                    "/web/api/media/user/info",
                    "/api/galaxy/user/info",
                    "/api/sns/web/v1/user/selfinfo",
                )
            ):
                return
            if resp.status != 200:
                return
            ct = (resp.headers.get("content-type") or "").lower()
            if "json" not in ct:
                return
            parsed = extract_profile_from_json(u, resp.json())
            if parsed.get("actual"):
                info["actual"] = parsed["actual"]
                info["_profile_from_live_api"] = True
            if parsed.get("avatar") and not info.get("avatar"):
                info["avatar"] = parsed["avatar"]
        except Exception:
            pass

    page.on("response", on_response)


def fetch_douyin_profile(page, info):
    """Read-only same-origin API fallback on creator.douyin.com when upload page DOM omits nickname."""
    if info.get("platform") != "douyin" or info.get("actual"):
        return
    try:
        if urlsplit(page.url).hostname != "creator.douyin.com":
            return
        payload = page.evaluate("""async () => {
            for (const endpoint of ['/aweme/v1/creator/user/info/', '/web/api/media/user/info/?device_platform=web']) {
                try {
                    const r = await fetch(endpoint, { credentials: 'include' });
                    if (!r.ok) continue;
                    const data = await r.json();
                    if (data && (data.douyin_user_verify_info?.nick_name || data.user?.nickname)) {
                        return { url: location.origin + endpoint, data };
                    }
                } catch {}
            }
            return null;
        }""")
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            parsed = extract_profile_from_json(payload.get("url", "douyin.com"), payload["data"])
            if parsed.get("actual"):
                info["actual"] = parsed["actual"]
                info["_profile_from_live_api"] = True
            if parsed.get("avatar") and not info.get("avatar"):
                info["avatar"] = parsed["avatar"]
    except BrowserError:
        pass


def extract_profile(page, info):
    try:
        data = page.evaluate("""() => {
            const pick = selector => [...document.querySelectorAll(selector)].find(e=>e.offsetWidth && e.offsetHeight)
            let n=pick('.user-info .name-box,[class*="nickname" i],[class*="user-name" i],[class*="userName"],[class*="account-name"]')
            let a=pick('img.user_avatar,img[class*="avatar" i],[class*="avatar" i] img')
            let name=n?.innerText?.trim(), avatar=a?.src
            return {...(name && name.length<=80?{actual:name}:{}),...(avatar?.startsWith('https://')?{avatar}:{})}
        }""")
        if isinstance(data, dict):
            if data.get("actual") and not info.get("actual"):
                info["actual"] = data["actual"]
            if data.get("avatar") and not info.get("avatar"):
                info["avatar"] = data["avatar"]
    except BrowserError:
        pass
    if not info.get("actual"):
        fetch_douyin_profile(page, info)


def authenticated(page, info):
    if "/login" in urlsplit(page.url).path or visible(page.get_by_text(LOGIN)):
        return False
    signals = page.locator('input[type=file],.user-info .name-box,[class*="user-avatar"]')
    dashboard = page.get_by_text(re.compile("^(作品管理|笔记管理|发布笔记|发布视频|创作者首页|数据中心|上传视频)$"))
    if not signals.count() and not visible(dashboard):
        return False
    extract_profile(page, info)
    return True


def perform(page, info, job):
    dy = info["platform"] == "douyin"
    file = page.locator('input[type=file][accept*="video" i],input[type=file][accept*="mp4" i]').first
    wait(page, lambda: authenticated(page, info), "未确认创作者登录态，请检查网络或重新扫码", 20)
    if job is None:
        return
    job = dict(job)
    images = job.get("kind") == "images"
    if images:
        file = page.locator('input[type=file][accept*="image" i],input[type=file][accept*="jpg" i]').first
        if not file.count():
            dismiss_guides(page)
            tab = page.get_by_text(re.compile("^(上传图文|发布图文|图文发布)$")).filter(visible=True).first
            if not tab.count():
                try:
                    page.keyboard.press("Escape")
                except BrowserError:
                    pass
                tab = page.get_by_text(re.compile("^(上传图文|发布图文|图文发布)$")).filter(visible=True).first
            if not tab.count():
                raise Stop("未找到图文入口")
            tab.click()
            file = page.locator('input[type=file][accept*="image" i],input[type=file][accept*="jpg" i]').first
    wait(page, lambda: file.count(), "未找到对应上传入口", 15)
    guard(page)
    upload_files = json.loads(job["files"]) if images else job["video"]
    file.set_input_files(upload_files, timeout=30000)
    title = page.locator('input[placeholder*="标题"]:visible,textarea[placeholder*="标题"]:visible')
    editor = page.locator('[contenteditable=true]:visible')
    try:
        wait(page, lambda: title.count() == 1 and editor.count() == 1, "标题或正文编辑器未就绪", 300)
        dismiss_guides(page)
        guard(page)
        title.fill(job["title"])
        guard(page)
        editor.fill(job["body"])
        page.wait_for_timeout(300)
        dismiss_topic_popup(page, editor)
        dismiss_guides(page)
        ready = re.compile(
            "重新上传|重新选择|更换视频|上传成功|上传完成" if dy else "重新上传|替换视频|上传成功|上传完成|更换视频"
        )
        if job.get("cover"):
            guard(page)
            dismiss_guides(page)
            trigger = page.get_by_text(re.compile("^(编辑封面|选择封面|设置封面)$")).filter(visible=True).first
            if trigger.count():
                trigger.click()
            local = page.get_by_text(re.compile("^(上传封面|本地上传)$")).filter(visible=True).first
            if local.count():
                local.click()
            cover = page.locator('[class*="cover" i] input[type=file],[role=dialog] input[type=file]')
            if cover.count() != 1:
                raise Stop("无法确认封面上传控件，未提交")
            cover.set_input_files(job["cover"])
            page.get_by_role("button", name=re.compile("^(确定|完成)$")).click()
            wait(page, lambda: visible(page.locator('[class*="cover" i] img')), "未确认封面", 15)
        access = job.get("access", "公开")
        if access != "公开":
            guard(page)
            dismiss_guides(page)
            option = page.get_by_text(
                re.compile(
                    "^(仅自己可见|私密|仅我可见)$"
                    if access == "私密"
                    else "^(仅互关好友可见|仅好友可见|好友可见|仅好友)$"
                )
            ).filter(visible=True)
            if not option.count():
                page.get_by_text(re.compile("^公开(可见)?$")).filter(visible=True).first.click()
            if option.count() != 1:
                raise Stop("不支持所选可见范围，已停止")
            option.click()
            if not visible(
                page.locator('[aria-checked=true],label:has(input:checked),[role=combobox],.d-select-description').filter(
                    has_text=re.compile("私密|仅自己|仅我" if access == "私密" else "好友")
                )
            ):
                raise Stop("无法确认可见范围，已停止")

        diag = {}

        def uploaded():
            if visible(page.get_by_text(re.compile("上传失败|转码失败|格式不支持"))):
                raise Stop("视频上传失败")
            dismiss_guides(page)
            matched_ready = bool(
                visible(page.get_by_text(ready))
                or (
                    images
                    and page.locator('[class*="preview"] img:visible,[class*="upload"] img:visible').count()
                    >= len(upload_files)
                )
            )
            busy_text = find_busy_upload_text(page)
            btn = locate_publish_button(page)
            diag.update(
                ready=matched_ready,
                busy=bool(busy_text),
                busy_text=busy_text,
                btn_mode=btn["mode"],
                btn_count=btn["count"],
                btn_vis=btn["visible"],
                btn_en=btn["enabled"],
            )
            return matched_ready and not busy_text and btn["count"] == 1 and btn["visible"] and btn["enabled"]

        def upload_timeout_reason():
            parts = [
                f"ready={diag.get('ready')}",
                f"busy={diag.get('busy')}" + (f"({diag.get('busy_text')})" if diag.get("busy_text") else ""),
                f"btn={diag.get('btn_mode')}(count={diag.get('btn_count')},vis={diag.get('btn_vis')},en={diag.get('btn_en')})",
            ]
            return "上传未确认或发布按钮不可用 [" + ", ".join(parts) + "]"

        wait(page, uploaded, upload_timeout_reason, 900)
        dismiss_topic_popup(page, editor)
        dismiss_guides(page)
        if normalize_text(title.input_value()) != normalize_text(job["title"]) or normalize_text(
            editor.inner_text()
        ) != normalize_text(job["body"]):
            raise Stop("文案与输入不一致")
        success = page.get_by_text(re.compile(r"^(作品|笔记|视频)?(发布成功|已发布|提交成功|已提交审核)[！!]?$"))
        if visible(success):
            raise Stop("页面已有成功提示，未点击")
        guard(page)
        try:
            click_publish_button(page)
            wait(page, lambda: visible(success), "未见成功提示", 60)
        except Exception as exc:
            save_debug_screenshot(page, info, f"job_{info.get('job_id', 'submit')}_unknown")
            raise Stop("提交结果未知，请先核查后台 " + (str(exc) if isinstance(exc, Stop) else type(exc).__name__)) from exc
    except BrowserTimeout as exc:
        guard(page)
        save_debug_screenshot(page, info, f"job_{info.get('job_id', 'edit')}_timeout")
        raise Stop("编辑页面超时") from exc


def _check_qr_authenticated(page, info, target_url, state):
    """Fast multi-signal login detection for QR flow; never blocked by stale '已扫码' DOM text."""
    # 1. Live profile API returned real creator nickname during this session
    if info.get("_profile_from_live_api") and info.get("actual"):
        return True
    # 2. Authenticated session cookies already present (or QR poll confirmed)
    has_cookies = has_auth_cookies(page, info["platform"])
    if has_cookies or info.get("qr_state") == "confirmed":
        fetch_douyin_profile(page, info)
        if info.get("_profile_from_live_api") and info.get("actual"):
            return True
        if has_cookies:
            # If cookies are set but SPA didn't finish navigating to dashboard, navigate to creator URL once.
            if not state.get("reloaded_after_cookie"):
                state["reloaded_after_cookie"] = True
                try:
                    page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                except BrowserError:
                    pass
                fetch_douyin_profile(page, info)
                if (info.get("_profile_from_live_api") and info.get("actual")) or authenticated(page, info):
                    return True
            if authenticated(page, info):
                return True
    # 3. Standard creator DOM signals
    return authenticated(page, info)


def _write_live_frame(page, info):
    """Atomically capture current browser viewport to session frame_path for interactive remote verification."""
    frame_path = info.get("frame_path")
    if not frame_path:
        return False
    try:
        png = page.screenshot(type="png", timeout=3000)
        target = Path(frame_path)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = target.with_suffix(".tmp")
        with tmp.open("wb") as f:
            f.write(png)
        os.replace(tmp, target)
        vp = page.viewport_size or {"width": 1440, "height": 960}
        on_frame = info.get("on_frame")
        if callable(on_frame):
            on_frame(vp)
        return True
    except Exception:
        return False


def _execute_human_action(page, cmd):
    """Execute a single strictly human-triggered UI action on the verification page. Never logs sensitive text."""
    action = str(cmd.get("action") or "")
    if action == "click":
        rx = float(cmd["rx"])
        ry = float(cmd["ry"])
        if not (0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0):
            return
        vp = page.viewport_size or {"width": 1440, "height": 960}
        x = max(1.0, min(vp["width"] - 1.0, rx * vp["width"]))
        y = max(1.0, min(vp["height"] - 1.0, ry * vp["height"]))
        page.mouse.click(x, y)
        page.wait_for_timeout(280)
    elif action == "type":
        text = str(cmd.get("text") or "")
        # Clear dict reference immediately so sensitive input is not retained in memory
        cmd["text"] = ""
        if cmd.get("clear_first"):
            try:
                page.keyboard.press("Meta+a")
                page.keyboard.press("Backspace")
            except BrowserError:
                pass
        if text:
            page.keyboard.insert_text(text)
        text = ""
        if cmd.get("press_enter"):
            page.keyboard.press("Enter")
        page.wait_for_timeout(280)
    elif action == "key":
        key_name = str(cmd.get("key") or "")
        if key_name in ALLOWED_VERIFY_KEYS:
            page.keyboard.press(key_name)
            page.wait_for_timeout(250)
    elif action == "refresh":
        page.wait_for_timeout(80)


def interactive_verify_loop(page, info, url, state, reason):
    """Keep Chrome alive while the owner completes 2FA/SMS/password/face verification interactively."""
    action_queue = info.get("action_queue")
    on_verify = info.get("on_verify")
    progress = info.get("progress", lambda message: None)
    verify_timeout = float(info.get("verify_timeout", 240))
    verify_max_timeout = float(info.get("verify_max_timeout", max(verify_timeout + 120, 360)))
    verify_extend = float(info.get("verify_extend", 90))
    frame_interval = float(info.get("frame_interval", 1.3))

    now = time.monotonic()
    verify_deadline = now + verify_timeout
    hard_deadline = now + verify_max_timeout
    last_frame_at = 0.0
    last_probe_at = 0.0

    vp = page.viewport_size or {"width": 1440, "height": 960}
    status_msg = reason or "需要身份验证，请在下方画面点击选项并完成验证"
    if callable(on_verify):
        on_verify(True, vp, status_msg)
    else:
        progress(status_msg)

    _write_live_frame(page, info)
    last_frame_at = time.monotonic()

    while time.monotonic() < verify_deadline:
        if info.get("cancelled", lambda: False)():
            raise Stop("已取消扫码")

        # Priority #1: Check whether owner's verification succeeded and login completed
        if _check_qr_authenticated(page, info, url, state):
            if not info.get("actual"):
                profile_deadline = min(verify_deadline, time.monotonic() + 3.0)
                while not info.get("actual") and time.monotonic() < profile_deadline:
                    if info.get("cancelled", lambda: False)():
                        break
                    page.wait_for_timeout(300)
                    extract_profile(page, info)
            return

        # Process any queued human interaction immediately
        acted = False
        if action_queue is not None:
            while True:
                try:
                    cmd = action_queue.get_nowait()
                except queue.Empty:
                    break
                done_evt = cmd.get("done")
                try:
                    _execute_human_action(page, cmd)
                    acted = True
                    # Extend idle deadline slightly on human interaction, bounded by hard ceiling
                    verify_deadline = min(hard_deadline, max(verify_deadline, time.monotonic() + verify_extend))
                    _write_live_frame(page, info)
                    last_frame_at = time.monotonic()
                except Exception:
                    _write_live_frame(page, info)
                    last_frame_at = time.monotonic()
                finally:
                    if done_evt is not None:
                        done_evt.set()

        if acted and _check_qr_authenticated(page, info, url, state):
            if not info.get("actual"):
                profile_deadline = min(verify_deadline, time.monotonic() + 3.0)
                while not info.get("actual") and time.monotonic() < profile_deadline:
                    if info.get("cancelled", lambda: False)():
                        break
                    page.wait_for_timeout(300)
                    extract_profile(page, info)
            return

        # Periodically probe Douyin creator user info API in case verification completes in-place
        now = time.monotonic()
        if info["platform"] == "douyin" and now - last_probe_at >= 2.0:
            last_probe_at = now
            fetch_douyin_profile(page, info)
            if info.get("_profile_from_live_api") and info.get("actual"):
                return

        # Refresh live verification screenshot every ~1.3s
        if now - last_frame_at >= frame_interval:
            _write_live_frame(page, info)
            last_frame_at = time.monotonic()

        page.wait_for_timeout(100)

    hint = extract_page_hint(page)
    if hint:
        info["page_hint"] = hint
    save_debug_screenshot(page, info, f"qr_{info.get('account_key', 'auth')}_verify_timeout")
    raise Stop("身份验证超时，请重新发起扫码")


def remote_login(page, info, url, deadline):
    out = info["qr_out"]
    switched = saved = False
    progress = info.get("progress", lambda message: None)
    last_stage = ""
    state = {"reloaded_after_cookie": False, "off_host_since": None, "last_active_probe": 0.0}
    for k in ("_profile_from_live_api", "qr_state", "qr_error", "qr_verify", "screenshot", "page_hint"):
        info.pop(k, None)
    can_interact = bool(info.get("action_queue") is not None and info.get("frame_path"))

    def stage(message):
        nonlocal last_stage
        if last_stage != message:
            progress(message)
            last_stage = message

    def fail_with_shot(message, tag="error"):
        hint = extract_page_hint(page)
        if hint:
            info["page_hint"] = hint
        save_debug_screenshot(page, info, f"qr_{info.get('account_key', 'auth')}_{tag}")
        raise Stop(message)

    def handle_verify(reason):
        if can_interact:
            interactive_verify_loop(page, info, url, state, reason)
            return True
        fail_with_shot(f"{reason}，已停止等待并保存现场截图", "verify")
        return False

    if out.exists():
        raise Stop("二维码路径已存在，请指定新路径")
    attach_qr_listener(page, info)

    while time.monotonic() < deadline:
        if info.get("cancelled", lambda: False)():
            raise Stop("已取消扫码")

        # 1. Priority #1: Check login success FIRST (cookies / API / DOM) so stale '已扫码' text never blocks completion!
        if _check_qr_authenticated(page, info, url, state):
            if not info.get("actual"):
                profile_deadline = min(deadline, time.monotonic() + 3.0)
                while not info.get("actual") and time.monotonic() < profile_deadline:
                    if info.get("cancelled", lambda: False)():
                        break
                    page.wait_for_timeout(300)
                    extract_profile(page, info)
            return

        # 2. Priority #2: Immediate Passport QR API signals (2FA / cancel / expire)
        if info.get("qr_verify"):
            if handle_verify(info["qr_verify"]):
                return
        if info.get("qr_error"):
            fail_with_shot(info["qr_error"], "error")

        # 3. Check host redirects (allow brief same-root SSO hop, switch to interactive verify if verify page)
        cur_host = urlsplit(page.url).hostname
        target_host = urlsplit(url).hostname
        if cur_host != target_host:
            if urlsplit(page.url).path == "/website-login/error":
                fail_with_shot("平台拒绝此次扫码，请在官方创作者页面人工核验登录环境", "refused")
            if _same_root_domain(cur_host, target_host) and re.search(r"verify|captcha", page.url, re.I):
                if handle_verify("平台跳转至安全验证页面，请在下方画面完成验证"):
                    return
            elif _same_root_domain(cur_host, target_host):
                if state["off_host_since"] is None:
                    state["off_host_since"] = time.monotonic()
                elif time.monotonic() - state["off_host_since"] > 12.0:
                    if handle_verify("登录停留在验证/确认中间页，请在下方画面完成操作"):
                        return
            else:
                fail_with_shot("登录跳转异常或需安全验证，已停止", "redirect")
        else:
            state["off_host_since"] = None

        # 4. Guard against captcha / slider / post-scan secondary verification
        try:
            guard(page, signing_in=True)
        except Stop as exc:
            if can_interact and saved:
                if handle_verify("出现安全验证，请在下方画面亲自完成验证"):
                    return
            fail_with_shot(str(exc), "captcha")

        text = page.locator("body").inner_text(timeout=2000)
        if saved:
            challenge = detect_post_scan_challenge(page, text)
            if challenge:
                if handle_verify(challenge):
                    return

        if re.search("二维码.{0,4}(失效|过期)|扫码超时|登录已取消|二维码已刷新", text):
            fail_with_shot("二维码过期或登录已取消，请重新获取", "expired")

        # 5. Update scanned status (only AFTER confirming not already logged in)
        if info.get("qr_state") == "scanned" or re.search("已扫码|扫码成功|扫描成功|手机.{0,8}确认|请在.{0,8}确认", text):
            stage("已扫码，请在手机上确认登录")
            # Actively probe Douyin creator user info API every 2s after scan in case SPA didn't redirect cleanly
            if info["platform"] == "douyin" and time.monotonic() - state["last_active_probe"] >= 2.0:
                state["last_active_probe"] = time.monotonic()
                fetch_douyin_profile(page, info)
                if info.get("_profile_from_live_api") and info.get("actual"):
                    return

        if not saved:
            # Only inspect square image surfaces in the login form, never the full page.
            element = page.evaluate_handle("""() => [...document.querySelectorAll('canvas,img,div,svg')].find(e=>{
                const r=e.getBoundingClientRect();
                if(r.width<110 || r.width>320 || Math.abs(r.width-r.height)>5 || !e.checkVisibility())return false;
                if(e.tagName==='DIV' && !getComputedStyle(e).backgroundImage.includes('url('))return false;
                if(e.tagName==='IMG' && (!e.complete || !e.naturalWidth))return false;
                let a=e;
                for(let i=0;i<6 && a;i++,a=a.parentElement){
                    if(/扫码登录|扫一扫|扫码登陆|扫描二维码|扫码确认/.test(a.innerText||'') && a.clientWidth<1000)return true;
                }
                return false;
            })""")
            try:
                if element.as_element():
                    png = element.as_element().screenshot(timeout=2500)
                    guard(page, signing_in=True)
                    # Never expose a partly written PNG to state polling.
                    tmp = out.with_suffix(".part")
                    try:
                        with tmp.open("xb") as f:
                            f.write(png)
                        os.link(tmp, out)
                    finally:
                        tmp.unlink(missing_ok=True)
                    saved = True
                    stage("请用手机扫码，并在 App 内确认登录")
                    print(f"二维码已保存 {out}，等待手机扫码确认", flush=True)
                elif info["platform"] == "xhs" and not switched:
                    switch = page.locator('img.css-wemwzq:visible, img[alt*="扫码"]:visible, [class*="qrcode-switch"]:visible')
                    if switch.count() == 1 and visible(page.get_by_text("短信登录", exact=True)):
                        switch.click()
                        switched = True
            finally:
                element.dispose()
        page.wait_for_timeout(400)
    fail_with_shot("扫码确认超时" if saved else "未获取二维码或登录态未确认，已超时", "timeout")


def capture_avatar(page, info):
    # Store a small authenticated thumbnail. The LAN client may not reach the CDN.
    avatar = page.locator('img.user_avatar,img[class*="avatar" i],[class*="avatar" i] img').filter(visible=True).first
    try:
        if avatar.count():
            page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=avatar.element_handle(), timeout=3500)
            if avatar.evaluate("img => Math.max(img.offsetWidth,img.offsetHeight)<=180"):
                image = avatar.screenshot(type="png", timeout=2000)
                info["portrait"] = "data:image/png;base64," + base64.b64encode(image).decode()
                return
    except BrowserError:
        pass  # Fall through to API avatar fetch below.
    av_url = info.get("avatar") or ""
    if av_url.startswith("https://"):
        try:
            resp = page.context.request.get(av_url, timeout=4000)
            if resp.ok:
                raw = resp.body()
                ct = (resp.headers.get("content-type") or "image/jpeg").split(";")[0].strip().lower()
                if ct in ("image/png", "image/jpeg", "image/webp") and 0 < len(raw) <= 200_000:
                    info["portrait"] = f"data:{ct};base64," + base64.b64encode(raw).decode()
        except Exception:
            pass


def parse_metrics(text):
    # XHS reports net follower change and views, distinct from new followers/plays.
    names = "新增粉丝|新增播放|新增评论|新增点赞|新增收藏|净涨粉|观看数|评论数|点赞数|收藏数"
    result = {
        key: int(value.replace(",", ""))
        for key, value in re.findall(rf"(?m)^[ \t]*({names})\s*([+-]?\d[\d,]*)(?=\s|$)", text)
    }
    period = re.search(r"统计周期\s*(\d{2}-\d{2}\s*至\s*\d{2}-\d{2})", text)
    if result and period:
        result["统计周期"] = period[1]
    return result


def browser(profile, info, mode, job):
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy") and k != "BARK_URL"}
    env["NO_PROXY"] = "*"
    if info.get("cancelled", lambda: False)():
        raise Stop("已取消扫码")
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(profile),
            channel="chrome",
            headless=mode != "login" and not info.get("headed", False),
            env=env,
            device_scale_factor=2 if info.get("headed") else 1,
            args=["--disable-quic", "--disable-features=UseDnsHttpsSvcbAlpn"]
            if os.getenv("CN_PUB_SYSTEM_PROXY") == "1"
            else ["--no-proxy-server"],
            viewport={"width": 1440, "height": 960},
        )
        page = None
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(2500)
            attach_profile_listener(page, info)
            url = URLS[info["platform"]]
            if job is not None and dict(job).get("kind") == "images" and info["platform"] in IMAGE_URLS:
                url = IMAGE_URLS[info["platform"]]
            if mode == "login-qr":
                deadline = time.monotonic() + info["timeout"]
                try:
                    if info.get("cancelled", lambda: False)():
                        raise Stop("已取消扫码")
                    start = (
                        "https://creator.xiaohongshu.com/login"
                        if info["platform"] == "xhs" and info.get("headed")
                        else url
                    )
                    page.goto(start, wait_until="commit", timeout=min(12000, info["timeout"] * 1000))
                    remote_login(page, info, url, deadline)
                    if info.get("headed"):
                        capture_avatar(page, info)
                    return
                except BrowserTimeout as exc:
                    raise Stop("扫码页面超时") from exc
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if mode == "login":
                input(f'请扫码登录「{info["name"]}」，完成后回车检查，勿关闭窗口：')
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if urlsplit(page.url).hostname != urlsplit(url).hostname:
                guard(page)
                raise Stop("跳转到非创作者域名")
            perform(page, info, job)
            if job is None and not info.get("actual"):
                profile_deadline = time.monotonic() + 3.0
                while not info.get("actual") and time.monotonic() < profile_deadline:
                    page.wait_for_timeout(300)
                    extract_profile(page, info)
            if info.get("headed") and job is None:
                capture_avatar(page, info)
            if info.get("collect"):
                home = (
                    "https://creator.douyin.com/creator-micro/home"
                    if info["platform"] == "douyin"
                    else "https://creator.xiaohongshu.com/new/home"
                )
                page.goto(home, wait_until="domcontentloaded", timeout=30000)
                deadline = time.monotonic() + 12
                while True:
                    guard(page)
                    info["metrics"] = parse_metrics(page.locator("body").inner_text())
                    if info["metrics"] and (info["platform"] != "xhs" or "统计周期" in info["metrics"]):
                        # The XHS overview initially renders a row of placeholder zeros.
                        page.wait_for_timeout(700)
                        guard(page)
                        info["metrics"] = parse_metrics(page.locator("body").inner_text())
                        break
                    if time.monotonic() >= deadline:
                        info["metrics"] = {}
                        break
                    page.wait_for_timeout(400)
        except Exception:
            if page and mode == "publish" and not info.get("screenshot"):
                save_debug_screenshot(page, info, f"job_{info.get('job_id', 'fail')}")
            raise
        finally:
            try:
                ctx.close()
            except Exception:
                pass
