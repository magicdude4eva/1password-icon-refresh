"""Run with: python3 -m unittest -v   (uses a local test server, no internet)"""
import argparse
import contextlib
import http.server
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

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


class NameLookups(unittest.TestCase):
    def test_each_name_once_and_paced(self):
        asked = []

        def lookup(host, *a):
            asked.append(host)
            if host == "missing":
                raise socket.gaierror(-2, "unknown")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))]
        names = o.Names(lookup, per_second=20)
        start = time.monotonic()
        with ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(lambda i: names(f"h{i % 4}", 443), range(40)))
        self.assertEqual(sorted(asked), ["h0", "h1", "h2", "h3"])
        self.assertGreaterEqual(time.monotonic() - start, 0.14)
        self.assertEqual(answers[0][0][4], ("192.0.2.1", 443))
        for _ in range(2):
            with self.assertRaises(socket.gaierror):
                names("missing", 80)
        self.assertEqual(asked.count("missing"), 1)

    def test_dns_outage_keeps_previous_results(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "logins.json").write_text(json.dumps(
                [{"id": str(i), "title": "", "vault": "", "site": f"https://s{i}.invalid"} for i in range(20)]))
            args = argparse.Namespace(logins=d / "logins.json", out=d / "out", workers=4, no_app_logos=True, missing=False,
                                      selected=None)
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit), \
                    mock.patch.object(o, "find_site", return_value=([], "address could not be looked up (DNS)")):
                o.cmd_find(args)
            self.assertFalse((d / "out").exists())


class Busy(unittest.TestCase):
    def test_stops_asking_and_tries_again_later(self):
        routes = {"/": (429, b"<html>")}
        server, base = serve(routes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(o.find_site(base), ([], o.BUSY))

        def calm_down(_):
            routes.update({"/": b"<html>", "/logo192.png": png(192)})
        with mock.patch.object(o.time, "sleep", calm_down), contextlib.redirect_stdout(io.StringIO()):
            icons, note = o.search_all([base], {}, 1)[base]
        self.assertEqual((icons[0]["size"], note), (192, ""))

    def test_missing_keeps_good_icons(self):
        def row(site, size, **more):
            return {"site": site, "note": "", **more,
                    "icons": [{"file": "a.png", "size": size, "found_as": "x", "source": "y"}]}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.png").write_bytes(png(8))
            (Path(d) / "icons.json").write_text(json.dumps(
                [row("big", 128), row("svg", "vector"), row("small", 64), row("main", 512, icon_site="other")]))
            self.assertEqual(sorted(o.keep_found(Path(d))), ["big", "svg"])
            self.assertEqual(o.keep_found(Path(d) / "none"), {})


class OtherAddresses(unittest.TestCase):
    def test_export_puts_main_site_first(self):
        urls = [{"href": "https://b.com/x"}, {"href": "https://a.com", "primary": True}, {"href": "https://b.com/y"}]
        row = o.reduce_items([{"id": "1", "urls": urls}])[0]
        self.assertEqual((row["site"], row["other_sites"]), ("https://a.com", ["https://b.com"]))

    def test_best_site(self):
        results = {s: ([{"size": n}] if n else [], "") for s, n in
                   {"good": 128, "small": 32, "small2": 32, "big": 512, "none": 0}.items()}

        def best(site, *others):
            return o.best_site(results, {"site": site, "other_sites": others})
        self.assertEqual(best("good", "big"), "good")
        self.assertEqual(best("small", "none", "big"), "big")
        self.assertEqual(best("small", "small2"), "small")
        self.assertEqual(best("none", "none"), "none")
        self.assertIsNone(best(None))

    def test_sign_in_services_are_ignored(self):
        login = {"other_sites": ["https://acme.b2clogin.com", "https://auth0.com", "https://notokta.com"]}
        self.assertEqual(o.alternatives(login), ["https://notokta.com"])

    def test_whole_run(self):
        main, main_url = serve({"/": b"<html>", "/favicon.ico": png(16)})
        other, other_url = serve({"/": b"<html>", "/logo192.png": png(192)})
        for server in (main, other):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "logins.json").write_text(json.dumps([
                {"id": "1", "title": "Two", "vault": "V", "site": main_url, "other_sites": [other_url]},
                {"id": "2", "title": "One", "vault": "V", "site": main_url}]))
            args = argparse.Namespace(logins=d / "logins.json", out=d / "out", workers=2, no_app_logos=True, missing=False,
                                      selected=None)
            with contextlib.redirect_stdout(io.StringIO()):
                o.cmd_find(args)
            two, one = json.loads((d / "out/icons.json").read_text())
            self.assertEqual((two["icon_site"], two["quality"], two["icons"][0]["size"]), (other_url, "check", 192))
            self.assertIn("another saved address", two["note"])
            self.assertEqual((one["icon_site"], one["quality"]), (main_url, "poor"))
            self.assertIn(two["icons"][0]["file"].split("/")[1], (d / "out/review.html").read_text())


class Downloaded(unittest.TestCase):
    def test_saved_icon_counts_for_main_and_other_site(self):
        rows = [{"id": "1", "site": "https://a.com", "icon_site": "https://b.com"}]
        for name in ("a.com.png", "b.com.png"):
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / name).touch()
                o.mark_downloaded(rows, Path(d))
            self.assertTrue(rows[0]["done"])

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
                         [{"id": "1", "title": "T", "vault": "V", "site": "https://example.com", "other_sites": []}])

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
