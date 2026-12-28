import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cli
import cnpub_cli
import web


class CnpubCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for key in ("ROOT", "STATE"):
            p = patch.object(cli, key, self.root)
            p.start()
            self.addCleanup(p.stop)
        (self.root / "accounts.json").write_bytes(Path("accounts.example.json").read_bytes())
        items = web.accounts()
        items["douyin"].update(actual="示例昵称", name="示例创作者A", status="登录有效", checked=1798300000)
        items["xhs"].update(actual="示例小红书号", name="示例小红书号", status="登录有效", checked=1798300000)
        web.save_accounts(items)
        web.sessions.clear()
        self.mock_net = {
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
        p_net = patch.object(web, "detect_network", side_effect=lambda force=False: dict(self.mock_net))
        p_net.start()
        self.addCleanup(p_net.stop)
        self.server = web.server("127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

        self.cfg_dir = self.root / "client_cfg"
        self.key_file = self.cfg_dir / "web.key"
        cnpub_cli.write_key_secure(self.key_file, self.server.token)
        host, port = self.server.server_address
        self.url = f"http://{host}:{port}"

        # Inject broken SOCKS5/HTTP proxies to prove cnpub completely bypasses proxy env vars
        env_patch = patch.dict(
            os.environ,
            {
                "ALL_PROXY": "socks5://127.0.0.1:1",
                "all_proxy": "socks5://127.0.0.1:1",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "CNPUB_URL": self.url,
                "CNPUB_KEY_FILE": str(self.key_file),
                "CNPUB_CONFIG_DIR": str(self.cfg_dir),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.video = self.root / "sample.mp4"
        self.video.write_bytes(b"0000ftypisom" + b"abcd" * 20)
        self.cover = self.root / "cover.jpg"
        self.cover.write_bytes(bytes.fromhex("ffd8ff") + b"jpegdata")

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cnpub_cli.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, out.getvalue(), err.getvalue()

    def test_config_show_never_leaks_key(self):
        rc, out, err = self.run_cli(["config", "show"])
        self.assertEqual(rc, 0, err)
        self.assertNotIn(self.server.token, out)
        self.assertNotIn(self.server.token, err)
        self.assertIn("0o600", out)

    def test_doctor_and_accounts(self):
        rc, out, err = self.run_cli(["doctor", "--json"])
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertTrue(doc["ok"])
        self.assertTrue(doc["local"]["proxy_bypassed"])
        self.assertEqual(doc["network"]["effective_ip"], "203.0.113.10")
        self.assertEqual(doc["network"]["proxy_mode"], "直连隔离")

        rc, out, err = self.run_cli(["doctor"])
        self.assertEqual(rc, 0, err)
        self.assertIn("203.0.113.10", out)
        self.assertIn("中国 上海 电信", out)
        self.assertIn("直连隔离", out)

        rc, out, err = self.run_cli(["accounts", "list"])
        self.assertEqual(rc, 0, err)
        self.assertIn("示例昵称", out)
        self.assertNotIn("与实名不一致", out)

        rc, out, err = self.run_cli(["accounts", "add", "--platform", "xhs", "--name", "测试新号", "--json"])
        self.assertEqual(rc, 0, err)
        new_id = json.loads(out)["account"]
        rc, out, err = self.run_cli(["accounts", "rm", new_id, "--json"])
        self.assertEqual(rc, 0, err)

    def test_validate_and_dry_run_leave_zero_side_effects(self):
        rc, out, err = self.run_cli(
            [
                "validate",
                "--account",
                "xhs",
                "--video",
                str(self.video),
                "--cover",
                str(self.cover),
                "--title",
                "本地校验测试",
                "--body",
                "正文",
                "--tags",
                "好物,日常",
                "--at",
                "2099-05-01 20:00",
                "--json",
            ]
        )
        self.assertEqual(rc, 0, err)
        val = json.loads(out)
        self.assertTrue(val["ok"])
        uploads = self.root / "uploads"
        self.assertFalse(uploads.exists() and list(uploads.iterdir()))

        exported = self.root / "exported_payload.json"
        rc, out, err = self.run_cli(
            [
                "publish",
                "--account",
                "xhs",
                "--account",
                "douyin",
                "--video",
                str(self.video),
                "--title",
                "双号演练",
                "--at",
                "2099-05-01 20:00",
                "--dry-run",
                "--export-payload",
                str(exported),
                "--json",
            ]
        )
        self.assertEqual(rc, 0, err)
        dr = json.loads(out)
        self.assertTrue(dr["dry_run"])
        self.assertEqual(len(dr["would_enqueue"]), 2)
        self.assertTrue(exported.is_file())
        self.assertFalse(uploads.exists() and list(uploads.iterdir()))

        # Confirm zero jobs in DB
        rc, out, _ = self.run_cli(["records", "list", "--json"])
        self.assertEqual(json.loads(out)["total"], 0)

    def test_upload_publish_drafts_records_screenshot_and_stats(self):
        # Upload
        rc, out, err = self.run_cli(["upload", str(self.video), str(self.cover), "--json"])
        self.assertEqual(rc, 0, err)
        files = json.loads(out)["files"]
        self.assertEqual(len(files), 2)

        # Save draft
        rc, out, err = self.run_cli(
            [
                "drafts",
                "save",
                "--account",
                "xhs",
                "--video",
                files[0]["file"],
                "--cover",
                files[1]["file"],
                "--title",
                "草稿测试",
                "--at",
                "2099-06-01 18:00",
                "--json",
            ]
        )
        self.assertEqual(rc, 0, err)
        did = json.loads(out)["id"]

        rc, out, err = self.run_cli(["drafts", "list", "--json"])
        self.assertEqual(len(json.loads(out)["drafts"]), 1)
        rc, out, err = self.run_cli(["drafts", "show", str(did), "--json"])
        self.assertEqual(json.loads(out)["id"], did)

        # Publish draft (real)
        rc, out, err = self.run_cli(["drafts", "publish", str(did), "--json"])
        self.assertEqual(rc, 0, err)
        jid = json.loads(out)["ids"][0]

        # Records show / clone / cancel
        rc, out, err = self.run_cli(["records", "show", str(jid), "--json"])
        self.assertEqual(rc, 0, err)
        self.assertIn("等待定时", json.loads(out)["display_status"])

        clone_path = self.root / "cloned.json"
        rc, out, err = self.run_cli(["records", "clone", str(jid), "--out", str(clone_path), "--json"])
        self.assertEqual(rc, 0, err)
        self.assertTrue(clone_path.is_file())

        rc, out, err = self.run_cli(["records", "cancel", str(jid), "--json"])
        self.assertEqual(rc, 0, err)

        # Simulate failure with debug screenshot, pull screenshot via CLI, then retry
        dbg = self.root / "debug"
        dbg.mkdir(parents=True, exist_ok=True)
        (dbg / f"job_{jid}_555.png").write_bytes(b"\x89PNG\r\n\x1a\nfakeimg")
        with closing(sqlite3.connect(self.root / "jobs.db", isolation_level=None)) as db:
            db.execute("UPDATE jobs SET status='failed', detail=? WHERE id=?", (f"超时（现场截图：job_{jid}_555.png）", jid))

        shot_out = self.root / "pulled.png"
        rc, out, err = self.run_cli(["records", "screenshot", str(jid), "--out", str(shot_out), "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(shot_out.read_bytes(), b"\x89PNG\r\n\x1a\nfakeimg")

        rc, out, err = self.run_cli(["records", "retry", str(jid), "--json"])
        self.assertEqual(rc, 0, err)

        # Stats
        rc, out, err = self.run_cli(["stats", "--days", "30", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["range"], "30")


if __name__ == "__main__":
    unittest.main()
