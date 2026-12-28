#!/usr/bin/env python3
"""cnpub: Client CLI for a cn-social-publisher server (Douyin + Xiaohongshu)."""
import argparse
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:18920"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "cn-social-publisher"
DEFAULT_KEY_FILE = DEFAULT_CONFIG_DIR / "web.key"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "config.json"
REMOTE_ASSET_RE = re.compile(r"^[0-9a-f]{32}\.(mp4|jpg|png)$")


class CliError(Exception):
    def __init__(self, message, status=0, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def config_dir():
    env_dir = os.environ.get("CNPUB_CONFIG_DIR")
    return Path(env_dir).expanduser() if env_dir else DEFAULT_CONFIG_DIR


def key_file_path(override=None):
    if override:
        return Path(override).expanduser()
    env_key_file = os.environ.get("CNPUB_KEY_FILE")
    if env_key_file:
        return Path(env_key_file).expanduser()
    return config_dir() / "web.key"


def config_file_path():
    return config_dir() / "config.json"


def load_config():
    p = config_file_path()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_config(data):
    d = config_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    p = config_file_path()
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(p)


def resolve_url(override=None):
    if override:
        return override.rstrip("/")
    env_url = os.environ.get("CNPUB_URL")
    if env_url:
        return env_url.rstrip("/")
    cfg = load_config()
    return str(cfg.get("url") or DEFAULT_URL).rstrip("/")


def load_key(override_file=None, required=True):
    env_key = os.environ.get("CNPUB_KEY", "").strip()
    if env_key and not override_file:
        return env_key
    p = key_file_path(override_file)
    if p.is_file():
        token = p.read_text(encoding="utf-8").strip()
        if token:
            return token
    if required:
        raise CliError(f"未找到控制台密钥（{p}），请先运行：cnpub config init --host <SSH 主机名> --url <服务端地址>")
    return ""


def write_key_secure(path, token):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token.strip() + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


class DirectClient:
    """HTTP client that strictly ignores ALL_PROXY / HTTP_PROXY / HTTPS_PROXY."""

    def __init__(self, base_url, token="", timeout=60):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _headers(self, extra=None):
        h = {}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if extra:
            h.update(extra)
        return h

    def request(self, method, path, data=None, params=None, expect_binary=False):
        url = self.base_url + path
        if params:
            q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
            if q:
                url = f"{url}?{q}"
        body = None
        headers = self._headers()
        if data is not None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if expect_binary:
                    return raw
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            payload = None
            msg = f"HTTP {exc.code}"
            try:
                payload = json.loads(raw.decode("utf-8"))
                if isinstance(payload, dict) and payload.get("error"):
                    msg = str(payload["error"])
            except Exception:
                if raw:
                    msg = raw.decode("utf-8", errors="replace").strip()[:300]
            raise CliError(msg, status=exc.code, payload=payload) from None
        except urllib.error.URLError as exc:
            raise CliError(f"无法连接服务端 {self.base_url}：{exc.reason}") from None

    def upload_file(self, local_path):
        p = Path(local_path).expanduser().resolve()
        if not p.is_file():
            raise CliError(f"本地文件不存在：{p}")
        ext = p.suffix.lower().lstrip(".")
        if ext == "jpeg":
            ext = "jpg"
        if ext not in ("mp4", "jpg", "png"):
            raise CliError(f"不支持的文件格式（仅支持 mp4/jpg/png）：{p.name}")
        size = p.stat().st_size
        if size <= 0:
            raise CliError(f"文件为空：{p.name}")
        parsed = urllib.parse.urlsplit(self.base_url)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn = conn_cls(parsed.hostname, port, timeout=max(self.timeout, 300))
        try:
            conn.putrequest("POST", f"/api/media/{ext}")
            if self.token:
                conn.putheader("Authorization", f"Bearer {self.token}")
            conn.putheader("Content-Length", str(size))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.endheaders()
            with p.open("rb") as f:
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status < 200 or resp.status >= 300:
                msg = f"上传失败 (HTTP {resp.status})"
                payload = None
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    if payload.get("error"):
                        msg = payload["error"]
                except Exception:
                    pass
                raise CliError(msg, status=resp.status, payload=payload)
            return json.loads(raw.decode("utf-8"))
        except (OSError, http.client.HTTPException) as exc:
            raise CliError(f"上传连接失败（{p.name}）：{exc}") from None
        finally:
            conn.close()


def inspect_local_media(path_str, expected_kind):
    p = Path(path_str).expanduser().resolve()
    if not p.is_file():
        raise CliError(f"本地文件不存在：{p}")
    ext = p.suffix.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    with p.open("rb") as f:
        head = f.read(12)
        if expected_kind == "video":
            if ext != "mp4" or head[4:8] != b"ftyp":
                raise CliError(f"无效的 MP4 文件：{p.name}")
        else:
            if ext not in ("jpg", "png") or not head.startswith(
                (bytes.fromhex("ffd8ff"), bytes.fromhex("89504e470d0a1a0a"))
            ):
                raise CliError(f"无效的 JPG/PNG 图片：{p.name}")
        f.seek(0)
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return {
        "name": p.name,
        "path": str(p),
        "ext": ext,
        "size": p.stat().st_size,
        "sha256": sha,
    }


def parse_accounts_arg(accounts_list):
    out = []
    for raw in accounts_list or []:
        for part in str(raw).split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def build_payload_from_args(args, client, upload_local=False):
    payload = {}
    if getattr(args, "payload", None):
        pf = Path(args.payload).expanduser()
        if not pf.is_file():
            raise CliError(f"payload 文件不存在：{pf}")
        try:
            payload = json.loads(pf.read_text(encoding="utf-8"))
        except Exception as exc:
            raise CliError(f"payload JSON 解析失败：{exc}") from None
        if not isinstance(payload, dict):
            raise CliError("payload 必须是 JSON 对象")

    cli_accounts = parse_accounts_arg(getattr(args, "account", None))
    if cli_accounts:
        payload["accounts"] = cli_accounts
    if getattr(args, "title", None) is not None:
        payload["title"] = args.title
    if getattr(args, "body", None) is not None:
        payload["body"] = args.body
    if getattr(args, "tags", None) is not None:
        payload["tags"] = args.tags
    if getattr(args, "access", None) is not None:
        payload["access"] = args.access
    if getattr(args, "at", None) is not None:
        payload["at"] = args.at
        payload["scheduled"] = bool(args.at)

    raw_video = getattr(args, "video", None)
    raw_images = getattr(args, "images", None)
    raw_cover = getattr(args, "cover", None)

    if raw_video:
        payload["kind"] = "video"
        payload["media"] = [raw_video]
    elif raw_images:
        payload["kind"] = "images"
        payload["media"] = list(raw_images)
    else:
        payload.setdefault("kind", "video")

    if raw_cover is not None:
        payload["cover"] = raw_cover

    kind = payload.get("kind", "video")
    media_items = payload.get("media") or []
    remote_media = []
    local_media_meta = []
    local_paths = []
    for item in media_items:
        s = str(item)
        if REMOTE_ASSET_RE.fullmatch(s):
            remote_media.append(s)
        else:
            local_paths.append(s)

    if local_paths and remote_media:
        if not upload_local:
            raise CliError("请勿在同一批中混用本地文件路径与远端 asset ID（正式 publish 时可自动上传）")
    if local_paths:
        if upload_local:
            for lp in local_paths:
                inspect_local_media(lp, "video" if kind == "video" else "image")
                up = client.upload_file(lp)
                remote_media.append(up["file"])
            payload["media"] = remote_media
            payload.pop("media_meta", None)
        else:
            for lp in local_paths:
                local_media_meta.append(inspect_local_media(lp, "video" if kind == "video" else "image"))
            payload.pop("media", None)
            payload["media_meta"] = local_media_meta

    cover_val = payload.get("cover") or ""
    if cover_val and not REMOTE_ASSET_RE.fullmatch(str(cover_val)):
        if upload_local:
            inspect_local_media(cover_val, "image")
            up = client.upload_file(cover_val)
            payload["cover"] = up["file"]
            payload.pop("cover_meta", None)
        else:
            payload["cover_meta"] = inspect_local_media(cover_val, "image")
            payload["cover"] = ""

    return payload


def emit(data, as_json, human_fn):
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        human_fn(data)


def platform_cn(p):
    return "小红书" if p == "xhs" else "抖音" if p == "douyin" else str(p or "")


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


# ---------- Subcommand handlers ----------

def cmd_config_init(args):
    host = args.host
    remote_key = args.remote_key
    url = (getattr(args, "url", None) or DEFAULT_URL).rstrip("/")
    kpath = key_file_path(args.key_file)
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, f"cat {remote_key}"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        raise CliError(f"通过 ssh {host} 拉取密钥失败：{err or 'exit ' + str(res.returncode)}")
    token = res.stdout.strip()
    if not token:
        raise CliError("远端 web.key 为空")
    write_key_secure(kpath, token)
    save_config({"url": url})
    client = DirectClient(url, token)
    doc = client.request("GET", "/api/doctor")
    out = {
        "ok": True,
        "url": url,
        "key_file": str(kpath),
        "key_mode": oct(stat.S_IMODE(kpath.stat().st_mode)),
        "service_version": doc.get("service", {}).get("version"),
        "accounts_total": doc.get("accounts", {}).get("total", 0),
    }

    def human(d):
        print(f"✅ 已安全同步密钥至 {d['key_file']} (权限 {d['key_mode']})")
        print(f"   服务端：{d['url']}（API v{d['service_version']}，在线账号总数 {d['accounts_total']}）")

    emit(out, args.json, human)


def cmd_config_show(args):
    url = resolve_url(args.url)
    kpath = key_file_path(args.key_file)
    exists = kpath.is_file()
    mode = oct(stat.S_IMODE(kpath.stat().st_mode)) if exists else None
    out = {
        "url": url,
        "key_file": str(kpath),
        "key_exists": exists,
        "key_mode": mode,
        "env_key_set": bool(os.environ.get("CNPUB_KEY")),
    }

    def human(d):
        print(f"服务端地址：{d['url']}")
        print(f"密钥路径：{d['key_file']}（{'已就绪 ' + str(d['key_mode']) if d['key_exists'] else '未配置'}）")

    emit(out, args.json, human)


def cmd_doctor(args, client):
    kpath = key_file_path(args.key_file)
    local_info = {
        "url": client.base_url,
        "key_file": str(kpath),
        "key_exists": kpath.is_file(),
        "key_mode": oct(stat.S_IMODE(kpath.stat().st_mode)) if kpath.is_file() else None,
        "proxy_bypassed": True,
    }
    params = {"refresh": "1"} if getattr(args, "refresh", False) else None
    doc = client.request("GET", "/api/doctor", params=params)
    out = {"local": local_info, **doc}

    def human(d):
        svc = d["service"]
        sch = d["scheduler"]
        disk = d["disk"]
        acc = d["accounts"]
        jobs = d["jobs"]
        net = d.get("network") or {}
        print(f"🩺 cn-social-publisher 诊断报告（{svc['server_time_str']}）")
        print(f"  服务端：{d['local']['url']}  状态={svc['status']}  版本=v{svc['version']}（已绕过本机代理）")
        print(f"  本机密钥：{d['local']['key_file']} ({d['local']['key_mode'] or 'env'})")
        if net:
            n_icon = "🚨" if (net.get("risk") or not net.get("is_mainland_cn")) else "✅"
            sp = net.get("system_proxy") or {}
            sp_desc = ""
            if sp.get("enabled"):
                sp_addr = sp.get("http") or sp.get("https") or sp.get("socks")
                sp_state = "国内直连/规则分流" if sp.get("cn_probe_mainland") else "全局海外" if sp.get("cn_probe_mainland") is False else "未探测"
                sp_desc = f" | 系统代理 {sp_addr} ({sp_state})"
            print(
                f"  网络出口：{n_icon} {net.get('effective_ip') or '未知'} · {net.get('location') or '未知'}"
                f"（{net.get('proxy_mode') or '未知'}{sp_desc}）"
            )
            if net.get("warning"):
                print(f"  ⚠️ 代理告警：{net['warning']}")
        ld = "已加载" if sch["launchd_loaded"] is True else "未加载" if sch["launchd_loaded"] is False else "未知"
        busy = "执行中" if sch["worker_busy"] else "空闲"
        print(f"  调度器：launchd={ld}  worker={busy}  到期积压={sch['pending_due']}  最近日志={sch['last_log_str'] or '无'}")
        print(f"  磁盘余量：{disk['free_gb']} GB 可用（uploads {disk['uploads_count']} 个 / {disk['uploads_mb']} MB，截图 {disk['debug_count']} 张）")
        print(
            f"  账号汇总：共 {acc['total']} 个（有效 {acc['valid']} / 失效 {acc['expired']} / 未检 {acc['unchecked']} / 忙碌 {acc['busy']} | 抖音 {acc['by_platform']['douyin']} / 小红书 {acc['by_platform']['xhs']}）"
        )
        print(
            f"  任务队列：待发 {jobs['pending']} · 发布中 {jobs['running']} · 已发出 {jobs['submitted']} · 失败 {jobs['failed']} · 未知 {jobs['unknown']} · 草稿 {d['drafts_count']}"
        )
        if sch.get("err_tail"):
            print("  最近错误日志：")
            for ln in sch["err_tail"]:
                print(f"    {ln}")

    emit(out, args.json, human)


def cmd_accounts_list(args, client):
    params = {}
    if args.platform:
        params["platform"] = args.platform
    if args.status:
        params["status"] = args.status
    data = client.request("GET", "/api/accounts", params=params)
    for item in data.get("accounts", []):
        actual = (item.get("actual") or "").strip()
        name = (item.get("name") or "").strip()
        item["display_name"] = actual or name or item["account"]

    def human(d):
        rows = d.get("accounts", [])
        if not rows:
            print("暂无符合条件的账号")
            return
        for a in rows:
            icon = "✅" if a["health"] == "valid" else "❌" if a["health"] == "expired" else "⏳"
            if a.get("busy"):
                icon = "🔄"
            print(f"{icon} [{platform_cn(a['platform'])}] {a['display_name']}")
            print(f"   ID: {a['account']}  |  状态: {a.get('status', '未检查')}  |  检测: {a.get('checked_str') or '未检测'}")

    emit(data, args.json, human)


def cmd_accounts_check(args, client):
    if args.account and not args.all:
        res = client.request("POST", "/api/accounts/check", {"account": args.account})
        targets = [args.account]
    else:
        res = client.request("POST", "/api/accounts/check", {"all": True})
        targets = res.get("started", [])

    if args.wait and targets:
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            acc_data = client.request("GET", "/api/accounts")
            by_id = {x["account"]: x for x in acc_data.get("accounts", [])}
            if all(not by_id.get(k, {}).get("busy") for k in targets):
                res["results"] = [by_id[k] for k in targets if k in by_id]
                break
            time.sleep(1.5)

    def human(d):
        if "results" in d:
            for a in d["results"]:
                display = a.get("actual") or a.get("name")
                print(f"- {a['account']} [{platform_cn(a['platform'])}] {display} -> {a.get('status')}")
        elif "started" in d:
            print(f"已触发全量检测：{', '.join(d['started']) or '无'}")
            if d.get("skipped"):
                print(f"已跳过：{d['skipped']}")
        else:
            print(f"已触发账号检测：{d.get('account')}（加 --wait 可等待结果）")

    emit(res, args.json, human)


def cmd_accounts_add(args, client):
    body = {"platform": args.platform, "name": args.name or "", "authorize": bool(args.authorize)}
    if args.key:
        body["account"] = args.key
    res = client.request("POST", "/api/accounts/add", body)
    if args.authorize and (args.qr_out or args.wait):
        res = _poll_qr_flow(client, res["account"], args.qr_out, args.wait, args.timeout, res)

    def human(d):
        print(f"已{'发起授权' if args.authorize else '添加账号'}：{d['account']} ({platform_cn(args.platform)})")
        if d.get("qr_saved"):
            print(f"二维码已保存至：{d['qr_saved']}")
        if d.get("final_status"):
            print(f"扫码结果：{d['final_status']}")

    emit(res, args.json, human)


def _poll_qr_flow(client, key, qr_out, wait, timeout, base):
    deadline = time.monotonic() + timeout
    qr_saved = ""
    while time.monotonic() < deadline:
        st = client.request("GET", f"/api/accounts/login-qr/{key}")
        base["qr_status"] = st
        if st.get("qr") and qr_out and not qr_saved:
            png = client.request("GET", f"/api/qr/{key}", expect_binary=True)
            out_p = Path(qr_out).expanduser()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(png)
            qr_saved = str(out_p)
            base["qr_saved"] = qr_saved
            if not wait:
                return base
        if st.get("done"):
            base["final_status"] = st.get("status")
            base["ok"] = st.get("ok")
            if st.get("screenshot"):
                base["screenshot"] = st["screenshot"]
            if st.get("page_hint"):
                base["page_hint"] = st["page_hint"]
            return base
        if not qr_out and not wait and st.get("qr"):
            return base
        time.sleep(1.0)
    return base


def cmd_accounts_login_qr(args, client):
    if args.account:
        res = client.request("POST", "/api/accounts/login-qr", {"account": args.account})
        key = args.account
    else:
        if not args.platform:
            raise CliError("请指定 --account <id>，或新授权指定 --platform douyin|xhs")
        res = client.request("POST", "/api/accounts/login-qr", {"platform": args.platform, "name": args.name or ""})
        key = res["account"]
    if args.qr_out or args.wait:
        res = _poll_qr_flow(client, key, args.qr_out, args.wait, args.timeout, res)

    def human(d):
        print(f"已启动扫码登录：{key}")
        if d.get("qr_saved"):
            print(f"二维码已保存至：{d['qr_saved']}（也可直接访问 {client.base_url}/ 扫码）")
        else:
            print(f"请打开控制台 {client.base_url}/ 或使用 --qr-out <path.png> 获取二维码")
        if d.get("final_status"):
            print(f"最终状态：{d['final_status']}")
        if d.get("screenshot"):
            print(f"现场截图：/api/debug/{d['screenshot']}")
        if d.get("page_hint"):
            print(f"页面提示：{d['page_hint']}")

    emit(res, args.json, human)


def cmd_accounts_rm(args, client):
    res = client.request("POST", "/api/accounts/rm", {"account": args.account})

    def human(d):
        print(f"已移除账号配置：{d['account']}（历史记录与本地 Profile 已保留）")

    emit(res, args.json, human)


def cmd_upload(args, client):
    uploaded = []
    for path_str in args.files:
        res = client.upload_file(path_str)
        res["source"] = str(Path(path_str).expanduser().resolve())
        uploaded.append(res)
    out = {"files": uploaded}

    def human(d):
        for item in d["files"]:
            print(f"✅ {item['file']}  ({item['kind']}, {fmt_bytes(item['size'])}) <- {Path(item['source']).name}")

    emit(out, args.json, human)


def _print_validation(v):
    icon = "✅ 校验通过" if v.get("ok") else "❌ 校验未通过"
    sched = v.get("checks", {}).get("schedule", {})
    print(f"{icon}  |  发布方式：{sched.get('method', '')}  排期：{sched.get('due_str', '')}")
    for e in v.get("errors", []):
        print(f"  [错误] {e}")
    for w in v.get("warnings", []):
        print(f"  [提示] {w}")


def cmd_validate(args, client):
    payload = build_payload_from_args(args, client, upload_local=False)
    res = client.request("POST", "/api/validate", payload)
    emit(res, args.json, _print_validation)
    if not res.get("ok"):
        sys.exit(2)


def cmd_publish(args, client):
    dry = bool(args.dry_run)
    payload = build_payload_from_args(args, client, upload_local=not dry)
    if args.export_payload:
        out_p = Path(args.export_payload).expanduser()
        export_obj = {k: v for k, v in payload.items() if k not in ("dry_run",)}
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(export_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    payload["dry_run"] = dry
    res = client.request("POST", "/api/publish", payload)

    def human(d):
        if d.get("dry_run"):
            print("🧪 [DRY-RUN 演练通过，未入队、未产生线上副作用]")
            for item in d.get("would_enqueue", []):
                print(
                    f"  -> [{platform_cn(item['platform'])}] {item['name']} ({item['account']}) | "
                    f"{item['kind']} | {item['method']} ({item['due_str']}) | {item['access']} | 《{item['title']}》"
                )
            for w in d.get("warnings", []):
                print(f"  [提示] {w}")
        else:
            ids = d.get("ids", [])
            print(f"🚀 已正式入队，任务编号：{', '.join('#' + str(i) for i in ids)}")

    emit(res, args.json, human)


def cmd_drafts_list(args, client):
    res = client.request("GET", "/api/drafts")

    def human(d):
        rows = d.get("drafts", [])
        if not rows:
            print("草稿箱为空")
            return
        for item in rows:
            p = item.get("payload") or {}
            accs = ", ".join(p.get("accounts") or []) or "未选账号"
            print(f"#{item['id']}  《{p.get('title') or '未命名'}》  [{p.get('kind', 'video')}]  账号：{accs}  更新：{item.get('updated_str')}")

    emit(res, args.json, human)


def cmd_drafts_show(args, client):
    res = client.request("GET", f"/api/drafts/{args.id}")

    def human(d):
        p = d.get("payload") or {}
        print(f"草稿 #{d['id']}（更新时间：{d.get('updated_str')}）")
        print(json.dumps(p, ensure_ascii=False, indent=2))

    emit(res, args.json, human)


def cmd_drafts_save(args, client):
    payload = build_payload_from_args(args, client, upload_local=True)
    if args.id is not None:
        payload["draftId"] = args.id
    res = client.request("POST", "/api/drafts/save", payload)

    def human(d):
        if d.get("conflict"):
            print("⚠️ 草稿冲突，未能保存")
        else:
            print(f"💾 草稿已保存：#{d['id']}")

    emit(res, args.json, human)


def cmd_drafts_publish(args, client):
    body = {"dry_run": bool(args.dry_run), "keep_draft": bool(args.keep)}
    if args.at is not None:
        body["at"] = args.at
        body["scheduled"] = bool(args.at)
    cli_accounts = parse_accounts_arg(args.account)
    if cli_accounts:
        body["accounts"] = cli_accounts
    res = client.request("POST", f"/api/drafts/{args.id}/publish", body)

    def human(d):
        if d.get("dry_run"):
            print(f"🧪 草稿 #{args.id} 演练通过（未入队）")
            for item in d.get("would_enqueue", []):
                print(f"  -> {item['name']} ({item['account']}) | {item['method']} ({item['due_str']}) | 《{item['title']}》")
        else:
            print(f"🚀 草稿 #{args.id} 已发布入队：{d.get('ids')}")

    emit(res, args.json, human)


def cmd_drafts_rm(args, client):
    res = client.request("POST", f"/api/drafts/{args.id}/rm", {})

    def human(d):
        print(f"🗑️ 已删除草稿 #{d['id']}")

    emit(res, args.json, human)


def cmd_records_list(args, client):
    params = {
        "status": args.status,
        "platform": args.platform,
        "account": args.account,
        "kind": args.kind,
        "method": args.method,
        "q": args.q,
        "limit": args.limit,
    }
    res = client.request("GET", "/api/records", params=params)

    def human(d):
        rows = d.get("records", [])
        if not rows:
            print("暂无符合条件的发布记录")
            return
        print(f"共 {d.get('total', len(rows))} 条记录（展示 {len(rows)} 条）：")
        for r in rows:
            st = r["status"]
            icon = "✅" if st == "submitted" else "🕒" if st == "pending" else "❌" if st in ("failed", "unknown") else "🔄" if st == "running" else "⚪"
            timing = (
                f"计划 {r['due_str']} | 实发 {r['submitted_at_str'] or r['due_str']}"
                if st == "submitted" and r.get("method") == "定时"
                else f"排期 {r['due_str']}"
            )
            shot_tip = f" [有现场截图: {r['screenshot']}]" if r.get("screenshot") else ""
            print(f"{icon} #{r['id']}  {r['display_status']}  |  [{platform_cn(r['platform'])}] {r['account_display']}  |  《{r['title']}》")
            print(f"     方式：{r['method']} · {r['kind']} · {r['access']}  |  {timing}{shot_tip}")
            if r.get("detail"):
                print(f"     日志：{r['detail']}")

    emit(res, args.json, human)


def cmd_records_show(args, client):
    res = client.request("GET", f"/api/records/{args.id}")

    def human(d):
        print(f"任务 #{d['id']}  《{d['title']}》")
        print(f"  状态：{d['display_status']} ({d['status']})")
        print(f"  账号：[{platform_cn(d['platform'])}] {d['account_display']} ({d['account']})")
        print(f"  类型：{d['kind']}  |  方式：{d['method']}  |  可见范围：{d['access']}")
        print(f"  创建：{d['created_str'] or '—'}")
        print(f"  计划/排期：{d['due_str'] or '—'}")
        if d.get("submitted_at"):
            print(f"  实际发出：{d['submitted_at_str']}")
        if d.get("body"):
            print(f"  正文：{d['body']}")
        if d.get("detail"):
            print(f"  执行日志：{d['detail']}")
        if d.get("screenshot"):
            print(f"  失败现场截图：{d['screenshot']}（可用 cnpub records screenshot {d['id']} --out fail_{d['id']}.png 下载）")

    emit(res, args.json, human)


def cmd_records_retry(args, client):
    res = client.request("POST", f"/api/records/{args.id}/retry", {})

    def human(d):
        print(f"🔁 任务 #{d['id']} 已重新排入立即发布队列")

    emit(res, args.json, human)


def cmd_records_cancel(args, client):
    res = client.request("POST", f"/api/records/{args.id}/cancel", {})

    def human(d):
        print(f"🛑 已取消待发任务 #{d['id']}")

    emit(res, args.json, human)


def cmd_records_clone(args, client):
    body = {"save_draft": bool(args.to_draft)}
    res = client.request("POST", f"/api/records/{args.id}/clone", body)
    if args.out:
        out_p = Path(args.out).expanduser()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(res["payload"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        res["saved_to"] = str(out_p)

    def human(d):
        if d.get("draft_id"):
            print(f"📋 已从记录 #{args.id} 克隆为草稿 #{d['draft_id']}")
        elif d.get("saved_to"):
            print(f"📋 已导出克隆 payload 至 {d['saved_to']}")
        else:
            print(json.dumps(d["payload"], ensure_ascii=False, indent=2))

    emit(res, args.json, human)


def cmd_records_screenshot(args, client):
    png = client.request("GET", f"/api/records/{args.id}/screenshot", expect_binary=True)
    out_p = Path(args.out).expanduser()
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(png)
    res = {"ok": True, "id": args.id, "out": str(out_p.resolve()), "size": len(png)}

    def human(d):
        print(f"📸 已保存任务 #{d['id']} 现场截图至 {d['out']} ({fmt_bytes(d['size'])})")

    emit(res, args.json, human)


def cmd_stats(args, client):
    refresh_res = None
    if args.refresh:
        body = {"account": args.account} if args.account else {"all": True}
        refresh_res = client.request("POST", "/api/stats/refresh", body)
    data = client.request("GET", "/api/stats", params={"days": args.days})
    if refresh_res is not None:
        data["refresh"] = refresh_res

    def human(d):
        s = d["summary"]
        rate = f"{s['success_rate']}%" if s["success_rate"] is not None else "—"
        rng = "全部" if d["range"] == "all" else f"近 {d['range']} 日"
        print(f"📊 发布统计（{rng}）")
        print(
            f"  已发出 {s['submitted']}  |  成功率 {rate}  |  待发 {s['pending']}  |  发布中 {s['running']}  |  失败 {s['failed']}  |  未知 {s['unknown']}"
        )
        print(f"  平台分布：抖音 {d['by_platform'].get('douyin', 0)} · 小红书 {d['by_platform'].get('xhs', 0)}")
        if d.get("snapshots"):
            print("  账号最新后台快照：")
            for k, snap in d["snapshots"].items():
                if snap.get("data"):
                    metrics = " ".join(f"{mk}={mv}" for mk, mv in snap["data"].items())
                    print(f"    - [{platform_cn(snap['platform'])}] {snap['name']} ({snap['stamp_str']}): {metrics}")
                else:
                    print(f"    - [{platform_cn(snap['platform'])}] {snap['name']}: 暂无快照（{snap['status']}）")
        if d.get("refresh"):
            print(f"  🔄 已触发后台数据刷新：{d['refresh'].get('started') or d['refresh'].get('account')}")

    emit(data, args.json, human)


# ---------- Parser ----------

def _add_media_flags(p):
    p.add_argument("--payload", help="标准 payload.json 文件路径")
    p.add_argument("--account", action="append", help="目标账号 ID（可重复指定或逗号分隔）")
    media = p.add_mutually_exclusive_group()
    media.add_argument("--video", help="本地 MP4 路径或已上传素材 ID")
    media.add_argument("--images", nargs="+", help="多张本地 JPG/PNG 路径或已上传素材 ID")
    p.add_argument("--cover", help="自定义封面图（本地 JPG/PNG 或已上传素材 ID）")
    p.add_argument("--title", help="作品标题")
    p.add_argument("--body", help="作品正文")
    p.add_argument("--tags", help="话题标签（逗号、空格或 # 分隔）")
    p.add_argument("--access", choices=["公开", "私密", "仅好友"], help="可见范围")
    p.add_argument("--at", help='北京时间定时（如 "2026-12-28 20:00"），留空表示立即发布')


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 格式输出（便于程序解析）")
    common.add_argument("--url", default=argparse.SUPPRESS, help=f"覆盖服务端地址（默认 {DEFAULT_URL}）")
    common.add_argument("--key-file", default=argparse.SUPPRESS, help=f"覆盖密钥路径（默认 {DEFAULT_KEY_FILE}）")

    p = argparse.ArgumentParser(
        prog="cnpub",
        description="抖音 + 小红书本地多账号发布 CLI（直连服务器，绕过本机代理）",
        parents=[common],
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    # config
    p_cfg = sub.add_parser("config", help="配置服务端地址与安全同步 web.key", parents=[common])
    sub_cfg = p_cfg.add_subparsers(dest="subcmd", required=True)
    p_cfg_init = sub_cfg.add_parser("init", help="从服务器通过 SSH 安全同步 web.key (chmod 600)", parents=[common])
    p_cfg_init.add_argument("--host", required=True, help="SSH 主机名")
    p_cfg_init.add_argument("--remote-key", default="~/cn-social-publisher/state/web.key", help="远端 web.key 路径")
    p_cfg_init.set_defaults(handler=cmd_config_init, no_auth=True)

    p_cfg_show = sub_cfg.add_parser("show", help="查看当前连接配置（绝不打印密钥明文）", parents=[common])
    p_cfg_show.set_defaults(handler=cmd_config_show, no_auth=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="检查服务健康、出口 IP/代理风险、调度器、磁盘余量与账号汇总", parents=[common])
    p_doc.add_argument("--refresh", action="store_true", help="忽略 60s 缓存，强制重新探测出口 IP")
    p_doc.set_defaults(handler=cmd_doctor)

    # accounts
    p_acc = sub.add_parser("accounts", help="管理抖音/小红书账号（查询/检测/新增/扫码/移除）", parents=[common])
    sub_acc = p_acc.add_subparsers(dest="subcmd", required=True)

    p_acc_ls = sub_acc.add_parser("list", help="列出账号（以平台真实昵称为准展示）", parents=[common])
    p_acc_ls.add_argument("--platform", choices=["douyin", "xhs"], help="按平台筛选")
    p_acc_ls.add_argument("--status", choices=["valid", "expired", "unchecked"], help="按登录健康状态筛选")
    p_acc_ls.set_defaults(handler=cmd_accounts_list)

    p_acc_ck = sub_acc.add_parser("check", help="检测单个或全部账号登录态并同步真实昵称", parents=[common])
    p_acc_ck.add_argument("--account", help="指定单个账号 ID")
    p_acc_ck.add_argument("--all", action="store_true", help="检测全部账号")
    p_acc_ck.add_argument("--wait", action="store_true", help="等待后台检测完成并输出结果")
    p_acc_ck.add_argument("--timeout", type=int, default=120, help="等待超时秒数（默认 120）")
    p_acc_ck.set_defaults(handler=cmd_accounts_check)

    p_acc_add = sub_acc.add_parser("add", help="新增账号（可选 --authorize 直接扫码授权）", parents=[common])
    p_acc_add.add_argument("--platform", required=True, choices=["douyin", "xhs"], help="平台")
    p_acc_add.add_argument("--name", default="", help="本地备注名（可选）")
    p_acc_add.add_argument("--key", default="", help="自定义账号 ID（可选）")
    p_acc_add.add_argument("--authorize", action="store_true", help="立即启动扫码授权")
    p_acc_add.add_argument("--qr-out", help="保存二维码 PNG 的路径")
    p_acc_add.add_argument("--wait", action="store_true", help="等待扫码确认完成")
    p_acc_add.add_argument("--timeout", type=int, default=180, help="扫码等待超时秒数")
    p_acc_add.set_defaults(handler=cmd_accounts_add)

    p_acc_qr = sub_acc.add_parser("login-qr", help="获取已有账号或新账号的登录二维码", parents=[common])
    p_acc_qr.add_argument("--account", help="已有账号 ID")
    p_acc_qr.add_argument("--platform", choices=["douyin", "xhs"], help="新授权平台")
    p_acc_qr.add_argument("--name", default="", help="新授权备注名")
    p_acc_qr.add_argument("--qr-out", help="保存二维码 PNG 到本地路径")
    p_acc_qr.add_argument("--wait", action="store_true", help="等待扫码完成")
    p_acc_qr.add_argument("--timeout", type=int, default=180, help="超时秒数")
    p_acc_qr.set_defaults(handler=cmd_accounts_login_qr)

    p_acc_rm = sub_acc.add_parser("rm", help="移除账号配置（保留历史记录与本地 Profile）", parents=[common])
    p_acc_rm.add_argument("account", help="要移除的账号 ID")
    p_acc_rm.set_defaults(handler=cmd_accounts_rm)

    # upload
    p_up = sub.add_parser("upload", help="流式上传本地视频/图片/封面到服务器", parents=[common])
    p_up.add_argument("files", nargs="+", help="一个或多个本地 mp4/jpg/png 文件路径")
    p_up.set_defaults(handler=cmd_upload)

    # validate
    p_val = sub.add_parser("validate", help="全面校验（账号登录态/格式大小/平台规则/定时/防重，不入队不上传垃圾）", parents=[common])
    _add_media_flags(p_val)
    p_val.set_defaults(handler=cmd_validate)

    # publish
    p_pub = sub.add_parser("publish", help="支持单号/多号一键发布或 --dry-run 演练（支持本地文件或 payload.json）", parents=[common])
    _add_media_flags(p_pub)
    p_pub.add_argument("--dry-run", action="store_true", help="仅演练不入队、不产生线上副作用")
    p_pub.add_argument("--export-payload", help="将归一化后的 payload 导出为 JSON 文件")
    p_pub.set_defaults(handler=cmd_publish)

    # drafts
    p_dr = sub.add_parser("drafts", help="草稿箱管理（与 Web 暂存 Tab 完全互通）", parents=[common])
    sub_dr = p_dr.add_subparsers(dest="subcmd", required=True)

    p_dr_ls = sub_dr.add_parser("list", help="列出全部草稿", parents=[common])
    p_dr_ls.set_defaults(handler=cmd_drafts_list)

    p_dr_sh = sub_dr.add_parser("show", help="查看草稿详情", parents=[common])
    p_dr_sh.add_argument("id", type=int, help="草稿 ID")
    p_dr_sh.set_defaults(handler=cmd_drafts_show)

    p_dr_sv = sub_dr.add_parser("save", help="保存或更新草稿（自动上传本地素材）", parents=[common])
    p_dr_sv.add_argument("--id", type=int, help="更新已有草稿 ID")
    _add_media_flags(p_dr_sv)
    p_dr_sv.set_defaults(handler=cmd_drafts_save)

    p_dr_pb = sub_dr.add_parser("publish", help="将草稿直接发布或干跑演练", parents=[common])
    p_dr_pb.add_argument("id", type=int, help="草稿 ID")
    p_dr_pb.add_argument("--account", action="append", help="覆盖发布账号")
    p_dr_pb.add_argument("--at", help="覆盖定时时间")
    p_dr_pb.add_argument("--dry-run", action="store_true", help="仅演练不入队")
    p_dr_pb.add_argument("--keep", action="store_true", help="发布后保留原草稿")
    p_dr_pb.set_defaults(handler=cmd_drafts_publish)

    p_dr_rm = sub_dr.add_parser("rm", help="删除草稿", parents=[common])
    p_dr_rm.add_argument("id", type=int, help="草稿 ID")
    p_dr_rm.set_defaults(handler=cmd_drafts_rm)

    # records
    p_rec = sub.add_parser("records", help="发布记录查询、重试、取消、克隆与失败现场截图", parents=[common])
    sub_rec = p_rec.add_subparsers(dest="subcmd", required=True)

    p_rec_ls = sub_rec.add_parser("list", help="筛选与搜索发布记录", parents=[common])
    p_rec_ls.add_argument("--status", choices=["pending", "running", "submitted", "failed", "unknown", "cancelled"])
    p_rec_ls.add_argument("--platform", choices=["douyin", "xhs"])
    p_rec_ls.add_argument("--account")
    p_rec_ls.add_argument("--kind", choices=["video", "images"])
    p_rec_ls.add_argument("--method", choices=["立即", "定时"])
    p_rec_ls.add_argument("--q", help="搜索关键词（标题/正文/日志/账号）")
    p_rec_ls.add_argument("--limit", type=int, default=20, help="最多返回条数（默认 20）")
    p_rec_ls.set_defaults(handler=cmd_records_list)

    p_rec_sh = sub_rec.add_parser("show", help="查看单条发布记录完整详情", parents=[common])
    p_rec_sh.add_argument("id", type=int, help="任务 ID")
    p_rec_sh.set_defaults(handler=cmd_records_show)

    p_rec_rt = sub_rec.add_parser("retry", help="重试明确失败的任务", parents=[common])
    p_rec_rt.add_argument("id", type=int, help="任务 ID")
    p_rec_rt.set_defaults(handler=cmd_records_retry)

    p_rec_cn = sub_rec.add_parser("cancel", help="取消待发任务", parents=[common])
    p_rec_cn.add_argument("id", type=int, help="任务 ID")
    p_rec_cn.set_defaults(handler=cmd_records_cancel)

    p_rec_cl = sub_rec.add_parser("clone", help="克隆任务为 payload.json 或草稿", parents=[common])
    p_rec_cl.add_argument("id", type=int, help="任务 ID")
    p_rec_cl.add_argument("--out", help="导出为 payload.json 文件")
    p_rec_cl.add_argument("--to-draft", action="store_true", help="直接存为新草稿")
    p_rec_cl.set_defaults(handler=cmd_records_clone)

    p_rec_sc = sub_rec.add_parser("screenshot", help="下载失败任务的现场调试截图", parents=[common])
    p_rec_sc.add_argument("id", type=int, help="任务 ID")
    p_rec_sc.add_argument("--out", required=True, help="输出 PNG 路径")
    p_rec_sc.set_defaults(handler=cmd_records_screenshot)

    # stats
    p_st = sub.add_parser("stats", help="查看近 7/30/全部日发布统计与账号数据快照", parents=[common])
    p_st.add_argument("--days", default="7", choices=["7", "30", "all"], help="统计周期（7 / 30 / all）")
    p_st.add_argument("--refresh", action="store_true", help="触发后台刷新各账号数据快照")
    p_st.add_argument("--account", help="仅刷新指定账号快照（配合 --refresh）")
    p_st.set_defaults(handler=cmd_stats)

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    if not hasattr(args, "url"):
        args.url = None
    if not hasattr(args, "key_file"):
        args.key_file = None
    try:
        if getattr(args, "no_auth", False):
            args.handler(args)
            return 0
        url = resolve_url(args.url)
        token = load_key(args.key_file, required=True)
        client = DirectClient(url, token)
        args.handler(args, client)
        return 0
    except CliError as exc:
        if args.json:
            err_obj = {"ok": False, "error": str(exc)}
            if exc.status:
                err_obj["status"] = exc.status
            if exc.payload is not None:
                err_obj["detail"] = exc.payload
            print(json.dumps(err_obj, ensure_ascii=False, indent=2))
        else:
            print(f"❌ {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
