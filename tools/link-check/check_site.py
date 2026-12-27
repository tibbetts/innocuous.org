#!/usr/bin/env python3
"""Check the built site before it is deployed.

  python3 tools/link-check/check_site.py public --base-url https://bulrushlabs.com/

Fails (exit 1) when, in the built output:
  - an internal link, image, stylesheet, script or preview-card URL points at
    a file that does not exist,
  - a link to #anchor points at an id (or old-style name=) that is not on the
    target page,
  - an address in required-urls.txt is missing: the old WordPress permalinks,
    category and tag pages, aliases, recovered uploads and the RSS feeds,
    which inbound links and feed readers depend on.

Known-dead links that cannot be fixed live in exceptions.txt, one per line,
each with a reason; an exception that no longer matches anything is reported
so the list stays honest.

Outside links are not checked here (the network is not part of a deploy).
Check them by hand with --external, which requests each one and reports
failures without being part of CI.

Standard library only, like the rest of tools/.
"""
import argparse
import concurrent.futures
import html.parser
import os
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import unquote, urljoin, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))

# Old and alternate hosts whose paths are this site's paths. innocuous.org is
# redirected path-for-path to bulrushlabs.com by Cloudflare, so an old post's
# absolute link to http://innocuous.org/articles/... must resolve here too.
SITE_HOSTS = {"bulrushlabs.com", "www.bulrushlabs.com", "innocuous.org", "www.innocuous.org"}

URL_ATTRS = {
    ("a", "href"), ("area", "href"), ("link", "href"), ("img", "src"),
    ("script", "src"), ("source", "src"), ("video", "src"), ("audio", "src"),
    ("iframe", "src"), ("video", "poster"),
}
SRCSET_ATTRS = {("img", "srcset"), ("source", "srcset")}
# <link rel=...> values that are about the page, not a resource to fetch.
SKIP_LINK_RELS = {"preconnect", "dns-prefetch"}
META_URL_PROPS = {"og:image", "twitter:image", "og:url"}


class Page(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = set()
        self.urls = []  # (url, what) pairs

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for key in ("id", "name") if tag == "a" else ("id",):
            if a.get(key):
                self.ids.add(a[key])
        if tag == "link" and set((a.get("rel") or "").split()) & SKIP_LINK_RELS:
            return
        for name, value in attrs:
            if value is None:
                continue
            if (tag, name) in URL_ATTRS:
                self.urls.append((value.strip(), f"<{tag} {name}>"))
            elif (tag, name) in SRCSET_ATTRS:
                for part in value.split(","):
                    if part.strip():
                        self.urls.append((part.split()[0], f"<{tag} srcset>"))
        if tag == "meta" and (a.get("property") or a.get("name")) in META_URL_PROPS and a.get("content"):
            self.urls.append((a["content"].strip(), f"<meta {a.get('property') or a.get('name')}>"))


def load_list(path):
    """Lines of a list file, without blank lines and # comments."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.split(" #", 1)[0].rstrip() if not line.startswith("#") else ""
            if line.strip():
                out.append((n, line))
    return out


def load_exceptions(path):
    """'page | url | reason' lines -> {(page, url): reason}."""
    ex = {}
    for n, line in load_list(path):
        parts = [p.strip() for p in line.split(" | ")]
        if len(parts) != 3 or not all(parts):
            sys.exit(f"{path}:{n}: expected 'page | url | reason', got: {line}")
        ex[(parts[0], parts[1])] = parts[2]
    return ex


class Site:
    def __init__(self, root, base_url):
        self.root = os.path.abspath(root)
        self.base = urlsplit(base_url)
        self.hosts = SITE_HOSTS | {self.base.netloc}
        # A repo-subpath deploy (…github.io/innocuous.org/) serves from a prefix.
        self.prefix = self.base.path.rstrip("/")
        self._pages = {}

    def page_path(self, file):
        rel = os.path.relpath(file, self.root).replace(os.sep, "/")
        return "/" + (rel[: -len("index.html")] if rel.endswith("index.html") else rel)

    def internal_path(self, url, from_page):
        """Site path for an internal URL, or None if it is external/not a fetch."""
        if re.match(r"^(mailto|tel|data|javascript|sms):", url, re.I):
            return None
        absolute = urljoin(f"https://{self.base.netloc}{self.prefix}{from_page}", url)
        u = urlsplit(absolute)
        if u.scheme not in ("http", "https") or u.netloc not in self.hosts:
            return None
        path = unquote(u.path) or "/"
        if self.prefix and path.startswith(self.prefix + "/"):
            path = path[len(self.prefix):]
        return path, u.fragment

    def file_for(self, path):
        """The built file that serves a site path, or None. Mirrors GitHub
        Pages: /x/ serves x/index.html, and /x serves x or x/index.html."""
        f = os.path.join(self.root, path.lstrip("/"))
        if path.endswith("/"):
            f = os.path.join(f, "index.html")
            return f if os.path.isfile(f) else None
        if os.path.isfile(f):
            return f
        if os.path.isfile(os.path.join(f, "index.html")):
            return os.path.join(f, "index.html")
        return None

    def parse(self, file):
        if file not in self._pages:
            p = Page()
            with open(file, encoding="utf-8", errors="replace") as fh:
                p.feed(fh.read())
            self._pages[file] = p
        return self._pages[file]


def walk(root, ext):
    for d, _, files in os.walk(root):
        for name in files:
            if name.endswith(ext):
                yield os.path.join(d, name)


def check(args):
    site = Site(args.public, args.base_url)
    exceptions = load_exceptions(args.exceptions)
    used_exceptions = set()
    problems = []
    external = {}
    checked = 0

    def problem(page, url, msg):
        if (page, url) in exceptions:
            used_exceptions.add((page, url))
        else:
            problems.append(f"{page}: {msg}")

    html_files = sorted(walk(site.root, ".html"))
    for file in html_files:
        page = site.page_path(file)
        for url, what in site.parse(file).urls:
            if not url or url == "#":
                continue
            target = site.internal_path(url, page)
            if target is None:
                if url.startswith(("http://", "https://")):
                    external.setdefault(url, page)
                continue
            checked += 1
            path, frag = target
            tfile = site.file_for(path)
            if tfile is None:
                problem(page, url, f"{what} {url} -> nothing at {path}")
                continue
            if frag and tfile.endswith(".html") and frag not in site.parse(tfile).ids:
                problem(page, url, f"{what} {url} -> no id=\"{frag}\" on {site.page_path(tfile)}")

    # Feeds: every item link must be a page that exists.
    for file in sorted(walk(site.root, ".xml")):
        page = site.page_path(file)
        with open(file, encoding="utf-8") as fh:
            text = fh.read()
        for url in re.findall(r"<(?:link|loc)>([^<]+)</(?:link|loc)>", text):
            target = site.internal_path(url.strip(), page)
            if target is None:
                continue
            checked += 1
            if site.file_for(target[0]) is None:
                problem(page, url, f"feed/sitemap entry {url} -> nothing at {target[0]}")

    required = load_list(args.required)
    for n, path in required:
        path = path.strip()
        if site.file_for(path) is None:
            problems.append(f"required address missing: {path}  ({os.path.basename(args.required)}:{n})")

    stale = sorted(set(exceptions) - used_exceptions)

    print(f"Checked {len(html_files)} pages: {checked} internal links, "
          f"{len(required)} required addresses, {len(used_exceptions)} known exceptions.")
    for page, url in stale:
        print(f"note: exception no longer needed (nothing is broken there): {page} | {url}")
    if problems:
        print(f"\n{len(problems)} problem(s):", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print(f"\nFix the link, or if it cannot be fixed add 'page | url | reason' to "
              f"{os.path.relpath(args.exceptions)}.", file=sys.stderr)
        return 1, external
    print("No problems found.")
    return 0, external


def check_external(external):
    def fetch(url):
        req = urllib.request.Request(url, method="GET", headers={"User-Agent": "Mozilla/5.0 (bulrushlabs.com link check)"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except Exception as e:  # DNS failure, timeout, TLS...
            return type(e).__name__
    print(f"\nRequesting {len(external)} outside links (manual check, not part of the deploy)...")
    bad = []
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        for (url, page), status in zip(external.items(), pool.map(fetch, external)):
            if status != 200 and not (isinstance(status, int) and 200 <= status < 400):
                bad.append((page, url, status))
    for page, url, status in sorted(bad):
        print(f"  {status}  {url}  (on {page})")
    print(f"{len(bad)} of {len(external)} outside links did not answer OK. "
          "403/429/999 are often bot blocking: check those in a browser.")
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("public", help="the built site (Hugo's public/)")
    ap.add_argument("--base-url", required=True, help="the baseURL the site was built with")
    ap.add_argument("--required", default=os.path.join(HERE, "required-urls.txt"))
    ap.add_argument("--exceptions", default=os.path.join(HERE, "exceptions.txt"))
    ap.add_argument("--external", action="store_true", help="also request every outside link (manual)")
    args = ap.parse_args()
    if not os.path.isfile(os.path.join(args.public, "index.html")):
        sys.exit(f"{args.public}/index.html not found: build the site first.")
    rc, external = check(args)
    if args.external:
        rc = check_external(external) or rc
    sys.exit(rc)


if __name__ == "__main__":
    main()
