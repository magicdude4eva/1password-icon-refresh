#!/usr/bin/env python3
"""Find good icons for 1Password logins, locally.

  op_icons.py export            1Password CLI -> logins.json (id, title, vault, site only)
  op_icons.py find              logins.json   -> output/icons.json, output/icons/, output/review.html
  op_icons.py page              rebuild review.html, marking logins whose icon you saved in
                                output/icons_selected/ as done (contacts no site)

Each site is contacted directly. Only local logins without a good icon use an outside source:
the logo of the recognised app, from the Dashboard Icons collection on GitHub.
"""
import argparse, base64, collections, concurrent.futures as cf, hashlib, io, ipaddress, json, os
import re, socket, ssl, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
import warnings, zlib
from html.parser import HTMLParser
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
UA = "Mozilla/5.0"
TIMEOUT, SITE_BUDGET = 8, 30          # seconds per request / per site
MAX_HTML, MAX_ICON = 1_500_000, 4_000_000
MAX_CANDIDATES, KEEP, SIZE = 12, 3, 256
Image.MAX_IMAGE_PIXELS = 20_000_000
WEB_ROOT = ("favicon.svg", "icon.svg", "logo.svg", "android-chrome-512x512.png", "icon-512x512.png",
            "icons/icon-512x512.png", "logo512.png", "android-chrome-192x192.png", "icons/icon-192x192.png",
            "logo192.png", "mstile-150x150.png", "apple-touch-icon.png", "apple-touch-icon-precomposed.png",
            "icon.png", "logo.png", "favicon.png", "favicon-32x32.png", "favicon.ico")
WEB_ROOT_PUBLIC = ("android-chrome-512x512.png", "android-chrome-192x192.png", "logo192.png",
                   "apple-touch-icon-precomposed.png")
REQUEST_GAP = 1                        # seconds between requests to a public site
warnings.simplefilter("error", Image.DecompressionBombWarning)
FORMATS = ("PNG", "ICO", "JPEG", "WEBP", "GIF", "BMP")
LOGOS = "https://raw.githubusercontent.com/homarr-labs/dashboard-icons/main/"
# Sign-in services used by many companies: they show their own logo, not the company's.
SIGN_IN = ("ciamlogin.com", "b2clogin.com", "microsoftonline.com", "auth0.com", "okta.com", "onelogin.com",
           "amazoncognito.com")
# Login pages, not folders of an app.
PAGES = {"login", "signin", "sign-in", "register", "signup", "sign-up", "auth", "account", "accounts", "user",
         "users", "en", "de"}
# Names in that collection that are also everyday words, so a match would mean nothing.
GENERIC = {"git", "router", "printer", "dashboard", "box", "music", "video", "files", "settings", "nginx",
           "apache", "server", "home", "web", "login", "admin", "status", "cloud", "local"}
# Suffixes under which each name belongs to somebody else: never use the parent's icon.
SHARED = {"github.io", "gitlab.io", "pages.dev", "workers.dev", "herokuapp.com", "netlify.app",
          "vercel.app", "blogspot.com", "wordpress.com", "web.app", "firebaseapp.com", "myshopify.com",
          "azurewebsites.net", "cloudfront.net", "amazonaws.com", "duckdns.org", "synology.me"}
SECOND = {"co", "com", "org", "net", "gov", "ac", "edu", "or", "ne", "go", "gv", "gob", "web", "nom"}


def private_write(path, data):
    """Write atomically, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)     # mkstemp creates the file as 0600
    with os.fdopen(fd, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())
    os.replace(tmp, path)


# ---------- name lookups ----------
class Names:
    """Look up each host name once per run, and not too fast.

    Pi-hole blocks a computer that sends more than 1000 queries a minute, and one lookup is at least two (IPv4
    and IPv6). Using one answer throughout also means a site cannot pass the private address check with one
    address and then be contacted at another.
    """
    def __init__(self, lookup=socket.getaddrinfo, per_second=5):
        self.lookup, self.gap = lookup, 1 / per_second
        self.lock, self.answers, self.next = threading.Lock(), {}, 0.0

    def __call__(self, host, port, family=0, type=0, proto=0, flags=0):
        with self.lock:
            answer = self.answers.get(host)
            if mine := answer is None:
                answer = self.answers[host] = cf.Future()
                wait = 0.0
                if not re.fullmatch(r"[\d.]+|.*:.*", str(host)):         # addresses need no query
                    now = time.monotonic()
                    self.next = max(self.next, now) + self.gap
                    wait = self.next - self.gap - now
        if mine:
            time.sleep(wait)
            try:
                answer.set_result(self.lookup(host, None, 0, socket.SOCK_STREAM))
            except Exception as e:
                answer.set_exception(e)
        return [(f, t, p, name, (addr[0], port or 0, *addr[2:])) for f, t, p, name, addr in answer.result()
                if family in (0, f)]


socket.getaddrinfo = Names()


# ---------- export ----------
def origin(url):
    """Keep scheme, host and port. Paths and queries can hold tokens or user names."""
    url = (url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        u = urllib.parse.urlsplit(url)
        host, port = u.hostname, u.port
        if u.scheme not in ("http", "https") or not host:
            return None
        host = host.rstrip(".")
        if ":" in host:
            host = f"[{ipaddress.ip_address(host)}]"
        else:
            host = host.encode("idna").decode()
            if not re.fullmatch(r"[A-Za-z0-9._-]+", host):
                return None
    except (ValueError, UnicodeError):
        return None
    return f"{u.scheme}://{host.lower()}" + (f":{port}" if port else "")


def app_path(url):
    """Folder of a local app, such as /admin. Dropped if any part could be an ID or token."""
    path = urllib.parse.urlsplit(url if "://" in url else "https://" + url).path
    parts = [p for p in path.split("/") if p]
    if len(parts) == 1 and parts[0].lower() in PAGES:
        return ""
    ok = len(parts) <= 3 and all(re.fullmatch(r"[A-Za-z][A-Za-z_.-]{0,19}", p) for p in parts)
    return "/" + "/".join(parts) if parts and ok else ""


def reduce_items(items):
    """Keep ID, title, vault and sites only. The main site comes first, the rest go to other_sites."""
    urls = {it["id"]: [(u["href"], o) for u in sorted(it.get("urls") or [], key=lambda u: not u.get("primary"))
                       if (o := origin(u.get("href")))] for it in items}
    # Only addresses with a usable folder need a DNS lookup, to see whether they are local.
    hosts = {urllib.parse.urlsplit(o).hostname for us in urls.values() for href, o in us if app_path(href.strip())}
    with cf.ThreadPoolExecutor(16) as pool:
        private = dict(zip(hosts, pool.map(is_private, hosts)))
    out = []
    for it in items:
        # several local apps often share one host, so their folder is kept
        sites = [o + (app_path(href.strip()) if private.get(urllib.parse.urlsplit(o).hostname) else "")
                 for href, o in urls[it["id"]]]
        sites = list(dict.fromkeys(sites)) or [None]
        out.append({"id": it["id"], "title": it.get("title", ""),
                    "vault": (it.get("vault") or {}).get("name", ""), "site": sites[0], "other_sites": sites[1:]})
    return out


def cmd_export(a):
    cmd = ["op", "item", "list", "--categories", "Login", "--format", "json"]
    if a.vault:
        cmd += ["--vault", a.vault]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE)      # prompts and errors stay visible
    except FileNotFoundError:
        sys.exit("The 1Password CLI ('op') is not installed. See README.md.")
    if r.returncode:
        sys.exit("'op item list' failed; see its message above.")
    logins = reduce_items(json.loads(r.stdout))
    private_write(a.logins, json.dumps(logins, indent=1, ensure_ascii=False))
    print(f"{len(logins)} logins written to {a.logins} "
          f"({sum(not l['site'] for l in logins)} without a usable website)")


# ---------- fetching ----------
def is_private(host):
    """True/False, or None if the name does not resolve."""
    try:
        infos = socket.getaddrinfo(host.strip("[]"), None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None
    return any(not ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


class Blocked(Exception):
    pass


BUSY = "site answered HTTP 429, too many requests"


class Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 6

    def __init__(self, allow_private):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        guard(newurl, self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def guard(url, allow_private):
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise Blocked("unsupported address")
    # A public website must not be able to point this tool at the home network.
    if not allow_private and is_private(u.hostname):
        raise Blocked("public site points to a private address")


class Site:
    def __init__(self, base):
        self.base, self.refused = base, None
        self.next = 0.0                        # earliest time for the next request
        self.named = False                     # the page named at least one icon
        self.busy = False                      # the site asked for fewer requests (HTTP 429)
        self.clues = []                        # (where, text) that may name the app
        self.private = is_private(urllib.parse.urlsplit(base).hostname)    # may wait its turn
        self.deadline = time.monotonic() + SITE_BUDGET
        handlers = [urllib.request.ProxyHandler({}), Redirects(bool(self.private))]
        if self.private:                       # self-signed certificates are normal at home
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        self.opener = urllib.request.build_opener(*handlers)

    def get(self, url, limit, accept, errors_too=False):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("site took too long")
        guard(url, bool(self.private))
        if not self.private:
            time.sleep(max(0, self.next - time.monotonic()))
            self.next = time.monotonic() + REQUEST_GAP
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept,
                                                   "Accept-Encoding": "gzip"})
        try:
            r = self.opener.open(req, timeout=min(TIMEOUT, left))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                self.busy = True
                raise
            for realm in re.findall(r'realm="([^"]{1,80})"', e.headers.get("WWW-Authenticate", "")):
                self.clues.append(("login prompt", realm))
            # Routers and printers often send their login page with a 401 or 403.
            if not errors_too or "html" not in e.headers.get("Content-Type", ""):
                raise
            self.refused, r = e.code, e
        with r:
            chunks, size = [], 0
            while size <= limit:
                if time.monotonic() > self.deadline:
                    raise TimeoutError("site took too long")
                c = r.read1(65536)
                if not c:
                    break
                chunks.append(c)
                size += len(c)
            data = b"".join(chunks)[:limit]
            if r.headers.get("Content-Encoding", "").lower() == "gzip":
                data = zlib.decompressobj(47).decompress(data, limit)
            return data, r.geturl(), r.headers


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.icons, self.manifest, self.base = [], None, None
        self.title, self.in_title, self.names = "", False, []

    def handle_starttag(self, tag, attrs):
        d = {k: v or "" for k, v in attrs}
        self.in_title = tag == "title" and not self.title
        if tag == "meta" and d.get("name", "").lower() in ("application-name", "apple-mobile-web-app-title"):
            self.names.append(d.get("content", "")[:80])
        if tag == "base" and d.get("href") and not self.base:
            self.base = d["href"]
        if tag != "link" or not d.get("href"):
            return
        rel = d.get("rel", "").lower().split()
        if "manifest" in rel:
            self.manifest = self.manifest or d["href"]
        elif any(r.startswith("apple-touch-icon") for r in rel):
            self.icons.append((d["href"], declared(d.get("sizes")) or 180, "touch icon"))
        elif "icon" in rel:
            svg = "svg" in d.get("type", "") or d["href"].lower().split("?")[0].endswith(".svg")
            self.icons.append((d["href"], 512 if svg else declared(d.get("sizes")) or 32, "site icon"))

    def handle_endtag(self, tag):
        self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title = (self.title + data)[:200]


def declared(s):
    n = [int(x) for x in re.findall(r"(\d{1,4})[xX]\d", s or "")]
    return max(n, default=512 if (s or "").lower() == "any" else 0)


def decode(data):
    """Return (RGBA image, native size, is_vector) or raise ValueError."""
    head = data[:2000].lstrip().lower()
    if b"<svg" in head or (head.startswith(b"<?xml") and b"<svg" in data[:20000].lower()):
        r = subprocess.run(["rsvg-convert", "-w", str(SIZE), "-h", str(SIZE), "--keep-aspect-ratio"],
                           input=data, capture_output=True, timeout=10)
        if r.returncode:
            raise ValueError("unreadable SVG")
        im = Image.open(io.BytesIO(r.stdout), formats=("PNG",)).convert("RGBA")
        return im, SIZE, True
    im = Image.open(io.BytesIO(data), formats=FORMATS)
    im.load()
    return im.convert("RGBA"), min(im.size), False


def blank(im):
    alpha = im.getchannel("A")
    if alpha.getextrema()[1] < 16:
        return True
    return all(hi - lo < 6 for lo, hi in im.getextrema())       # one flat colour


def faint(im):
    """See-through logo in near-black or near-white: vanishes in dark or light mode."""
    small = im.resize((32, 32))
    solid = [(r * 299 + g * 587 + b * 114) // 1000 for r, g, b, a in
             (small.getpixel((x, y)) for y in range(32) for x in range(32)) if a > 128]
    return bool(solid) and len(solid) < 820 and (max(solid) < 70 or min(solid) > 200)


def candidates(site, url):
    """Icons named by the page and its manifest, plus standard locations."""
    page, final, headers = site.get(url, MAX_HTML, "text/html,*/*;q=0.5", errors_too=True)
    p = Links()
    p.feed(page.decode(headers.get_content_charset() or "utf-8", "replace")
           if known(headers.get_content_charset()) else page.decode("utf-8", "replace"))
    site.clues += [("page name", n) for n in p.names] + [("page title", p.title)]
    base = urllib.parse.urljoin(final, p.base or "")
    found = [(urllib.parse.urljoin(base, h), s, k) for h, s, k in p.icons]
    if p.manifest and not p.manifest.startswith("data:"):
        found += manifest_icons(site, urllib.parse.urljoin(base, p.manifest))
    site.named = bool(found)
    standard = (("/apple-touch-icon.png", 180), ("/favicon.svg", 150), ("/favicon.ico", 16))
    if site.named and not site.private:        # ask public sites only for what may still help
        standard = standard[:1] if max(size for _, size, _ in found) < 128 else ()
    for path, s in standard:
        found.append((urllib.parse.urljoin(final, path), s, "default location"))
    seen, out = set(), []
    for c in sorted(found, key=lambda c: -min(c[1], SIZE)):
        if c[0] not in seen:
            seen.add(c[0])
            out.append(c)
    # Always leave room for the guesses at the end of the list.
    return (out[:MAX_CANDIDATES - 2] + out[-2:] if len(out) > MAX_CANDIDATES else out), final


def manifest_icons(site, url):
    found = []
    try:
        data, final, _ = site.get(url, 300_000, "*/*")
        for i in json.loads(data.decode("utf-8-sig")).get("icons", []):
            if i.get("src") and "monochrome" not in i.get("purpose", ""):
                # maskable icons have wide padding: prefer the others
                rank = declared(i.get("sizes")) or 192
                rank = min(rank, 100) if i.get("purpose") == "maskable" else rank
                found.append((urllib.parse.urljoin(final, i["src"]), rank, "app icon"))
    except Exception:
        pass
    return found


def web_root(site, folders):
    """Second stage: well-known names in the web root (and app folder) that the page did not mention."""
    found = []
    for folder in folders:
        for m in ("manifest.json", "site.webmanifest", "manifest.webmanifest")[:None if site.private else 2]:
            found += manifest_icons(site, folder + m)
        found += [(folder + n, 0, "web root") for n in (WEB_ROOT if site.private else WEB_ROOT_PUBLIC)]
    return found


def known(charset):
    try:
        "".encode(charset or "utf-8")
        return True
    except LookupError:
        return False


def load(site, url):
    if url.startswith("data:"):
        head, _, body = url.partition(",")
        raw = urllib.parse.unquote_to_bytes(body)
        return base64.b64decode(raw) if head.endswith(";base64") else raw
    return site.get(url, MAX_ICON, "image/*,*/*;q=0.5")[0]


def explain(e):
    if isinstance(getattr(e, "reason", e), socket.gaierror):
        return "address could not be looked up (DNS)"
    if isinstance(e, urllib.error.HTTPError):
        return BUSY if e.code == 429 else f"site answered HTTP {e.code}"
    e = getattr(e, "reason", e)
    if isinstance(e, TimeoutError):
        return "site did not answer in time"
    if isinstance(e, ssl.SSLError):
        return "certificate or TLS error"
    return str(e)[:120] or type(e).__name__


def collect(site, cands, icons, seen, tried, load_with=None):
    for url, _, kind in cands:
        enough = not site.private and sum(i["size"] >= 128 and not i["faint"] for i in icons) >= KEEP
        if url in tried or enough or (site.busy and not load_with):
            continue
        tried.add(url)
        try:
            im, native, vector = decode(load_with(url) if load_with else load(site, url))
        except Exception:
            continue
        w, h = im.size
        if blank(im) or max(w, h) > 2 * min(w, h):
            continue
        side = min(SIZE, max(w, h))
        im.thumbnail((side, side), Image.LANCZOS)
        square = Image.new("RGBA", (side, side))
        square.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
        buf = io.BytesIO()
        square.save(buf, "PNG", optimize=True)
        digest = hashlib.sha256(buf.getvalue()).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        icons.append({"png": buf.getvalue(), "size": native, "vector": vector, "kind": kind,
                      "faint": faint(square),
                      "source": url if not url.startswith("data:") else "embedded in page"})


def network(host):
    """State shared by all public sites on the same network, such as the shops of one platform."""
    try:
        address = socket.getaddrinfo(host.strip("[]"), None)[0][4][0]
    except (OSError, UnicodeError):
        address = host
    with NETWORKS_LOCK:
        return NETWORKS.setdefault(address.rsplit(".", 1)[0], {"lock": threading.Lock(), "busy": False})


NETWORKS, NETWORKS_LOCK = {}, threading.Lock()


def search(base, clues=None):
    """One site at a time per public network: platforms limit requests to all their sites together."""
    host = urllib.parse.urlsplit(base).hostname
    if is_private(host) is not False:
        return search_now(base, clues)
    net = network(host)
    with net["lock"]:
        if net["busy"]:                        # asking on would only make the platform refuse longer
            return [], BUSY
        icons, note = search_now(base, clues)
        net["busy"] = note == BUSY
        return icons, note


def search_now(base, clues):
    site = Site(base)
    if clues is not None:
        site.clues = clues
    if site.private is None:
        return [], "address could not be looked up (DNS)"
    tries = [base]
    if base.startswith("http://") and not site.private:
        tries.insert(0, "https" + base[4:])
    err, cands, final, offline = None, None, base, False
    for t in tries:
        try:
            cands, final = candidates(site, t if urllib.parse.urlsplit(t).path else t + "/")
            break
        except Exception as e:
            err = err or explain(e)
            offline = not isinstance(e, urllib.error.HTTPError)
    if cands is None and offline:
        return [], err
    if cands is None:       # front page refused: the default files are often still served
        top = "/".join(tries[0].split("/")[:3])
        cands = [(top + p, s, "default location") for p, s in
                 (("/apple-touch-icon.png", 180), ("/favicon.svg", 150), ("/favicon.ico", 16))]
    icons, seen, tried = [], set(), set()
    collect(site, cands, icons, seen, tried)
    if not site.busy and (site.private or not site.named) and not any(i["size"] >= 128 and not i["faint"] for i in icons):
        here = urllib.parse.urlsplit(final)
        root = f"{here.scheme}://{here.netloc}/"
        folders = [root]
        app = (here.path if here.path.strip("/") else urllib.parse.urlsplit(base).path).strip("/").split("/")[0]
        if app and (here.path.count("/") > 1 or urllib.parse.urlsplit(base).path):
            folders.insert(0, f"{root}{app}/")
        collect(site, web_root(site, dict.fromkeys(folders)), icons, seen, tried)
    icons.sort(key=lambda i: (i["size"] < 64, i["faint"], -min(i["size"], SIZE)))
    asked, got = (urllib.parse.urlsplit(x).hostname for x in (base, final))
    note = f"redirected to {got}" if parent(asked) != parent(got) else ""
    if site.busy and (not icons or icons[0]["size"] < 128):
        return icons[:KEEP], BUSY
    if icons and icons[0]["faint"] and not note:
        note = "may be hard to see in dark or light mode"
    return icons[:KEEP], note if icons else (
        err or (f"site answered HTTP {site.refused}" if site.refused else "no usable icon found"))


def parent(host):
    """Rough registrable domain (example.co.uk, example.com); the host itself if unsure."""
    if not host or re.fullmatch(r"[\d.]+|.*:.*", host):
        return host
    p = host.split(".")
    n = 3 if len(p) > 2 and p[-2] in SECOND and len(p[-1]) == 2 else 2
    top = ".".join(p[-n:])
    return host if ".".join(p[-2:]) in SHARED else top


def find_site(base, clues=None):
    """Return (icons, note). Anything that may name the app is added to the list clues."""
    try:
        icons, note = search(base, clues)
        host = urllib.parse.urlsplit(base).hostname
        top = parent(host)
        if (not icons or icons[0]["size"] < 64) and top != host and not is_private(host):
            more, _ = search("https://" + top)
            if more and (not icons or more[0]["size"] > icons[0]["size"]):
                return (more + icons)[:KEEP], f"icon taken from {top}"
        return icons, note
    except Exception as e:
        return [], explain(e)


def quality(icons, note):
    if not icons:
        return "none"
    s = icons[0]["size"]
    if s < 64:
        return "poor"
    return "good" if s >= 128 and not note else "check"


# ---------- logos for local apps ----------
def is_local(host):
    if host.endswith((".local", ".lan", ".home.arpa", ".internal")):
        return True                            # also when the device is off
    return bool(is_private(host))


def match_app(clues, names):
    """First clue that contains a known app name, longest name first: (app, where) or None."""
    for where, text in clues:
        words = re.findall(r"[a-z0-9]+", text.lower())
        for n in (4, 3, 2, 1):
            for i in range(len(words) - n + 1):
                app = "-".join(words[i:i + n])
                if app in names and app not in GENERIC and (len(app) > 2 or app == "hp") and not app.isdigit():
                    return app, where
    return None


def add_logos(results, clues, titles, fetch=None):
    """Offer the app's logo for local sites without a good icon. Matching happens on this computer."""
    todo = [s for s, (icons, _) in results.items()
            if (not icons or icons[0]["size"] < 128) and is_local(urllib.parse.urlsplit(s).hostname)]
    if not todo:
        return 0
    source = Site(LOGOS)
    fetch = fetch or (lambda path: source.get(LOGOS + path, MAX_ICON, "*/*")[0])
    try:
        names = set(json.loads(fetch("metadata.json")))
    except Exception as e:
        print(f"App logos skipped: {explain(e)}")
        return 0
    added = 0
    for s in todo:
        host = urllib.parse.urlsplit(s).hostname
        name = "" if re.fullmatch(r"[\d.]+|.*:.*", host) else host.split(".")[0]
        hit = match_app(clues.get(s, []) + [("address", name)] + [("login title", t) for t in titles[s]], names)
        if not hit:
            continue
        source.deadline = time.monotonic() + SITE_BUDGET
        found = []
        collect(source, [(LOGOS + f"png/{hit[0]}.png", 0, "app logo")], found, set(), set(),
                load_with=lambda url: fetch(url[len(LOGOS):]))
        if not found:
            continue
        icons, note = results[s]
        if icons and icons[0]["size"] >= 64:   # its own icon is usable: offer the logo second
            results[s] = (icons[:1] + found + icons[1:])[:KEEP], note
        else:
            results[s] = (found + icons)[:KEEP], f"looks like {hit[0]}, going by the {hit[1]}"
        added += 1
    return added


# ---------- output ----------
def file_stem(site):
    name = re.sub(r"[^A-Za-z0-9.-]", "_", site.split("://")[1])
    return name + ("_http" if site.startswith("http://") else "")


def mark_downloaded(rows, folder):
    """Set "downloaded" on logins whose icon is in folder, and "done" if no other login shares it."""
    saved = set()
    for f in folder.glob("*.png") if folder.is_dir() else ():
        stem = re.sub(r" ?\(\d+\)$", "", f.stem)              # the browser's "name (1).png"
        saved |= {stem, re.sub(r"_\d$", "", stem)}            # second or third choice: "name_2.png"
    stems = [{file_stem(s) for s in (row["site"], row.get("icon_site")) if s} for row in rows]
    users = collections.Counter(stem for group in stems for stem in group)
    for row, group in zip(rows, stems):
        row["downloaded"] = bool(group & saved)
        row["done"] = row["downloaded"] and all(users[stem] == 1 for stem in group & saved)


def write_page(out, rows, folder):
    mark_downloaded(rows, folder)
    private_write(out / "icons.json", json.dumps(rows, indent=1, ensure_ascii=False))
    sites, logins = {}, []
    for row in rows:
        key = row.get("icon_site") or row["site"]
        if key and key not in sites:
            icons = [i for i in row["icons"] if (out / i["file"]).is_file()]
            sites[key] = {"icons": icons, "data": [
                base64.b64encode((out / i["file"]).read_bytes()).decode() for i in icons]}
        logins.append({k: row[k] for k in ("id", "title", "vault", "site", "quality", "note", "downloaded", "done")}
                      | {"icon_site": key})
    data = json.dumps({"folder": str(out.resolve()), "logins": logins, "sites": sites}, ensure_ascii=False)
    page = (HERE / "review_template.html").read_text().replace("__DATA__", data.replace("<", "\\u003c"))
    private_write(out / "review.html", page)
    print(f"{sum(r['downloaded'] for r in rows)} logins with a downloaded icon, "
          f"{sum(r['done'] for r in rows)} of them marked done")
    print(f"Open {out / 'review.html'}")


def cmd_page(a):
    try:
        rows = json.loads((a.out / "icons.json").read_text())
    except FileNotFoundError:
        sys.exit(f"{a.out / 'icons.json'} not found. Run 'op_icons.py find' first.")
    write_page(a.out, rows, a.selected or a.out / "icons_selected")


def search_all(sites, clues, workers):
    results = {}
    clues.update({s: [] for s in sites})
    with cf.ThreadPoolExecutor(workers) as pool:
        jobs = {pool.submit(find_site, s, clues[s]): s for s in sites}
        for n, job in enumerate(cf.as_completed(jobs), 1):
            results[jobs[job]] = job.result()
            print(f"\r{n}/{len(sites)}", end="", flush=True)
    print()
    return results


def better(new, old):
    """The new result, unless the old one had a larger icon."""
    def size(result):
        return min(result[0][0]["size"], SIZE) if result[0] else 0
    return old if size(old) > size(new) else new


def previous(out):
    """Results of the previous search: site -> (icons, note)."""
    kept = {}
    try:
        rows = json.loads((out / "icons.json").read_text())
    except FileNotFoundError:
        return kept
    for row in rows:
        site, icons = row["site"], []
        if not site or row.get("icon_site", site) != site or site in kept:
            continue
        for i in row["icons"]:
            f = out / i["file"]
            if f.is_file():
                vector = i["size"] == "vector"
                png = f.read_bytes()
                icons.append({"png": png, "size": SIZE if vector else i["size"], "vector": vector,
                              "kind": i["found_as"], "source": i["source"], "faint": faint(Image.open(io.BytesIO(png)).convert("RGBA"))})
        if icons:
            kept[site] = icons, row["note"]
    return kept


def weak(results, site):
    icons = results[site][0] if site else []
    return not icons or icons[0]["size"] < 128


def alternatives(login):
    return [s for s in login.get("other_sites", [])
            if not f".{urllib.parse.urlsplit(s).hostname}".endswith(tuple(f".{d}" for d in SIGN_IN))]


def best_site(results, login):
    """The main site, unless its icon is weak and another saved address has a larger one."""
    main = login["site"]
    if not weak(results, main):
        return main

    def size(site):
        icons = results.get(site, ([], ""))[0]
        return min(icons[0]["size"], SIZE) if icons else 0
    return max([main, *alternatives(login)], key=size)     # the first one wins a tie


def cmd_find(a):
    try:
        logins = json.loads(a.logins.read_text())
    except FileNotFoundError:
        sys.exit(f"{a.logins} not found. Run 'op_icons.py export' first.")
    sites = sorted({l["site"] for l in logins if l["site"]})
    print(f"{len(logins)} logins, {len(sites)} different sites")
    clues, start = {}, time.monotonic()
    old = {s: r for s, r in previous(a.out).items() if s in sites} if a.missing else {}
    kept = {s: r for s, r in old.items() if not weak(old, s)}
    if kept:
        print(f"{len(kept)} sites already have a good icon")
    results = kept | search_all([s for s in sites if s not in kept], clues, a.workers)
    results |= {s: better(results[s], r) for s, r in old.items()}
    others = sorted({o for l in logins if weak(results, l["site"]) for o in alternatives(l)} - set(results))
    if others:
        print(f"{len(others)} other saved addresses, for logins without a good icon")
        results |= search_all(others, clues, a.workers)
    for l in logins:
        l["icon_site"] = best_site(results, l)
    failed = sum(note.startswith("address could not") for _, note in results.values())
    if failed > 10 and failed > len(results) / 5:
        sys.exit(f"{failed} of {len(results)} addresses could not be looked up, so something is wrong with DNS. "
                 "The previous results were kept. Try again in a few minutes.")
    used = {l["icon_site"] for l in logins if l["icon_site"]}
    results = {s: results[s] for s in results if s in used}
    if not a.no_app_logos:
        titles = {s: [l["title"] for l in logins if l["icon_site"] == s] for s in used}
        print(f"{add_logos(results, clues, titles)} app logos added for local logins")
    icon_dir = a.out / "icons"
    icon_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    a.out.chmod(0o700)
    meta = {}
    for s, (icons, note) in results.items():
        name, entries = file_stem(s), []
        for i, ic in enumerate(icons):
            f = f"{name}{'' if i == 0 else f'_{i + 1}'}.png"
            private_write(icon_dir / f, ic["png"])
            entries.append({"file": f"icons/{f}", "source": ic["source"], "found_as": ic["kind"],
                            "size": "vector" if ic["vector"] else ic["size"]})
        meta[s] = {"quality": quality(icons, note), "note": note, "icons": entries}
    rows = [{**l, **(meta.get(l["icon_site"]) or
                     {"quality": "none", "note": "no website saved in this login", "icons": []})}
            for l in logins]
    for row in rows:
        if row["icon_site"] != row["site"]:
            row["note"] = "; ".join(filter(None, (
                f"icon from another saved address, {row['icon_site'].split('://')[1]}", row["note"])))
            row["quality"] = "check" if row["quality"] == "good" else row["quality"]
    count = {q: sum(r["quality"] == q for r in rows) for q in ("good", "check", "poor", "none")}
    print(", ".join(f"{v} {k}" for k, v in count.items()), f"({time.monotonic() - start:.0f}s)")
    write_page(a.out, rows, a.selected or a.out / "icons_selected")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(required=True)
    e = sub.add_parser("export")
    e.add_argument("--vault", help="only this vault")
    e.set_defaults(run=cmd_export)
    f = sub.add_parser("find")
    f.add_argument("--workers", type=int, default=12)
    f.add_argument("--missing", action="store_true", help="search only the sites without a good icon so far")
    f.add_argument("--no-app-logos", action="store_true", help="contact only the sites themselves")
    f.set_defaults(run=cmd_find)
    g = sub.add_parser("page")
    g.set_defaults(run=cmd_page)
    for s in (f, g):
        s.add_argument("--out", type=Path, default=HERE / "output")
        s.add_argument("--selected", type=Path, metavar="FOLDER",
                       help="where you save downloaded icons (default: icons_selected in the output folder)")
    for s in (e, f):
        s.add_argument("--logins", type=Path, default=HERE / "logins.json")
    a = p.parse_args()
    a.run(a)


if __name__ == "__main__":
    main()
