"""Step 5 (optional) - Make the draft ontology easy for domain experts to review.

Reads output/worksafebc-ontology.ttl and writes:
  output/worksafebc-ontology.html   readable documentation (pyLODE): one self-contained page
  output/ontology-review.xlsx       review sheet: one row per class / relationship with
                                    Decision, Suggested change and Comment columns

Usage:
    python export_review.py
    python export_review.py --ttl path/to/file.ttl --outdir path/to/folder
"""
from __future__ import annotations

import argparse
import datetime as dt
import subprocess
import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from rdflib import BNode, Graph, URIRef
from rdflib.collection import Collection
from rdflib.namespace import OWL, RDF, RDFS, SKOS, XSD

from common import CORE_CLASSES, CORE_PROPERTIES, ROOT

FONT = "Arial"
DECISIONS = ["Approve", "Change", "Remove", "Unsure"]
INPUT_FILL = PatternFill("solid", fgColor="FFF9C4")      # light yellow: cells reviewers fill in
HEAD_FILL = PatternFill("solid", fgColor="1F3864")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def local(u) -> str:
    s = str(u)
    if s.startswith(str(XSD)):
        return "xsd:" + s[len(str(XSD)):]
    return s.rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def label_of(g: Graph, node) -> str:
    return str(next(g.objects(node, RDFS.label), local(node)))


def names(g: Graph, node) -> str:
    """Domain / range as text; union classes are shown as 'A or B'."""
    if isinstance(node, BNode):
        lst = next(g.objects(node, OWL.unionOf), None)
        if lst is not None:
            return " or ".join(names(g, m) for m in Collection(g, lst))
        return "(complex expression)"
    return local(node)


def class_rows(g: Graph):
    core = {c["name"] for c in CORE_CLASSES}
    classes = [c for c in g.subjects(RDF.type, OWL.Class) if isinstance(c, URIRef)]
    parent = {}
    for c in classes:
        ps = [p for p in g.objects(c, RDFS.subClassOf) if isinstance(p, URIRef) and p != OWL.Thing]
        parent[c] = ps[0] if ps else None
    children: dict = {}
    for c, p in parent.items():
        children.setdefault(p, []).append(c)
    for v in children.values():
        v.sort(key=lambda x: label_of(g, x).lower())

    rows = []

    def walk(c, path):
        here = path + [label_of(g, c)]
        rows.append({
            "name": local(c), "label": label_of(g, c),
            "definition": str(next(g.objects(c, SKOS.definition), "")),
            "parent": local(parent[c]) if parent[c] else "(top level)",
            "origin": "Core" if local(c) in core else "Proposed by model",
            "path": " > ".join(here), "level": len(path),
        })
        for k in children.get(c, []):
            walk(k, here)

    for root in children.get(None, []):
        walk(root, [])
    return rows


def property_rows(g: Graph):
    core = {p["name"] for p in CORE_PROPERTIES}
    out = []
    for kind, typ in (("object", OWL.ObjectProperty), ("datatype", OWL.DatatypeProperty)):
        for p in g.subjects(RDF.type, typ):
            out.append({
                "name": local(p), "label": label_of(g, p), "kind": kind,
                "definition": str(next(g.objects(p, SKOS.definition), "")),
                "domain": ", ".join(names(g, d) for d in g.objects(p, RDFS.domain)),
                "range": ", ".join(names(g, r) for r in g.objects(p, RDFS.range)),
                "origin": "Core" if local(p) in core else "Proposed by model",
            })
    out.sort(key=lambda r: (r["kind"], r["label"].lower()))
    return out


def style_header(ws, ncols):
    for c in range(1, ncols + 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(name=FONT, bold=True, color="FFFFFF")
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        cell.border = BORDER
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "C2"


def build_sheet(wb, title, headers, widths, rows, keys, input_cols, level_key=None):
    ws = wb.create_sheet(title)
    ws.append(headers)
    style_header(ws, len(headers))
    for i, r in enumerate(rows, start=2):
        for j, k in enumerate(keys, start=1):
            cell = ws.cell(row=i, column=j, value=r[k] if k else None)
            cell.font = Font(name=FONT, size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=True,
                                       indent=(r[level_key] if level_key and j == 2 else 0))
            cell.border = BORDER
        for j in input_cols:
            ws.cell(row=i, column=j).fill = INPUT_FILL
    for j, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(j)].width = w
    last = len(rows) + 1
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last}"
    dv = DataValidation(type="list", formula1='"' + ",".join(DECISIONS) + '"', allow_blank=True,
                        showErrorMessage=True, errorTitle="Decision",
                        error="Pick one of: " + ", ".join(DECISIONS))
    ws.add_data_validation(dv)
    dv.add(f"{get_column_letter(input_cols[0])}2:{get_column_letter(input_cols[0])}{last}")
    return ws, last


def readme_sheet(wb, ttl_name, n_cls, n_prop, cls_last, prop_last):
    ws = wb.active
    ws.title = "Read me"
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 26
    for col in "BCDE":
        ws.column_dimensions[col].width = 30

    def put(cell, value, bold=False, size=10, fill=None, wrap=True, color="000000"):
        c = ws[cell]
        c.value = value
        c.font = Font(name=FONT, size=size, bold=bold, color=color)
        c.alignment = Alignment(vertical="top", wrap_text=wrap)
        if fill:
            c.fill = fill
        return c

    put("A1", "WorkSafeBC website ontology (draft): expert review", bold=True, size=14, wrap=False)
    put("A2", f"Source: {ttl_name}. Generated {dt.date.today().isoformat()}. "
              "Terms were proposed by a language model from worksafebc.com HTML pages (PDFs excluded) "
              "and have not yet been validated by experts.")
    ws.merge_cells("A2:E2")
    ws.row_dimensions[2].height = 42

    put("A4", "How to review", bold=True, size=11)
    steps = [
        "1. Open the Classes sheet (things the website talks about) and the Relationships sheet (how they connect).",
        "2. For each row, read the Definition and check the Parent (classes) or Domain and Range (relationships).",
        "3. Fill ONLY the yellow cells: pick a Decision, and if it is not Approve, write the fix in Suggested change and why in Comment.",
        "4. Use the filters in the header row to focus, e.g. only rows with no Decision yet.",
    ]
    for i, s in enumerate(steps, start=5):
        put(f"A{i}", s)
        ws.merge_cells(f"A{i}:E{i}")
        ws.row_dimensions[i].height = 28

    put("A10", "Decisions", bold=True, size=11)
    meaning = [("Approve", "Name, definition and place in the hierarchy are right."),
               ("Change", "Keep it, but something needs fixing (say what in Suggested change)."),
               ("Remove", "Should not be in the ontology (say why in Comment)."),
               ("Unsure", "Need someone else to look at it.")]
    for i, (d, m) in enumerate(meaning, start=11):
        put(f"A{i}", d, bold=True)
        put(f"B{i}", m)
        ws.merge_cells(f"B{i}:E{i}")

    put("A16", "Example (do not copy into the other sheets)", bold=True, size=11)
    for j, h in enumerate(["Term", "Decision", "Suggested change", "Comment"]):
        c = ws.cell(row=17, column=1 + j, value=h)
        c.font = Font(name=FONT, bold=True, color="FFFFFF")
        c.fill = HEAD_FILL
    ex = ["Hazard", "Change", "Limit the definition to sources of harm in the workplace.",
          "As written it also covers hazards outside work."]
    for j, v in enumerate(ex):
        c = ws.cell(row=18, column=1 + j, value=v)
        c.font = Font(name=FONT, size=10)
        c.alignment = Alignment(wrap_text=True, vertical="top")
        if j > 0:
            c.fill = INPUT_FILL
    ws.row_dimensions[18].height = 42

    put("A20", "Progress (updates as you fill the sheets)", bold=True, size=11)
    for j, h in enumerate(["", "Classes", "Relationships"]):
        c = ws.cell(row=21, column=1 + j, value=h)
        c.font = Font(name=FONT, bold=True, color="FFFFFF")
        c.fill = HEAD_FILL
    cr, pr = f"Classes!G2:G{cls_last}", f"Relationships!H2:H{prop_last}"
    lines = [
        ("Total terms", f"=COUNTA(Classes!A2:A{cls_last})", f"=COUNTA(Relationships!A2:A{prop_last})"),
        ("Reviewed", f"=COUNTA({cr})", f"=COUNTA({pr})"),
        ("Approve", f'=COUNTIF({cr},"Approve")', f'=COUNTIF({pr},"Approve")'),
        ("Change", f'=COUNTIF({cr},"Change")', f'=COUNTIF({pr},"Change")'),
        ("Remove", f'=COUNTIF({cr},"Remove")', f'=COUNTIF({pr},"Remove")'),
        ("Unsure", f'=COUNTIF({cr},"Unsure")', f'=COUNTIF({pr},"Unsure")'),
        ("% reviewed", "=IFERROR(B23/B22,0)", "=IFERROR(C23/C22,0)"),
    ]
    for i, (name, f1, f2) in enumerate(lines, start=22):
        put(f"A{i}", name, bold=(name == "Total terms"))
        for col, f in (("B", f1), ("C", f2)):
            c = ws[f"{col}{i}"]
            c.value = f
            c.font = Font(name=FONT, size=10)
            c.number_format = "0%" if name == "% reviewed" else "0"
            c.alignment = Alignment(horizontal="right")
    wb.calculation.fullCalcOnLoad = True      # no cached values: make Excel/LibreOffice compute on open


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ttl", default=str(ROOT / "output" / "worksafebc-ontology.ttl"))
    ap.add_argument("--outdir", default=str(ROOT / "output"))
    args = ap.parse_args()
    ttl, out = Path(args.ttl), Path(args.outdir)
    if not ttl.exists():
        raise SystemExit(f"{ttl} not found. Run build_owl.py first.")
    out.mkdir(parents=True, exist_ok=True)

    html = out / "worksafebc-ontology.html"
    subprocess.run([sys.executable, "-m", "pylode", str(ttl), "-o", str(html), "-c", "true"], check=True)

    g = Graph()
    g.parse(ttl)
    crows, prows = class_rows(g), property_rows(g)

    wb = Workbook()
    _, cls_last = build_sheet(
        wb, "Classes",
        ["Term", "Label (indented by depth)", "Definition", "Parent", "Origin", "Path from top",
         "Decision", "Suggested change", "Comment"],
        [24, 34, 60, 22, 18, 50, 14, 40, 40], crows,
        ["name", "label", "definition", "parent", "origin", "path", None, None, None],
        input_cols=[7, 8, 9], level_key="level")
    _, prop_last = build_sheet(
        wb, "Relationships",
        ["Term", "Label", "Type", "Definition", "Domain (from)", "Range (to)", "Origin",
         "Decision", "Suggested change", "Comment"],
        [24, 28, 11, 60, 26, 26, 18, 14, 40, 40], prows,
        ["name", "label", "kind", "definition", "domain", "range", "origin", None, None, None],
        input_cols=[8, 9, 10])
    readme_sheet(wb, ttl.name, len(crows), len(prows), cls_last, prop_last)
    wb.move_sheet("Read me", offset=-2)
    xlsx = out / "ontology-review.xlsx"
    wb.save(xlsx)
    print(f"Wrote {html}\nWrote {xlsx}  ({len(crows)} classes, {len(prows)} relationships)")


if __name__ == "__main__":
    main()
