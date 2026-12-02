# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A four-step Python pipeline that crawls worksafebc.com (HTML only) and produces a draft OWL ontology (classes and relationships, not page instances) in Turtle at `output/worksafebc-ontology.ttl`. See `README.md` for the full walkthrough. There is no test suite, linter config, or git repo.

## Commands

```bash
python -m venv .venv && source .venv/bin/activate   # a .venv already exists in the repo
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...                 # only propose_terms.py needs it

python crawl.py --limit 50          # smoke test; omit --limit for the full crawl (resumable)
python extract.py                   # prints page counts per type; check them
python propose_terms.py --dry-run   # estimate API calls/tokens first
python propose_terms.py             # --reduce-only reruns just the consolidation
python build_owl.py                 # --terms PATH --out PATH to override defaults
python export_review.py             # optional: output/worksafebc-ontology.html (pyLODE) + output/ontology-review.xlsx for expert review
```

On Windows/PowerShell use `.venv\Scripts\Activate.ps1` and `$env:ANTHROPIC_API_KEY = "sk-ant-..."` instead of the bash `source`/`export` lines above.

`crawl.py` also writes `data/skipped.jsonl` (every PDF/non-HTML URL it skipped, with a reason: `skipped_extension` or `non_html_content_type`) and logs the totals when it finishes.

Steps run in this order and communicate only through files under `data/` (`raw/*.html` → `pages.jsonl` / `quotes.jsonl` / `excluded.jsonl` → `candidates/*.json` + `terms.json` → `output/*.ttl` + `output/build_report.txt`). Every step is rerunnable; `propose_terms.py` caches each LLM answer in `data/candidates/`, so reruns only pay for unprocessed chunks.

## Architecture

- `config.yaml` drives everything: crawl scope, `extract.doc_type_rules`, sampling sizes and model for the LLM phase, and the ontology IRI/prefix. `crawl.user_agent` in `config.yaml` is a placeholder; the real contact address lives in the git-ignored `config.local.yaml`, which `load_config()` merges over `config.yaml` (never commit it, and `data/` is also git-ignored), and the ontology namespace is `https://example.org/semantica-ke/site/draft-b` (`#` suffix on `base_iri`), as given in the user's guidance.
- `common.py` holds the shared helpers (`load_config`, `data_path`, JSONL I/O) **and the fixed ontology core**: `DOC_TYPES`, `CORE_CLASSES`, `CORE_PROPERTIES`. The LLM adds domain terms around the core and never renames or removes it; `build_owl.py` writes the core first. Change the core here, not in the LLM prompts.
- Five mutually disjoint content classes under `WebContent`: `Regulation`, `QuotedRegulation`, `Guideline`, `Policy`, `GeneralSiteInformation`. Domain terms go under `DomainConcept`.
- Document typing (`extract.py`): first matching regex in `doc_type_rules` against the URL path wins; unmatched pages are `general_site_information`. Quoted regulation is detected separately: a `<blockquote>` whose lead-in matches `CITATION_RE` ("Section 4.9 of the OHS Regulation … states:"). Matches become `quotes.jsonl` rows and are *removed* from the host page text so guideline wording and legislation never mix. "PDF wrapper" pages are URLs ending in `.ashx` on the source site: `ashx` is in `crawl.skip_extensions` and `extract.py` also excludes any already-crawled `.ashx` URL (reason `pdf_wrapper_ashx`). A secondary heuristic (<150 words and a link to a PDF) still excludes other short PDF-linking pages.
- `propose_terms.py` is map-reduce: sampled pages are chunked and each chunk yields candidate classes/properties (map, cached); candidates are merged by name, ranked by frequency, and consolidated in one call with definitions, hierarchy, and domain/range (reduce). Output is constrained by `TERM_SCHEMA`.
- `build_owl.py` (rdflib) resolves all references and auto-fixes problems: unknown parent/domain/range, datatype vs object property mix-ups, cycles. Every fix is logged in `output/build_report.txt`, which is the first thing to review after a build. Multiple domain/range classes become `owl:unionOf`.
- Invariants the output must satisfy: every class has `rdfs:label`, `skos:definition`, `rdfs:subClassOf`; every relationship has label, definition, domain, and range.

## Notes

- The default model is `claude-sonnet-5-5` in `config.yaml` (`propose.model`); the env var `ANTHROPIC_MODEL` overrides it.
- Crawl scope is `/en/` only. The compensation policy manual (RSCM) chapters (`/resources/law-policy/...`, redirecting to `/en/resources/...`) are ~90-word pages whose real content is a PDF ("Download PDF" button), so they are PDF wrappers and are excluded; the manual's policy text is therefore not in the corpus. `extract.pdf_wrapper.text_patterns` catches such wrappers by their wording, because the download button is not a plain `.pdf`/`.ashx` link. Scrapy's `JOBDIR` dedupe means a rerun only fetches URLs never seen before, so new scope needs new `seeds`; pages already crawled are not re-parsed for links.
- The Workers Compensation Act is deliberately typed as `regulation` via a rule in `config.yaml`; split it into its own type there if wanted.
- After `extract.py`, inspect which URLs fell into `general_site_information` and add `doc_type_rules` as needed.
