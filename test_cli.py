import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright
import cli
import platforms


class Queue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for key in ("STATE","ROOT"):
            p = patch.object(cli,key,root)
            p.start()
            self.addCleanup(p.stop)
        (root/"accounts.json").write_bytes(Path("accounts.example.json").read_bytes())
        self.video = root/"a.mp4"
        self.video.write_bytes(b"0000ftypisom")
        self.args = ["enqueue","--account","xhs","--title","标题","--video",str(self.video),"--tags","视频,日常"]
        p = patch.object(cli,"execute",return_value="")
        self.execute = p.start()
        self.addCleanup(p.stop)
        p=patch.dict("os.environ",{"BARK_URL":""})
        p.start()
        self.addCleanup(p.stop)

    def rows(self):
        db=sqlite3.connect(cli.STATE/"jobs.db",isolation_level=None)
        self.addCleanup(db.close)
        return db.execute("select status,body from jobs").fetchall()

    def test_crud(self):
        self.assertEqual(cli.main(self.args),0)
        self.assertEqual(cli.main(["list"]),0)
        self.assertEqual(cli.main(["cancel","1"]),0)
        self.assertEqual(self.rows(),[("cancelled","#视频 #日常")])
        self.assertEqual(cli.main(["cancel","1"]),1)
        cli.main(["run-due"])
        self.execute.assert_not_called()

    def test_due(self):
        self.assertEqual(cli.main(self.args+["--at","2099-01-01T00:00"]),0)
        cli.main(["run-due"])
        self.execute.assert_not_called()
        self.assertEqual(cli.parse_time("2026-01-01T08:00"),cli.parse_time("2026-01-01T00:00Z"))

    def test_dry(self):
        self.assertEqual(cli.main(self.args+["--dry-run"]),0)
        self.assertFalse(self.rows())
        cli.main(self.args)
        self.assertEqual(cli.main(["run-due","--dry-run"]),0)
        self.assertEqual(self.rows()[0][0],"pending")
        self.execute.assert_not_called()

    def test_once(self):
        cli.main(self.args)
        self.assertEqual(cli.main(self.args),1)
        cli.main(["run-due"])
        cli.main(["run-due"])
        self.execute.assert_called_once()
        self.assertEqual(self.rows()[0][0],"submitted")
        self.assertEqual(cli.main(self.args),1)
        self.assertEqual(cli.main(self.args+["--account","douyin"]),0)

    def test_changed(self):
        cli.main(self.args)
        self.video.write_bytes(b"bad")
        self.assertEqual(cli.main(["run-due"]),1)
        self.execute.assert_not_called()

    def test_interrupted(self):
        cli.main(self.args)
        self.execute.side_effect=KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            cli.main(["run-due"])
        cli.main(["run-due"])
        self.assertEqual(self.rows()[0][0],"unknown")
        self.execute.assert_called_once()

    def test_wal_mode_and_busy_timeout(self):
        from contextlib import closing
        with closing(cli.connect()) as db:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertGreaterEqual(timeout, 15000)

    def test_tags_flexible_parsing(self):
        self.assertEqual(cli.parse_tags("#测试 #日常 #"), ["测试", "日常"])
        self.assertEqual(cli.parse_tags("#美食#探店, 好物"), ["美食", "探店", "好物"])
        self.assertEqual(cli.main(["enqueue", "--account", "xhs", "--title", "标题", "--video", str(self.video), "--tags", "#测试 #"]), 0)
        self.assertEqual(self.rows(), [("pending", "#测试")])

    def test_profile_lock_skips_busy_account(self):
        self.assertEqual(cli.main(self.args), 0)
        with cli.profile_lock("xhs", "xhs", blocking=False) as locked:
            self.assertTrue(locked)
            self.assertEqual(cli.main(["run-due"]), 0)
        self.execute.assert_not_called()
        self.assertEqual(self.rows()[0][0], "pending")
        self.assertEqual(cli.main(["run-due"]), 0)
        self.execute.assert_called_once()
        self.assertEqual(self.rows()[0][0], "submitted")

    def test_submitted_at_migration_and_write(self):
        import io
        from contextlib import closing
        # Simulate pre-migration DB (no submitted_at column) with 2 existing submitted jobs
        with closing(cli.connect()) as db:
            db.executescript("""
                CREATE TABLE jobs(
                    id INTEGER PRIMARY KEY, account TEXT, platform TEXT, name TEXT, video TEXT,
                    digest TEXT, title TEXT, body TEXT, due INTEGER, status TEXT DEFAULT 'pending',
                    detail TEXT DEFAULT '', kind TEXT DEFAULT 'video', files TEXT DEFAULT '[]',
                    cover TEXT DEFAULT '', access TEXT DEFAULT '公开', created INTEGER DEFAULT 0,
                    method TEXT DEFAULT '定时', form TEXT DEFAULT '{}'
                );
                INSERT INTO jobs(id,account,platform,name,title,due,status,created,method)
                    VALUES(1,'xhs','xhs','旧号1','历史任务1',1798301753,'submitted',1798300115,'立即');
                INSERT INTO jobs(id,account,platform,name,title,due,status,created,method)
                    VALUES(2,'douyin','douyin','旧号2','历史任务2',1798338600,'submitted',1798300116,'定时');
            """)
            cli.schema(db)
            rows = db.execute("SELECT id, status, due, submitted_at FROM jobs ORDER BY id").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["submitted_at"], 1798301753)
            self.assertEqual(rows[1]["submitted_at"], 1798338600)
        # Enqueue and submit a new job; submitted_at must be stamped cleanly
        self.assertEqual(cli.main(self.args), 0)
        self.assertEqual(cli.main(["run-due"]), 0)
        with closing(cli.connect()) as db:
            row3 = db.execute("SELECT status, submitted_at FROM jobs WHERE id=3").fetchone()
            self.assertEqual(row3["status"], "submitted")
            self.assertGreater(row3["submitted_at"], 1700000000)

    def test_worker_lock_silent_exit_zero(self):
        import fcntl
        import io
        from contextlib import redirect_stderr
        self.assertEqual(cli.main(self.args), 0)
        with (cli.STATE / "worker.lock").open("a") as fp:
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc = cli.main(["run-due"])
                self.assertEqual(rc, 0)
                self.assertEqual(err_buf.getvalue(), "")
            finally:
                fcntl.flock(fp, fcntl.LOCK_UN)
        self.execute.assert_not_called()

    def test_douyin_profile_json_and_listener(self):
        dy1 = {
            "douyin_user_verify_info": {
                "nick_name": "示例昵称",
                "avatar_url": "https://p11.douyinpic.com/avatar.jpeg",
            }
        }
        self.assertEqual(
            platforms.extract_profile_from_json("https://creator.douyin.com/aweme/v1/creator/user/info/", dy1),
            {"actual": "示例昵称", "avatar": "https://p11.douyinpic.com/avatar.jpeg"},
        )
        dy2 = {
            "status_code": 0,
            "user": {
                "nickname": "备用昵称",
                "avatar_thumb": {"url_list": ["https://p3.douyinpic.com/thumb.jpeg"]},
            },
        }
        self.assertEqual(
            platforms.extract_profile_from_json("https://creator.douyin.com/web/api/media/user/info/", dy2),
            {"actual": "备用昵称", "avatar": "https://p3.douyinpic.com/thumb.jpeg"},
        )
        # Live passive response interception when upload DOM has no nickname element
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        class MockDouyin(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/aweme/v1/creator/user/info"):
                    body = json.dumps(dy1, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    html = (
                        '<!doctype html><input type="file" accept="video/*">'
                        '<script>fetch("/aweme/v1/creator/user/info/")</script>'
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(html)

        import json
        with ThreadingHTTPServer(("127.0.0.1", 0), MockDouyin) as srv:
            Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{srv.server_port}"
                info = dict(platform="douyin", name="示例创作者A")
                with sync_playwright() as pw:
                    b = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
                    try:
                        page = b.new_page()
                        platforms.attach_profile_listener(page, info)
                        page.goto(base + "/creator-micro/content/upload", wait_until="networkidle")
                        platforms.wait(page, lambda: platforms.authenticated(page, info), "timeout", 5)
                        self.assertEqual(info.get("actual"), "示例昵称")
                        self.assertEqual(info.get("avatar"), "https://p11.douyinpic.com/avatar.jpeg")
                    finally:
                        b.close()
            finally:
                srv.shutdown()

    def test_normalize_text_and_debug_screenshot(self):
        self.assertEqual(platforms.normalize_text("第一行 \u200b\r\n第二行  \n"), "第一行\n第二行")
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = b.new_page()
                page.set_content("<h1>debug</h1>")
                info = dict(debug_dir=Path(temp))
                name = platforms.save_debug_screenshot(page, info, "job_9")
                self.assertTrue(name.startswith("job_9_") and name.endswith(".png"))
                self.assertTrue((Path(temp) / name).is_file())
            finally:
                b.close()


class Forms(unittest.TestCase):
    def test_offline(self):
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            video = Path(temp)/"demo.mp4"
            video.write_bytes(b"0000ftypisom")
            b=pw.chromium.launch(channel="chrome",args=["--no-proxy-server"])
            try:
                page=b.new_page()
                page.route("**/*", lambda route: route.abort())
                for platform in platforms.URLS:
                    html="""<span>测试</span><input type=file accept="video/*">
                    <input placeholder="标题"><div contenteditable=true></div>
                    <span>上传成功</span><button onclick="this.textContent='发布成功'">发布</button>"""
                    info=dict(platform=platform,name="测试")
                    job=dict(video=str(video),title="样例",body="内容 #测试")
                    page.set_content(html)
                    platforms.perform(page,info,job)
                    self.assertEqual(page.locator("button").inner_text(),"发布成功")
                    for problem in ["扫码登录","拖动滑块",'<div class="captcha">验证</div>']:
                        page.set_content(html+"<p>"+problem+"</p>")
                        with self.assertRaises(platforms.Stop):
                            platforms.perform(page,info,job)
                        self.assertFalse(page.locator("input").first.input_value())
                    page.set_content(html.replace('type=file','type=file onchange="document.body.insertAdjacentHTML(\'beforeend\',\'<p>安全验证</p>\')"'))
                    with self.assertRaises(platforms.Stop):
                        platforms.perform(page,info,job)
                    self.assertEqual(page.locator("button").inner_text(),"发布")
            finally:
                b.close()

    def test_xhs_closed_shadow_publish_and_overlays(self):
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            video = Path(temp) / "demo.mp4"
            video.write_bytes(b"0000ftypisom")
            b = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = b.new_page(viewport={"width": 1440, "height": 960})
                page.set_content("""
                <style>
                  xhs-publish-btn { display:block; position:fixed; bottom:0; left:338px; width:680px; height:90px; }
                  .guide-pop { position:fixed; top:140px; left:240px; padding:16px; background:#fff; border:1px solid #ccc; z-index:20; }
                  .topic-pop { position:fixed; bottom:20px; left:650px; width:220px; height:180px; background:#fff; border:1px solid #ccc; z-index:30; display:none; }
                </style>
                <span>示例小红书号</span>
                <input type="file" accept="video/*">
                <span>重新上传</span>
                <div class="guide-pop" id="guidePop">
                  <div>视频可以PK封面啦，快来试试吧</div>
                  <button type="button" onclick="document.getElementById('guidePop').remove()">我知道了</button>
                </div>
                <input placeholder="填写标题会有更多赞哦">
                <div contenteditable="true" oninput="if(this.innerText.includes('#')) document.getElementById('topicPop').style.display='block'"></div>
                <div class="topic-pop" id="topicPop">#示例话题 1.2万浏览</div>
                <div id="result"></div>
                <xhs-publish-btn is-publish="true" is-save-draft="true" submit-text="发布" save-text="暂存离开" submit-disabled="false" submit-loading="false"></xhs-publish-btn>
                <script>
                  document.addEventListener('keydown', e => {
                    if (e.key === 'Escape') document.getElementById('topicPop').style.display = 'none';
                  });
                  class XhsBtn extends HTMLElement {
                    connectedCallback() {
                      const sr = this.attachShadow({ mode: 'closed' });
                      sr.innerHTML = '<style>.bar{display:flex;gap:24px;justify-content:center;padding-top:25px}button{width:120px;height:40px}</style>'
                        + '<div class="bar"><button id="draft" type="button">暂存离开</button><button id="pub" type="button" aria-disabled="false">发布</button></div>';
                      sr.getElementById('draft').addEventListener('click', () => {
                        document.getElementById('result').textContent = '误点草稿';
                      });
                      sr.getElementById('pub').addEventListener('click', () => {
                        document.getElementById('result').textContent = '发布成功';
                      });
                    }
                  }
                  customElements.define('xhs-publish-btn', XhsBtn);
                </script>
                """)
                info = dict(platform="xhs", name="示例小红书号")
                job = dict(video=str(video), title="示例标题一", body="正文内容 #示例话题")
                platforms.perform(page, info, job)
                self.assertEqual(page.locator("#result").inner_text(), "发布成功")
                self.assertEqual(page.locator("#guidePop").count(), 0)
                self.assertFalse(page.locator("#topicPop").is_visible())
            finally:
                b.close()

    def test_douyin_advisory_tooltip_hidden_busy_and_zero_width(self):
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            video = Path(temp) / "demo.mp4"
            video.write_bytes(b"0000ftypisom")
            b = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = b.new_page(viewport={"width": 1440, "height": 960})
                page.set_content("""
                <span>示例创作者A</span>
                <input type="file" accept="video/*">
                <span>重新上传</span>
                <span style="display:none">转码中</span>
                <div class="semi-popover-content">点击发布后，如作品还在上传中，请勿关闭页面，等待上传发布完成。</div>
                <div class="semi-popover" id="dyGuide">
                  <div>视频预览功能</div>
                  <button type="button" onclick="document.getElementById('dyGuide').remove()">我知道了</button>
                </div>
                <div class="semi-modal" id="dangerModal">
                  <div>确认离开此页面？未保存内容将丢失</div>
                  <button type="button" onclick="window.__dangerClicked=true">我知道了</button>
                </div>
                <input placeholder="填写作品标题，为作品获得更多流量">
                <div contenteditable="true" oninput="if(!this.textContent.endsWith('\u200b')) this.textContent += '\u200b'"></div>
                <button type="button" onclick="this.textContent='发布成功'">发布</button>
                """)
                info = dict(platform="douyin", name="示例创作者A")
                job = dict(video=str(video), title="示例标题二", body="正文内容 #示例话题二")
                platforms.perform(page, info, job)
                self.assertEqual(page.locator("button", has_text="发布成功").count(), 1)
                self.assertEqual(page.locator("#dyGuide").count(), 0)
                self.assertFalse(page.evaluate("() => Boolean(window.__dangerClicked)"))
            finally:
                b.close()

    def test_busy_upload_detection_and_timeout_diagnostics(self):
        with sync_playwright() as pw:
            b = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = b.new_page()
                page.set_content("""
                <div class="semi-popover-content">点击发布后，如作品还在上传中，请勿关闭页面，等待上传发布完成。</div>
                <span style="display:none">上传中 50%</span>
                """)
                self.assertEqual(platforms.find_busy_upload_text(page), "")
                page.set_content("<span>视频上传中 45%</span>")
                self.assertEqual(platforms.find_busy_upload_text(page), "视频上传中 45%")
                with self.assertRaisesRegex(platforms.Stop, r"ready=False"):
                    platforms.wait(page, lambda: False, lambda: "上传未确认 [ready=False]", seconds=0.1)
            finally:
                b.close()

class Profiles(unittest.TestCase):
    def test_local_persistence_and_isolation(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                if self.path == "/init":
                    self.send_header("Set-Cookie", "demo=yes; Max-Age=3600; Path=/")
                self.end_headers()
                if self.path == "/init" or "demo=yes" in self.headers.get("Cookie", ""):
                    self.wfile.write(b'<span>demo</span><input type=file accept="video/*">')
                else:
                    self.wfile.write("扫码登录".encode())

        with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server, tempfile.TemporaryDirectory() as temp:
            Thread(target=server.serve_forever,daemon=True).start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                info = dict(platform="local",name="demo")
                with patch.dict(platforms.URLS,local=base+"/init"):
                    platforms.browser(Path(temp)/"a",info,"check",None)
                    platforms.URLS["local"]=base+"/check"
                    platforms.browser(Path(temp)/"a",info,"check",None)
                    with self.assertRaisesRegex(platforms.Stop,"登录失效"):
                        platforms.browser(Path(temp)/"b",info,"check",None)
            finally:
                server.shutdown()

class RemoteQR(unittest.TestCase):
    def test_qr_cli(self):
        args = cli.parser().parse_args(["login-qr", "--account", "douyin", "--qr-out", "/tmp/test.png"])
        self.assertEqual(args.timeout, 180)
        self.assertEqual(args.qr_out, Path("/tmp/test.png"))

    def test_remote_login(self):
        import time
        with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome",args=["--no-proxy-server"])
            try:
                page = browser.new_page()
                page.set_viewport_size({"width":800,"height":600})
                out = Path(temp)/"qr.png"
                stages = []
                info = dict(platform="xhs", name="测试", qr_out=out, progress=stages.append)
                page.set_content("""<div>短信登录</div><img class="css-wemwzq" style="width:64px;height:64px"
                onclick="document.querySelector('section').hidden=false;setTimeout(()=>document.body.innerHTML='&lt;span>测试&lt;/span>&lt;input type=file accept=video/*>',1200)">
                <section hidden>扫码登录<canvas width=180 height=180></canvas></section>""")
                platforms.remote_login(page,info,page.url,time.monotonic()+6)
                self.assertIn("请用手机扫码，并在 App 内确认登录", stages)
                self.assertTrue(out.read_bytes().startswith(b'\x89PNG'))
                with self.assertRaisesRegex(platforms.Stop,"已存在"):
                    platforms.remote_login(page,info,page.url,time.monotonic()+1)
                out.unlink()
                page.set_content('<div class="user-info"><span class="name-box">真实昵称📸</span></div><div>笔记管理</div>')
                platforms.remote_login(page,info,page.url,time.monotonic()+2)
                self.assertEqual(info["actual"],"真实昵称📸")
                page.set_content("<p>二维码已过期</p>")
                with self.assertRaisesRegex(platforms.Stop,"过期"):
                    platforms.remote_login(page,info,page.url,time.monotonic()+1)
                page.set_content("<p>拖动滑块</p>")
                with self.assertRaisesRegex(platforms.Stop,"人机验证"):
                    platforms.remote_login(page,info,page.url,time.monotonic()+1)
                page.set_content("<span>扫码登录</span>")
                with self.assertRaisesRegex(platforms.Stop,"超时"):
                    platforms.remote_login(page,info,page.url,time.monotonic()+0.2)
                self.assertFalse(out.exists())
            finally:
                browser.close()

    def test_remote_login_fast_detect_ignores_stale_scanned_text_and_2fa_shot(self):
        import json
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        # Unit test QR poll JSON parser
        self.assertEqual(
            platforms.parse_qr_poll_json(
                "https://creator.douyin.com/passport/web/check_qrconnect/",
                {"data": {"status": "3"}},
            ),
            {"qr_state": "confirmed"},
        )
        self.assertIn(
            "qr_verify",
            platforms.parse_qr_poll_json(
                "https://creator.douyin.com/passport/web/check_qrconnect/",
                {"data": {"verify_ticket": "abc", "description": "请完成身份验证"}},
            ),
        )
        self.assertIn(
            "qr_error",
            platforms.parse_qr_poll_json(
                "https://creator.douyin.com/passport/web/check_qrconnect/",
                {"data": {"status": "4"}},
            ),
        )

        # Scenario 1: Stale "已扫码，请在手机上确认登录" remains in DOM, while user/info API succeeds
        class MockScanServer(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/aweme/v1/creator/user/info"):
                    body = json.dumps(
                        {"douyin_user_verify_info": {"nick_name": "新扫抖音号", "avatar_url": "https://p11.douyinpic.com/a.jpeg"}},
                        ensure_ascii=False,
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    html = (
                        '<!doctype html><div>扫码登录 已扫码，请在手机上确认登录</div>'
                        '<canvas width="180" height="180"></canvas>'
                        '<script>setTimeout(()=>fetch("/aweme/v1/creator/user/info/"), 300)</script>'
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(html)

        with ThreadingHTTPServer(("127.0.0.1", 0), MockScanServer) as srv, tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            Thread(target=srv.serve_forever, daemon=True).start()
            browser = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = browser.new_page(viewport={"width": 800, "height": 600})
                base = f"http://127.0.0.1:{srv.server_port}"
                info = dict(
                    platform="douyin",
                    name="临时备注",
                    account_key="dy_test",
                    qr_out=Path(temp) / "qr1.png",
                    debug_dir=Path(temp) / "dbg",
                )
                platforms.attach_profile_listener(page, info)
                page.goto(base + "/creator-micro/content/upload", wait_until="domcontentloaded")
                t0 = time.monotonic()
                platforms.remote_login(page, info, base + "/creator-micro/content/upload", t0 + 10)
                self.assertLess(time.monotonic() - t0, 5.0)
                self.assertEqual(info.get("actual"), "新扫抖音号")

                # Scenario 2: Post-scan secondary verification triggers fast Stop + debug screenshot + page_hint
                info2 = dict(
                    platform="douyin",
                    name="临时备注2",
                    account_key="dy_2fa",
                    qr_out=Path(temp) / "qr2.png",
                    debug_dir=Path(temp) / "dbg",
                )
                page.set_content("""
                <div>扫码登录<canvas width=180 height=180></canvas></div>
                <script>
                  setTimeout(() => {
                    document.body.innerHTML = '<div role="dialog">为了你的账号安全，请完成身份验证并接收短信验证码</div>';
                  }, 300);
                </script>
                """)
                t1 = time.monotonic()
                with self.assertRaisesRegex(platforms.Stop, "二次验证"):
                    platforms.remote_login(page, info2, page.url, t1 + 15)
                self.assertLess(time.monotonic() - t1, 5.0)
                self.assertTrue(info2.get("screenshot", "").endswith(".png"))
                self.assertTrue((Path(temp) / "dbg" / info2["screenshot"]).is_file())
                self.assertIn("身份验证", info2.get("page_hint", ""))
            finally:
                browser.close()
                srv.shutdown()

    def test_interactive_verify_click_type_no_secret_log_and_cancel(self):
        import io
        import queue
        import threading
        import time
        from contextlib import redirect_stderr, redirect_stdout

        with tempfile.TemporaryDirectory() as temp, sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = browser.new_page(viewport={"width": 800, "height": 600})
                page.set_content("""
                <style>
                  body { margin:0; font-family:sans-serif; }
                  #qrbox { padding:20px; }
                  #verifyBox { display:none; padding:20px; }
                  #smsBtn { position:fixed; left:200px; top:160px; width:200px; height:60px; }
                  #codeInput { position:fixed; left:200px; top:260px; width:200px; height:40px; }
                </style>
                <div id="qrbox">扫码登录<canvas width="180" height="180"></canvas></div>
                <div id="verifyBox">
                  <div role="dialog">为了你的账号安全，请完成身份验证</div>
                  <button id="smsBtn" onclick="window.__picked='sms'; document.getElementById('codeInput').focus();">接收短信验证码</button>
                  <input id="codeInput" onkeydown="if(event.key==='Enter' && this.value==='654321'){ document.body.innerHTML='<div class=user-info><span class=name-box>示例创作者B</span></div><div>作品管理</div>'; }">
                </div>
                <script>
                  setTimeout(() => {
                    document.getElementById('qrbox').style.display = 'none';
                    document.getElementById('verifyBox').style.display = 'block';
                  }, 300);
                </script>
                """)
                act_q = queue.Queue()
                verify_ready = threading.Event()
                frame_count = [0]
                frame_path = Path(temp) / "live_frame.png"
                info = dict(
                    platform="douyin",
                    name="临时",
                    account_key="dy_int",
                    qr_out=Path(temp) / "qr.png",
                    frame_path=frame_path,
                    action_queue=act_q,
                    debug_dir=Path(temp) / "dbg",
                    verify_timeout=15,
                    frame_interval=0.5,
                    on_verify=lambda flag, vp, msg: verify_ready.set() if flag else None,
                    on_frame=lambda vp: frame_count.__setitem__(0, frame_count[0] + 1),
                )
                out_buf, err_buf = io.StringIO(), io.StringIO()
                err_holder = []

                def driver():
                    try:
                        assert verify_ready.wait(5), "verify mode did not activate"
                        # Click center of #smsBtn: (300/800=0.375, 190/600=0.3167)
                        d1 = threading.Event()
                        act_q.put({"action": "click", "rx": 300 / 800, "ry": 190 / 600, "done": d1})
                        assert d1.wait(5)
                        # Type sensitive SMS code and press Enter
                        d2 = threading.Event()
                        act_q.put({"action": "type", "text": "654321", "press_enter": True, "done": d2})
                        assert d2.wait(5)
                    except Exception as exc:
                        err_holder.append(exc)

                t = threading.Thread(target=driver, daemon=True)
                t.start()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    platforms.remote_login(page, info, page.url, time.monotonic() + 15)
                t.join(timeout=5)
                self.assertEqual(err_holder, [])
                self.assertEqual(info.get("actual"), "示例创作者B")
                self.assertTrue(frame_path.is_file())
                self.assertGreaterEqual(frame_count[0], 2)
                # Secret SMS code must NEVER appear in stdout, stderr, or info dict
                self.assertNotIn("654321", out_buf.getvalue())
                self.assertNotIn("654321", err_buf.getvalue())
                self.assertNotIn("654321", repr(info))

                # Verify cancel exits promptly during verify loop
                cancelled = [False]
                verify_ready2 = threading.Event()
                info_cancel = dict(
                    platform="douyin",
                    name="取消测试",
                    account_key="dy_cancel",
                    qr_out=Path(temp) / "qr_c.png",
                    frame_path=Path(temp) / "live_frame_c.png",
                    action_queue=queue.Queue(),
                    debug_dir=Path(temp) / "dbg",
                    verify_timeout=15,
                    cancelled=lambda: cancelled[0],
                    on_verify=lambda flag, vp, msg: verify_ready2.set() if flag else None,
                )
                page.set_content("""
                <div>扫码登录<canvas width=180 height=180></canvas></div>
                <script>setTimeout(()=>{ document.body.innerHTML='<div role="dialog">身份验证</div>'; }, 250);</script>
                """)
                def trigger_cancel():
                    if verify_ready2.wait(5):
                        cancelled[0] = True
                tc = threading.Thread(target=trigger_cancel, daemon=True)
                tc.start()
                with self.assertRaisesRegex(platforms.Stop, "已取消扫码"):
                    platforms.remote_login(page, info_cancel, page.url, time.monotonic() + 15)
                tc.join(timeout=3)
            finally:
                browser.close()
