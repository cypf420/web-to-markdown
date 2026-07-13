from __future__ import annotations

import contextlib
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import scrape_to_markdown as scraper


PNG = b"\x89PNG\r\n\x1a\nshared-image"


class FixtureHandler(BaseHTTPRequestHandler):
    page_version = 1

    def log_message(self, *_args):
        pass

    def send_bytes(self, payload: bytes, content_type: str, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/robots.txt":
            return self.send_bytes(b"User-agent: *\nDisallow: /blocked\n", "text/plain")
        if self.path == "/image.png":
            return self.send_bytes(PNG, "image/png")
        if self.path == "/large":
            return self.send_bytes(b"x" * 4096, "text/html")
        if self.path == "/blocked":
            return self.send_bytes(b"blocked", "text/plain")
        if self.path == "/next":
            html = '<html lang="zh-CN"><title>第二页</title><main><h1>第二页</h1><p>递归抓取成功。</p></main></html>'
            return self.send_bytes(html.encode(), "text/html; charset=utf-8")
        body = f"正文版本 {self.page_version}"
        html = f'''<!doctype html><html lang="zh-CN"><head>
        <title>抓取测试</title><link rel="canonical" href="/canonical">
        <meta name="author" content="测试作者">
        <meta property="article:published_time" content="2026-07-13">
        </head><body><main><h1>正文标题</h1><p>{body}</p>
        <img src="/image.png"><img srcset="/small.png 1x, /image.png 2x">
        <div style="background-image:url('/image.png')"></div><a href="/next">下一页</a>
        </main></body></html>'''
        return self.send_bytes(html.encode(), "text/html; charset=utf-8")


class ScraperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        with contextlib.suppress(Exception):
            cls.server.server_close()

    def args(self, *extra: str):
        args = scraper.build_parser().parse_args(list(extra))
        scraper.validate_args(args)
        return args

    def test_private_network_is_blocked_by_default(self):
        with self.assertRaises(ValueError):
            scraper.validate_url(self.base, False, set())

    def test_response_size_limit_is_enforced(self):
        with TemporaryDirectory() as tmp:
            args = self.args(self.base + "/large", "--output-dir", tmp, "--render", "http", "--allow-private-network", "--max-html-mb", "0.001")
            result = scraper.run(args)[0]
            self.assertEqual(result["status"], "failed")
            self.assertIn("size limit", result["error"])

    def test_optional_high_quality_extractor_branch(self):
        class FakeTrafilatura:
            @staticmethod
            def extract(*_args, **_kwargs):
                return "<article><h1>高级正文</h1><p>" + ("正文内容" * 40) + "</p></article>"

        previous = scraper.trafilatura
        scraper.trafilatura = FakeTrafilatura()
        try:
            title, html, extractor = scraper.extract_html(
                "https://example.com/article",
                "<html><title>高级提取测试</title><body><main><p>原始正文</p></main></body></html>",
            )
        finally:
            scraper.trafilatura = previous
        self.assertEqual(title, "高级提取测试")
        self.assertEqual(extractor, "trafilatura")
        self.assertIn("高级正文", html)

    def test_single_page_metadata_images_and_deduplication(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "note.md"
            args = self.args(self.base + "/", "-o", str(target), "--render", "http", "--allow-private-network")
            results = scraper.run(args)
            self.assertEqual(results[0]["status"], "created")
            text = target.read_text(encoding="utf-8")
            self.assertIn('author: "测试作者"', text)
            self.assertIn('published_at: "2026-07-13"', text)
            self.assertIn('canonical_url: "' + self.base + '/canonical"', text)
            self.assertRegex(text, r"content_hash: \"sha256:[0-9a-f]{64}\"")
            assets = list((Path(tmp) / "assets" / "抓取测试").glob("image-*.*"))
            self.assertEqual(len(assets), 1)
            self.assertGreaterEqual(results[0]["images"]["reused"], 1)

    def test_robots_policy_blocks_disallowed_page(self):
        with TemporaryDirectory() as tmp:
            args = self.args(self.base + "/blocked", "--output-dir", tmp, "--render", "http", "--allow-private-network")
            results = scraper.run(args)
            self.assertEqual(results[0]["status"], "failed")
            self.assertIn("robots.txt", results[0]["error"])

    def test_same_host_crawl_and_manifest(self):
        with TemporaryDirectory() as tmp:
            args = self.args(self.base + "/", "--crawl", "--max-depth", "1", "--max-pages", "5", "--delay", "0", "--output-dir", tmp, "--render", "http", "--no-images", "--allow-private-network")
            results = scraper.run(args)
            self.assertEqual(len(results), 2)
            self.assertTrue(all(item["status"] == "created" for item in results))
            manifest = json.loads((Path(tmp) / ".scrape-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["results"]), 2)

    def test_unchanged_and_diff_update(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "note.md"
            base_args = [self.base + "/", "-o", str(target), "--render", "http", "--no-images", "--allow-private-network"]
            self.assertEqual(scraper.run(self.args(*base_args))[0]["status"], "created")
            self.assertEqual(scraper.run(self.args(*base_args))[0]["status"], "unchanged")
            self.assertEqual(scraper.run(self.args(*base_args, "--dry-run"))[0]["status"], "unchanged")
            FixtureHandler.page_version = 2
            try:
                updated = scraper.run(self.args(*base_args, "--diff", "--update", "backup"))[0]
                self.assertEqual(updated["status"], "updated")
                self.assertTrue(Path(updated["diff"]).exists())
                self.assertTrue(list(Path(tmp).glob("note.md.*.bak")))
            finally:
                FixtureHandler.page_version = 1

    def test_dry_run_does_not_write(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "dry.md"
            args = self.args(self.base + "/", "-o", str(target), "--render", "http", "--allow-private-network", "--dry-run")
            result = scraper.run(args)[0]
            self.assertEqual(result["status"], "would-create")
            self.assertFalse(target.exists())

    def test_same_title_uses_distinct_paths(self):
        with TemporaryDirectory() as tmp:
            first = self.args(self.base + "/?a=1", "--output-dir", tmp, "--render", "http", "--no-images", "--allow-private-network")
            second = self.args(self.base + "/?a=2", "--output-dir", tmp, "--render", "http", "--no-images", "--allow-private-network")
            first_path = Path(scraper.run(first)[0]["path"])
            second_path = Path(scraper.run(second)[0]["path"])
            self.assertNotEqual(first_path, second_path)
            self.assertTrue(first_path.exists() and second_path.exists())


if __name__ == "__main__":
    unittest.main()
