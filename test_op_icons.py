"""Run with: python3 -m unittest -v   (uses a local test server, no internet)"""
import http.server
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path

from PIL import Image

import op_icons as o


def png(size, colour="red"):
    im = Image.new("RGBA", (size, size), colour)
    im.paste((255, 255, 255, 255), (size // 4, size // 4, size // 2, size // 2))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def serve(routes, fallback=(404, b"")):
    """routes: path -> body or (status, body). Returns the server's address."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            r = routes.get(self.path, fallback)
            status, body = r if isinstance(r, tuple) else (200, r)
            self.send_response(status)
            if status in (301, 302):
                self.send_header("Location", body.decode())
                body = b""
            self.send_header("Content-Type", "text/html" if b"<html" in body else "application/octet-stream")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


class Finding(unittest.TestCase):
    def find(self, routes, path="", **kw):
        server, base = serve(routes, **kw)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        icons, note = o.find_site(base + path)
        return [(i["source"].replace(base, ""), i["size"]) for i in icons], note

    def test_link_in_page(self):
        icons, _ = self.find({"/": b'<html><link rel="apple-touch-icon" href="/a.png">', "/a.png": png(180)})
        self.assertEqual(icons[0], ("/a.png", 180))

    def test_manifest(self):
        m = json.dumps({"icons": [{"src": "big.png", "sizes": "512x512"}]}).encode()
        icons, _ = self.find({"/": b'<html><link rel=manifest href="/x/m.json">', "/x/m.json": m,
                              "/x/big.png": png(512)})
        self.assertEqual(icons[0], ("/x/big.png", 512))

    def test_web_root_without_links(self):
        icons, _ = self.find({"/": b"<html>login", "/logo192.png": png(192)})
        self.assertEqual(icons, [("/logo192.png", 192)])

    def test_unlinked_manifest_in_web_root(self):
        m = json.dumps({"icons": [{"src": "/i/app.png", "sizes": "256x256"}]}).encode()
        icons, _ = self.find({"/": b"<html>", "/manifest.json": m, "/i/app.png": png(256)})
        self.assertEqual(icons, [("/i/app.png", 256)])

    def test_every_path_returns_the_web_page(self):
        icons, note = self.find({}, fallback=(200, b"<html>app"))
        self.assertEqual((icons, note), ([], "no usable icon found"))

    def test_login_page_with_401(self):
        icons, _ = self.find({"/": (401, b'<html><link rel=icon href="/k.png" sizes=128x128>'), "/k.png": png(128)})
        self.assertEqual(icons, [("/k.png", 128)])

    def test_401_without_icon_is_explained(self):
        self.assertEqual(self.find({"/": (401, b"<html>")}), ([], "site answered HTTP 401"))

    def test_app_in_folder(self):
        routes = {"/": (403, b""), "/admin": (302, b"/admin/login"), "/admin/login": b"<html>",
                  "/admin/favicon.png": png(150)}
        icons, _ = self.find(routes, "/admin")
        self.assertEqual(icons, [("/admin/favicon.png", 150)])

    def test_unusable_images_are_skipped(self):
        flat = io.BytesIO()
        Image.new("RGBA", (300, 300), "white").save(flat, "PNG")
        icons, _ = self.find({"/": b'<html><link rel=icon href="/w.png" sizes=300x300>', "/w.png": flat.getvalue(),
                              "/favicon.ico": png(32)})
        self.assertEqual(icons, [("/favicon.ico", 32)])

    def test_offline(self):
        server, base = serve({})
        server.shutdown()
        server.server_close()
        self.assertIn("refused", o.find_site(base)[1])


class AppLogos(unittest.TestCase):
    NAMES = {"restic", "brother", "home-assistant", "home", "printer", "hp", "3cx"}

    def test_match(self):
        def match(*texts):
            return o.match_app([(str(i), t) for i, t in enumerate(texts)], self.NAMES)
        self.assertEqual(match("rest-server", "Restic backup"), ("restic", "1"))
        self.assertEqual(match("Brother DCP-L3560CDW series"), ("brother", "0"))
        self.assertEqual(match("My Home Assistant"), ("home-assistant", "0"))
        self.assertIsNone(match("Home printer", "Brotherhood", ""))

    def logos(self, site, icons, clues=()):
        asked, results = [], {site: (icons, "")}

        def fetch(path):
            asked.append(path)
            return json.dumps(dict.fromkeys(self.NAMES)).encode() if path == "metadata.json" else png(400)
        o.add_logos(results, {site: list(clues)}, {site: ["Backup"]}, fetch)
        return asked, results[site]

    def test_local_site_gets_logo(self):
        asked, (icons, note) = self.logos("http://192.168.1.2", [], [("page title", "Restic")])
        self.assertEqual(asked, ["metadata.json", "png/restic.png"])
        self.assertEqual((icons[0]["kind"], note), ("app logo", "looks like restic, going by the page title"))
        self.assertEqual(o.quality(icons, note), "check")

    def test_usable_own_icon_stays_first(self):
        _, (icons, _) = self.logos("http://192.168.1.2", [{"size": 96, "kind": "own"}], [("page title", "Restic")])
        self.assertEqual([i["kind"] for i in icons], ["own", "app logo"])

    def test_nothing_is_fetched_without_need(self):
        self.assertEqual(self.logos("http://192.168.1.2", [{"size": 128}])[0], [])      # good icon
        self.assertEqual(self.logos("https://1.1.1.1", [])[0], [])                      # public site
        self.assertEqual(self.logos("http://192.168.1.2", [])[0], ["metadata.json"])    # not recognised

    def test_clues_are_read(self):
        server, base = serve({"/": b"<html><title>Brother X1</title><svg><title>no</title></svg>"})
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        clues = []
        o.find_site(base, clues)
        self.assertEqual(clues, [("page title", "Brother X1")])


class Downloaded(unittest.TestCase):
    def test_saved_icons_mark_logins(self):
        sites = {"plain": "https://a.com", "second": "https://b.com", "copy": "https://c.com",
                 "http": "http://192.168.1.2:81/admin", "twin1": "https://d.com", "twin2": "https://d.com",
                 "not saved": "https://sub.a.com", "no site": None}
        rows = [{"id": k, "site": v} for k, v in sites.items()]
        with tempfile.TemporaryDirectory() as d:
            for name in ("a.com.png", "b.com_2.png", "c.com (1).png", "192.168.1.2_81_admin_http.png", "d.com.png",
                         "sub.a.com.txt"):
                (Path(d) / name).touch()
            o.mark_downloaded(rows, Path(d))
        self.assertEqual([r["id"] for r in rows if r["done"]], ["plain", "second", "copy", "http"])
        self.assertEqual([r["id"] for r in rows if r["downloaded"] and not r["done"]], ["twin1", "twin2"])

    def test_missing_folder(self):
        rows = [{"id": "1", "site": "https://a.com"}]
        o.mark_downloaded(rows, Path("/does/not/exist"))
        self.assertFalse(rows[0]["done"])


class Privacy(unittest.TestCase):
    def test_export_keeps_only_what_is_needed(self):
        item = {"id": "1", "title": "T", "vault": {"id": "v", "name": "V"}, "additional_information": "SECRET",
                "urls": [{"href": "https://SECRET:SECRET@example.com/reset/SECRET?t=SECRET", "primary": True}]}
        self.assertEqual(o.reduce_items([item]),
                         [{"id": "1", "title": "T", "vault": "V", "site": "https://example.com"}])

    def test_local_app_folder_is_kept_but_not_ids(self):
        def site(url):
            return o.reduce_items([{"id": "1", "urls": [{"href": url}]}])[0]["site"]
        self.assertEqual(site("http://192.168.1.2:81/admin/login?next=x"), "http://192.168.1.2:81/admin/login")
        self.assertEqual(site("192.168.1.2/admin"), "https://192.168.1.2/admin")
        self.assertEqual(site("http://192.168.1.2/reset/a8f3c1d9e0b7"), "http://192.168.1.2")

    def test_public_site_cannot_reach_private_address(self):
        for url in ("http://127.0.0.1/", "http://192.168.1.1/a.png", "http://[::1]/", "file:///etc/passwd"):
            with self.assertRaises(o.Blocked):
                o.guard(url, False)


if __name__ == "__main__":
    unittest.main()
