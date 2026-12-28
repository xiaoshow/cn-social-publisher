import json
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from http.client import HTTPConnection
import web
import cli


class Web(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name)
        for key in ('ROOT','STATE'):
            p=patch.object(cli,key,root)
            p.start()
            self.addCleanup(p.stop)
        (root/'accounts.json').write_bytes(Path('accounts.example.json').read_bytes())
        web.sessions.clear()
        self.mock_net_data = {
            "ok": True,
            "effective_ip": "203.0.113.10",
            "location": "中国 上海 电信",
            "short_location": "上海电信",
            "is_mainland_cn": True,
            "proxy_mode": "直连隔离",
            "risk": False,
            "warning": "",
            "chrome_proxy_policy": "direct (--no-proxy-server)",
            "system_proxy": {
                "enabled": True,
                "http": "127.0.0.1:8080",
                "https": "127.0.0.1:8080",
                "socks": "127.0.0.1:8080",
                "cn_probe_ip": "203.0.113.10",
                "cn_probe_location": "中国 上海 电信",
                "cn_probe_mainland": True,
            },
            "source": "pconline",
            "checked": 1798343600,
            "checked_str": "2026-12-27 11:53:20",
            "cached": False,
        }
        self._net_patch = patch.object(web, "detect_network", side_effect=lambda force=False: dict(self.mock_net_data, cached=not force))
        self._net_patch.start()
        self.addCleanup(self._net_patch.stop)
        self.s=web.server('127.0.0.1',0)
        threading.Thread(target=self.s.serve_forever,daemon=True).start()
        self.addCleanup(self.s.server_close)
        self.addCleanup(self.s.shutdown)

    def api(self,path,data=None,status=200,auth=True,method=None):
        c=HTTPConnection(*self.s.server_address,timeout=5)
        h={'Authorization':'Bearer '+self.s.token} if auth else {}
        body=data if isinstance(data,bytes) or data is None else json.dumps(data)
        verb=method or ('POST' if data is not None else 'GET')
        c.request(verb,'/api/'+path,body,h)
        r=c.getresponse()
        raw=r.read()
        c.close()
        self.assertEqual(r.status,status,raw)
        return raw if r.getheader('Content-Type')=='image/png' else json.loads(raw)

    def test_health_accounts(self):
        self.assertTrue(self.api('health',auth=False)['ok'])
        self.api('state',auth=False,status=401)
        a=self.api('add',dict(platform='douyin',name='新号'))
        self.assertIn(a['account'],self.api('state')['accounts'])
        self.api('delete',a)
        self.assertNotIn(a['account'],self.api('state')['accounts'])

    def test_jobs(self):
        def payload(keys):
            return json.dumps(dict(accounts=keys,title='测试',at='2099-07-01T08:00')).encode()+b'\n0000ftypisom'
        ids=self.api('jobs',payload(['douyin','xhs']))['ids']
        self.assertEqual(len(ids),2)
        self.api('jobs',payload(['douyin']),409)
        self.api('delete',dict(account='douyin'),400)
        self.api('cancel',dict(id=ids[0]))
        self.assertEqual(self.api('state')['jobs'][-1]['status'],'cancelled')
        self.assertEqual(len(list((cli.STATE/'uploads').iterdir())),1)

    def test_qr(self):
        ready=threading.Event()
        finish=threading.Event()
        def fake(key,info,mode):
            info['qr_out'].write_bytes(b'png')
            ready.set()
            finish.wait(3)
            return ''
        with patch.object(cli,'execute',fake):
            self.api('login-qr',dict(account='douyin'))
            self.assertTrue(ready.wait(2))
            self.api('qr/douyin',auth=False,status=401)
            self.assertEqual(self.api('qr/douyin'),b'png')
            finish.set()
            for _ in range(50):
                if not self.api('state')['accounts']['douyin']['busy']:
                    break
            self.api('qr/douyin',status=404)

    def test_workspace(self):
        a=self.api("add",dict(platform="xhs"))
        self.assertTrue(a["account"].startswith("xhs_"))
        f=self.api("media/jpg",bytes.fromhex("ffd8ff")+b"test")["file"]
        d=dict(accounts=["xhs"],kind="images",media=[f],title="图文",access="私密",at="2099-01-01T00:00")
        self.api("draft",d)
        self.api("publish",d)
        state=self.api("state")
        self.assertEqual(state["jobs"][0]["kind"],"images")
        self.assertEqual(state["jobs"][0]["access"],"私密")
        self.assertEqual(len(state["drafts"]),1)
        self.api("retry",dict(id=1),400)
        self.api("publish",dict(d,media=["../x.jpg"]),400)

    def test_incomplete_schedule_cannot_run_immediately(self):
        f = self.api("media/jpg", bytes.fromhex("ffd8ff")+b"test")["file"]
        self.api("publish", dict(accounts=["xhs"], kind="images", media=[f],
                                 title="图文", scheduled=True, at=""), 400)
        self.assertEqual(self.api("state")["jobs"], [])

    def test_draft_edit(self):
        original = self.api("draft", dict(title="a"))
        self.assertEqual(self.api("draft", dict(title="b",draftId=original["id"])), original)
        rows = self.api("state")["drafts"]
        self.assertEqual([json.loads(row["data"]) for row in rows], [dict(title="b")])

    def test_cancel_provisional_profile(self):
        import time
        ready = threading.Event()
        def fake(key, info, mode):
            profile = cli.STATE/"profiles"/"douyin"/key
            profile.mkdir(parents=True)
            info["qr_out"].write_bytes(b"png")
            ready.set()
            for _ in range(100):
                if info["cancelled"]():
                    return "已取消扫码"
                time.sleep(.02)
            return "超时"
        with patch.object(cli, "execute", fake):
            previous = self.api("state")["accounts"]
            key = self.api("authorize", dict(platform="douyin"))["account"]
            self.assertTrue(ready.wait(2))
            self.assertTrue(self.api("state")["authorizations"][key]["qr"])
            self.api("stop-qr", dict(account=key))
            for _ in range(100):
                if key not in self.api("state")["authorizations"]:
                    break
                time.sleep(.02)
            self.assertNotIn(key, web.sessions)
            self.assertFalse((cli.STATE/"profiles"/"douyin"/key).exists())
            self.assertFalse(list(cli.STATE.glob("*.png")))
            self.assertEqual(previous, self.api("state")["accounts"])

    def test_authorization_persists_only_on_success(self):
        import time
        def fake_ok(key, info, mode):
            info["actual"] = "真实抓取昵称"
            return ""
        with patch.object(cli, "execute", fake_ok):
            key = self.api("authorize", dict(platform="xhs", name="临时手写备注"))["account"]
            for _ in range(100):
                if key in self.api("state")["accounts"]:
                    break
                time.sleep(.02)
            acc = self.api("state")["accounts"][key]
            self.assertEqual(acc["status"], "登录有效")
            self.assertEqual(acc["actual"], "真实抓取昵称")
            self.assertEqual(acc["name"], "真实抓取昵称")

    def test_qr_failure_exposes_screenshot_and_hint(self):
        import time
        def fake_fail(key, info, mode):
            dbg = cli.STATE / "debug"
            dbg.mkdir(parents=True, exist_ok=True)
            (dbg / "qr_fail_1.png").write_bytes(b"\x89PNG\r\n\x1a\nshot")
            info["screenshot"] = "qr_fail_1.png"
            info["page_hint"] = "为了你的账号安全，请完成身份验证"
            return "手机确认后页面出现二次验证提示（现场截图：qr_fail_1.png）"
        with patch.object(cli, "execute", fake_fail):
            key = self.api("authorize", dict(platform="douyin"))["account"]
            for _ in range(100):
                auths = self.api("state")["authorizations"]
                if key in auths and not auths[key]["busy"]:
                    break
                time.sleep(.02)
            st = self.api("state")["authorizations"][key]
            self.assertEqual(st["screenshot"], "qr_fail_1.png")
            self.assertIn("身份验证", st["page_hint"])

    def test_metrics(self):
        import platforms
        text = "统计周期 12-19 至 12-25\n观看数\n1,123\n环比-59%\n评论数\n0\n净涨粉\n-3\n新增粉丝 1.2万"
        self.assertEqual(platforms.parse_metrics(text),
                         {"统计周期":"12-19 至 12-25","观看数":1123,"评论数":0,"净涨粉":-3})
        self.assertEqual(platforms.parse_metrics("新增播放 4,000\n新增评论 8"),{"新增播放":4000,"新增评论":8})

    def test_query_string_and_path_traversal(self):
        (cli.ROOT / "index.html").write_bytes(b"<!doctype html><html>ok</html>")
        c = HTTPConnection(*self.s.server_address, timeout=5)
        c.request("GET", "/?from=bookmark")
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 200)
        c.request("GET", "/api/health?t=123")
        r = c.getresponse()
        self.assertTrue(json.loads(r.read())["ok"])
        f = self.api("media/jpg", bytes.fromhex("ffd8ff") + b"test")["file"]
        c.request("GET", f"/api/media/nested/{f}", headers={"Authorization": "Bearer " + self.s.token})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 400)
        c.request("GET", "/api/debug/../web.key", headers={"Authorization": "Bearer " + self.s.token})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 400)
        c.close()

    def test_media_range_streaming_and_cookie_auth(self):
        payload = b"0000ftypisom" + b"0123456789abcdef" * 100
        fname = self.api("media/mp4", payload)["file"]
        c = HTTPConnection(*self.s.server_address, timeout=5)
        # Obtain readonly media cookie via /api/state
        c.request("GET", "/api/state", headers={"Authorization": "Bearer " + self.s.token})
        r = c.getresponse()
        r.read()
        cookie = r.getheader("Set-Cookie").split(";")[0]
        self.assertIn("cn_pub_media=", cookie)
        # Range request with readonly cookie (no Bearer header, mimicking <video>)
        c.request("GET", f"/api/media/{fname}", headers={"Cookie": cookie, "Range": "bytes=0-11"})
        r = c.getresponse()
        body = r.read()
        self.assertEqual(r.status, 206)
        self.assertEqual(r.getheader("Accept-Ranges"), "bytes")
        self.assertEqual(r.getheader("Content-Range"), f"bytes 0-11/{len(payload)}")
        self.assertEqual(body, b"0000ftypisom")
        # Invalid range returns 416
        c.request("GET", f"/api/media/{fname}", headers={"Cookie": cookie, "Range": "bytes=999999-1000000"})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 416)
        # Unauthorized request without cookie or bearer returns 401
        c.request("GET", f"/api/media/{fname}")
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 401)
        # Logout clears cookie
        c.request("POST", "/api/logout")
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 200)
        self.assertIn("Max-Age=0", r.getheader("Set-Cookie"))
        c.close()

    def test_publish_validation_and_missing_media(self):
        missing = "a" * 32 + ".mp4"
        self.api("publish", dict(accounts=["xhs"], kind="video", media=[missing], title="缺文件"), 400)
        f = self.api("media/jpg", bytes.fromhex("ffd8ff") + b"test")["file"]
        self.api("publish", dict(accounts="xhs", kind="images", media=[f], title="字符串账号"), 400)
        self.api("publish", dict(accounts=["xhs", "xhs"], kind="images", media=[f], title="重复账号"), 400)
        self.api("publish", dict(accounts=["xhs"], kind="images", media=[f], title="now时间", at="now"), 400)

    def test_debug_screenshot_endpoint(self):
        dbg = cli.STATE / "debug"
        dbg.mkdir(parents=True, exist_ok=True)
        (dbg / "job_1_123.png").write_bytes(b"\x89PNG\r\n\x1a\n1234")
        self.api("debug/job_1_123.png", auth=False, status=401)
        self.assertEqual(self.api("debug/job_1_123.png"), b"\x89PNG\r\n\x1a\n1234")

    def test_browser_round_trip(self):
        """Exercise the actual DOM and queue in a temporary workspace without a worker."""
        import base64
        import sqlite3
        import time
        from contextlib import closing
        from playwright.sync_api import sync_playwright
        (cli.ROOT/"index.html").write_bytes(Path("index.html").read_bytes())
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        media = [dict(name=f"{n}.png", mimeType="image/png", buffer=png) for n in range(3)]
        host, port = self.s.server_address
        with closing(sqlite3.connect(cli.STATE/"jobs.db", isolation_level=None)) as db:
            for age in (1, 9, 40):
                db.execute("INSERT INTO jobs(account,platform,name,status,created) VALUES('douyin','douyin','示例','submitted',?)",
                           (int(time.time()) - age * 86400,))
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome",args=["--no-proxy-server"])
            try:
                for width,height in ((1440,900),(390,844)):
                    with self.subTest(width=width):
                        page = browser.new_page(viewport=dict(width=width,height=height), locale="zh-CN",
                                                is_mobile=width==390, has_touch=width==390)
                        try:
                            self.browser_flow(page, f"http://{host}:{port}/", media)
                        finally:
                            page.close()
            finally:
                browser.close()

    def browser_flow(self, page, url, media):
        from playwright.sync_api import expect
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda m: errors.append(m.text) if m.type=="error" else None)
        page.on("response", lambda r: errors.append(r.status) if r.status>=400 else None)
        page.on("dialog", lambda d: d.accept() if "立即" not in d.message else d.dismiss())
        page.add_init_script("addEventListener('unhandledrejection', e=>console.error(e.reason.message))")
        page.set_default_timeout(5000)
        page.goto(url)
        page.fill("#key",self.s.token)
        page.click("#unlock button")
        page.click('[data-page="stats"]')
        button = lambda label: page.get_by_role("button",name=label,exact=True)
        for name, count in (("近 7 日",1),("近 30 日",2),("全部",3)):
            button(name).click()
            expect(page.locator(".stats strong").first).to_have_text(str(count))
            self.assertNotIn("NaN",page.locator("polyline").get_attribute("points"))
            self.assertTrue(page.evaluate("document.querySelector('#pane').scrollWidth<=document.querySelector('#pane').clientWidth"))
        page.click('[data-page="post"]')
        page.check('.choices input[value="xhs"]')
        page.set_input_files("#coverRow input", media[0])
        button("恢复默认").click()
        expect(button("恢复默认")).to_have_count(0)
        button("图文发布").click()
        page.set_input_files("#file",media)
        tiles = page.locator(".tile")
        expect(tiles).to_have_count(3)
        first = tiles.first.locator("img").get_attribute("data-file")
        tiles.first.drag_to(tiles.last)
        expect(tiles.last.locator("img")).to_have_attribute("data-file",first)
        tiles.first.get_by_text("删除").click()
        page.fill("#title","临时样例")
        page.select_option("#method", label="定时发布")
        page.fill("#at","2099-08-23T14:32")
        page.reload()
        page.click('[data-page="post"]')
        expect(page.locator('.choices input[value="xhs"]')).to_be_checked()
        expect(page.locator("#at")).to_have_value("2099-08-23T14:32")
        expect(tiles).to_have_count(2)
        button("存草稿").click()
        button("继续编辑").click()
        button("确认发布").click()
        page.locator("#rows .list").filter(has_text="等待定时").get_by_text("复制再发").click()
        expect(page.locator("#method")).to_have_value("定时发布")
        expect(page.locator("#at")).to_have_value("")
        page.click('[data-page="jobs"]')
        button("取消").click()
        expect(button("取消")).to_have_count(0)
        page.locator("button").filter(has_text="草稿箱").click()
        button("删除").click()
        expect(page.locator("#draftCount")).to_have_text("0")
        button("锁定").click()
        expect(page.locator("#key")).to_be_visible()
        self.assertEqual(errors,[])

    def test_rest_api_full_suite(self):
        import sqlite3
        import time
        from contextlib import closing
        # 1. Doctor & Accounts
        doc = self.api("doctor")
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["accounts"]["total"], 2)
        self.assertGreater(doc["disk"]["free_bytes"], 0)

        items = web.accounts()
        items["douyin"].update(actual="示例昵称", status="登录有效", checked=1798300000)
        items["xhs"].update(status="登录失效，请重新扫码", checked=1798300000)
        web.save_accounts(items)

        accs = self.api("accounts")["accounts"]
        by_id = {a["account"]: a for a in accs}
        self.assertEqual(by_id["douyin"]["display_name"], "示例昵称")
        self.assertNotIn("name_mismatch", by_id["douyin"])
        self.assertEqual(by_id["xhs"]["health"], "expired")
        self.assertEqual(len(self.api("accounts?platform=douyin")["accounts"]), 1)
        self.assertEqual(len(self.api("accounts?status=expired")["accounts"]), 1)

        # 2. Upload + Validate + Dry-run Publish (no side effects) + Real Publish
        up = self.api("media/mp4", b"0000ftypisom123456")
        self.assertIn("sha256", up)
        self.assertEqual(up["kind"], "video")

        # Expired account fails validate
        v_bad = self.api("validate", dict(accounts=["xhs"], kind="video", media=[up["file"]], title="测试标题"))
        self.assertFalse(v_bad["ok"])
        self.assertTrue(any("登录已失效" in e for e in v_bad["errors"]))

        # Valid account with long title produces warning, ok=True
        v_ok = self.api("validate", dict(accounts=["douyin"], kind="video", media=[up["file"]], title="这" * 35, tags="a,b,c,d,e,f"))
        self.assertTrue(v_ok["ok"])
        self.assertGreaterEqual(len(v_ok["warnings"]), 2)

        # Dry-run publish must not create any job
        dr = self.api("publish", dict(accounts=["douyin"], kind="video", media=[up["file"]], title="演练标题", at="2099-01-01 20:00", dry_run=True))
        self.assertTrue(dr["dry_run"])
        self.assertEqual(len(dr["would_enqueue"]), 1)
        self.assertEqual(self.api("records")["total"], 0)

        # Real publish
        pub = self.api("publish", dict(accounts=["douyin"], kind="video", media=[up["file"]], title="正式标题", at="2099-01-01 20:00"))
        jid = pub["ids"][0]
        # Duplicate detected by validate!
        v_dup = self.api("validate", dict(accounts=["douyin"], kind="video", media=[up["file"]], title="重复视频"))
        self.assertFalse(v_dup["ok"])
        self.assertTrue(any("防重拦截" in e for e in v_dup["errors"]))

        # 3. Records: list, filter, show, clone, cancel, retry, screenshot
        from urllib.parse import quote
        recs = self.api("records?platform=douyin&status=pending&q=" + quote("正式"))
        self.assertEqual(recs["total"], 1)
        self.assertIn("等待定时", recs["records"][0]["display_status"])
        rec_one = self.api(f"records/{jid}")
        self.assertEqual(rec_one["id"], jid)
        cloned = self.api(f"records/{jid}/clone", {})
        self.assertEqual(cloned["payload"]["title"], "正式标题")
        cloned_draft = self.api(f"records/{jid}/clone", {"save_draft": True})
        did = cloned_draft["draft_id"]
        self.assertEqual(len(self.api("drafts")["drafts"]), 1)
        self.assertEqual(self.api(f"drafts/{did}")["id"], did)

        # Cancel pending job
        self.api(f"records/{jid}/cancel", {})
        self.assertEqual(self.api(f"records/{jid}")["status"], "cancelled")

        # Mark failed + attach debug screenshot, then verify screenshot endpoint + retry
        dbg = cli.STATE / "debug"
        dbg.mkdir(parents=True, exist_ok=True)
        (dbg / f"job_{jid}_999.png").write_bytes(b"\x89PNG\r\n\x1a\nshot")
        with closing(sqlite3.connect(cli.STATE / "jobs.db", isolation_level=None)) as db:
            db.execute("UPDATE jobs SET status='failed', detail=? WHERE id=?", (f"超时（现场截图：job_{jid}_999.png）", jid))
        self.assertEqual(self.api(f"records/{jid}/screenshot"), b"\x89PNG\r\n\x1a\nshot")
        self.api(f"records/{jid}/retry", {})
        self.assertEqual(self.api(f"records/{jid}")["status"], "pending")

        # 4. Drafts publish dry-run + rm
        self.api(f"records/{jid}/cancel", {})
        dp_dry = self.api(f"drafts/{did}/publish", {"at": "2099-02-01 12:00", "dry_run": True})
        self.assertTrue(dp_dry["dry_run"])
        self.api(f"drafts/{did}/rm", {})
        self.assertEqual(self.api("drafts")["drafts"], [])

        # 5. Media delete protection & cleanup
        self.api(f"media/{up['file']}", method="DELETE", status=409)
        up2 = self.api("media/jpg", bytes.fromhex("ffd8ff") + b"extra")
        self.api(f"media/{up2['file']}", method="DELETE", status=200)

        # 6. Stats & Batch check
        st = self.api("stats?days=30")
        self.assertEqual(st["range"], "30")
        self.assertIn("summary", st)
        with patch.object(cli, "execute", return_value=""):
            chk = self.api("accounts/check", {"all": True})
            self.assertEqual(set(chk["started"]), {"douyin", "xhs"})
            for _ in range(50):
                if not any(a["busy"] for a in self.api("accounts")["accounts"]):
                    break
                time.sleep(0.02)

    def test_browser_status_badges_screenshot_mismatch_and_cnpub_tab(self):
        import base64
        import sqlite3
        import time
        from contextlib import closing
        from playwright.sync_api import sync_playwright, expect
        (cli.ROOT / "index.html").write_bytes(Path("index.html").read_bytes())
        items = web.accounts()
        items["douyin"].update(actual="示例昵称", name="示例创作者A", status="登录有效", checked=int(time.time()))
        web.save_accounts(items)
        dbg = cli.STATE / "debug"
        dbg.mkdir(parents=True, exist_ok=True)
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        (dbg / "job_3_100.png").write_bytes(png)
        now = int(time.time())
        with closing(sqlite3.connect(cli.STATE / "jobs.db", isolation_level=None)) as db:
            db.execute(
                "INSERT INTO jobs(id,account,platform,name,title,due,status,created,method,submitted_at) VALUES(1,'douyin','douyin','示例创作者A','定时已发作品',?,'submitted',?,'定时',?)",
                (now - 3600, now - 7200, now - 3540),
            )
            db.execute(
                "INSERT INTO jobs(id,account,platform,name,title,due,status,created,method,submitted_at) VALUES(2,'douyin','douyin','示例创作者A','等待定时作品',?,'pending',?,'定时',0)",
                (now + 7200, now - 60),
            )
            db.execute(
                "INSERT INTO jobs(id,account,platform,name,title,due,status,detail,created,method,submitted_at) VALUES(3,'douyin','douyin','示例创作者A','失败调试作品',?,'failed','上传超时（现场截图：job_3_100.png）',?,'立即',0)",
                (now - 300, now - 300),
            )
        host, port = self.s.server_address
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.on("response", lambda r: errors.append(r.status) if r.status >= 400 else None)
                page.goto(f"http://{host}:{port}/")
                page.fill("#key", self.s.token)
                page.click("#unlock button")
                # Accounts page shows single real nickname with NO mismatch warning tag
                expect(page.locator("#rows")).to_contain_text("示例昵称")
                self.assertNotIn("与实名不一致", page.locator("#rows").inner_text())
                # Publish page checkboxes also show single real nickname with NO mismatch tip
                page.click('[data-page="post"]')
                expect(page.locator(".choices")).to_contain_text("示例昵称")
                self.assertNotIn("不一致", page.locator(".choices").inner_text())
                # Jobs page distinguishes 已发出 · / 等待定时 · / 发布失败
                page.click('[data-page="jobs"]')
                expect(page.locator("#rows")).to_contain_text("已发出 ·")
                expect(page.locator("#rows")).to_contain_text("原计划")
                expect(page.locator("#rows")).to_contain_text("实发")
                expect(page.locator("#rows")).to_contain_text("等待定时 ·")
                expect(page.locator("#rows")).to_contain_text("发布失败")
                # Open failed job detail modal -> debug screenshot loads cleanly
                page.locator("#rows .list").filter(has_text="失败调试作品").get_by_text("详情").click()
                expect(page.locator("#modal img.detail-shot")).to_be_visible()
                expect(page.locator("#modal img.detail-shot")).to_have_js_property("naturalWidth", 1)
                page.locator("#modal .dlg-close").click()
                # CLI tab updated to cnpub
                page.click('[data-page="help"]')
                expect(page.locator("#page")).to_contain_text("cnpub doctor")
                expect(page.locator("#page")).to_contain_text("cnpub publish")
                self.assertEqual(errors, [])
            finally:
                browser.close()

    def test_interactive_verify_api_security_and_cleanup(self):
        import queue
        import time

        ready = threading.Event()
        received = []

        def fake_verify(key, info, mode):
            profile = cli.STATE / "profiles" / "douyin" / key
            profile.mkdir(parents=True, exist_ok=True)
            info["frame_path"].write_bytes(b"\x89PNG\r\n\x1a\nframe1")
            info["on_verify"](True, {"width": 1440, "height": 960}, "请在下方画面选择验证方式")
            info["on_frame"]({"width": 1440, "height": 960})
            ready.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if info["cancelled"]():
                    return "已取消扫码"
                try:
                    cmd = info["action_queue"].get(timeout=0.05)
                except queue.Empty:
                    continue
                received.append({k: v for k, v in cmd.items() if k != "done"})
                if cmd["action"] == "type":
                    cmd["text"] = ""
                    info["actual"] = "示例创作者A"
                    info["frame_path"].write_bytes(b"\x89PNG\r\n\x1a\nframe2")
                    info["on_frame"]({"width": 1440, "height": 960})
                    cmd["done"].set()
                    return ""
                info["on_frame"]({"width": 1440, "height": 960})
                cmd["done"].set()
            return "身份验证超时"

        with patch.object(cli, "execute", fake_verify):
            key = self.api("authorize", dict(platform="douyin"))["account"]
            self.assertTrue(ready.wait(3))
            # Auth required
            self.api("login-interact", dict(account=key, action="refresh"), status=401, auth=False)
            self.api(f"qr-frame/{key}", status=401, auth=False)
            # Validation checks
            self.api("login-interact", dict(account=key, action="click", rx=1.5, ry=0.5), status=400)
            self.api("login-interact", dict(account=key, action="key", key="F12"), status=400)
            # Frame readable
            self.assertEqual(self.api(f"qr-frame/{key}"), b"\x89PNG\r\n\x1a\nframe1")
            # Valid click
            r_click = self.api("login-interact", dict(account=key, action="click", rx=0.25, ry=0.75))
            self.assertTrue(r_click["ok"])
            # Valid type — secret must NEVER appear in response
            r_type = self.api("login-interact", dict(account=key, action="type", text="TopSecret9988"))
            self.assertTrue(r_type["ok"])
            self.assertNotIn("TopSecret9988", json.dumps(r_type, ensure_ascii=False))
            # Wait for session to finish and save account with actual name + clean frame file
            for _ in range(100):
                st = self.api("state")
                if key in st["accounts"] and not st["accounts"][key]["busy"]:
                    break
                time.sleep(0.02)
            acc = self.api("state")["accounts"][key]
            self.assertEqual(acc["actual"], "示例创作者A")
            self.assertEqual(acc["name"], "示例创作者A")
            self.assertEqual(acc["status"], "登录有效")
            self.assertFalse(list(cli.STATE.glob("*_frame.png")))
            self.assertEqual(received[0]["action"], "click")
            self.assertEqual(received[1]["action"], "type")

    def test_browser_interactive_verify_modal_desktop_and_mobile(self):
        import base64
        import queue
        import time
        from playwright.sync_api import sync_playwright, expect

        (cli.ROOT / "index.html").write_bytes(Path("index.html").read_bytes())
        # 1x1 PNG (scaled cleanly in #vframe)
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        host, port = self.s.server_address

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                for width, height in ((1440, 900), (390, 844)):
                    with self.subTest(width=width):
                        events = []
                        def fake_flow(key, info, mode):
                            info["frame_path"].write_bytes(png)
                            info["on_verify"](True, {"width": 1440, "height": 960}, "请完成身份验证")
                            info["on_frame"]({"width": 1440, "height": 960})
                            deadline = time.monotonic() + 10
                            while time.monotonic() < deadline:
                                if info["cancelled"]():
                                    return "已取消扫码"
                                try:
                                    cmd = info["action_queue"].get(timeout=0.05)
                                except queue.Empty:
                                    continue
                                events.append((cmd["action"], cmd.get("key"), cmd.get("rx"), cmd.get("ry")))
                                if cmd["action"] == "key" and cmd.get("key") == "Enter":
                                    info["actual"] = f"验证成功号_{width}"
                                    info["on_frame"]({"width": 1440, "height": 960})
                                    cmd["done"].set()
                                    return ""
                                info["on_frame"]({"width": 1440, "height": 960})
                                cmd["done"].set()
                            return "超时"

                        with patch.object(cli, "execute", fake_flow):
                            page = browser.new_page(
                                viewport={"width": width, "height": height},
                                locale="zh-CN",
                                is_mobile=width == 390,
                                has_touch=width == 390,
                            )
                            errors = []
                            page.on("pageerror", lambda e: errors.append(str(e)))
                            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                            page.on("response", lambda r: errors.append(r.status) if r.status >= 400 else None)
                            try:
                                page.set_default_timeout(6000)
                                page.goto(f"http://{host}:{port}/")
                                page.fill("#key", self.s.token)
                                page.click("#unlock button")
                                page.get_by_role("button", name="＋ 授权账号").click()
                                page.get_by_role("button", name="开始扫码").click()
                                expect(page.locator("#modal.verify-mode")).to_be_visible()
                                expect(page.locator("#vframe")).to_have_js_property("naturalWidth", 1)
                                # Verify zero horizontal overflow in modal on desktop & 390px mobile
                                self.assertTrue(
                                    page.evaluate("document.querySelector('#modal').scrollWidth <= document.querySelector('#modal').clientWidth + 1")
                                )
                                # Click live frame
                                page.locator("#vframe").click()
                                # Verify default password mask, toggle to plain text for SMS code, send, verify input immediately cleared
                                expect(page.locator("#vinput")).to_have_attribute("type", "password")
                                page.click("#vmaskBtn")
                                expect(page.locator("#vinput")).to_have_attribute("type", "text")
                                page.fill("#vinput", "889900")
                                page.click("#vsendBtn")
                                expect(page.locator("#vinput")).to_have_value("")
                                # Quick button Enter finishes verification -> modal auto-closes & account appears
                                page.get_by_role("button", name="回车确认").click()
                                expect(page.locator("#modal")).to_be_hidden()
                                expect(page.locator("#rows")).to_contain_text(f"验证成功号_{width}")
                                self.assertIn("click", [e[0] for e in events])
                                self.assertIn("type", [e[0] for e in events])
                                self.assertEqual(errors, [])
                            finally:
                                page.close()
            finally:
                browser.close()

    def test_default_bind_is_loopback(self):
        self.assertEqual(web.parse_args([]).host, "127.0.0.1")
        self.assertEqual(web.parse_args(["--host", "0.0.0.0"]).host, "0.0.0.0")
        with patch.object(web, "ThreadingHTTPServer") as srv:
            web.server()
        self.assertEqual(srv.call_args.args[0], ("127.0.0.1", 18920))

    def test_network_detection_and_global_proxy_risk(self):
        # 1. scutil --proxy parser
        parsed_proxy = web.parse_scutil_proxy("""
        <dictionary> {
          HTTPEnable : 1
          HTTPPort : 8080
          HTTPProxy : 127.0.0.1
          HTTPSEnable : 1
          HTTPSPort : 8080
          HTTPSProxy : 127.0.0.1
          SOCKSEnable : 1
          SOCKSPort : 8080
          SOCKSProxy : 127.0.0.1
        }
        """)
        self.assertTrue(parsed_proxy["enabled"])
        self.assertEqual(parsed_proxy["http"], "127.0.0.1:8080")

        # 2. IP geo parsers (mainland CN vs overseas vs HK)
        pc_raw = json.dumps({"ip": "203.0.113.10", "pro": "上海市", "city": "上海市", "addr": "上海市 电信"}, ensure_ascii=False).encode("gb18030")
        pc = web.parse_ip_response("pconline", pc_raw)
        self.assertEqual(pc["ip"], "203.0.113.10")
        self.assertEqual(pc["location"], "中国 上海 电信")
        self.assertTrue(pc["is_mainland_cn"])

        ipip_hk = json.dumps({"ret": "ok", "data": {"ip": "1.2.3.4", "location": ["中国", "香港", "", "", ""]}}).encode()
        self.assertFalse(web.parse_ip_response("ipip", ipip_hk)["is_mainland_cn"])

        ipapi_us = json.dumps({"status": "success", "country": "美国", "countryCode": "US", "regionName": "Example State", "city": "示例城", "isp": "Example ISP", "query": "198.51.100.20"}).encode()
        us = web.parse_ip_response("ipapi", ipapi_us)
        self.assertFalse(us["is_mainland_cn"])
        self.assertEqual(us["ip"], "198.51.100.20")

        # 3. Real detect_network logic (unpatched) across 4 scenarios
        self._net_patch.stop()
        with web._net_cache_lock:
            web._net_cache["data"] = None
            web._net_cache["stamp"] = 0.0

        cn_probe = {"ip": "203.0.113.10", "location": "中国 上海 电信", "short_location": "上海电信", "is_mainland_cn": True, "source": "pconline"}
        us_probe = {"ip": "198.51.100.20", "location": "美国 示例城", "short_location": "美国示例城", "is_mainland_cn": False, "source": "ipapi"}

        with patch.object(web, "read_system_proxy", return_value=parsed_proxy):
            # Scenario A: direct CN + system proxy rule-split CN -> 直连隔离, no risk + 60s cache works
            with patch.object(web, "probe_egress", side_effect=[cn_probe, cn_probe]), patch.dict("os.environ", {"CN_PUB_SYSTEM_PROXY": ""}):
                r1 = web.detect_network(force=True)
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["proxy_mode"], "直连隔离")
                self.assertEqual(r1["effective_ip"], "203.0.113.10")
                self.assertFalse(r1["cached"])
                r2 = web.detect_network(force=False)
                self.assertTrue(r2["cached"])

            # Scenario B: direct CN + system proxy accidentally set to Global US -> ⚠️ 全局海外代理风险
            with patch.object(web, "probe_egress", side_effect=[cn_probe, us_probe]), patch.dict("os.environ", {"CN_PUB_SYSTEM_PROXY": ""}):
                r_glob = web.detect_network(force=True)
                self.assertTrue(r_glob["risk"])
                self.assertEqual(r_glob["proxy_mode"], "⚠️ 全局海外代理风险")
                self.assertIn("全局海外", r_glob["warning"])

            # Scenario C: CN_PUB_SYSTEM_PROXY=1 + rule-split CN -> 规则分流
            with patch.object(web, "probe_egress", side_effect=[cn_probe, cn_probe]), patch.dict("os.environ", {"CN_PUB_SYSTEM_PROXY": "1"}):
                r_rule = web.detect_network(force=True)
                self.assertFalse(r_rule["risk"])
                self.assertEqual(r_rule["proxy_mode"], "规则分流")

            # Scenario D: Direct exit itself is overseas (e.g. TUN VPN) -> ⚠️ 全局海外代理风险
            with patch.object(web, "probe_egress", side_effect=[us_probe, us_probe]), patch.dict("os.environ", {"CN_PUB_SYSTEM_PROXY": ""}):
                r_tun = web.detect_network(force=True)
                self.assertTrue(r_tun["risk"])
                self.assertFalse(r_tun["is_mainland_cn"])
                self.assertEqual(r_tun["proxy_mode"], "⚠️ 全局海外代理风险")

        # 4. /api/network auth check
        self.api("network", auth=False, status=401)

    def test_browser_network_bar_normal_and_risk_alert(self):
        from playwright.sync_api import sync_playwright, expect
        (cli.ROOT / "index.html").write_bytes(Path("index.html").read_bytes())
        host, port = self.s.server_address
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                for width, height in ((1440, 900), (390, 844)):
                    with self.subTest(width=width):
                        page = browser.new_page(viewport={"width": width, "height": height}, locale="zh-CN", is_mobile=width == 390, has_touch=width == 390)
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))
                        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                        page.on("response", lambda r: errors.append(r.status) if r.status >= 400 else None)
                        try:
                            page.set_default_timeout(6000)
                            # Normal mainland CN badge
                            page.goto(f"http://{host}:{port}/")
                            page.fill("#key", self.s.token)
                            page.click("#unlock button")
                            expect(page.locator("#netBar .net-pill")).to_contain_text("上海电信 · 203.0.113.10（直连）")
                            self.assertTrue(page.evaluate("document.querySelector('#netBar').scrollWidth <= document.querySelector('#netBar').clientWidth + 1"))
                            # Flip mock to overseas global proxy risk and click badge to refresh
                            self.mock_net_data.update(
                                ok=False,
                                effective_ip="198.51.100.20",
                                location="美国 示例城",
                                short_location="美国示例城",
                                is_mainland_cn=False,
                                proxy_mode="⚠️ 全局海外代理风险",
                                risk=True,
                                warning="当前 Chrome 实际出口为非中国大陆 IP（198.51.100.20 · 美国 示例城）",
                            )
                            page.click("#netBar .net-pill")
                            expect(page.locator("#netBar .net-alert")).to_contain_text("检测到海外/全局代理出口")
                            expect(page.locator("#netBar .net-alert")).to_contain_text("198.51.100.20")
                            self.assertTrue(page.evaluate("document.querySelector('#netBar').scrollWidth <= document.querySelector('#netBar').clientWidth + 1"))
                            # Restore normal for next subTest
                            self.mock_net_data.update(
                                ok=True,
                                effective_ip="203.0.113.10",
                                location="中国 上海 电信",
                                short_location="上海电信",
                                is_mainland_cn=True,
                                proxy_mode="直连隔离",
                                risk=False,
                                warning="",
                            )
                            self.assertEqual(errors, [])
                        finally:
                            page.close()
            finally:
                browser.close()

    def test_stale_editor_cannot_modify_another_draft(self):
        first = self.api("draft", dict(title="第一份"))
        version = self.api("state")["drafts"][0]["updated"]
        old = dict(title="过期修改", draftId=first["id"], draftVersion=version)
        self.api("draft", dict(old, title="另一设备的修改"))
        self.assertTrue(self.api("draft", old)["conflict"])
        self.assertTrue(self.api("discard", dict(first, draftVersion=version))["conflict"])
        row = self.api("state")["drafts"][0]
        self.assertEqual(json.loads(row["data"])["title"], "另一设备的修改")
        self.api("discard", dict(first, draftVersion=row["updated"]))
        second = self.api("draft", dict(title="第二份"))
        self.assertNotEqual(first, second)
        self.assertTrue(self.api("draft", old)["conflict"])
        self.assertTrue(self.api("discard", first)["conflict"])
        self.assertEqual(json.loads(self.api("state")["drafts"][0]["data"])["title"], "第二份")

    def test_cancel_during_existing_login_preserves_health(self):
        import time
        items = web.accounts()
        items["xhs"].update(status="登录有效", checked=1234, actual="原账号")
        web.save_accounts(items)
        prior = self.api("state")["accounts"]
        started = threading.Event()
        def wait_cancel(key, info, mode):
            started.set()
            for _ in range(100):
                if info["cancelled"]():
                    return "已取消扫码"
                time.sleep(.02)
            return "超时"
        with patch.object(cli, "execute", wait_cancel):
            self.api("login-qr", dict(account="xhs"))
            self.assertTrue(started.wait(2))
            self.api("stop-qr", dict(account="xhs"))
            for _ in range(100):
                if not self.api("state")["accounts"]["xhs"]["busy"]:
                    break
                time.sleep(.02)
            self.assertEqual(self.api("state")["accounts"], prior)
            self.assertEqual(web.accounts(), items)

    def test_browser_interrupted_upload_and_conflict(self):
        """Hold the second image in flight, reload and save from a stale editor."""
        import base64
        from playwright.sync_api import sync_playwright, expect
        (cli.ROOT/"index.html").write_bytes(Path("index.html").read_bytes())
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        media = [dict(name=f"{n}.png", mimeType="image/png", buffer=png) for n in range(2)]
        host, port = self.s.server_address
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome", args=["--no-proxy-server"])
            try:
                for width,height in [(1440,900),(390,844)]:
                    with self.subTest(width=width):
                        page = browser.new_page(viewport=dict(width=width,height=height), locale="zh-CN",
                                                is_mobile=width==390, has_touch=width==390)
                        errors, dialogs, transfers = [], [], []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                        page.on("response", lambda r: errors.append(r.status) if r.status >= 400 else None)
                        page.add_init_script("addEventListener('unhandledrejection',e=>console.error(e.reason.message))")
                        def accept(dialog):
                            dialogs.append(dialog.type)
                            dialog.accept()
                        page.on("dialog", accept)
                        def hold_second(route):
                            transfers.append(route)
                            if len(transfers) == 1:
                                route.continue_()
                        page.route("**/api/media/png", hold_second)
                        page.set_default_timeout(5000)
                        page.goto(f"http://{host}:{port}/")
                        page.evaluate("localStorage.setItem('cn-form','{invalid')")
                        page.reload()
                        page.fill("#key", self.s.token)
                        page.click("#unlock button")
                        page.click('[data-page="post"]')
                        button = lambda name: page.get_by_role("button", name=name, exact=True)
                        button("图文发布").click()
                        title = "这是很长的中文标题📸" * 9
                        page.fill("#title", title)
                        page.set_input_files("#file", media)
                        page.wait_for_function("document.querySelector('#drop').innerText.includes('1.png')")
                        self.assertEqual(len(page.evaluate("JSON.parse(localStorage.getItem('cn-form')).media")),1)
                        button("存草稿").click()
                        expect(page.locator("#notice")).to_contain_text("请等待")
                        self.assertFalse(self.api("state")["drafts"])
                        page.reload()
                        self.assertIn("beforeunload", dialogs)
                        page.click('[data-page="post"]')
                        expect(page.locator("#title")).to_have_value(title)
                        expect(page.locator(".tile")).to_have_count(1)
                        expect(page.locator(".tile img")).to_have_js_property("naturalWidth",1)
                        page.evaluate("""() => {
                            const b = [...document.querySelectorAll('button')].find(x=>x.innerText==='存草稿')
                            b.click(); b.click()
                        }""")
                        expect(button("继续编辑")).to_have_count(1)
                        self.assertTrue(page.evaluate("document.querySelector('#pane').scrollWidth<=document.querySelector('#pane').clientWidth"))
                        button("继续编辑").click()
                        page.fill("#title","本机另存")
                        row = self.api("state")["drafts"][0]
                        self.api("draft", dict(json.loads(row["data"]), draftId=row["id"],
                                               draftVersion=row["updated"],title="来自另一设备"))
                        button("存草稿").click()
                        expect(button("继续编辑")).to_have_count(2)
                        self.assertIn("confirm", dialogs)
                        rows = self.api("state")["drafts"]
                        self.assertEqual([json.loads(row["data"])["title"] for row in rows],["本机另存","来自另一设备"])
                        page.close()
                        for row in rows:
                            self.api("discard", dict(id=row["id"]))
                        self.assertEqual(errors,[])
            finally:
                browser.close()
