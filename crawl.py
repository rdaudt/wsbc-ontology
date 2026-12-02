"""Step 1 - Crawl worksafebc.com.

Reads the sitemap plus the seed URLs in config.yaml, follows internal links
under the allowed path prefixes, skips PDFs and other non-HTML files, obeys
robots.txt, and saves each HTML page to data/raw/<sha1>.html with an index
row in data/crawl_index.jsonl.

Usage:
    python crawl.py              # full crawl
    python crawl.py --limit 50   # stop after 50 pages (smoke test)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urldefrag, urlparse

import scrapy
from scrapy.crawler import CrawlerProcess
from scrapy.spiders.sitemap import Sitemap   # works on old and new Scrapy

from common import data_path, load_config


def url_key(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


class WorkSafeBCSpider(scrapy.Spider):
    name = "worksafebc"

    def __init__(self, cfg: dict, **kw):
        super().__init__(**kw)
        c = cfg["crawl"]
        self.cfg = cfg
        self.sitemap_url = c["sitemap"]
        self.seeds = c.get("seeds", [])
        self.netloc = c["allowed_domain"]
        self.allowed_domains = [urlparse("//" + self.netloc).hostname]
        self.prefixes = tuple(c.get("allowed_path_prefixes", ["/"]))
        self.skip_ext = {e.lower().lstrip(".") for e in c.get("skip_extensions", [])}
        self.raw_dir = data_path(cfg, "raw", "x").parent
        self.index_path = data_path(cfg, "crawl_index.jsonl")
        self.index_file = open(self.index_path, "a", encoding="utf-8")
        self.seen_saved: set[str] = set()
        # Log of URLs skipped because they are PDFs / other non-HTML files.
        self.skipped_path = data_path(cfg, "skipped.jsonl")
        self.skipped_seen: set[str] = set()
        self.skip_counts: Counter = Counter()
        if self.skipped_path.exists():
            with open(self.skipped_path, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        self.skipped_seen.add(r["url"])
                        self.skip_counts[r["reason"]] += 1
                    except Exception:
                        pass
        self.skipped_file = open(self.skipped_path, "a", encoding="utf-8")
        # Resume support: skip pages already saved in an earlier run.
        if self.index_path.exists():
            with open(self.index_path, encoding="utf-8") as f:
                for line in f:
                    try:
                        self.seen_saved.add(json.loads(line)["url"])
                    except Exception:
                        pass

    # ---------- URL filtering ----------
    def normalise(self, url: str) -> str:
        url, _ = urldefrag(url)              # drop #fragments
        return url.rstrip("/") or url

    def wanted(self, url: str) -> bool:
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            return False
        if p.netloc != self.netloc:
            return False
        if not p.path.startswith(self.prefixes):
            return False
        ext = p.path.rsplit(".", 1)[-1].lower() if "." in p.path.rsplit("/", 1)[-1] else ""
        if ext in self.skip_ext:
            self.log_skip(url, "skipped_extension", ext=ext)
            return False
        return True

    def log_skip(self, url: str, reason: str, **extra) -> None:
        """Record a skipped URL once (the same link appears on many pages)."""
        if url in self.skipped_seen:
            return
        self.skipped_seen.add(url)
        self.skip_counts[reason] += 1
        row = {"url": url, "reason": reason, **extra}
        self.skipped_file.write(json.dumps(row) + "\n")
        self.skipped_file.flush()

    # ---------- start ----------
    async def start(self):
        yield scrapy.Request(self.sitemap_url, callback=self.parse_sitemap, dont_filter=True)
        for s in self.seeds:
            yield scrapy.Request(s, callback=self.parse_page)

    def parse_sitemap(self, response):
        sm = Sitemap(response.body)
        for entry in sm:
            loc = response.urljoin(entry["loc"])
            if sm.type == "sitemapindex":
                yield scrapy.Request(loc, callback=self.parse_sitemap)
            else:
                url = self.normalise(loc)
                if self.wanted(url):
                    yield scrapy.Request(url, callback=self.parse_page)

    # ---------- pages ----------
    def parse_page(self, response):
        ctype = response.headers.get("Content-Type", b"").decode("latin-1").lower()
        if "html" not in ctype:
            # PDFs etc. served without an extension
            self.log_skip(self.normalise(response.url), "non_html_content_type", content_type=ctype)
            return
        url = self.normalise(response.url)
        if url not in self.seen_saved:
            self.seen_saved.add(url)
            key = url_key(url)
            (self.raw_dir / f"{key}.html").write_bytes(response.body)
            row = {
                "url": url,
                "file": f"raw/{key}.html",
                "status": response.status,
                "content_type": ctype,
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self.index_file.write(json.dumps(row) + "\n")
            self.index_file.flush()

        for href in response.css("a::attr(href)").getall():
            nxt = self.normalise(response.urljoin(href))
            if self.wanted(nxt) and nxt not in self.seen_saved:
                yield scrapy.Request(nxt, callback=self.parse_page)

    def closed(self, reason):
        self.index_file.close()
        self.skipped_file.close()
        self.logger.info("Saved %d pages to %s", len(self.seen_saved), self.index_path)
        total = sum(self.skip_counts.values())
        self.logger.info("Skipped %d non-HTML URLs (%s), listed in %s",
                         total, dict(self.skip_counts), self.skipped_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--limit", type=int, default=0, help="stop after N pages (0 = no limit)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    c = cfg["crawl"]

    settings = {
        "ROBOTSTXT_OBEY": True,
        "USER_AGENT": c["user_agent"],
        "DOWNLOAD_DELAY": c.get("download_delay_seconds", 1.0),
        "CONCURRENT_REQUESTS": c.get("concurrent_requests", 4),
        "CONCURRENT_REQUESTS_PER_DOMAIN": c.get("concurrent_requests", 4),
        "AUTOTHROTTLE_ENABLED": True,
        "AUTOTHROTTLE_START_DELAY": c.get("download_delay_seconds", 1.0),
        "AUTOTHROTTLE_TARGET_CONCURRENCY": 2.0,
        "HTTPCACHE_ENABLED": False,
        "RETRY_TIMES": 3,
        "LOG_LEVEL": "INFO",
        # Don't download big binaries if one slips through with an HTML-looking URL.
        "DOWNLOAD_MAXSIZE": 25 * 1024 * 1024,
        "JOBDIR": str(data_path(cfg, "crawl_state", "x").parent),  # resumable with Ctrl-C
    }
    if args.limit:
        settings["CLOSESPIDER_PAGECOUNT"] = args.limit

    process = CrawlerProcess(settings)
    process.crawl(WorkSafeBCSpider, cfg=cfg)
    process.start()


if __name__ == "__main__":
    main()
