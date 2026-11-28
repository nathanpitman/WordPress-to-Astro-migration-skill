#!/usr/bin/env python3
"""Polite BFS crawler. Stdlib only. Caches raw body + headers; does not follow redirects automatically.

Usage:
    python3 scripts/crawl.py              # first crawl, or resume an interrupted one (fetched pages are skipped)
    python3 scripts/crawl.py --refresh    # re-crawl the live site for a change report (policies/refreshing-from-source.md)

Every HTML page in crawl-index.json gets content hashes (pagehash.py), its ETag and Last-Modified validators and
when it was fetched, so a later crawl can be compared with this one.

--refresh first copies the current crawl (index, pages, sitemaps, probes, robots.txt) to
.crawl-cache/snapshots/<crawledAt>/, then re-fetches every page: the sitemap and link seeds as usual, plus every
URL the previous crawl requested (so removed pages are seen as removed, not just missing). Pages whose previous
response carried an ETag or Last-Modified are requested conditionally; a 304 reuses the previous copy. Then run
source_diff.py for the report. An interrupted refresh resumes with --refresh again (it does not snapshot twice)."""
import datetime, hashlib, http.client, json, os, re, shutil, sys, time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urldefrag, quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import CFG, ROOT, ORIGIN, HOST, require_origin, user_agent

require_origin()
from pagehash import page_hashes
UA = user_agent()
DELAY = CFG["crawl"]["delaySeconds"]  # seconds between requests; raise it if robots.txt declares a crawl-delay
CACHE = os.path.join(ROOT, ".crawl-cache")
PAGES = os.path.join(CACHE, "pages")
INDEX = os.path.join(CACHE, "crawl-index.json")
SNAPSHOTS = os.path.join(CACHE, "snapshots")
REFRESH = "--refresh" in sys.argv
os.makedirs(PAGES, exist_ok=True)
for d in ("sitemaps", "probes"):
    os.makedirs(os.path.join(CACHE, d), exist_ok=True)

# Never requested, whatever robots.txt says: the admin area (admin-ajax.php is allowed), login, internal search results.
ALWAYS_DISALLOWED = [re.compile(p) for p in (r"^(/wp)?/wp-admin/(?!admin-ajax\.php)", r"^(/wp)?/wp-login\.php", r"^/\?s=", r"^/page/[^/]*/\?s=", r"^/search/")]
robots_rules = []  # (is_allow, compiled pattern, length) for User-agent: *, filled from robots.txt


def parse_robots(text):
    """Allow/Disallow rules that apply to every crawler; the most specific (longest) matching rule wins."""
    rules, applies = [], False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        field, value = (x.strip() for x in line.split(":", 1))
        field = field.lower()
        if field == "user-agent":
            applies = value == "*"
        elif applies and field in ("allow", "disallow") and value:
            pat = re.escape(value).replace(r"\*", ".*")
            pat = pat[:-2] + "$" if pat.endswith(r"\$") else pat
            rules.append((field == "allow", re.compile("^" + pat), len(value)))
    return rules


def allowed(path_query):
    if any(r.search(path_query) for r in ALWAYS_DISALLOWED):
        return False
    hits = [(n, a) for a, r, n in robots_rules if r.search(path_query)]
    return not hits or max(hits)[1]


class Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []  # (kind, url)
        self.canonical = None
        self.title = ""
        self._t = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(("a", a["href"]))
        elif tag == "link":
            rel = (a.get("rel") or "").lower()
            if "canonical" in rel.split():
                self.canonical = a.get("href")
            if a.get("href") and any(x in rel for x in ("next", "prev", "alternate", "amphtml")):
                self.links.append(("link-" + rel, a["href"]))
        elif tag == "form" and a.get("action"):
            self.links.append(("form", a["action"]))
        elif tag == "title":
            self._t = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._t = False

    def handle_data(self, d):
        if self._t:
            self.title += d


def key(url):
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def fetch(url, extra_headers=None):
    sp = urlsplit(url)
    path = quote(sp.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if sp.query:
        path += "?" + quote(sp.query, safe="/%:@!$&'()*+,;=-._~?")
    conn = (http.client.HTTPSConnection if sp.scheme == "https" else http.client.HTTPConnection)(sp.netloc, timeout=30)  # http only for a local test fixture
    conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,*/*", "Accept-Encoding": "identity", **(extra_headers or {})})
    r = conn.getresponse()
    body = r.read()
    hdrs = [(k, v) for k, v in r.getheaders()]
    conn.close()
    return r.status, hdrs, body


def norm(href, base):
    href = href.strip()
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "data:", "#", "sms:")):
        return None
    u = urldefrag(urljoin(base, href))[0]
    return u


def get_text(path_or_url, save_as=None):
    """GET a same-host text resource (robots.txt, a sitemap, a feed); keeps a verbatim copy in .crawl-cache/."""
    url = path_or_url if path_or_url.startswith("http") else ORIGIN + path_or_url
    time.sleep(DELAY)
    try:
        status, _, body = fetch(url)
    except Exception:
        return None
    if status != 200:
        return None
    if save_as:
        os.makedirs(os.path.dirname(os.path.join(CACHE, save_as)), exist_ok=True)
        with open(os.path.join(CACHE, save_as), "wb") as f:
            f.write(body)
    return body.decode("utf-8", "replace")


def discover_sitemap_urls():
    """robots.txt, then every sitemap it names (or the usual locations), following sitemap indexes. Returns page URLs on this host."""
    global robots_rules
    robots = get_text("/robots.txt", "robots.txt") or ""
    robots_rules = parse_robots(robots)
    todo = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots) or [ORIGIN + p for p in ("/wp-sitemap.xml", "/sitemap_index.xml", "/sitemap.xml")]
    urls, seen = [], set()
    while todo:
        sm = todo.pop(0)
        if sm in seen or urlsplit(sm).netloc != HOST:
            continue
        seen.add(sm)
        text = get_text(sm, "sitemaps" + urlsplit(sm).path)
        if not text:
            continue
        for ref in re.findall(r'<\?xml-stylesheet[^>]*href="([^"]+\.xsl)"', text):  # the sitemap's own stylesheet, kept verbatim too
            xsl = urljoin(sm, ref)
            if urlsplit(xsl).netloc == HOST and xsl not in seen:
                seen.add(xsl)
                get_text(xsl, "sitemaps" + urlsplit(xsl).path)
        locs = re.findall(r"<loc>\s*([^<]*?)\s*</loc>", text)
        if "<sitemapindex" in text:
            todo += locs
        else:
            urls += [u for u in locs if urlsplit(u).netloc == HOST]
    for p in CFG["crawl"]["probes"]:  # feeds and similar: kept verbatim for the SEO inventory, not crawled
        get_text(p, "probes/" + p.strip("/") + "/index.xml")
    return list(dict.fromkeys(urls))


def _tree_size(path):
    return sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(path) for f in fs) if os.path.isdir(path) else 0


def snapshot(prev):
    """Copy the current crawl to snapshots/<when it was taken>/ before a refresh overwrites it. Returns its path relative to the cache."""
    when = prev.get("crawledAt") or datetime.datetime.fromtimestamp(os.path.getmtime(INDEX)).astimezone().isoformat(timespec="seconds")
    name = re.sub(r"[^0-9T]", "", when[:19]).replace("T", "-")
    dest = os.path.join(SNAPSHOTS, name)
    if os.path.exists(dest):
        raise SystemExit(f"snapshot {dest} already exists; move it aside or delete it if it is a failed earlier attempt")
    need = _tree_size(PAGES) + _tree_size(os.path.join(CACHE, "sitemaps")) + _tree_size(os.path.join(CACHE, "probes"))
    free = shutil.disk_usage(CACHE).free
    if free < 3 * need:  # the snapshot, plus room for the new crawl
        raise SystemExit(f"not enough free disk for a refresh: need about {3 * need // 2**20} MB, {free // 2**20} MB free")
    os.makedirs(dest)
    shutil.copy2(INDEX, os.path.join(dest, "crawl-index.json"))
    for d in ("pages", "sitemaps", "probes"):
        if os.path.isdir(os.path.join(CACHE, d)):
            shutil.copytree(os.path.join(CACHE, d), os.path.join(dest, d))
    if os.path.exists(os.path.join(CACHE, "robots.txt")):
        shutil.copy2(os.path.join(CACHE, "robots.txt"), os.path.join(dest, "robots.txt"))
    print("previous crawl kept in", os.path.relpath(dest, CACHE))
    return os.path.relpath(dest, CACHE).replace(os.sep, "/")


def main():
    idx = json.load(open(INDEX)) if os.path.exists(INDEX) else {"pages": {}, "external": {}, "assets": {}}
    old_by_final, snap = {}, None
    if REFRESH:
        if not idx["pages"]:
            raise SystemExit("nothing to refresh: no previous crawl in .crawl-cache/; run crawl.py without --refresh first")
        if not idx.get("refreshInProgress"):
            snap = snapshot(idx)
            idx = {"pages": {}, "external": {}, "assets": {}, "previous": snap, "refreshInProgress": True}
            json.dump(idx, open(INDEX, "w"))
        snap = idx["previous"]
        prev = json.load(open(os.path.join(CACHE, snap, "crawl-index.json")))
        old_by_final = {e["final"]: e for e in prev["pages"].values() if e.get("final") and e.get("key")}
    seeds = [ORIGIN + "/", ORIGIN + CFG["notFoundSample"]] + discover_sitemap_urls()  # the sample 404 caches the themed 404 template
    if REFRESH:  # every URL the previous crawl asked for, so a removed page is seen as removed
        seeds += [u for u, e in prev["pages"].items() if "skipped" not in e]
    queue = []
    seen = set(idx["pages"].keys())
    for s in seeds:
        if s not in seen and s not in queue:
            queue.append(s)
            reason = "seed" if s in (ORIGIN + "/", ORIGIN + CFG["notFoundSample"]) else "sitemap" if s not in (prev["pages"] if REFRESH else {}) else "previous crawl"
            idx.setdefault("discovered", {}).setdefault(s, [reason])
    # re-queue anything discovered but not yet fetched
    for u in list(idx.get("discovered", {})):
        if u not in seen and u not in queue:
            queue.append(u)

    n = 0
    while queue:
        url = queue.pop(0)
        if url in idx["pages"]:
            continue
        sp = urlsplit(url)
        pq = (sp.path or "/") + (("?" + sp.query) if sp.query else "")
        if not allowed(pq):
            idx["pages"][url] = {"skipped": "robots.txt disallow"}
            continue
        chain = []
        cur = url
        status = None
        for _ in range(8):
            time.sleep(DELAY)
            old = old_by_final.get(cur) if old_by_final.get(cur, {}).get("status") == 200 else None
            cond = {}
            if old and old.get("etag"):
                cond["If-None-Match"] = old["etag"]
            if old and old.get("lastModified"):
                cond["If-Modified-Since"] = old["lastModified"]
            try:
                status, hdrs, body = fetch(cur, cond)
            except Exception as e:
                idx["pages"][url] = {"error": repr(e), "chain": chain}
                status = None
                break
            not_modified = status == 304 and old is not None
            if not_modified:  # unchanged since the previous crawl: reuse its copy
                body = open(os.path.join(CACHE, snap, "pages", old["key"] + ".html"), "rb").read()
                hdrs = json.load(open(os.path.join(CACHE, snap, "pages", old["key"] + ".headers.json")))["headers"]
                status = 200
            h = {k.lower(): v for k, v in hdrs}
            chain.append({"url": cur, "status": status, "location": h.get("location")})
            k = key(cur)
            with open(os.path.join(PAGES, k + ".headers.json"), "w") as f:
                json.dump({"url": cur, "status": status, "headers": hdrs}, f)
            if status in (301, 302, 303, 307, 308) and h.get("location"):
                nxt = urljoin(cur, h["location"])
                if urlsplit(nxt).netloc != HOST:
                    break
                cur = nxt
                continue
            break
        if status is None:
            continue
        final = cur
        entry = {"final": final, "status": status, "chain": chain, "key": key(final)}
        ct = (h.get("content-type") or "")
        entry["content_type"] = ct
        if "html" in ct:
            with open(os.path.join(PAGES, key(final) + ".html"), "wb") as f:
                f.write(body)
            entry["fetchedAt"] = now()
            entry["etag"] = h.get("etag")
            entry["lastModified"] = h.get("last-modified")
            entry["hash"] = page_hashes(body)
            if not_modified:
                entry["notModified"] = True
            p = Links()
            try:
                p.feed(body.decode("utf-8", "replace"))
            except Exception as e:
                entry["parse_error"] = repr(e)
            entry["title"] = " ".join(p.title.split())
            entry["canonical"] = p.canonical
            internal = []
            for kind, href in p.links:
                u = norm(href, final)
                if not u:
                    continue
                us = urlsplit(u)
                if us.netloc == HOST:
                    # only crawl HTML-ish paths (skip obvious assets)
                    if re.search(r"\.(jpe?g|png|gif|svg|webp|avif|pdf|zip|css|js|ico|woff2?|ttf|mp4|mp3|docx?|xlsx?|pptx?)$", us.path, re.I):
                        idx["assets"].setdefault(u, []).append(final)
                        continue
                    if us.path.startswith("/wp-json/") or us.path.endswith(("/feed/", "/feed", "/xmlrpc.php")) or us.path.startswith("/wp/xmlrpc"):
                        idx["assets"].setdefault(u, []).append(final)  # API/feed endpoints: recorded, not crawled
                        continue
                    internal.append((kind, u))
                    if u not in idx["pages"] and u not in queue:
                        queue.append(u)
                        idx.setdefault("discovered", {}).setdefault(u, []).append("link from " + final)
                    elif u in idx.get("discovered", {}) and len(idx["discovered"][u]) < 5:
                        idx["discovered"][u].append("link from " + final)
                else:
                    idx["external"].setdefault(u, []).append(final)
            entry["links"] = internal
        idx["pages"][url] = entry
        n += 1
        if n % 20 == 0:
            json.dump(idx, open(INDEX, "w"))
            print(f"{n} fetched, {len(queue)} queued", flush=True)
    idx["crawledAt"] = now()
    idx.pop("refreshInProgress", None)
    json.dump(idx, open(INDEX, "w"))
    print("done", len(idx["pages"]), "pages")
    if REFRESH:
        print("refresh complete; previous crawl in .crawl-cache/" + snap + ". Next: python3 scripts/source_diff.py")


if __name__ == "__main__":
    main()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import stamp
    stamp.script_ran(1)
    stamp.crawled()
