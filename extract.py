"""Step 2 - Extract clean text and classify each page.

For every crawled page:
  * classifies it as regulation / guideline / policy / general_site_information
    using the URL rules in config.yaml;
  * pulls out quoted legislation (e.g. a guideline's "Regulatory excerpt":
    "Section 4.9 of the OHS Regulation ... states:" followed by a blockquote)
    as separate quoted_regulation records, and removes that text from the
    page body so it is not mixed with the guideline's own words;
  * extracts the main text with Trafilatura;
  * excludes pages that are just wrappers around a PDF.

Outputs:
  data/pages.jsonl      one row per kept page
  data/quotes.jsonl     one row per quoted-regulation block
  data/excluded.jsonl   PDF wrappers and empty pages, with the reason

Usage:
    python extract.py
"""
from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin, urlparse

import trafilatura
from bs4 import BeautifulSoup, NavigableString

from common import ROOT, data_path, load_config, read_jsonl, write_jsonl

# "Section 4.9 of the OHS Regulation ("Regulation") states:"
# "Sections 4.13 and 4.14 of the Occupational Health and Safety Regulation state in part:"
# "Section 21(1) of the Workers Compensation Act states:"
_REF = r"\d+(?:\.\d+)*(?:\([0-9a-zA-Z]+\))*"
CITATION_RE = re.compile(
    rf"(?P<kind>sections?|parts?)\s+(?P<ref>{_REF}(?:\s*(?:,|and|to|–|-)\s*{_REF})*)"
    r"\s+of\s+the\s+(?P<instrument>OHS\s+Regulation|Occupational\s+Health\s+and\s+Safety\s+Regulation|"
    r"Workers\s+Compensation\s+Act|Act|Regulation)\b[^:.]{0,80}?\bstates?(?:\s+in\s+part)?\s*:?\s*$",
    re.IGNORECASE,
)


def classify(url: str, rules: list[dict]) -> str:
    path = urlparse(url).path
    for r in rules:
        if re.search(r["pattern"], path, re.IGNORECASE):
            return r["type"]
    return "general_site_information"


def preceding_text(node, max_chars: int = 400) -> str:
    """Text immediately before a node in document order (the quote's lead-in)."""
    parts: list[str] = []
    total = 0
    for el in node.previous_elements:
        if isinstance(el, NavigableString):
            s = str(el).strip()
            if s:
                parts.append(s)
                total += len(s)
                if total >= max_chars:
                    break
    return " ".join(reversed(parts))[-max_chars:]


def instrument_name(raw: str) -> str:
    r = raw.lower()
    if "act" in r and "regulation" not in r:
        return "Workers Compensation Act"
    return "OHS Regulation"


def pull_quotes(soup: BeautifulSoup, selectors: list[str], page_url: str) -> list[dict]:
    """Find quoted legislation blocks, return them, and remove them from the soup."""
    quotes, to_remove = [], []
    for sel in selectors:
        for bq in soup.select(sel):
            lead = preceding_text(bq)
            m = CITATION_RE.search(lead)                # anchored: lead-in must end with "...states:"
            if not m:
                continue                                # ordinary blockquote: leave it in the body
            text = bq.get_text(" ", strip=True)
            if not text:
                continue
            links = [urljoin(page_url, a["href"]) for a in bq.find_all("a", href=True)]
            quotes.append({
                "source_url": page_url,
                "lead_in": lead[m.start():].strip(),
                "cited_ref": re.sub(r"\s+", " ", m.group("ref")).strip(),
                "cited_instrument": instrument_name(m.group("instrument")),
                "partial": "in part" in lead[m.start():].lower(),
                "text": text,
                "links": links,
            })
            to_remove.append(bq)
    # Remove only after all blocks are checked, so a later blockquote can't
    # inherit an earlier quote's lead-in.
    for bq in to_remove:
        bq.decompose()
    return quotes


def pdf_link_count(soup: BeautifulSoup) -> int:
    n = 0
    for a in soup.find_all("a", href=True):
        path = urlparse(a["href"]).path.lower()
        if path.endswith(".pdf") or "/pdf/" in path or "pdf" in (a.get("type") or "").lower():
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    args = ap.parse_args()
    cfg = load_config(args.config)
    ex = cfg["extract"]
    rules = ex["doc_type_rules"]
    selectors = ex.get("quote_selectors", ["blockquote"])
    min_words = ex["pdf_wrapper"]["min_words"]
    min_pdf_links = ex["pdf_wrapper"]["min_pdf_links"]
    text_patterns = [re.compile(p, re.IGNORECASE) for p in ex["pdf_wrapper"].get("text_patterns", [])]

    index_path = data_path(cfg, "crawl_index.jsonl")
    if not index_path.exists():
        raise SystemExit("No crawl index found. Run crawl.py first.")

    pages, quotes, excluded = [], [], []
    seen = set()
    for row in read_jsonl(index_path):
        url = row["url"]
        if url in seen:
            continue
        seen.add(url)
        html_path = ROOT / cfg.get("data_dir", "data") / row["file"]
        if not html_path.exists():
            continue
        html = html_path.read_text(encoding="utf-8", errors="replace")
        soup = BeautifulSoup(html, "lxml")
        title = (soup.title.get_text(strip=True) if soup.title else "") or url

        # PDF wrapper pages are the .ashx URLs. The crawler now skips them; this
        # catches any already saved by an earlier crawl.
        if urlparse(url).path.lower().endswith(".ashx"):
            excluded.append({"url": url, "reason": "pdf_wrapper_ashx"})
            continue

        doc_type = classify(url, rules)
        n_pdf = pdf_link_count(soup)
        page_quotes = pull_quotes(soup, selectors, url)

        text = trafilatura.extract(
            str(soup), url=url, include_comments=False, include_tables=True,
            favor_recall=True, deduplicate=True,
        ) or ""
        words = len(text.split())

        says_pdf = any(p.search(text) for p in text_patterns)
        if words < min_words and (n_pdf >= min_pdf_links or says_pdf) and not page_quotes:
            excluded.append({"url": url, "reason": "pdf_wrapper", "words": words,
                             "pdf_links": n_pdf, "says_pdf_download": says_pdf})
            continue
        if words == 0 and not page_quotes:
            excluded.append({"url": url, "reason": "no_main_text"})
            continue

        for i, q in enumerate(page_quotes):
            q["id"] = f"{row['file'].rsplit('/', 1)[-1][:-5]}-q{i}"
            q["doc_type"] = "quoted_regulation"
            q["quoted_in_doc_type"] = doc_type
        quotes.extend(page_quotes)

        pages.append({
            "url": url,
            "title": title,
            "doc_type": doc_type,
            "words": words,
            "n_quotes": len(page_quotes),
            "text": text,
        })

    write_jsonl(data_path(cfg, "pages.jsonl"), pages)
    write_jsonl(data_path(cfg, "quotes.jsonl"), quotes)
    write_jsonl(data_path(cfg, "excluded.jsonl"), excluded)

    counts = Counter(p["doc_type"] for p in pages)
    print(f"Kept {len(pages)} pages: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print(f"Quoted-regulation blocks: {len(quotes)}")
    print(f"Excluded: {len(excluded)} ({Counter(e['reason'] for e in excluded)})")


if __name__ == "__main__":
    main()
