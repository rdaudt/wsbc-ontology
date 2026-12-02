"""Step 3 - Propose ontology terms with an LLM (Anthropic API).

Phase A (map): samples pages of each document type, splits them into chunks,
and asks the model which classes and relationships each chunk evidences.
Every answer is cached in data/candidates/ so a rerun skips finished chunks.

Phase B (reduce): merges the candidates by name, ranks them by how often they
were proposed, and makes one consolidation call that returns the final term
list - each class with a label, definition and parent; each relationship with
a label, definition, domain and range - written to data/terms.json.

Requires ANTHROPIC_API_KEY in the environment.

Usage:
    python propose_terms.py --dry-run    # show how many API calls it would make
    python propose_terms.py
    python propose_terms.py --reduce-only  # rerun only the consolidation
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

from common import (CORE_CLASSES, CORE_PROPERTIES, XSD_TYPES, data_path,
                    load_config, read_jsonl)

# ---------------------------------------------------------------- schema
TERM_SCHEMA = {
    "type": "object",
    "properties": {
        "classes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "UpperCamelCase identifier, singular noun, e.g. FallProtectionSystem"},
                    "label": {"type": "string", "description": "Readable label in lower case except proper nouns, e.g. 'fall protection system'"},
                    "definition": {"type": "string", "description": "One-sentence definition in the WorkSafeBC context, max 35 words"},
                    "parent": {"type": "string", "description": "Name of the parent class: a core class or another class in this answer"},
                },
                "required": ["name", "label", "definition", "parent"],
            },
        },
        "properties": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "lowerCamelCase verb phrase, e.g. requiresControl"},
                    "label": {"type": "string", "description": "Readable label, e.g. 'requires control'"},
                    "definition": {"type": "string", "description": "One-sentence definition, max 35 words"},
                    "kind": {"type": "string", "enum": ["object", "datatype"]},
                    "domain": {"type": "array", "items": {"type": "string"}, "description": "Class name(s) the subject belongs to"},
                    "range": {"type": "array", "items": {"type": "string"}, "description": "Class name(s) for object properties; one xsd type for datatype properties"},
                },
                "required": ["name", "label", "definition", "kind", "domain", "range"],
            },
        },
    },
    "required": ["classes", "properties"],
}

TOOL = {
    "name": "record_terms",
    "description": "Record ontology classes and relationships.",
    "input_schema": TERM_SCHEMA,
}


def core_block() -> str:
    lines = ["Core classes (fixed; reuse them, do not redefine them):"]
    for c in CORE_CLASSES:
        lines.append(f"- {c['name']} (parent: {c['parent'] or 'none'}): {c['definition']}")
    lines.append("Core relationships (fixed):")
    for p in CORE_PROPERTIES:
        lines.append(f"- {p['name']} ({'|'.join(p['domain'])} -> {'|'.join(p['range'])}): {p['definition']}")
    lines.append("Allowed datatype ranges: " + ", ".join(XSD_TYPES))
    return "\n".join(lines)


MAP_SYSTEM = f"""You are an ontology engineer drafting an OWL ontology for the content of worksafebc.com,
the website of WorkSafeBC (British Columbia's workers' compensation and occupational health and safety agency).

{core_block()}

Rules:
- Propose only terms the text actually evidences. Prefer general, reusable concepts
  (e.g. Hazard, Employer, ConfinedSpace, ExposureLimit, Claim) over one-off specifics
  (no individual section numbers, product names, or people).
- Real-world concepts descend from DomainConcept (directly or via another proposed class).
  Only kinds of document or passage descend from WebContent or its subclasses.
- Keep regulations, quoted regulations, guidelines, policies and general site information distinct;
  never merge them or make one a subclass of another.
- Every relationship needs a domain and a range. Use only core class names, names of classes you
  propose in the same answer, or (for datatype properties) one allowed xsd type.
- Definitions: one sentence, no circularity (don't define a term with its own label).
- Return 0-15 classes and 0-10 relationships per text. Return empty lists if nothing new is evidenced.
Always answer by calling record_terms."""

REDUCE_SYSTEM = f"""You are an ontology engineer consolidating candidate terms into one coherent draft OWL ontology
for the content of worksafebc.com.

{core_block()}

You receive candidate classes and relationships proposed from many pages, with how often each was proposed.
Produce the final list:
- Merge synonyms and near-duplicates into one term; pick the clearest name and label.
- Build a sensible class hierarchy under DomainConcept (aim for 2-4 levels, a handful of top-level groupings
  such as Hazard, Person or Role, Organization, Equipment, Workplace, Activity, Control Measure, Claim or Benefit,
  Legal Obligation - but follow the evidence).
- Keep the five document classes distinct; you may add subclasses under them (e.g. kinds of policy) if evidenced.
- Write a fresh, precise one-sentence definition for every term.
- Every relationship has a domain and a range that name classes in your final list, core classes, or one
  allowed xsd type for datatype properties. Prefer the most specific class that is still correct for all uses.
- Do NOT repeat the core classes or core relationships in your output; they are added automatically.
- Drop rare, vague or overly specific candidates.
Always answer by calling record_terms."""


# ---------------------------------------------------------------- helpers
def chunk(text: str, size: int) -> list[str]:
    paras = re.split(r"\n\s*\n|\n", text)
    out, cur = [], ""
    for p in paras:
        if len(cur) + len(p) + 1 > size and cur:
            out.append(cur)
            cur = ""
        cur += p + "\n"
        while len(cur) > size:                       # very long paragraph
            out.append(cur[:size])
            cur = cur[size:]
    if cur.strip():
        out.append(cur)
    return out


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def call_tool(client, model: str, system: str, user: str, max_tokens: int) -> dict:
    with client.messages.stream(
        model=model,
        max_tokens=max_tokens,
        system=system,
        tools=[TOOL],
        # Forcing a tool ({"type": "tool"} / "any") is rejected by some newer models;
        # the system prompts already tell the model to answer by calling record_terms.
        tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": user}],
    ) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason == "max_tokens":
        print("  warning: response hit max_tokens; output may be incomplete", file=sys.stderr)
    for block in msg.content:
        if block.type == "tool_use":
            return block.input
    # No tool call: treat as a failure so it is not cached as "no terms" and a rerun retries it.
    raise RuntimeError("model did not call record_terms (stop_reason=%s)" % msg.stop_reason)


# ---------------------------------------------------------------- phase A
def build_jobs(cfg: dict) -> list[dict]:
    pc = cfg["propose"]
    pages_path = data_path(cfg, "pages.jsonl")
    if not pages_path.exists():
        raise SystemExit("No pages.jsonl found. Run extract.py first.")
    by_type = defaultdict(list)
    for p in read_jsonl(pages_path):
        by_type[p["doc_type"]].append(p)

    rng = random.Random(42)
    jobs = []
    for doc_type, pages in sorted(by_type.items()):
        n = pc["sample_pages_per_type"].get(doc_type, 20)
        # Prefer substantive pages, then sample.
        pages = sorted(pages, key=lambda p: -p["words"])
        pool = pages[: max(n * 3, n)]
        sample = pool if len(pool) <= n else rng.sample(pool, n)
        for p in sample:
            for i, c in enumerate(chunk(p["text"], pc["chunk_chars"])[: pc["max_chunks_per_page"]]):
                key = hashlib.sha1(f"{p['url']}#{i}#{len(c)}".encode()).hexdigest()
                jobs.append({"key": key, "url": p["url"], "title": p["title"],
                             "doc_type": doc_type, "chunk": c})
    return jobs


def run_map(cfg, client, model, jobs, workers):
    cache_dir = data_path(cfg, "candidates", "x").parent
    todo = [j for j in jobs if not (cache_dir / f"{j['key']}.json").exists()]
    print(f"Map phase: {len(jobs)} chunks, {len(jobs) - len(todo)} cached, {len(todo)} to call.")

    def work(j):
        user = (f"Document type: {j['doc_type']}\nTitle: {j['title']}\nURL: {j['url']}\n\n"
                f"Text:\n<<<\n{j['chunk']}\n>>>")
        out = call_tool(client, model, MAP_SYSTEM, user, max_tokens=4000)
        out["_source"] = {"url": j["url"], "doc_type": j["doc_type"]}
        (cache_dir / f"{j['key']}.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        return j["url"]

    done = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(work, j) for j in todo]
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as e:                       # keep going; rerun picks up failures
                failed += 1
                print(f"  chunk failed: {e}", file=sys.stderr)
            done += 1
            if done == 10 and failed == 10:              # systematic error (bad model/key/params): stop early
                ex.shutdown(wait=False, cancel_futures=True)
                raise SystemExit("The first 10 chunks all failed; stopping. Fix the error above and rerun.")
            if done % 10 == 0 or done == len(todo):
                print(f"  {done}/{len(todo)}")


# ---------------------------------------------------------------- phase B
def aggregate(cfg) -> tuple[list[dict], list[dict]]:
    cache_dir = data_path(cfg, "candidates", "x").parent
    core = {norm(c["name"]) for c in CORE_CLASSES} | {norm(p["name"]) for p in CORE_PROPERTIES}
    classes, props = {}, {}
    for f in cache_dir.glob("*.json"):
        d = json.loads(f.read_text(encoding="utf-8"))
        dt = d.get("_source", {}).get("doc_type", "?")
        for c in d.get("classes", []):
            k = norm(c.get("name", ""))
            if not k or k in core:
                continue
            e = classes.setdefault(k, {"name": c["name"], "label": c.get("label", ""), "count": 0,
                                       "definitions": [], "parents": Counter(), "doc_types": Counter()})
            e["count"] += 1
            e["parents"][c.get("parent", "")] += 1
            e["doc_types"][dt] += 1
            if len(e["definitions"]) < 2 and c.get("definition"):
                e["definitions"].append(c["definition"])
        for p in d.get("properties", []):
            k = norm(p.get("name", ""))
            if not k or k in core:
                continue
            e = props.setdefault(k, {"name": p["name"], "label": p.get("label", ""), "kind": p.get("kind", "object"),
                                     "count": 0, "definitions": [], "domains": Counter(), "ranges": Counter()})
            e["count"] += 1
            for x in p.get("domain", []):
                e["domains"][x] += 1
            for x in p.get("range", []):
                e["ranges"][x] += 1
            if len(e["definitions"]) < 2 and p.get("definition"):
                e["definitions"].append(p["definition"])
    cl = sorted(classes.values(), key=lambda e: -e["count"])
    pr = sorted(props.values(), key=lambda e: -e["count"])
    return cl, pr


def run_reduce(cfg, client, model):
    pc = cfg["propose"]
    cl, pr = aggregate(cfg)
    if not cl and not pr:
        raise SystemExit("No candidates found. Run the map phase first.")
    cl = cl[: pc["max_candidate_classes"]]
    pr = pr[: pc["max_candidate_properties"]]
    print(f"Reduce phase: {len(cl)} candidate classes, {len(pr)} candidate relationships.")

    lines = ["CANDIDATE CLASSES (name | label | times proposed | usual parents | doc types | sample definition):"]
    for e in cl:
        lines.append(f"- {e['name']} | {e['label']} | {e['count']} | "
                     f"{', '.join(k for k, _ in e['parents'].most_common(2))} | "
                     f"{', '.join(k for k, _ in e['doc_types'].most_common(3))} | {e['definitions'][0] if e['definitions'] else ''}")
    lines.append("\nCANDIDATE RELATIONSHIPS (name | kind | times proposed | domains | ranges | sample definition):")
    for e in pr:
        lines.append(f"- {e['name']} | {e['kind']} | {e['count']} | "
                     f"{', '.join(k for k, _ in e['domains'].most_common(3))} | "
                     f"{', '.join(k for k, _ in e['ranges'].most_common(3))} | {e['definitions'][0] if e['definitions'] else ''}")
    lines.append(f"\nTarget: about {pc['target_classes']} classes and {pc['target_properties']} relationships.")

    out = call_tool(client, model, REDUCE_SYSTEM, "\n".join(lines), max_tokens=32000)
    out_path = data_path(cfg, "terms.json")
    out_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {len(out.get('classes', []))} classes and {len(out.get('properties', []))} relationships to {out_path}")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--dry-run", action="store_true", help="count chunks and exit")
    ap.add_argument("--reduce-only", action="store_true", help="skip the map phase")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    cfg = load_config(args.config)
    model = os.environ.get("ANTHROPIC_MODEL", cfg["propose"]["model"])

    if args.dry_run:
        jobs = build_jobs(cfg)
        per = Counter(j["doc_type"] for j in jobs)
        chars = sum(len(j["chunk"]) for j in jobs)
        print(f"Would send {len(jobs)} chunks ({chars:,} characters, about {chars // 4:,} input tokens) "
              f"plus 1 consolidation call, using {model}.")
        print("Chunks per type: " + ", ".join(f"{k}={v}" for k, v in sorted(per.items())))
        return

    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Set ANTHROPIC_API_KEY first.")
    import anthropic
    client = anthropic.Anthropic(max_retries=5)

    if not args.reduce_only:
        run_map(cfg, client, model, build_jobs(cfg), args.workers)
    run_reduce(cfg, client, model)


if __name__ == "__main__":
    main()
