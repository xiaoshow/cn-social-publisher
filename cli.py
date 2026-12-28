import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import platforms

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
TZ = ZoneInfo("Asia/Shanghai")


def connect():
    STATE.mkdir(mode=0o700, exist_ok=True)
    db = sqlite3.connect(STATE / "jobs.db", timeout=15.0, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA busy_timeout=15000")
    return db


@contextmanager
def profile_lock(platform, key, blocking=False, cancelled=None):
    locks = STATE / "locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = locks / f"{platform}_{key}.lock"
    with lock_path.open("a") as fp:
        acquired = False
        while True:
            if cancelled and cancelled():
                yield False
                return
            try:
                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if not blocking:
                    yield False
                    return
                time.sleep(0.2)
        try:
            yield True
        finally:
            if acquired:
                fcntl.flock(fp, fcntl.LOCK_UN)


def parse_time(value):
    if value == "now":
        return int(time.time())
    d = datetime.fromisoformat(value)
    return int((d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp())


def parser():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(required=True, dest="cmd")
    for name in ("login-qr", "login", "check", "enqueue", "list", "cancel", "run-due"):
        s = sub.add_parser(name)
        if name in ("login-qr", "login", "check", "enqueue"):
            s.add_argument("--account", required=True)
        if name == "login-qr":
            s.add_argument("--qr-out", required=True, type=Path)
            s.add_argument("--timeout", type=int, default=180)
        if name in ("enqueue", "run-due"):
            s.add_argument("--dry-run", action="store_true")
        if name == "enqueue":
            media = s.add_mutually_exclusive_group(required=True)
            media.add_argument("--video")
            media.add_argument("--images", nargs="+")
            s.add_argument("--cover", default="")
            s.add_argument("--access", choices=["公开", "私密", "仅好友"], default="公开")
            s.add_argument("--title", required=True)
            s.add_argument("--body", default="")
            s.add_argument("--tags", default="")
            s.add_argument("--at", type=parse_time, default="now")
        if name == "cancel":
            s.add_argument("id", type=int)
    return p


def account(key):
    if not isinstance(key, str) or not re.fullmatch("[a-z0-9_-]+", key):
        raise ValueError("账号 ID 仅支持小写英文、数字、下划线及短横线")
    info = json.loads((ROOT / "accounts.json").read_text()).get(key)
    if not info or info["platform"] not in platforms.URLS or not info["name"].strip():
        raise ValueError("账号未配置或配置错误")
    return info


def digest(video):
    path = Path(video)
    if path.suffix.lower() != ".mp4" or not path.is_file():
        raise ValueError("需要本地 MP4 文件")
    with path.open("rb") as f:
        if f.read(12)[4:8] != b"ftyp":
            raise ValueError("MP4 文件头无效")
        f.seek(0)
        return hashlib.file_digest(f, "sha256").hexdigest()


def alert(key, message):
    print(key, message, file=sys.stderr)
    url = os.getenv("BARK_URL")
    if url:
        try:
            data = json.dumps(dict(title="发布提醒", body=f"{key} {message}")).encode()
            req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5):
                pass
        except Exception:
            print("Bark 发送失败", file=sys.stderr)


def execute(key, info, mode, job=None):
    info.setdefault("debug_dir", STATE / "debug")
    info.setdefault("account_key", key)
    if job is not None:
        info["job_id"] = job["id"]
    try:
        platforms.browser(STATE / "profiles" / info["platform"] / key, info, mode, job)
    except platforms.Stop as exc:
        msg = str(exc)
        shot = info.get("screenshot")
        if shot and shot not in msg:
            msg = f"{msg}（现场截图：{shot}）"
        return msg
    except Exception as exc:
        msg = "浏览器或网络错误 " + type(exc).__name__
        shot = info.get("screenshot")
        if shot:
            msg = f"{msg}（现场截图：{shot}）"
        return msg
    return ""


def parse_debug_screenshot(detail):
    m = re.search(r"现场截图：([a-z0-9_-]+\.png)", detail or "", re.IGNORECASE)
    return m.group(1) if m else ""


def format_ts(ts, short=False):
    if not ts:
        return ""
    dt = datetime.fromtimestamp(int(ts), TZ)
    return dt.strftime("%m-%d %H:%M") if short else dt.strftime("%Y-%m-%d %H:%M:%S")


def schema(db):
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS drafts(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT, updated INTEGER);
    CREATE TABLE IF NOT EXISTS snapshots(account TEXT, stamp INTEGER, data TEXT);
    CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY, account TEXT, platform TEXT, name TEXT, video TEXT,
        digest TEXT, title TEXT, body TEXT, due INTEGER, status TEXT DEFAULT 'pending',
        detail TEXT DEFAULT '');
    CREATE UNIQUE INDEX IF NOT EXISTS once_per_account ON jobs(account,digest)
        WHERE status IN ('pending','running','submitted','unknown');
    """)

    cols = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
    for key, default in dict(
        kind="'video'",
        files="'[]'",
        cover="''",
        access="'公开'",
        created="0",
        method="'定时'",
        form="'{}'",
    ).items():
        if key not in cols:
            db.execute(f"ALTER TABLE jobs ADD COLUMN {key} DEFAULT {default}")
    if "submitted_at" not in cols:
        db.execute("ALTER TABLE jobs ADD COLUMN submitted_at INTEGER DEFAULT 0")
        db.execute(
            "UPDATE jobs SET submitted_at=COALESCE(NULLIF(due,0), created, 0) "
            "WHERE status='submitted' AND COALESCE(submitted_at,0)=0"
        )


def image_digest(path):
    p = Path(path)
    if not p.is_file():
        raise ValueError("图片文件不存在")
    with p.open("rb") as f:
        if not f.read(12).startswith((bytes.fromhex("ffd8ff"), bytes.fromhex("89504e470d0a1a0a"))):
            raise ValueError("只支持 JPG / PNG")
        f.seek(0)
        return hashlib.file_digest(f, "sha256").hexdigest()


def media_digest(files, kind):
    if not files:
        raise ValueError("请选择媒体文件")
    if kind == "video":
        return digest(files[0])
    if len(files) > 30:
        raise ValueError("单次图文最多支持 30 张图片")
    return hashlib.sha256("".join(image_digest(x) for x in files).encode()).hexdigest()


def parse_tags(raw):
    text = (raw or "").strip()
    if not text:
        return []
    return [t for t in re.split(r"[,，\s#]+", text) if t]


INSERT = (
    "INSERT INTO jobs(account,platform,name,video,digest,title,body,due,kind,files,cover,access,created,method,form) VALUES("
    + ",".join(["?"] * 15)
    + ")"
)


def job_values(args, checksum=None):
    info = account(args.account)
    title = (args.title or "").strip()
    tags = parse_tags(getattr(args, "tags", ""))
    if not title or "\n" in title or "\r" in title:
        raise ValueError("标题不能为空且不能包含换行")
    body = " ".join([(getattr(args, "body", "") or "").strip()] + ["#" + t for t in tags]).strip()
    kind = "images" if getattr(args, "images", None) else "video"
    raw_files = getattr(args, "images", None) or [args.video]
    files = [str(Path(x).expanduser().resolve()) for x in raw_files]
    path = files[0]
    cover = getattr(args, "cover", "") or ""
    if cover:
        cover = str(Path(cover).expanduser().resolve())
        image_digest(cover)
    now = int(time.time())
    return (
        args.account,
        info["platform"],
        info["name"],
        path,
        checksum or media_digest(files, kind),
        title,
        body,
        args.at,
        kind,
        json.dumps(files),
        cover,
        getattr(args, "access", "公开"),
        now,
        getattr(args, "method", "定时" if args.at > now else "立即"),
        json.dumps(getattr(args, "form", {}), ensure_ascii=False),
    )


def queue(db, args):
    schema(db)
    if args.cmd == "list":
        for row in db.execute("SELECT * FROM jobs ORDER BY due,id"):
            item = dict(row)
            item["due"] = datetime.fromtimestamp(row["due"], TZ).isoformat() if row["due"] else None
            item["submitted_at"] = (
                datetime.fromtimestamp(row["submitted_at"], TZ).isoformat() if row["submitted_at"] else None
            )
            print(json.dumps(item, ensure_ascii=False))
    elif args.cmd == "cancel":
        if not db.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND status='pending'", (args.id,)).rowcount:
            raise ValueError("任务不存在或已离开待发布队列")
    elif args.cmd == "enqueue":
        values = job_values(args)
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute(INSERT, values)
            if args.dry_run:
                db.execute("ROLLBACK")
                print("演练通过，未入队", values)
            else:
                db.execute("COMMIT")
                print("已入队", row.lastrowid)
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
    else:
        return run_due(db, args.dry_run)
    return 0


def run_due(db, dry):
    failed = False
    with (STATE / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return 0
            raise
        if not dry:
            for old in db.execute("SELECT * FROM jobs WHERE status='running'").fetchall():
                db.execute("UPDATE jobs SET status='unknown',detail='上次执行中断' WHERE id=?", (old["id"],))
                alert(old["account"], f'任务 {old["id"]} 中断，请人工核查')
                failed = True
        rows = db.execute(
            "SELECT * FROM jobs WHERE status='pending' AND due<=? ORDER BY due,id", (int(time.time()),)
        ).fetchall()
        for job in rows:
            key, jid = job["account"], job["id"]
            info = None
            try:
                info = account(key)
                if any(info[k] != job[k] for k in ("name", "platform")) or media_digest(
                    json.loads(job["files"]) or [job["video"]], job["kind"]
                ) != job["digest"]:
                    raise ValueError("账号配置或视频已变化")
                error = ""
            except (ValueError, OSError, KeyError) as exc:
                error = str(exc)
            if dry:
                print(jid, key, error or "演练通过", job["title"], job["body"])
                failed |= bool(error)
                continue
            if not error:
                with profile_lock(info["platform"], key, blocking=False) as locked:
                    if not locked:
                        # Account profile is busy in web login/check; retry on next tick without failing.
                        continue
                    if not db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='pending'", (jid,)).rowcount:
                        continue
                    error = execute(key, info, "publish", job)
            else:
                if not db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='pending'", (jid,)).rowcount:
                    continue
            status = "unknown" if error.startswith("提交结果未知") else "failed" if error else "submitted"
            submitted_at = int(time.time()) if status == "submitted" else 0
            db.execute(
                "UPDATE jobs SET status=?,detail=?,submitted_at=? WHERE id=?",
                (status, error, submitted_at, jid),
            )
            print(jid, status)
            if error:
                alert(key, f"任务 {jid} {error}")
                failed = True
                break
    return int(failed)


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    STATE.mkdir(mode=0o700, exist_ok=True)
    try:
        if args.cmd in ("login-qr", "login", "check"):
            info = account(args.account)
            if args.cmd == "login-qr":
                if not 1 <= args.timeout <= 900 or args.qr_out.suffix.lower() != ".png":
                    raise ValueError("指定 PNG 路径及 1-900 秒超时")
                info.update(qr_out=args.qr_out, timeout=args.timeout)
            with profile_lock(info["platform"], args.account, blocking=False) as locked:
                if not locked:
                    raise ValueError("该账号浏览器正在被其他任务占用，请稍后再试")
                error = execute(args.account, info, args.cmd)
            if error:
                alert(args.account, error)
                return 1
            if info.get("actual") or info.get("avatar"):
                try:
                    acc_path = ROOT / "accounts.json"
                    items = json.loads(acc_path.read_text())
                    if args.account in items:
                        for k in ("actual", "avatar", "portrait"):
                            if k in info:
                                items[args.account][k] = info[k]
                        if (info.get("actual") or "").strip():
                            items[args.account]["name"] = info["actual"].strip()
                        items[args.account]["status"] = "登录有效"
                        items[args.account]["checked"] = int(time.time())
                        tmp = ROOT / "accounts.json.tmp"
                        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            json.dump(items, f, ensure_ascii=False, indent=2)
                        tmp.replace(acc_path)
                except OSError:
                    pass
            display = (info.get("actual") or "").strip() or info["name"]
            print(display, "登录有效")
            return 0
        with closing(connect()) as db:
            return queue(db, args)
    except sqlite3.IntegrityError:
        print("该账号已有相同视频，已阻止重复入队", file=sys.stderr)
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
