"""Step 4 - Build the OWL ontology and save it as Turtle.

Reads data/terms.json (from propose_terms.py), adds the fixed core classes and
relationships, checks every reference, and writes output/worksafebc-ontology.ttl.

Every class gets: owl:Class, rdfs:label, skos:definition, rdfs:subClassOf.
Every relationship gets: owl:ObjectProperty or owl:DatatypeProperty,
rdfs:label, skos:definition, rdfs:domain, rdfs:range (a union class when more
than one class is given).

Problems that were auto-fixed (unknown parent, unknown domain or range,
datatype/object mix-ups, cycles) are listed in output/build_report.txt.

Usage:
    python build_owl.py
    python build_owl.py --terms path/to/terms.json --out path/to/file.ttl
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path

from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.collection import Collection
from rdflib.namespace import DCTERMS, OWL, RDF, RDFS, SKOS, XSD

from common import CORE_CLASSES, CORE_PROPERTIES, ROOT, XSD_TYPES, data_path, load_config

XSD_MAP = {t: XSD[t.split(":")[1]] for t in XSD_TYPES}


def upper_camel(s: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", s.strip())
    out = "".join(p[:1].upper() + p[1:] for p in parts if p)
    return out if out and out[0].isalpha() else f"C{out}"


def lower_camel(s: str) -> str:
    u = upper_camel(s)
    return u[:1].lower() + u[1:]


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


class Builder:
    def __init__(self, cfg: dict):
        o = cfg["ontology"]
        self.cfg = cfg
        self.ns = Namespace(o["base_iri"])
        self.g = Graph()
        self.g.bind(o.get("prefix", "wsbc"), self.ns)
        for p, n in [("owl", OWL), ("rdfs", RDFS), ("skos", SKOS), ("xsd", XSD), ("dcterms", DCTERMS)]:
            self.g.bind(p, n)
        self.report: list[str] = []
        self.classes: dict[str, dict] = {}     # norm key -> class dict (name, label, definition, parent)
        self.props: dict[str, dict] = {}

    # ------------------------------------------------ collect
    def add_classes(self, items, core=False):
        for c in items:
            name = upper_camel(c.get("name") or c.get("label", ""))
            k = norm(name)
            if not k:
                continue
            if k in self.classes:
                if not core and not self.classes[k].get("core"):
                    self.report.append(f"duplicate class {name}: kept first definition")
                continue
            self.classes[k] = {"name": name, "label": (c.get("label") or name).strip(),
                               "definition": (c.get("definition") or "").strip(),
                               "parent": c.get("parent"), "core": core}
        # Allow lookup by label too (e.g. parent given as "Control measure").
        self.label_index = {norm(v["label"]): k for k, v in self.classes.items()}

    def add_props(self, items, core=False):
        for p in items:
            name = lower_camel(p.get("name") or p.get("label", ""))
            k = norm(name)
            if not k:
                continue
            if k in self.props or k in self.classes:
                if not core:
                    self.report.append(f"duplicate or clashing property {name}: skipped")
                continue
            self.props[k] = {"name": name, "label": (p.get("label") or name).strip(),
                             "definition": (p.get("definition") or "").strip(),
                             "kind": p.get("kind", "object"),
                             "domain": list(p.get("domain") or []),
                             "range": list(p.get("range") or []), "core": core}

    def resolve_class(self, ref) -> str | None:
        if not ref:
            return None
        k = norm(ref)
        if k in self.classes:
            return k
        return self.label_index.get(k)

    # ------------------------------------------------ validate
    def validate(self):
        for k, c in self.classes.items():
            if c["core"]:
                continue
            if not c["definition"]:
                c["definition"] = f"A {c['label']} as referred to on worksafebc.com."
                self.report.append(f"class {c['name']}: no definition supplied; placeholder added (review)")
            pk = self.resolve_class(c["parent"])
            if pk is None or pk == k:
                self.report.append(f"class {c['name']}: parent '{c['parent']}' unknown; set to DomainConcept")
                pk = "domainconcept"
            c["parent_key"] = pk
        for c in self.classes.values():
            if c["core"]:
                c["parent_key"] = norm(c["parent"]) if c["parent"] else None

        # break parent cycles
        for k, c in self.classes.items():
            seen, cur = {k}, c.get("parent_key")
            while cur:
                if cur in seen:
                    self.report.append(f"class {c['name']}: parent cycle broken; set to DomainConcept")
                    c["parent_key"] = "domainconcept"
                    break
                seen.add(cur)
                cur = self.classes[cur].get("parent_key")

        for p in self.props.values():
            if not p["definition"]:
                p["definition"] = f"Relates things by '{p['label']}'."
                self.report.append(f"property {p['name']}: no definition supplied; placeholder added (review)")
            rng_xsd = [r for r in p["range"] if r in XSD_MAP]
            rng_cls = [r for r in p["range"] if self.resolve_class(r)]
            if p["kind"] == "datatype" and not rng_xsd and rng_cls:
                p["kind"] = "object"
                self.report.append(f"property {p['name']}: range is a class; changed to object property")
            if p["kind"] == "object" and rng_xsd and not rng_cls:
                p["kind"] = "datatype"
                self.report.append(f"property {p['name']}: range is a datatype; changed to datatype property")

            dom = []
            for d in p["domain"]:
                dk = self.resolve_class(d)
                if dk:
                    dom.append(dk)
                else:
                    self.report.append(f"property {p['name']}: domain '{d}' unknown; dropped")
            if not dom:
                dom = ["domainconcept"]
                self.report.append(f"property {p['name']}: no valid domain; set to DomainConcept (review)")
            p["domain_keys"] = sorted(set(dom))

            if p["kind"] == "datatype":
                p["range_xsd"] = rng_xsd[0] if rng_xsd else "xsd:string"
                if not rng_xsd:
                    self.report.append(f"property {p['name']}: no valid datatype range; set to xsd:string")
                if len(rng_xsd) > 1:
                    self.report.append(f"property {p['name']}: several datatype ranges; kept {rng_xsd[0]}")
            else:
                rk = [self.resolve_class(r) for r in p["range"]]
                bad = [r for r, x in zip(p["range"], rk) if not x]
                for b in bad:
                    self.report.append(f"property {p['name']}: range '{b}' unknown; dropped")
                rk = sorted({x for x in rk if x})
                if not rk:
                    rk = ["domainconcept"]
                    self.report.append(f"property {p['name']}: no valid range; set to DomainConcept (review)")
                p["range_keys"] = rk

    # ------------------------------------------------ emit
    def iri(self, key: str) -> URIRef:
        obj = self.classes.get(key) or self.props.get(key)
        return self.ns[obj["name"]]

    def class_expr(self, keys: list[str]):
        if len(keys) == 1:
            return self.iri(keys[0])
        node = BNode()
        self.g.add((node, RDF.type, OWL.Class))
        lst = BNode()
        Collection(self.g, lst, [self.iri(k) for k in keys])
        self.g.add((node, OWL.unionOf, lst))
        return node

    def emit(self):
        g, o = self.g, self.cfg["ontology"]
        ont = URIRef(o["ontology_iri"])
        g.add((ont, RDF.type, OWL.Ontology))
        g.add((ont, DCTERMS.title, Literal(o["title"], lang="en")))
        g.add((ont, RDFS.label, Literal(o["title"], lang="en")))
        g.add((ont, OWL.versionInfo, Literal(o["version"])))
        g.add((ont, DCTERMS.created, Literal(dt.date.today().isoformat(), datatype=XSD.date)))
        g.add((ont, DCTERMS.source, URIRef("https://www.worksafebc.com/")))
        g.add((ont, RDFS.comment, Literal(
            "Draft ontology derived from the HTML content of worksafebc.com (PDFs and PDF wrapper pages excluded). "
            "Keeps regulations, quoted regulations, guidelines, policies and general site information as distinct classes. "
            "Terms were proposed by a language model and need expert review.", lang="en")))

        for k, c in self.classes.items():
            s = self.iri(k)
            g.add((s, RDF.type, OWL.Class))
            g.add((s, RDFS.label, Literal(c["label"], lang="en")))
            g.add((s, SKOS.definition, Literal(c["definition"], lang="en")))
            g.add((s, RDFS.isDefinedBy, ont))
            if c.get("parent_key"):
                g.add((s, RDFS.subClassOf, self.iri(c["parent_key"])))
            else:
                g.add((s, RDFS.subClassOf, OWL.Thing))      # top-level classes still get a superclass

        for k, p in self.props.items():
            s = self.iri(k)
            g.add((s, RDF.type, OWL.ObjectProperty if p["kind"] == "object" else OWL.DatatypeProperty))
            g.add((s, RDFS.label, Literal(p["label"], lang="en")))
            g.add((s, SKOS.definition, Literal(p["definition"], lang="en")))
            g.add((s, RDFS.isDefinedBy, ont))
            g.add((s, RDFS.domain, self.class_expr(p["domain_keys"])))
            if p["kind"] == "object":
                g.add((s, RDFS.range, self.class_expr(p["range_keys"])))
            else:
                g.add((s, RDFS.range, XSD_MAP[p["range_xsd"]]))

        # The five document types are mutually exclusive, and documents are not domain concepts.
        doc = ["regulation", "quotedregulation", "guideline", "policy", "generalsiteinformation"]
        node = BNode()
        g.add((node, RDF.type, OWL.AllDisjointClasses))
        lst = BNode()
        Collection(g, lst, [self.iri(k) for k in doc])
        g.add((node, OWL.members, lst))
        g.add((self.iri("webcontent"), OWL.disjointWith, self.iri("domainconcept")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--terms", default=None, help="default: data/terms.json")
    ap.add_argument("--out", default=None, help="default: output/worksafebc-ontology.ttl")
    args = ap.parse_args()
    cfg = load_config(args.config)

    terms_path = Path(args.terms) if args.terms else data_path(cfg, "terms.json")
    if not terms_path.exists():
        raise SystemExit(f"{terms_path} not found. Run propose_terms.py first.")
    terms = json.loads(terms_path.read_text(encoding="utf-8"))

    b = Builder(cfg)
    b.add_classes(CORE_CLASSES, core=True)
    b.add_classes(terms.get("classes", []))
    b.add_props(CORE_PROPERTIES, core=True)
    b.add_props(terms.get("properties", []))
    b.validate()
    b.emit()

    out = Path(args.out) if args.out else ROOT / "output" / "worksafebc-ontology.ttl"
    out.parent.mkdir(parents=True, exist_ok=True)
    b.g.serialize(destination=str(out), format="turtle")

    report = out.parent / "build_report.txt"
    report.write_text("\n".join(b.report) + ("\n" if b.report else "No issues.\n"), encoding="utf-8")

    n_obj = sum(1 for p in b.props.values() if p["kind"] == "object")
    print(f"Wrote {out}")
    print(f"  {len(b.classes)} classes, {n_obj} object properties, {len(b.props) - n_obj} datatype properties, "
          f"{len(b.g)} triples")
    print(f"  {len(b.report)} auto-fixes listed in {report}")


if __name__ == "__main__":
    main()
