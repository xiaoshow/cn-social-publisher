"""Single-process LAN dashboard and REST API. One SQLite connection per request."""
import argparse
import errno
import fcntl
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import cli

lock = threading.RLock()
sessions = {}
browser_slot = threading.Lock()
MEDIA_COOKIE = "cn_pub_media"
API_VERSION = "2.1"
NET_CACHE_TTL = 60.0
_net_cache_lock = threading.Lock()
_net_cache = {"stamp": 0.0, "data": None}
NON_MAINLAND_CN_RE = re.compile(r"香港|澳门|台湾|Hong Kong|Macau|Macao|Taiwan", re.I)

PLATFORM_RULES = {
    "douyin": {
        "name": "抖音",
        "title_max": 30,
        "body_max": 1000,
        "tags_max": 5,
        "images_max": 30,
        "video_max_bytes": 2 * 1024**3,
        "image_max_bytes": 20 * 1024**2,
    },
    "xhs": {
        "name": "小红书",
        "title_max": 20,
        "body_max": 1000,
        "tags_max": 10,
        "images_max": 18,
        "video_max_bytes": 2 * 1024**3,
        "image_max_bytes": 20 * 1024**2,
    },
}


def accounts():
    return json.loads((cli.ROOT / "accounts.json").read_text())


def media_cookie_value(token):
    return hmac.new(token.encode(), b"cn-pub-media-readonly-v1", hashlib.sha256).hexdigest()


def account_health(info):
    st = str(info.get("status") or "")
    if st == "登录有效":
        return "valid"
    if not info.get("checked") or st in ("", "未检查", "已取消扫码"):
        return "unchecked"
    if not info.get("actual") and "登录失效" in st:
        return "expired"
    return "expired"


def login(key, info, session):
    mode = session["mode"]
    error = "检查异常"
    acquired = False
    try:
        while not session.get("cancel"):
            acquired = browser_slot.acquire(timeout=0.2)
            if acquired:
                break
        if session.get("cancel"):
            error = "已取消扫码"
            return
        with cli.profile_lock(
            info["platform"], key, blocking=True, cancelled=lambda: session.get("cancel", False)
        ) as locked:
            if not locked or session.get("cancel"):
                error = "已取消扫码"
                return
            if mode == "login-qr":
                def on_verify(flag, vp, msg):
                    with lock:
                        session["verify"] = bool(flag)
                        if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
                            session["viewport"] = {"width": int(vp["width"]), "height": int(vp["height"])}
                        if msg:
                            session["status"] = str(msg)

                def on_frame(vp):
                    with lock:
                        if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
                            session["viewport"] = {"width": int(vp["width"]), "height": int(vp["height"])}
                        session["frame_seq"] = int(session.get("frame_seq", 0)) + 1

                info.update(
                    qr_out=session["path"],
                    frame_path=session["frame_path"],
                    action_queue=session["actions"],
                    on_verify=on_verify,
                    on_frame=on_frame,
                    timeout=180,
                    headed=True,
                    progress=lambda message: session.update(status=message),
                    cancelled=lambda: session.get("cancel", False),
                )
            else:
                session["status"] = "更新中" if mode == "metrics" else "检查中"
            info["headed"] = True
            info["collect"] = mode == "metrics"
            error = cli.execute(key, info, "check" if mode == "metrics" else mode)
            if mode == "metrics" and not error and info.get("metrics"):
                with closing(cli.connect()) as db:
                    db.execute(
                        "INSERT INTO snapshots VALUES(?,?,?)",
                        (key, int(time.time()), json.dumps(info["metrics"], ensure_ascii=False)),
                    )
    finally:
        if acquired:
            browser_slot.release()
        with lock:
            session["path"].unlink(missing_ok=True)
            session["frame_path"].unlink(missing_ok=True)
            session.update(
                busy=False,
                verify=False,
                status=error or "登录有效",
                checked=int(time.time()),
                screenshot=info.get("screenshot", ""),
                page_hint=info.get("page_hint", ""),
            )
            items = accounts()
            if session.get("new"):
                if error:
                    # This random profile was created solely for this authorization.
                    if key not in items:
                        shutil.rmtree(cli.STATE / "profiles" / info["platform"] / key, ignore_errors=True)
                    if session.get("cancel"):
                        sessions.pop(key, None)
                else:
                    real_name = (info.get("actual") or "").strip() or info["name"]
                    items[key] = dict(name=real_name, platform=info["platform"])
            elif session.get("cancel") and mode == "login-qr":
                # Cancelling QR login for an existing account preserves its previous health state.
                sessions.pop(key, None)
            else:
                if key in items:
                    items[key].update({k: info[k] for k in ("actual", "avatar", "portrait") if k in info})
                    if (info.get("actual") or "").strip():
                        items[key]["name"] = info["actual"].strip()
                    items[key].update(status=session["status"], checked=session["checked"])
                    save_accounts(items)
            if session.get("new") and not error and key in items:
                items[key].update({k: info[k] for k in ("actual", "avatar", "portrait") if k in info})
                if (info.get("actual") or "").strip():
                    items[key]["name"] = info["actual"].strip()
                items[key].update(status=session["status"], checked=session["checked"])
                save_accounts(items)


def start_login(key, info, action, new=False):
    session = dict(
        mode=action,
        new=new,
        busy=True,
        verify=False,
        status="正在生成二维码，请稍候…" if action == "login-qr" else "等待检测",
        path=cli.STATE / (secrets.token_hex(16) + ".png"),
        frame_path=cli.STATE / (secrets.token_hex(16) + "_frame.png"),
        frame_seq=0,
        viewport={"width": 1440, "height": 960},
        actions=queue.Queue(maxsize=32),
        screenshot="",
        page_hint="",
    )
    sessions[key] = session
    threading.Thread(target=login, args=(key, info, session), daemon=True).start()


def session_state(s):
    return dict(
        status=s["status"],
        busy=s["busy"],
        verify=bool(s.get("verify", False)),
        frame_seq=int(s.get("frame_seq", 0)),
        viewport=s.get("viewport") or {"width": 1440, "height": 960},
        checked=s.get("checked"),
        qr=s["path"].is_file(),
        screenshot=s.get("screenshot", ""),
        page_hint=s.get("page_hint", ""),
    )


def login_interact(data):
    """Relay a human-triggered verification interaction to an active verify session. Never logs secrets."""
    if not isinstance(data, dict):
        raise ValueError("参数格式错误")
    key = str(data.get("account") or "").strip()
    if not key or not re.fullmatch(r"[a-z0-9_-]+", key):
        raise ValueError("账号参数无效")
    action = str(data.get("action") or "").strip()
    if action not in ("click", "type", "key", "refresh"):
        raise ValueError("不支持的交互操作")

    cmd = {"action": action}
    if action == "click":
        try:
            rx = float(data["rx"])
            ry = float(data["ry"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("点击坐标无效") from None
        if not (math.isfinite(rx) and math.isfinite(ry) and 0.0 <= rx <= 1.0 and 0.0 <= ry <= 1.0):
            raise ValueError("点击坐标超出范围")
        cmd["rx"] = rx
        cmd["ry"] = ry
    elif action == "type":
        text = data.get("text")
        if not isinstance(text, str) or not 0 < len(text) <= 256:
            raise ValueError("请输入有效的验证内容")
        cmd["text"] = text
        cmd["clear_first"] = bool(data.get("clear_first", False))
        cmd["press_enter"] = bool(data.get("press_enter", False))
    elif action == "key":
        key_name = str(data.get("key") or "")
        if key_name not in cli.platforms.ALLOWED_VERIFY_KEYS:
            raise ValueError("不支持的按键")
        cmd["key"] = key_name

    with lock:
        s = sessions.get(key)
        if not s or not s.get("busy") or s.get("mode") != "login-qr" or not s.get("verify"):
            raise ValueError("当前没有处于等待验证状态的登录会话")
        done = threading.Event()
        cmd["done"] = done
        try:
            s["actions"].put_nowait(cmd)
        except queue.Full:
            raise ValueError("操作过于频繁，请稍候再试") from None

    done.wait(timeout=3.0)
    with lock:
        cur = sessions.get(key) or {}
        return {
            "ok": True,
            "verify": bool(cur.get("verify", False)),
            "busy": bool(cur.get("busy", False)),
            "frame_seq": int(cur.get("frame_seq", 0)),
            "viewport": cur.get("viewport") or {"width": 1440, "height": 960},
            "status": cur.get("status", ""),
        }


def save_accounts(items):
    tmp = cli.ROOT / "accounts.json.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(cli.ROOT / "accounts.json")


def merged_accounts(include_avatars=True):
    with lock:
        acc = accounts()
        authorizations = {k: session_state(s) for k, s in sessions.items() if s.get("new") and k not in acc}
        out = {}
        for key, info in acc.items():
            row = dict(info)
            s = sessions.get(key, {})
            row.update(
                status=s.get("status", row.get("status", "未检查")),
                busy=s.get("busy", False),
                verify=bool(s.get("verify", False)),
                frame_seq=int(s.get("frame_seq", 0)),
                viewport=s.get("viewport") or {"width": 1440, "height": 960},
                checked=s.get("checked", row.get("checked")),
                qr=bool(s and s["path"].is_file()),
                screenshot=s.get("screenshot", ""),
                page_hint=s.get("page_hint", ""),
            )
            if not include_avatars:
                row.pop("avatar", None)
                row.pop("portrait", None)
            out[key] = row
    return out, authorizations


def manage(db, action, data):
    with lock:
        items = accounts()
        if action in ("add", "authorize"):
            platform = data["platform"]
            name = (data.get("name") or "").strip() or ("抖音" if platform == "douyin" else "小红书") + secrets.token_hex(2)
            if platform not in cli.platforms.URLS or not 0 < len(name) <= 80:
                raise ValueError("请填写平台和昵称")
            custom_key = (data.get("account") or data.get("key") or "").strip()
            if custom_key:
                if not re.fullmatch("[a-z0-9_-]+", custom_key):
                    raise ValueError("账号 ID 仅支持小写英文、数字、下划线及短横线")
                key = custom_key
            else:
                key = platform + "_" + secrets.token_hex(6)
            if key in items or key in sessions or (cli.STATE / "profiles" / platform / key).exists():
                raise ValueError("账号 ID 已存在，请更换或重新发起授权")
            items[key] = dict(name=name, platform=platform)
            if action == "authorize":
                start_login(key, items[key], "login-qr", new=True)
                return {"account": key, "name": name, "platform": platform}
        else:
            key = data["account"]
            if action == "stop-qr":
                if sessions.get(key, {}).get("mode") == "login-qr":
                    sessions[key]["cancel"] = True
                    if not sessions[key]["busy"] and sessions[key].get("new"):
                        sessions.pop(key, None)
                return {"ok": True}
            info = cli.account(key)
            if sessions.get(key, {}).get("busy"):
                raise ValueError("该账号正在登录或检查")
            if db.execute("SELECT 1 FROM jobs WHERE account=? AND status='running'", (key,)).fetchone():
                raise ValueError("账号正在发布")
            if action in ("check", "login-qr", "metrics"):
                start_login(key, info, action)
                return {"ok": True, "account": key}
            if db.execute("SELECT 1 FROM jobs WHERE account=? AND status='pending'", (key,)).fetchone():
                raise ValueError("请先取消该账号的待发任务")
            del items[key]
            sessions.pop(key, None)
        save_accounts(items)
        return {"account": key}


def trigger_batch_action(db, action, data):
    data = data if isinstance(data, dict) else {}
    target = data.get("account")
    if target and not data.get("all"):
        return manage(db, action, {"account": target})
    started, skipped = [], []
    with lock:
        keys = list(accounts().keys())
    for key in keys:
        try:
            manage(db, action, {"account": key})
            started.append(key)
        except ValueError as exc:
            skipped.append({"account": key, "reason": str(exc)})
    return {"ok": True, "action": action, "started": started, "skipped": skipped}


def upload(db, stream, size):
    line = stream.readline(min(size, 65536))
    if not line.endswith(b"\n"):
        raise ValueError("排期参数过长")
    data = json.loads(line)
    keys = data["accounts"]
    if not isinstance(keys, list) or not keys or any(not isinstance(k, str) for k in keys) or len(set(keys)) != len(keys):
        raise ValueError("请选择账号")
    due = cli.parse_time(data.get("at") or "now")
    if data.get("at") and due <= time.time():
        raise ValueError("定时时间必须晚于当前北京时间")
    folder = cli.STATE / "uploads"
    folder.mkdir(exist_ok=True)
    path = folder / (secrets.token_hex(16) + ".mp4")
    try:
        with path.open("xb") as f:
            remaining = size - len(line)
            while remaining:
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ValueError("上传中断")
                f.write(chunk)
                remaining -= len(chunk)
        checksum = cli.digest(path)
        with lock:
            db.execute("BEGIN IMMEDIATE")
            try:
                ids = []
                for key in keys:
                    args = SimpleNamespace(
                        account=key,
                        video=str(path),
                        at=due,
                        title=data["title"],
                        body=data.get("body", ""),
                        tags=data.get("tags", ""),
                    )
                    values = cli.job_values(args, checksum)
                    ids.append(db.execute(cli.INSERT, values).lastrowid)
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        return {"ids": ids}
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def asset(name):
    if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{32}\.(mp4|jpg|png)", name):
        raise ValueError("素材无效")
    return cli.STATE / "uploads" / name


def debug_asset(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]+\.png", name):
        raise ValueError("截图名称无效")
    return cli.STATE / "debug" / name


def store_file(stream, size, ext):
    norm_ext = "jpg" if ext == "jpeg" else ext
    if norm_ext not in ("mp4", "jpg", "png"):
        raise ValueError("素材无效")
    path = asset(secrets.token_hex(16) + "." + norm_ext)
    path.parent.mkdir(exist_ok=True)
    total = size
    try:
        with path.open("xb") as f:
            while size:
                buf = stream.read(min(size, 1048576))
                if not buf:
                    raise ValueError("文件不完整")
                f.write(buf)
                size -= len(buf)
        sha = (cli.digest if norm_ext == "mp4" else cli.image_digest)(path)
        return {
            "file": path.name,
            "kind": "video" if norm_ext == "mp4" else "image",
            "ext": norm_ext,
            "size": total,
            "sha256": sha,
        }
    except Exception:
        path.unlink(missing_ok=True)
        raise


def delete_media_file(db, name):
    path = asset(name)
    if not path.is_file():
        return None
    like = f"%{name}%"
    used_job = db.execute(
        "SELECT id FROM jobs WHERE video LIKE ? OR files LIKE ? OR cover LIKE ? OR form LIKE ? LIMIT 1",
        (like, like, like, like),
    ).fetchone()
    if used_job:
        raise PermissionError(f"素材已被任务 #{used_job['id']} 引用，无法删除")
    used_draft = db.execute("SELECT id FROM drafts WHERE data LIKE ? LIMIT 1", (like,)).fetchone()
    if used_draft:
        raise PermissionError(f"素材已被草稿 #{used_draft['id']} 引用，无法删除")
    path.unlink(missing_ok=True)
    return {"ok": True, "deleted": name}


def find_job_screenshot(row):
    name = cli.parse_debug_screenshot(row["detail"] if "detail" in row.keys() else "")
    if name:
        try:
            if debug_asset(name).is_file():
                return name
        except ValueError:
            pass
    dbg = cli.STATE / "debug"
    if dbg.is_dir():
        jid = row["id"]
        matches = sorted(dbg.glob(f"job_{jid}_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in matches:
            try:
                if debug_asset(p.name).is_file():
                    return p.name
            except ValueError:
                continue
    return ""


def job_display_status(item):
    st = item.get("status")
    method = item.get("method") or "立即"
    due = item.get("due") or 0
    submitted_at = item.get("submitted_at") or 0
    created = item.get("created") or 0
    if st == "submitted":
        ts = submitted_at or due or created
        return f"已发出 · {cli.format_ts(ts, short=True)}" if ts else "已发出"
    if st == "pending":
        if method == "定时" and due:
            return f"等待定时 · {cli.format_ts(due, short=True)}"
        return "待立即发出"
    return {
        "running": "发布中",
        "failed": "发布失败",
        "unknown": "结果未知",
        "cancelled": "已取消",
    }.get(st, str(st or ""))


def enrich_job(row, acc_map=None):
    item = dict(row)
    item["submitted_at"] = int(item.get("submitted_at") or 0)
    if acc_map and item.get("account") in acc_map:
        item["account_display"] = acc_map[item["account"]].get("actual") or item.get("name") or item["account"]
    else:
        item["account_display"] = item.get("name") or item.get("account") or ""
    shot = find_job_screenshot(row)
    item["screenshot"] = shot
    item["screenshot_url"] = f"/api/debug/{shot}" if shot else ""
    item["created_str"] = cli.format_ts(item.get("created"))
    item["due_str"] = cli.format_ts(item.get("due"))
    item["submitted_at_str"] = cli.format_ts(item.get("submitted_at"))
    item["display_status"] = job_display_status(item)
    try:
        item["files_list"] = json.loads(item.get("files") or "[]")
    except Exception:
        item["files_list"] = []
    try:
        item["form_data"] = json.loads(item.get("form") or "{}")
    except Exception:
        item["form_data"] = {}
    return item


def validate_payload(db, d):
    if not isinstance(d, dict):
        raise ValueError("参数格式错误")
    errors = []
    warnings = []
    acc_map, _ = merged_accounts(include_avatars=False)

    # 1. Accounts
    keys = d.get("accounts")
    acc_checks = []
    valid_keys = []
    if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not k.strip() for k in keys):
        errors.append("请至少选择一个有效账号")
    else:
        if len(set(keys)) != len(keys):
            errors.append("账号列表包含重复项")
        for key in keys:
            if not re.fullmatch("[a-z0-9_-]+", key):
                errors.append(f"账号 ID 非法：{key}")
                acc_checks.append({"account": key, "ok": False, "error": "账号 ID 非法"})
                continue
            info = acc_map.get(key)
            if not info or info.get("platform") not in cli.platforms.URLS:
                errors.append(f"账号不存在：{key}")
                acc_checks.append({"account": key, "ok": False, "error": "账号未配置"})
                continue
            valid_keys.append(key)
            health = account_health(info)
            item = {
                "account": key,
                "name": info.get("actual") or info.get("name"),
                "platform": info["platform"],
                "status": info.get("status", "未检查"),
                "health": health,
                "busy": bool(info.get("busy")),
                "ok": health != "expired",
            }
            if health == "expired":
                errors.append(f"账号 {key}（{item['name']}）登录已失效（{item['status']}），请先扫码恢复")
            elif health == "unchecked":
                warnings.append(f"账号 {key}（{item['name']}）尚未检测登录态，建议先执行 cnpub accounts check --account {key}")
            if info.get("busy"):
                warnings.append(f"账号 {key}（{item['name']}）正在检查或扫码中")
            acc_checks.append(item)

    # 2. Kind & Access
    kind = d.get("kind") or "video"
    if kind not in ("video", "images"):
        errors.append("发布类型仅支持 video 或 images")
    access = d.get("access", "公开")
    if access not in ("公开", "私密", "仅好友"):
        errors.append("可见范围仅支持 公开、私密、仅好友")

    # 3. Media (uploaded asset IDs or local media_meta descriptors)
    raw_media = d.get("media")
    media_meta = d.get("media_meta")
    media_checks = []
    checksum = ""
    if isinstance(raw_media, list) and raw_media:
        if kind == "video" and len(raw_media) != 1:
            errors.append("视频发布仅支持 1 条 MP4 视频")
        elif kind == "images" and len(raw_media) > 30:
            errors.append("单次图文最多支持 30 张图片")
        resolved_files = []
        for item in raw_media:
            try:
                p = asset(item)
                if not p.is_file():
                    errors.append(f"素材文件不存在：{item}")
                    media_checks.append({"file": item, "ok": False, "error": "文件不存在"})
                    continue
                sz = p.stat().st_size
                ext = p.suffix.lstrip(".").lower()
                if kind == "video" and ext != "mp4":
                    errors.append(f"视频模式仅支持 MP4：{item}")
                elif kind == "images" and ext not in ("jpg", "png"):
                    errors.append(f"图文模式仅支持 JPG/PNG：{item}")
                else:
                    if kind == "video":
                        sha = cli.digest(p)
                        if sz > 2 * 1024**3:
                            errors.append(f"视频超过 2 GB 上限：{item}")
                        elif sz > 1024**3:
                            warnings.append(f"视频体积较大（{sz / 1024**2:.1f} MB），请注意服务器磁盘空间")
                    else:
                        sha = cli.image_digest(p)
                        if sz > 50 * 1024**2:
                            errors.append(f"单张图片超过 50 MB 上限：{item}")
                        elif sz > 20 * 1024**2:
                            warnings.append(f"图片体积偏大（{sz / 1024**2:.1f} MB）：{item}")
                    resolved_files.append((str(p), sha))
                    media_checks.append({"file": item, "ext": ext, "size": sz, "sha256": sha, "ok": True})
            except ValueError as exc:
                errors.append(f"素材校验失败（{item}）：{exc}")
                media_checks.append({"file": str(item), "ok": False, "error": str(exc)})
        if resolved_files and len(resolved_files) == len(raw_media):
            if kind == "video":
                checksum = resolved_files[0][1]
            else:
                checksum = hashlib.sha256("".join(x[1] for x in resolved_files).encode()).hexdigest()
    elif isinstance(media_meta, list) and media_meta:
        if kind == "video" and len(media_meta) != 1:
            errors.append("视频发布仅支持 1 条 MP4 视频")
        elif kind == "images" and len(media_meta) > 30:
            errors.append("单次图文最多支持 30 张图片")
        shas = []
        for idx, meta in enumerate(media_meta):
            if not isinstance(meta, dict):
                errors.append(f"第 {idx + 1} 项本地素材信息格式错误")
                continue
            ext = str(meta.get("ext") or "").lower().lstrip(".")
            if ext == "jpeg":
                ext = "jpg"
            sz = int(meta.get("size") or 0)
            sha = str(meta.get("sha256") or "")
            name = str(meta.get("name") or f"media_{idx + 1}")
            item_ok = True
            if kind == "video" and ext != "mp4":
                errors.append(f"视频模式仅支持 MP4：{name}")
                item_ok = False
            elif kind == "images" and ext not in ("jpg", "png"):
                errors.append(f"图文模式仅支持 JPG/PNG：{name}")
                item_ok = False
            if sz <= 0:
                errors.append(f"素材文件为空：{name}")
                item_ok = False
            elif kind == "video" and sz > 2 * 1024**3:
                errors.append(f"视频超过 2 GB 上限：{name}")
                item_ok = False
            elif kind == "video" and sz > 1024**3:
                warnings.append(f"视频体积较大（{sz / 1024**2:.1f} MB），请注意服务器磁盘空间")
            elif kind == "images" and sz > 50 * 1024**2:
                errors.append(f"单张图片超过 50 MB 上限：{name}")
                item_ok = False
            elif kind == "images" and sz > 20 * 1024**2:
                warnings.append(f"图片体积偏大（{sz / 1024**2:.1f} MB）：{name}")
            if not re.fullmatch(r"[0-9a-f]{64}", sha):
                errors.append(f"素材摘要缺失或无效：{name}")
                item_ok = False
            else:
                shas.append(sha)
            media_checks.append({"name": name, "ext": ext, "size": sz, "sha256": sha, "local": True, "ok": item_ok})
        if shas and len(shas) == len(media_meta):
            checksum = shas[0] if kind == "video" else hashlib.sha256("".join(shas).encode()).hexdigest()
    else:
        errors.append("请选择媒体文件")

    # 4. Cover
    cover_check = None
    if d.get("cover"):
        try:
            cp = asset(d["cover"])
            if not cp.is_file():
                errors.append("封面文件不存在，请重新上传")
            else:
                cli.image_digest(cp)
                cover_check = {"file": d["cover"], "size": cp.stat().st_size, "ok": True}
        except ValueError as exc:
            errors.append(f"封面校验失败：{exc}")
    elif isinstance(d.get("cover_meta"), dict):
        cm = d["cover_meta"]
        ext = str(cm.get("ext") or "").lower().lstrip(".")
        sz = int(cm.get("size") or 0)
        if ext not in ("jpg", "jpeg", "png"):
            errors.append("封面仅支持 JPG / PNG")
        elif sz <= 0 or sz > 50 * 1024**2:
            errors.append("封面大小无效（需大于 0 且不超过 50 MB）")
        else:
            if sz > 20 * 1024**2:
                warnings.append(f"封面体积偏大（{sz / 1024**2:.1f} MB）")
            cover_check = {"name": cm.get("name", "cover"), "ext": ext, "size": sz, "local": True, "ok": True}

    # 5. Text & platform rules
    title = (d.get("title") or "").strip()
    body = (d.get("body") or "").strip()
    tags_list = cli.parse_tags(d.get("tags", ""))
    if not title or "\n" in title or "\r" in title:
        errors.append("标题不能为空且不能包含换行")

    seen_platforms = set()
    for key in valid_keys:
        plat = acc_map[key]["platform"]
        if plat in seen_platforms:
            continue
        seen_platforms.add(plat)
        rule = PLATFORM_RULES.get(plat)
        if not rule:
            continue
        if len(title) > rule["title_max"]:
            warnings.append(f"{rule['name']}标题建议不超过 {rule['title_max']} 字（当前 {len(title)} 字）")
        if len(body) > rule["body_max"]:
            warnings.append(f"{rule['name']}正文建议不超过 {rule['body_max']} 字（当前 {len(body)} 字）")
        if len(tags_list) > rule["tags_max"]:
            warnings.append(f"{rule['name']}话题建议不超过 {rule['tags_max']} 个（当前 {len(tags_list)} 个）")
        media_count = len(raw_media or media_meta or [])
        if kind == "images" and media_count > rule["images_max"]:
            warnings.append(f"{rule['name']}图文建议不超过 {rule['images_max']} 张（当前 {media_count} 张）")

    # 6. Schedule
    now = int(time.time())
    due = now
    method = "立即"
    raw_at = d.get("at")
    if d.get("scheduled") and not raw_at:
        errors.append("请选择定时时间")
    elif raw_at == "now":
        errors.append("请设置有效的定时时间")
    elif raw_at:
        try:
            due = cli.parse_time(str(raw_at))
            if due <= now:
                errors.append("定时时间必须晚于当前北京时间")
            method = "定时"
        except ValueError:
            errors.append(f"定时时间格式无效：{raw_at}（示例：2026-12-28 20:00）")

    # 7. Duplicate detection (once_per_account)
    dup_checks = []
    if checksum and valid_keys:
        for key in valid_keys:
            row = db.execute(
                "SELECT id, status, title FROM jobs WHERE account=? AND digest=? AND status IN ('pending','running','submitted','unknown') LIMIT 1",
                (key, checksum),
            ).fetchone()
            if row:
                dup_checks.append(
                    {"account": key, "existing_job_id": row["id"], "status": row["status"], "title": row["title"]}
                )
                errors.append(
                    f"防重拦截：账号 {key} 已有相同媒体任务 #{row['id']}（状态：{row['status']}，标题：{row['title']}）"
                )

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "checksum": checksum,
        "checks": {
            "accounts": acc_checks,
            "media": media_checks,
            "cover": cover_check,
            "text": {
                "title_len": len(title),
                "body_len": len(body),
                "tags": tags_list,
                "tag_count": len(tags_list),
            },
            "schedule": {
                "method": method,
                "due": due,
                "due_str": cli.format_ts(due),
            },
            "duplicates": dup_checks,
        },
        "normalized": {
            "accounts": valid_keys,
            "kind": kind,
            "media": raw_media or [],
            "cover": d.get("cover") or "",
            "title": title,
            "body": body,
            "tags": " ".join("#" + t for t in tags_list),
            "access": access,
            "at": str(raw_at) if raw_at else "",
            "scheduled": method == "定时",
        },
    }


def publish(db, d):
    if not isinstance(d, dict):
        raise ValueError("参数格式错误")
    if d.get("dry_run"):
        report = validate_payload(db, d)
        if not report["ok"]:
            return {"dry_run": True, "ok": False, "error": "；".join(report["errors"]), "validation": report}, 400
        acc_map, _ = merged_accounts(include_avatars=False)
        would = []
        sched = report["checks"]["schedule"]
        for key in report["normalized"]["accounts"]:
            info = acc_map[key]
            would.append(
                {
                    "account": key,
                    "name": info.get("actual") or info.get("name"),
                    "platform": info["platform"],
                    "kind": report["normalized"]["kind"],
                    "title": report["normalized"]["title"],
                    "access": report["normalized"]["access"],
                    "method": sched["method"],
                    "due": sched["due"],
                    "due_str": sched["due_str"],
                }
            )
        return {
            "dry_run": True,
            "ok": True,
            "would_enqueue": would,
            "warnings": report["warnings"],
            "validation": report,
        }, 200

    raw_media = d.get("media")
    keys = d.get("accounts")
    kind = d.get("kind")
    access = d.get("access", "公开")
    if (
        not isinstance(raw_media, list)
        or not raw_media
        or not isinstance(keys, list)
        or not keys
        or any(not isinstance(k, str) for k in keys)
        or len(set(keys)) != len(keys)
        or kind not in ("video", "images")
        or access not in ("公开", "私密", "仅好友")
    ):
        raise ValueError("请选择账号和媒体")
    files = []
    for item in raw_media:
        p = asset(item)
        if not p.is_file():
            raise ValueError("素材文件不存在，请重新上传")
        files.append(str(p))
    if kind == "video" and len(files) != 1:
        raise ValueError("请选择一条视频")
    if kind == "images" and len(files) > 30:
        raise ValueError("单次图文最多支持 30 张图片")
    cover = ""
    if d.get("cover"):
        cp = asset(d["cover"])
        if not cp.is_file():
            raise ValueError("封面文件不存在，请重新上传")
        cover = str(cp)
    if d.get("scheduled") and not d.get("at"):
        raise ValueError("请选择定时时间")
    if d.get("at") == "now":
        raise ValueError("请设置有效的定时时间")
    due = cli.parse_time(d.get("at") or "now")
    if d.get("at") and due <= time.time():
        raise ValueError("请设置未来时间")
    checksum = cli.media_digest(files, kind)
    ids = []
    with lock:
        db.execute("BEGIN IMMEDIATE")
        try:
            for key in keys:
                args = SimpleNamespace(
                    account=key,
                    video=files[0],
                    images=files if kind == "images" else None,
                    cover=cover,
                    at=due,
                    access=access,
                    title=d["title"],
                    body=d.get("body", ""),
                    tags=d.get("tags", ""),
                    form=d,
                )
                ids.append(db.execute(cli.INSERT, cli.job_values(args, checksum)).lastrowid)
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    return {"ids": ids}, 200


def parse_scutil_proxy(text):
    """Parse macOS `scutil --proxy` output into structured proxy settings."""
    kv = {}
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*:\s*(.+?)\s*$", line)
        if m:
            kv[m.group(1)] = m.group(2)

    def endpoint(enable_key, host_key, port_key):
        if kv.get(enable_key) == "1" and kv.get(host_key) and kv.get(port_key):
            return f"{kv[host_key]}:{kv[port_key]}"
        return ""

    http_ep = endpoint("HTTPEnable", "HTTPProxy", "HTTPPort")
    https_ep = endpoint("HTTPSEnable", "HTTPSProxy", "HTTPSPort")
    socks_ep = endpoint("SOCKSEnable", "SOCKSProxy", "SOCKSPort")
    return {
        "enabled": bool(http_ep or https_ep or socks_ep),
        "http": http_ep,
        "https": https_ep,
        "socks": socks_ep,
    }


def read_system_proxy():
    try:
        res = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0:
            return parse_scutil_proxy(res.stdout)
    except Exception:
        pass
    return {"enabled": False, "http": "", "https": "", "socks": ""}


def _clean_cn_place(text):
    s = str(text or "").strip()
    for suf in ("省", "市", "自治区", "特别行政区"):
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
            break
    return s


def _clean_isp(text):
    s = str(text or "").strip()
    for token in ("联通", "电信", "移动", "广电", "铁通", "教育网"):
        if token in s:
            return token
    return s


def parse_ip_response(source, raw_bytes):
    """Parse IP and geo metadata from pconline / ipip / ip-api responses."""
    if not raw_bytes:
        return None
    if source == "pconline":
        text = raw_bytes.decode("gb18030", errors="replace").strip()
        data = json.loads(text)
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return None
        pro = _clean_cn_place(data.get("pro"))
        city = _clean_cn_place(data.get("city"))
        addr = str(data.get("addr") or "").strip()
        isp = _clean_isp(addr.split()[-1] if addr else "")
        if pro:
            is_cn = not bool(NON_MAINLAND_CN_RE.search(pro + " " + city + " " + addr))
            parts = ["中国"]
            for p in (pro, city):
                if p and p not in parts:
                    parts.append(p)
            if isp and isp not in parts and isp != pro and isp != city:
                parts.append(isp)
            location = " ".join(parts)
            short_loc = (city or pro) + (isp if isp and isp not in (city or pro) else "")
            return {
                "ip": ip,
                "location": location,
                "short_location": short_loc or location,
                "is_mainland_cn": is_cn,
                "source": source,
            }
        # Overseas or unknown province in pconline
        is_cn = ("中国" in addr) and not bool(NON_MAINLAND_CN_RE.search(addr))
        loc = addr or "海外/未知"
        return {
            "ip": ip,
            "location": loc,
            "short_location": loc.replace(" ", "")[:18],
            "is_mainland_cn": is_cn,
            "source": source,
        }

    text = raw_bytes.decode("utf-8", errors="replace").strip()
    data = json.loads(text)
    if source == "ipip":
        if data.get("ret") != "ok" or not isinstance(data.get("data"), dict):
            return None
        d = data["data"]
        ip = str(d.get("ip") or "").strip()
        locs = [str(x).strip() for x in (d.get("location") or []) if str(x).strip()]
        if not ip:
            return None
        country = locs[0] if locs else ""
        joined = " ".join(locs)
        is_cn = country == "中国" and not bool(NON_MAINLAND_CN_RE.search(joined))
        dedup = []
        for item in locs:
            if item not in dedup:
                dedup.append(item)
        location = " ".join(dedup) or "未知"
        short_parts = [x for x in dedup if x != "中国"]
        short_loc = "".join(short_parts[:2]) or location
        return {
            "ip": ip,
            "location": location,
            "short_location": short_loc,
            "is_mainland_cn": is_cn,
            "source": source,
        }

    if source == "ipapi":
        if data.get("status") != "success":
            return None
        ip = str(data.get("query") or "").strip()
        if not ip:
            return None
        cc = str(data.get("countryCode") or "").upper()
        country = str(data.get("country") or "").strip()
        region = _clean_cn_place(data.get("regionName"))
        city = _clean_cn_place(data.get("city"))
        isp = _clean_isp(data.get("isp"))
        joined = f"{country} {region} {city}"
        is_cn = cc == "CN" and not bool(NON_MAINLAND_CN_RE.search(joined))
        parts = []
        for x in (country, region, city, isp if is_cn else ""):
            if x and x not in parts:
                parts.append(x)
        location = " ".join(parts) or cc or "未知"
        short_loc = "".join([x for x in parts if x != "中国"][:2]) or location
        return {
            "ip": ip,
            "location": location,
            "short_location": short_loc,
            "is_mainland_cn": is_cn,
            "source": source,
        }
    return None


def probe_egress(proxy_url=None, timeout=3.0):
    """Probe outbound IP & location via multi-source fallback. Never uses env proxies unintentionally."""
    handler = (
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        if proxy_url
        else urllib.request.ProxyHandler({})
    )
    opener = urllib.request.build_opener(handler)
    sources = (
        ("pconline", "https://whois.pconline.com.cn/ipJson.jsp?json=true"),
        ("ipip", "https://myip.ipip.net/json"),
        ("ipapi", "http://ip-api.com/json/?lang=zh-CN"),
    )
    fallback_result = None
    for source, url in sources:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cn-social-publisher/2.1"})
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(65536)
            parsed = parse_ip_response(source, raw)
            if not parsed:
                continue
            # If pconline returned overseas with blank province, prefer ipip/ipapi for richer city info
            if source == "pconline" and not parsed["is_mainland_cn"]:
                fallback_result = parsed
                continue
            return parsed
        except Exception:
            continue
    return fallback_result


def detect_network(force=False):
    """Detect Chrome effective outbound IP and macOS system proxy global-overseas risk (60s cached)."""
    now = time.time()
    if not force:
        with _net_cache_lock:
            if _net_cache["data"] is not None and now - _net_cache["stamp"] < NET_CACHE_TTL:
                cached = dict(_net_cache["data"])
                cached["cached"] = True
                return cached

    use_sys_proxy = os.getenv("CN_PUB_SYSTEM_PROXY") == "1"
    sys_proxy = read_system_proxy()
    sys_http_url = f"http://{sys_proxy['http'] or sys_proxy['https']}" if (sys_proxy["http"] or sys_proxy["https"]) else ""

    direct_info = probe_egress(proxy_url=None, timeout=3.0)
    sys_cn_info = probe_egress(proxy_url=sys_http_url, timeout=3.0) if sys_http_url else None

    effective = sys_cn_info if (use_sys_proxy and sys_http_url) else direct_info
    chrome_policy = f"system-proxy ({sys_http_url})" if (use_sys_proxy and sys_http_url) else "direct (--no-proxy-server)"

    eff_ip = (effective or {}).get("ip", "")
    eff_loc = (effective or {}).get("location", "")
    eff_short = (effective or {}).get("short_location", "")
    eff_cn = bool(effective and effective.get("is_mainland_cn"))

    sys_global_overseas = bool(sys_cn_info and not sys_cn_info.get("is_mainland_cn"))
    warning = ""
    risk = False

    if not effective or not eff_ip:
        proxy_mode = "检测失败"
        risk = True
        warning = "无法获取出口 IP（请求超时或网络受限），请检查服务器网络连接"
    elif not eff_cn:
        proxy_mode = "⚠️ 全局海外代理风险"
        risk = True
        warning = f"当前 Chrome 实际出口为非中国大陆 IP（{eff_ip} · {eff_loc}），检测到海外/全局代理出口，请检查服务器代理后再扫码或发布"
    elif sys_global_overseas:
        proxy_mode = "⚠️ 全局海外代理风险"
        risk = True
        warning = (
            f"检测到服务器系统代理（{sys_proxy['http'] or sys_proxy['https']}）处于全局海外模式"
            f"（国内地址出口 {sys_cn_info['ip']} · {sys_cn_info['location']}），请切回规则分流或关闭全局代理后再操作"
        )
    elif use_sys_proxy and sys_http_url:
        proxy_mode = "规则分流"
    else:
        proxy_mode = "直连隔离"

    checked_ts = int(time.time())
    result = {
        "ok": not risk,
        "effective_ip": eff_ip,
        "location": eff_loc,
        "short_location": eff_short or eff_loc,
        "is_mainland_cn": eff_cn,
        "proxy_mode": proxy_mode,
        "risk": risk,
        "warning": warning,
        "chrome_proxy_policy": chrome_policy,
        "system_proxy": {
            **sys_proxy,
            "cn_probe_ip": (sys_cn_info or {}).get("ip", ""),
            "cn_probe_location": (sys_cn_info or {}).get("location", ""),
            "cn_probe_mainland": sys_cn_info.get("is_mainland_cn") if sys_cn_info else None,
        },
        "source": (effective or {}).get("source", ""),
        "checked": checked_ts,
        "checked_str": cli.format_ts(checked_ts),
        "cached": False,
    }
    with _net_cache_lock:
        _net_cache["stamp"] = time.time()
        _net_cache["data"] = dict(result)
    return result


def doctor_report(db, refresh_network=False):
    now = int(time.time())
    acc_map, auths = merged_accounts(include_avatars=False)
    acc_summary = {"total": len(acc_map), "valid": 0, "expired": 0, "unchecked": 0, "busy": 0, "by_platform": {"douyin": 0, "xhs": 0}}
    for info in acc_map.values():
        h = account_health(info)
        acc_summary[h] += 1
        if info.get("busy"):
            acc_summary["busy"] += 1
        plat = info.get("platform")
        if plat in acc_summary["by_platform"]:
            acc_summary["by_platform"][plat] += 1

    job_counts = {k: 0 for k in ("pending", "running", "submitted", "failed", "unknown", "cancelled")}
    for r in db.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status"):
        job_counts[r["status"]] = r["c"]
    pending_due = db.execute("SELECT COUNT(*) FROM jobs WHERE status='pending' AND due<=?", (now,)).fetchone()[0]
    drafts_count = db.execute("SELECT COUNT(*) FROM drafts").fetchone()[0]

    # Check worker.lock state without blocking
    worker_busy = False
    lock_file = cli.STATE / "worker.lock"
    if lock_file.exists():
        try:
            with lock_file.open("a") as fp:
                try:
                    fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fp, fcntl.LOCK_UN)
                except (BlockingIOError, OSError) as exc:
                    if isinstance(exc, BlockingIOError) or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                        worker_busy = True
        except OSError:
            pass

    # Optional launchd check on macOS
    launchd_loaded = None
    try:
        res = subprocess.run(
            ["launchctl", "list", "local.cn-social-publisher"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        launchd_loaded = res.returncode == 0
    except Exception:
        launchd_loaded = None

    logs_dir = Path.home() / "Library" / "Logs"
    pub_log = logs_dir / "cn-publisher.log"
    pub_err = logs_dir / "cn-publisher.err"
    last_log_mtime = int(pub_log.stat().st_mtime) if pub_log.is_file() else 0
    err_lines = []
    if pub_err.is_file():
        try:
            err_lines = [ln for ln in pub_err.read_text(errors="replace").splitlines() if ln.strip()][-5:]
        except OSError:
            pass

    usage = shutil.disk_usage(cli.STATE)
    uploads_dir = cli.STATE / "uploads"
    uploads_files = [p for p in uploads_dir.iterdir() if p.is_file()] if uploads_dir.is_dir() else []
    uploads_bytes = sum(p.stat().st_size for p in uploads_files)
    debug_dir = cli.STATE / "debug"
    debug_count = len([p for p in debug_dir.glob("*.png")]) if debug_dir.is_dir() else 0

    return {
        "ok": True,
        "service": {
            "status": "ok",
            "version": API_VERSION,
            "server_time": now,
            "server_time_str": cli.format_ts(now),
        },
        "network": detect_network(force=refresh_network),
        "scheduler": {
            "launchd_loaded": launchd_loaded,
            "worker_busy": worker_busy,
            "pending_due": pending_due,
            "last_log_mtime": last_log_mtime,
            "last_log_str": cli.format_ts(last_log_mtime),
            "err_tail": err_lines,
        },
        "disk": {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "free_gb": round(usage.free / (1024**3), 2),
            "uploads_count": len(uploads_files),
            "uploads_bytes": uploads_bytes,
            "uploads_mb": round(uploads_bytes / (1024**2), 2),
            "debug_count": debug_count,
        },
        "accounts": acc_summary,
        "authorizations_active": len(auths),
        "jobs": job_counts,
        "drafts_count": drafts_count,
    }


def stats_report(db, days_param="7"):
    raw = str(days_param or "7").strip().lower()
    if raw in ("all", "0"):
        days = 0
        range_label = "all"
    else:
        try:
            days = max(1, min(3650, int(raw)))
        except ValueError:
            raise ValueError("days 仅支持正整数或 all")
        range_label = str(days)

    def sh_day(ts):
        return (int(ts or 0) + 28800) // 86400

    now_day = sh_day(time.time())
    all_jobs = [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY id DESC")]
    all_snaps = [dict(r) for r in db.execute("SELECT * FROM snapshots ORDER BY stamp DESC LIMIT 500")]
    acc_map, _ = merged_accounts(include_avatars=False)

    if days:
        start_day = now_day - days + 1
    else:
        candidates = [now_day]
        candidates.extend(sh_day(j.get("created") or j.get("due")) for j in all_jobs if (j.get("created") or j.get("due")))
        candidates.extend(sh_day(s.get("stamp")) for s in all_snaps if s.get("stamp"))
        start_day = min(candidates)

    rows = [j for j in all_jobs if sh_day(j.get("created") or j.get("due")) >= start_day]
    counts = {k: 0 for k in ("pending", "running", "submitted", "failed", "unknown", "cancelled")}
    by_platform = {"douyin": 0, "xhs": 0}
    by_account = {}
    daily_map = {}

    for j in rows:
        st = j.get("status")
        if st in counts:
            counts[st] += 1
        d_idx = sh_day(j.get("created") or j.get("due"))
        d_str = datetime.fromtimestamp(d_idx * 86400 - 28800, cli.TZ).strftime("%Y-%m-%d")
        bucket = daily_map.setdefault(d_str, {"date": d_str, "submitted": 0, "failed": 0, "pending": 0})
        if st in ("submitted", "failed", "pending"):
            bucket[st] += 1
        acc_entry = by_account.setdefault(
            j["account"],
            {
                "account": j["account"],
                "name": acc_map.get(j["account"], {}).get("actual") or j.get("name") or j["account"],
                "platform": j["platform"],
                "submitted": 0,
                "failed": 0,
                "pending": 0,
            },
        )
        if st in ("submitted", "failed", "pending"):
            acc_entry[st] += 1
        if st == "submitted" and j["platform"] in by_platform:
            by_platform[j["platform"]] += 1

    ok = counts["submitted"]
    fail = counts["failed"]
    success_rate = round(100.0 * ok / (ok + fail), 1) if (ok + fail) else None

    snaps_out = {}
    for key, info in acc_map.items():
        snap = next((s for s in all_snaps if s["account"] == key and sh_day(s["stamp"]) >= start_day), None)
        snaps_out[key] = {
            "account": key,
            "name": info.get("actual") or info.get("name"),
            "platform": info["platform"],
            "status": info.get("status", "未检查"),
            "stamp": snap["stamp"] if snap else 0,
            "stamp_str": cli.format_ts(snap["stamp"]) if snap else "",
            "data": json.loads(snap["data"]) if snap else None,
        }

    return {
        "range": range_label,
        "summary": {
            "total": len(rows),
            **counts,
            "success_rate": success_rate,
        },
        "by_platform": by_platform,
        "by_account": sorted(by_account.values(), key=lambda x: (-x["submitted"], x["account"])),
        "daily": sorted(daily_map.values(), key=lambda x: x["date"]),
        "snapshots": snaps_out,
    }


def query_records(db, params):
    acc_map, _ = merged_accounts(include_avatars=False)
    where = []
    args = []
    for col in ("status", "platform", "account", "kind", "method"):
        val = (params.get(col, [""])[0] or "").strip()
        if val:
            where.append(f"{col}=?")
            args.append(val)
    q = (params.get("q", [""])[0] or "").strip().lower()
    try:
        limit = max(1, min(500, int(params.get("limit", ["50"])[0] or "50")))
        offset = max(0, int(params.get("offset", ["0"])[0] or "0"))
    except ValueError:
        raise ValueError("limit / offset 参数无效")

    sql = "SELECT * FROM jobs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC"
    rows = [enrich_job(r, acc_map) for r in db.execute(sql, args)]
    if q:
        rows = [
            r
            for r in rows
            if q
            in " ".join(
                str(r.get(k) or "") for k in ("id", "title", "body", "detail", "account", "name", "account_display")
            ).lower()
        ]
    total = len(rows)
    return {"total": total, "limit": limit, "offset": offset, "records": rows[offset : offset + limit]}


def parse_range(header, total):
    if not header or not header.startswith("bytes="):
        return None
    spec = header[6:].split(",")[0].strip()
    m = re.fullmatch(r"(\d*)-(\d*)", spec)
    if not m or (not m[1] and not m[2]):
        raise ValueError("invalid range")
    if not m[1]:
        length = int(m[2])
        if length <= 0:
            raise ValueError("invalid range")
        start = max(0, total - length)
        end = total - 1
    else:
        start = int(m[1])
        end = int(m[2]) if m[2] else total - 1
    if start >= total or start > end:
        raise ValueError("range not satisfiable")
    return start, min(end, total - 1)


def save_draft_record(db, data):
    if not isinstance(data, dict):
        raise ValueError("草稿格式无效")
    payload = dict(data)
    draft_id = payload.pop("draftId", None)
    if draft_id is None and "id" in payload:
        draft_id = payload.pop("id")
    draft_ver = payload.pop("draftVersion", None)
    now = int(time.time())
    with lock:
        if draft_id is not None:
            row = db.execute("SELECT updated FROM drafts WHERE id=?", (int(draft_id),)).fetchone()
            if not row or (draft_ver is not None and int(draft_ver) != row["updated"]):
                return {"conflict": True}
            new_ver = max(now, int(row["updated"]) + 1)
            if not db.execute(
                "UPDATE drafts SET data=?,updated=? WHERE id=? AND updated=?",
                (json.dumps(payload, ensure_ascii=False), new_ver, int(draft_id), row["updated"]),
            ).rowcount:
                return {"conflict": True}
            return {"id": int(draft_id), "updated": new_ver}
        row = db.execute(
            "INSERT INTO drafts(data,updated) VALUES(?,?)",
            (json.dumps(payload, ensure_ascii=False), now),
        )
        return {"id": row.lastrowid, "updated": now}


def enrich_draft(row):
    item = dict(row)
    try:
        item["payload"] = json.loads(item.get("data") or "{}")
    except Exception:
        item["payload"] = {}
    item["updated_str"] = cli.format_ts(item.get("updated"))
    return item


class Handler(BaseHTTPRequestHandler):
    timeout = 120

    def has_bearer(self):
        return secrets.compare_digest(
            self.headers.get("Authorization", "").encode(), b"Bearer " + self.server.token.encode()
        )

    def has_media_cookie(self):
        raw = self.headers.get("Cookie", "")
        if not raw:
            return False
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return False
        morsel = jar.get(MEDIA_COOKIE)
        if not morsel:
            return False
        return secrets.compare_digest(morsel.value, media_cookie_value(self.server.token))

    def read_json_body(self, allow_empty=False):
        size = int(self.headers.get("Content-Length", "0"))
        if size == 0 and allow_empty:
            return {}
        if not 0 < size <= 1048576:
            raise ValueError("请求体大小无效")
        return json.loads(self.rfile.read(size))

    def reply(self, obj, status=200, mime="application/json", extra_headers=None):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def stream_file(self, path, mime):
        total = path.stat().st_size
        range_header = self.headers.get("Range")
        start, end, code = 0, total - 1, 200
        if range_header:
            try:
                parsed = parse_range(range_header, total)
                if parsed is not None:
                    start, end = parsed
                    code = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = max(0, end - start + 1) if total > 0 else 0
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if self.command == "HEAD" or length == 0:
            return
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1048576, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def handle_api(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        params = parse_qs(parsed.query)
        if self.command in ("GET", "HEAD") and route == "/":
            return self.reply((cli.ROOT / "index.html").read_bytes(), mime="text/html; charset=utf-8")
        if route == "/favicon.ico":
            return self.reply(b"", 204, "image/x-icon")
        if route == "/api/health":
            return self.reply({"ok": True, "version": API_VERSION})
        if self.command == "POST" and route == "/api/logout":
            return self.reply(
                {"ok": True},
                extra_headers=[
                    ("Set-Cookie", f"{MEDIA_COOKIE}=; Path=/api; HttpOnly; SameSite=Strict; Max-Age=0"),
                ],
            )
        is_readonly_asset = self.command in ("GET", "HEAD") and (
            route.startswith("/api/media/") or route.startswith("/api/debug/")
        )
        if is_readonly_asset:
            if not (self.has_bearer() or self.has_media_cookie()):
                return self.reply({"error": "请输入正确的控制台密钥"}, 401)
            if route.startswith("/api/media/"):
                path = asset(route.removeprefix("/api/media/"))
                if path.is_file():
                    mime = {".mp4": "video/mp4", ".png": "image/png", ".jpg": "image/jpeg"}[path.suffix]
                    return self.stream_file(path, mime)
                return self.reply({"error": "资源不存在"}, 404)
            path = debug_asset(route.removeprefix("/api/debug/"))
            if path.is_file():
                return self.stream_file(path, "image/png")
            return self.reply({"error": "资源不存在"}, 404)

        if not self.has_bearer():
            return self.reply({"error": "请输入正确的控制台密钥"}, 401)
        with closing(cli.connect()) as db:
            if self.command in ("GET", "HEAD"):
                if route == "/api/state":
                    acc, authorizations = merged_accounts(include_avatars=True)
                    rows = db.execute(
                        "SELECT id,account,name,platform,title,due,status,detail,body,created,method,kind,access,form,submitted_at FROM jobs ORDER BY id DESC"
                    )
                    jobs_list = []
                    for r in rows:
                        d = dict(r)
                        d["submitted_at"] = int(d.get("submitted_at") or 0)
                        d["screenshot"] = find_job_screenshot(r)
                        jobs_list.append(d)
                    cookie_val = media_cookie_value(self.server.token)
                    return self.reply(
                        {
                            "accounts": acc,
                            "authorizations": authorizations,
                            "jobs": jobs_list,
                            "drafts": [dict(r) for r in db.execute("SELECT * FROM drafts ORDER BY id DESC")],
                            "stats": [dict(r) for r in db.execute("SELECT * FROM snapshots ORDER BY stamp DESC LIMIT 500")],
                        },
                        extra_headers=[
                            ("Set-Cookie", f"{MEDIA_COOKIE}={cookie_val}; Path=/api; HttpOnly; SameSite=Strict"),
                        ],
                    )
                if route == "/api/doctor":
                    refresh_net = (params.get("refresh", ["0"])[0] or "0") in ("1", "true", "yes")
                    return self.reply(doctor_report(db, refresh_network=refresh_net))
                if route == "/api/network":
                    refresh_net = (params.get("refresh", ["0"])[0] or "0") in ("1", "true", "yes")
                    return self.reply(detect_network(force=refresh_net))
                if route == "/api/accounts":
                    inc_av = (params.get("include_avatars", ["0"])[0] or "0") in ("1", "true", "yes")
                    acc, auths = merged_accounts(include_avatars=inc_av)
                    pf = (params.get("platform", [""])[0] or "").strip()
                    stf = (params.get("status", [""])[0] or "").strip().lower()
                    items = []
                    for k, info in acc.items():
                        h = account_health(info)
                        if pf and info.get("platform") != pf:
                            continue
                        if stf and h != stf:
                            continue
                        actual = (info.get("actual") or "").strip()
                        note = (info.get("name") or "").strip()
                        items.append(
                            {
                                "account": k,
                                **info,
                                "display_name": actual or note or k,
                                "health": h,
                                "checked_str": cli.format_ts(info.get("checked")),
                            }
                        )
                    return self.reply({"accounts": items, "authorizations": auths})
                m_qr = re.fullmatch(r"/api/accounts/login-qr/([a-z0-9_-]+)", route)
                if m_qr:
                    key = m_qr.group(1)
                    with lock:
                        s = sessions.get(key)
                        acc_map = accounts()
                        in_accounts = key in acc_map
                        if s:
                            st = session_state(s)
                            return self.reply(
                                {
                                    "account": key,
                                    **st,
                                    "done": not st["busy"],
                                    "ok": (not st["busy"]) and st["status"] == "登录有效",
                                    "saved": in_accounts,
                                }
                            )
                        if in_accounts:
                            info = acc_map[key]
                            return self.reply(
                                {
                                    "account": key,
                                    "status": info.get("status", "未检查"),
                                    "busy": False,
                                    "checked": info.get("checked"),
                                    "qr": False,
                                    "done": True,
                                    "ok": info.get("status") == "登录有效",
                                    "saved": True,
                                }
                            )
                    return self.reply({"error": "未找到登录会话"}, 404)
                if route.startswith("/api/qr/"):
                    key = route.removeprefix("/api/qr/")
                    if "/" not in key and re.fullmatch(r"[a-z0-9_-]+", key):
                        with lock:
                            s = sessions.get(key)
                            if s and s["path"].is_file():
                                return self.reply(s["path"].read_bytes(), mime="image/png")
                if route.startswith("/api/qr-frame/"):
                    key = route.removeprefix("/api/qr-frame/")
                    if "/" not in key and re.fullmatch(r"[a-z0-9_-]+", key):
                        with lock:
                            s = sessions.get(key)
                            fpath = s.get("frame_path") if s else None
                            ended = bool(s and (not s.get("busy") or not s.get("verify")))
                        if fpath and fpath.is_file():
                            return self.reply(fpath.read_bytes(), mime="image/png")
                        if ended or key in accounts():
                            return self.reply(b"", 204, "image/png")
                if route == "/api/drafts":
                    rows = [enrich_draft(r) for r in db.execute("SELECT * FROM drafts ORDER BY id DESC")]
                    return self.reply({"drafts": rows})
                m_draft = re.fullmatch(r"/api/drafts/(\d+)", route)
                if m_draft:
                    row = db.execute("SELECT * FROM drafts WHERE id=?", (int(m_draft.group(1)),)).fetchone()
                    if not row:
                        return self.reply({"error": "草稿不存在"}, 404)
                    return self.reply(enrich_draft(row))
                if route == "/api/records":
                    return self.reply(query_records(db, params))
                m_rec = re.fullmatch(r"/api/records/(\d+)", route)
                if m_rec:
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (int(m_rec.group(1)),)).fetchone()
                    if not row:
                        return self.reply({"error": "记录不存在"}, 404)
                    acc_map, _ = merged_accounts(include_avatars=False)
                    return self.reply(enrich_job(row, acc_map))
                m_shot = re.fullmatch(r"/api/records/(\d+)/screenshot", route)
                if m_shot:
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (int(m_shot.group(1)),)).fetchone()
                    if not row:
                        return self.reply({"error": "记录不存在"}, 404)
                    shot = find_job_screenshot(row)
                    if not shot:
                        return self.reply({"error": "该任务没有可用的失败现场截图"}, 404)
                    path = debug_asset(shot)
                    if not path.is_file():
                        return self.reply({"error": "截图文件不存在"}, 404)
                    return self.stream_file(path, "image/png")
                if route == "/api/stats":
                    days_val = (params.get("days", ["7"])[0] or "7").strip()
                    return self.reply(stats_report(db, days_val))

            elif self.command == "DELETE":
                m_draft = re.fullmatch(r"/api/drafts/(\d+)", route)
                if m_draft:
                    did = int(m_draft.group(1))
                    with lock:
                        if not db.execute("DELETE FROM drafts WHERE id=?", (did,)).rowcount:
                            return self.reply({"error": "草稿不存在"}, 404)
                    return self.reply({"ok": True, "id": did})
                if route.startswith("/api/media/"):
                    name = route.removeprefix("/api/media/")
                    res = delete_media_file(db, name)
                    if res is None:
                        return self.reply({"error": "素材不存在"}, 404)
                    return self.reply(res)

            elif self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if route.startswith("/api/media/") and route != "/api/media/delete":
                    if not 0 < size <= 2**31:
                        raise ValueError("请求大小无效，视频上限约 2 GB")
                    ext = route.removeprefix("/api/media/")
                    if "/" in ext:
                        raise ValueError("素材无效")
                    return self.reply(store_file(self.rfile, size, ext))
                if route == "/api/jobs":
                    if not 0 < size <= 2**31:
                        raise ValueError("请求大小无效，视频上限约 2 GB")
                    return self.reply(upload(db, self.rfile, size))

                allow_empty = route in ("/api/accounts/check", "/api/stats/refresh") or bool(
                    re.fullmatch(r"/api/(records|drafts)/\d+/(retry|cancel|clone|publish|rm)", route)
                )
                data = self.read_json_body(allow_empty=allow_empty)

                if route == "/api/media/delete":
                    res = delete_media_file(db, data["file"])
                    if res is None:
                        return self.reply({"error": "素材不存在"}, 404)
                    return self.reply(res)
                if route == "/api/validate":
                    return self.reply(validate_payload(db, data))
                if route == "/api/publish":
                    res, status_code = publish(db, data)
                    return self.reply(res, status=status_code)
                if route == "/api/draft":
                    res = save_draft_record(db, data)
                    if not res.get("conflict"):
                        res = {"id": res["id"]}
                    return self.reply(res)
                if route == "/api/drafts/save":
                    return self.reply(save_draft_record(db, data))
                if route == "/api/discard":
                    did = int(data["id"])
                    draft_ver = data.get("draftVersion")
                    with lock:
                        row = db.execute("SELECT updated FROM drafts WHERE id=?", (did,)).fetchone()
                        if not row or (draft_ver is not None and int(draft_ver) != row["updated"]):
                            return self.reply({"conflict": True})
                        db.execute("DELETE FROM drafts WHERE id=? AND updated=?", (did, row["updated"]))
                    return self.reply({"ok": True})
                if route == "/api/retry":
                    if not db.execute(
                        "UPDATE jobs SET status='pending',detail='',due=?,method='立即',submitted_at=0 WHERE id=? AND status='failed'",
                        (int(time.time()), int(data["id"])),
                    ).rowcount:
                        raise ValueError("仅明确失败的任务允许重试")
                    return self.reply({"ok": True})
                if route in ("/api/login-interact", "/api/accounts/login-interact"):
                    return self.reply(login_interact(data))
                if route in (
                    "/api/add",
                    "/api/authorize",
                    "/api/metrics",
                    "/api/stop-qr",
                    "/api/delete",
                    "/api/check",
                    "/api/login-qr",
                ):
                    return self.reply(manage(db, route.removeprefix("/api/"), data))
                if route == "/api/cancel":
                    cli.queue(db, SimpleNamespace(cmd="cancel", id=int(data["id"])))
                    return self.reply({"ok": True})

                # New RESTful CLI routes
                if route == "/api/accounts/add":
                    action = "authorize" if data.get("authorize") else "add"
                    return self.reply(manage(db, action, data))
                if route == "/api/accounts/rm":
                    return self.reply(manage(db, "delete", data))
                if route == "/api/accounts/check":
                    return self.reply(trigger_batch_action(db, "check", data))
                if route == "/api/accounts/login-qr":
                    if data.get("account"):
                        return self.reply(manage(db, "login-qr", data))
                    return self.reply(manage(db, "authorize", data))
                if route == "/api/stats/refresh":
                    return self.reply(trigger_batch_action(db, "metrics", data))

                m_draft_rm = re.fullmatch(r"/api/drafts/(\d+)/rm", route)
                if m_draft_rm:
                    did = int(m_draft_rm.group(1))
                    with lock:
                        if not db.execute("DELETE FROM drafts WHERE id=?", (did,)).rowcount:
                            return self.reply({"error": "草稿不存在"}, 404)
                    return self.reply({"ok": True, "id": did})

                m_draft_pub = re.fullmatch(r"/api/drafts/(\d+)/publish", route)
                if m_draft_pub:
                    did = int(m_draft_pub.group(1))
                    row = db.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
                    if not row:
                        return self.reply({"error": "草稿不存在"}, 404)
                    payload = json.loads(row["data"] or "{}")
                    if isinstance(data, dict):
                        for k in ("accounts", "at", "scheduled", "access", "title", "body", "tags", "dry_run"):
                            if k in data and data[k] is not None:
                                payload[k] = data[k]
                    keep = bool(data.get("keep_draft") or data.get("keep")) if isinstance(data, dict) else False
                    res, status_code = publish(db, payload)
                    if status_code == 200 and not payload.get("dry_run") and not keep:
                        with lock:
                            db.execute("DELETE FROM drafts WHERE id=?", (did,))
                        res["draft_deleted"] = True
                    return self.reply(res, status=status_code)

                m_rec_retry = re.fullmatch(r"/api/records/(\d+)/retry", route)
                if m_rec_retry:
                    jid = int(m_rec_retry.group(1))
                    if not db.execute(
                        "UPDATE jobs SET status='pending',detail='',due=?,method='立即',submitted_at=0 WHERE id=? AND status='failed'",
                        (int(time.time()), jid),
                    ).rowcount:
                        raise ValueError("仅明确失败的任务允许重试")
                    return self.reply({"ok": True, "id": jid})

                m_rec_cancel = re.fullmatch(r"/api/records/(\d+)/cancel", route)
                if m_rec_cancel:
                    jid = int(m_rec_cancel.group(1))
                    cli.queue(db, SimpleNamespace(cmd="cancel", id=jid))
                    return self.reply({"ok": True, "id": jid})

                m_rec_clone = re.fullmatch(r"/api/records/(\d+)/clone", route)
                if m_rec_clone:
                    jid = int(m_rec_clone.group(1))
                    row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
                    if not row:
                        return self.reply({"error": "记录不存在"}, 404)
                    form_data = json.loads(row["form"] or "{}")
                    files_list = json.loads(row["files"] or "[]")
                    media_ids = form_data.get("media") or [Path(x).name for x in files_list if x]
                    cover_id = form_data.get("cover") or (Path(row["cover"]).name if row["cover"] else "")
                    cloned = {
                        "accounts": [row["account"]],
                        "kind": row["kind"] or form_data.get("kind") or "video",
                        "media": media_ids,
                        "cover": cover_id,
                        "title": row["title"] or form_data.get("title") or "",
                        "body": form_data.get("body", row["body"] or ""),
                        "tags": form_data.get("tags", ""),
                        "access": row["access"] or form_data.get("access") or "公开",
                        "at": "",
                        "scheduled": row["method"] == "定时",
                    }
                    if isinstance(data, dict) and data.get("save_draft"):
                        saved = save_draft_record(db, cloned)
                        return self.reply({"ok": True, "draft_id": saved["id"], "payload": cloned})
                    return self.reply({"ok": True, "source_id": jid, "payload": cloned})

        self.reply({"error": "资源不存在"}, 404)

    def do_GET(self):
        try:
            self.handle_api()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except PermissionError as exc:
            self.reply({"error": str(exc)}, 409)
        except sqlite3.IntegrityError:
            self.reply({"error": "已有相同视频，整批未入队"}, 409)
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError, json.JSONDecodeError) as exc:
            self.reply({"error": str(exc)}, 400)
        except (OSError, sqlite3.Error):
            self.reply({"error": "服务或存储异常"}, 500)

    do_POST = do_GET
    do_HEAD = do_GET
    do_DELETE = do_GET


def server(host="127.0.0.1", port=18920):
    os.umask(0o077)
    cli.STATE.mkdir(exist_ok=True, mode=0o700)
    with closing(cli.connect()) as db:
        cli.schema(db)
    key = cli.STATE / "web.key"
    if not key.exists():
        key.write_text(secrets.token_urlsafe(24))
    http = ThreadingHTTPServer((host, port), Handler)
    http.token = key.read_text().strip()
    if not http.token:
        raise ValueError("缺少密钥")
    return http


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="抖音 + 小红书发布工作台网页服务")
    p.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机；受信局域网访问用 0.0.0.0）")
    return p.parse_args(argv)


if __name__ == "__main__":
    server(host=parse_args().host).serve_forever()
