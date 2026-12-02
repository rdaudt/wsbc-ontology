"""Shared helpers: config loading, paths, JSONL I/O."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

import yaml

ROOT = Path(__file__).resolve().parent

# The five document types the ontology must keep apart.
DOC_TYPES = ["regulation", "quoted_regulation", "guideline", "policy", "general_site_information"]

# Fixed core of the ontology. The LLM adds domain terms around these; it never
# renames or removes them. build_owl.py writes them first.
CORE_CLASSES = [
    {"name": "WebContent", "label": "Web content", "parent": None,
     "definition": "Any page, or distinct passage of a page, published on the worksafebc.com website."},
    {"name": "Regulation", "label": "Regulation", "parent": "WebContent",
     "definition": "Legislative text as published by WorkSafeBC, such as a part or section of the Occupational Health and Safety Regulation or the Workers Compensation Act."},
    {"name": "QuotedRegulation", "label": "Quoted regulation", "parent": "WebContent",
     "definition": "A passage of legislative text reproduced inside another page, such as the regulatory excerpt in a guideline, rather than the authoritative legislative page itself."},
    {"name": "Guideline", "label": "Guideline", "parent": "WebContent",
     "definition": "A WorkSafeBC occupational health and safety guideline that explains or interprets how legislation applies; it is not itself law."},
    {"name": "Policy", "label": "Policy", "parent": "WebContent",
     "definition": "A policy of the WorkSafeBC Board of Directors, such as a prevention, compensation or assessment policy, that governs how WorkSafeBC applies the legislation."},
    {"name": "GeneralSiteInformation", "label": "General site information", "parent": "WebContent",
     "definition": "Website content that is not legislation, a guideline or a policy, such as service descriptions, how-to pages, news and contact information."},
    {"name": "DomainConcept", "label": "Domain concept", "parent": None,
     "definition": "A real-world thing, role, activity or condition that website content is about, such as a hazard, a worker role or a piece of equipment."},
]

CORE_PROPERTIES = [
    {"name": "quotesRegulation", "label": "quotes regulation", "kind": "object",
     "domain": ["QuotedRegulation"], "range": ["Regulation"],
     "definition": "Links a quoted passage to the legislative provision whose text it reproduces."},
    {"name": "containsQuotedRegulation", "label": "contains quoted regulation", "kind": "object",
     "domain": ["Guideline", "Policy", "GeneralSiteInformation"], "range": ["QuotedRegulation"],
     "definition": "Links a non-legislative page to a passage of legislative text that it reproduces."},
    {"name": "interpretsRegulation", "label": "interprets regulation", "kind": "object",
     "domain": ["Guideline"], "range": ["Regulation"],
     "definition": "Links a guideline to the legislative provision that it explains or interprets."},
    {"name": "hasLegislativeBasis", "label": "has legislative basis", "kind": "object",
     "domain": ["Policy"], "range": ["Regulation"],
     "definition": "Links a policy to the legislative provision under which it is made or which it applies."},
    {"name": "isAbout", "label": "is about", "kind": "object",
     "domain": ["WebContent"], "range": ["DomainConcept"],
     "definition": "Links a piece of website content to a domain concept that it discusses."},
    {"name": "sourceUrl", "label": "source URL", "kind": "datatype",
     "domain": ["WebContent"], "range": ["xsd:anyURI"],
     "definition": "The web address on worksafebc.com where the content is published."},
    {"name": "sectionNumber", "label": "section number", "kind": "datatype",
     "domain": ["WebContent"], "range": ["xsd:string"],
     "definition": "The official number of a legislative section, guideline or policy item, such as 4.9, G4.9 or D3-115-1."},
]

XSD_TYPES = ["xsd:string", "xsd:integer", "xsd:decimal", "xsd:boolean", "xsd:date", "xsd:dateTime", "xsd:anyURI"]


def _merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config(path: str | Path | None = None) -> dict:
    """Load config.yaml. With no explicit path, values in an optional, git-ignored
    config.local.yaml (e.g. the real crawl contact address) override it."""
    p = Path(path) if path else ROOT / "config.yaml"
    with open(p, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    local = ROOT / "config.local.yaml"
    if path is None and local.exists():
        with open(local, encoding="utf-8") as f:
            _merge(cfg, yaml.safe_load(f) or {})
    return cfg


def data_path(cfg: dict, *parts: str) -> Path:
    p = ROOT / cfg.get("data_dir", "data")
    p = p.joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def read_jsonl(path: Path) -> Iterator[dict]:
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)


def write_jsonl(path: Path, rows: Iterable[dict]) -> int:
    n = 0
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += 1
    return n
