"""Crawl the INTER-Mediator web sites (config.SITES) with conditional GETs.

The Japanese manual (https://inter-mediator.info/ja/) is the main one; the product site
(https://inter-mediator.com/ja/) and the committee site (https://inter-mediator.org/) are
crawled the same way. Page keys are the path below the site's base URL; pages of sites other
than the manual are prefixed with the site name ("com:courseware.html") so the manual's keys,
cache and chunk keys stay as they were.
"""
from __future__ import annotations

import json
import re
import time
from collections import deque
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from . import config
from .parse_html import GENERIC_LINK

USER_AGENT = "imsearch/0.1 (INTER-Mediator manual indexer)"
MAX_PAGES = 400  # per site
OLD_VERSION_TEXT = re.compile(r"Ver\.\s*[\d.]+\s*まで|\(Ver\.\s*[\d.]+\)|（Ver\.\s*[\d.]+）|Ver\.\s*\d+\s*の")
MAIN_SITE = "info"


def page_key(site: str, rel: str) -> str:
    return rel if site == MAIN_SITE else f"{site}:{rel}"


def split_key(key: str) -> tuple[str, str]:
    """(site, rel) of a page key."""
    site, sep, rel = key.partition(":")
    return (site, rel) if sep and site in config.SITES else (MAIN_SITE, key)


def _rel(url: str, base: str) -> str:
    return url[len(base):] if url.startswith(base) else url


def page_path(p: dict) -> Path:
    """Cached HTML file of a page entry (accepts old absolute paths from another machine)."""
    return config.SITES[p.get("site", MAIN_SITE)]["cache"] / Path(p["path"]).name


def site_exclude(site: str) -> dict:
    return config.exclude_config().get(config.SITES[site]["exclude"]) or {}


def is_excluded(key: str) -> bool:
    site, rel = split_key(key)
    ex = site_exclude(site)
    if rel in (ex.get("exclude_paths") or []):
        return True
    return any(rel.startswith(p) for p in (ex.get("exclude_prefixes") or []))


def _normalize(href: str, base_url: str, site_base: str) -> str | None:
    url, _ = urldefrag(urljoin(base_url, href))
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not url.startswith(site_base):
        return None
    path = u.path
    if path.endswith("/"):
        url += "index.html" if url != site_base else ""
    elif "." not in path.rsplit("/", 1)[-1]:
        url += "/index.html"
    if not (url.endswith(".html") or url == site_base):
        return None
    return url


def crawl(log=print) -> dict[str, dict]:
    """Crawl every site in config.SITE_NAMES; return {page_key: {"url", "title", "path", "site", "lang"}}."""
    pages: dict[str, dict] = {}
    for site in config.SITE_NAMES:
        pages.update(crawl_site(site, log=log))
    return pages


def crawl_site(site: str, log=print) -> dict[str, dict]:
    s = config.SITES[site]
    base = s["base"]
    cache_dir = s["cache"]
    cache_dir.mkdir(parents=True, exist_ok=True)
    meta_path = cache_dir / "_meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    confirmed = set(site_exclude(site).get("confirmed_current") or [])

    titles: dict[str, str] = {}
    pages: dict[str, dict] = {}
    start = [base] + [base + r for r in s.get("seeds", []) if not is_excluded(page_key(site, r))]
    seen = set(start)
    queue = deque(start)
    warned = set()
    stats = {"fetched": 0, "not_modified": 0, "failed": 0}

    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
        while queue and len(seen) <= MAX_PAGES:
            url = queue.popleft()
            rel = _rel(url, base) or "index.html"
            key = page_key(site, rel)
            fname = cache_dir / rel.replace("/", "__")
            m = meta.get(rel, {})
            headers = {}
            if fname.exists():
                if m.get("etag"):
                    headers["If-None-Match"] = m["etag"]
                if m.get("last_modified"):
                    headers["If-Modified-Since"] = m["last_modified"]
            try:
                r = c.get(url, headers=headers)
            except httpx.HTTPError as e:
                log(f"[yellow]fetch failed[/] {url}: {e}")
                stats["failed"] += 1
                continue
            if r.status_code == 304:
                stats["not_modified"] += 1
                html = fname.read_text(encoding="utf-8")
            elif r.status_code == 200:
                stats["fetched"] += 1
                html = r.text
                fname.write_text(html, encoding="utf-8")
                meta[rel] = {"etag": r.headers.get("etag", ""), "last_modified": r.headers.get("last-modified", "")}
                time.sleep(0.2)
            else:
                log(f"[yellow]HTTP {r.status_code}[/] {url}")
                stats["failed"] += 1
                continue

            tree = HTMLParser(html)
            for a in tree.css("a[href]"):
                nxt = _normalize(a.attributes.get("href") or "", url, base)
                if not nxt:
                    continue
                nrel = _rel(nxt, base) or "index.html"
                nkey = page_key(site, nrel)
                text = " ".join(a.text(strip=True).split())
                # keep the first descriptive link text ("こちらのページ" is replaced by a later, better one)
                if text and (nkey not in titles or GENERIC_LINK.match(titles[nkey])) and not GENERIC_LINK.match(text):
                    titles[nkey] = text
                elif text and nkey not in titles:
                    titles[nkey] = text
                if is_excluded(nkey):
                    continue
                if text and OLD_VERSION_TEXT.search(text) and nrel not in confirmed and nrel not in warned:
                    warned.add(nrel)
                    log(f"[yellow]possible old-version page[/] {nkey} 「{text}」 "
                        f"→ add to config/exclude.yaml ({s['exclude']}: exclude_paths or confirmed_current)")
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)

            if (url != base or s["include_top"]) and not is_excluded(key):
                # relative path: the cache dir may be copied elsewhere
                pages[key] = {"url": url, "path": fname.name, "site": site, "lang": s["lang"]}

    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1))
    for key, p in pages.items():
        p["title"] = titles.get(key, "")
    (cache_dir / "_pages.json").write_text(json.dumps(pages, ensure_ascii=False, indent=1))
    log(f"{site} crawl ({base}): {len(pages)} pages "
        f"(fetched {stats['fetched']}, not modified {stats['not_modified']}, failed {stats['failed']})")
    return pages


def cached_pages() -> dict[str, dict]:
    """The crawl cache of every site in config.SITE_NAMES, without network access."""
    pages: dict[str, dict] = {}
    for site in config.SITE_NAMES:
        s = config.SITES[site]
        saved = s["cache"] / "_pages.json"
        if saved.exists():
            for k, v in json.loads(saved.read_text()).items():
                if not is_excluded(k):
                    pages[k] = {"site": site, "lang": s["lang"], **v}
            continue
        for f in sorted(s["cache"].glob("*.html")):
            rel = f.name.replace("__", "/")
            key = page_key(site, rel)
            if (rel == "index.html" and not s["include_top"]) or is_excluded(key):
                continue
            url = s["base"] if rel == "index.html" else s["base"] + rel
            pages[key] = {"url": url, "path": f.name, "title": "", "site": site, "lang": s["lang"]}
    return pages
