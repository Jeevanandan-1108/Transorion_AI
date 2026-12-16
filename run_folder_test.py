"""Run every PDF inside ONE folder through the real extraction + validation
pipeline (the exact same code path as a live API/queue run) and save each
result's JSON -- plus a copy of the source PDF right next to it, same name,
one PDF to one JSON -- grouped under that folder's own name, so one test
batch never overwrites or mixes with another:

    results/validation_success/<FOLDER NAME>/<file>.json
    results/validation_success/<FOLDER NAME>/<file>.pdf
    results/validation_failed/<FOLDER NAME>/<file>.json
    results/validation_failed/<FOLDER NAME>/<file>.pdf

Also builds an Excel report inside the reports/ folder (created if it
doesn't exist yet):
    reports/<FOLDER NAME>_Validation_Report.xlsx
with a "Summary" tab (one row per file) and an "All Findings" tab (every
individual validation error/warning).

====================================================================
HOW TO USE -- plug in / plug out: only FOLDER_TO_TEST below ever needs
to change.
====================================================================
    1. Edit FOLDER_TO_TEST to the folder you want to test.
    2. Run:
           ./.venv/Scripts/python.exe run_folder_test.py
       (PYTHONIOENCODING=utf-8 should be set first on Windows -- see
       Documentation_medha.txt -- so the "|" column markers print cleanly.)

   You can also skip editing the file and pass the folder as an argument
   instead, which overrides FOLDER_TO_TEST for that one run:
           ./.venv/Scripts/python.exe run_folder_test.py "D:\\path\\to\\folder"
           ./.venv/Scripts/python.exe run_folder_test.py "D:\\path\\to\\folder" --type import

   The shipment type (export/import) is normally figured out automatically
   from the folder path itself (whichever of "EXPORT"/"IMPORT" appears in
   it, matching this project's own FILES/EXPORT, FILES/IMPORT convention)
   -- SHIPMENT_TYPE_OVERRIDE below or --type on the command line forces a
   specific one instead, for a folder whose path doesn't say either way.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import api
from invoice_extractor.concurrency import configure_cpu_pool, default_pdf_workers, shutdown_cpu_pool
from invoice_extractor.schema.schema import load_template_schema
from invoice_extractor.schema.templates_config import TEMPLATE_PATH

# ======================================================================
# EDIT THIS to test a different folder. Everything else below stays the
# same -- that is the whole point of this script.
# ======================================================================
FOLDER_TO_TEST = (
    r"D:\Jeeva\Projects\Transorian-langraph-uv\FILES\EXPORT\HETERO\HETERO"
)

# Leave as None to auto-infer "export"/"import" from the folder path above;
# set to "export", "import", or any other known template name to force it.
SHIPMENT_TYPE_OVERRIDE: str | None = None

DOC_CONCURRENCY = 4  # how many files of this folder to process at once


def _infer_shipment_type(folder: Path) -> str | None:
    parts_upper = {p.upper() for p in folder.parts}
    if "EXPORT" in parts_upper:
        return "export"
    if "IMPORT" in parts_upper:
        return "import"
    return None  # unknown -- let the pipeline auto-detect per file


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?", default=FOLDER_TO_TEST, help="Folder of PDFs to test (overrides FOLDER_TO_TEST)")
    p.add_argument("--type", dest="shipment_type", default=None, help="export/import/... (overrides auto-inference)")
    p.add_argument("--model", default=api.DEFAULT_MODEL)
    p.add_argument("--concurrency", type=int, default=DOC_CONCURRENCY)
    return p.parse_args()


def _save_result(result: dict, batch_name: str, used: set[str], pdf: Path | None = None) -> Path:
    """Same shape api._save_result uses, but grouped by this folder's own
    name (batch_name) instead of a new subfolder per file -- so a whole
    test run lands together and a re-run of the SAME folder is easy to
    find, while a name collision between two files still never overwrites
    (the usual _2, _3... suffix). When `pdf` is given, a copy of it is
    saved right next to the JSON under the SAME name (one PDF, one JSON,
    paired) -- api._save_result has no `pdf` to copy (its source is a temp
    upload already gone by the time it runs), so this is this script's own
    addition, not shared with the live API path."""
    subdir = "validation_success" if (result.get("validation") or {}).get("valid") else "validation_failed"
    folder = api.SAVE_DIR / subdir / batch_name
    folder.mkdir(parents=True, exist_ok=True)
    stem = Path(str(result.get("source_file") or "unnamed")).stem or "unnamed"
    name, n = stem, 1
    key = f"{subdir}/{batch_name}/{name}".lower()
    while key in used:
        n += 1
        name = f"{stem}_{n}"
        key = f"{subdir}/{batch_name}/{name}".lower()
    used.add(key)
    path = folder / f"{name}.json"
    path.write_text(json.dumps(api.apply_output_shape(result), indent=2, ensure_ascii=False), encoding="utf-8")
    if pdf is not None:
        shutil.copy2(pdf, folder / f"{name}{pdf.suffix}")
    return path


async def _run(folder: Path, shipment_type: str | None, model: str, concurrency: int) -> list[dict]:
    for st, p in TEMPLATE_PATH.items():
        api._schemas[st] = load_template_schema(p)
    configure_cpu_pool(default_pdf_workers())

    pdfs = sorted(p for p in folder.rglob("*") if p.suffix.lower() == ".pdf")
    print(f"{len(pdfs)} PDF(s) found under: {folder}", flush=True)
    print(f"shipment type: {shipment_type or 'auto-detect per file'}", flush=True)
    if not pdfs:
        shutdown_cpu_pool()
        return []

    batch_name = folder.name
    used: set[str] = set()
    sem = asyncio.Semaphore(concurrency)
    results: list[dict | None] = [None] * len(pdfs)

    async def one(i: int, pdf: Path) -> None:
        async with sem:
            t0 = time.perf_counter()
            try:
                result = await api._process_pdf(str(pdf), pdf.name, model, shipment_type, force_ocr=None)
            except Exception as e:
                result = {
                    "source_file": pdf.name, "is_invoice": None,
                    "error": str(getattr(e, "detail", e)),
                    "header": {}, "sheets": {}, "warnings": [],
                    "validation": {"valid": False, "status": "ERROR", "errors": [], "warnings": []},
                }
            dt = time.perf_counter() - t0
            out_path = _save_result(result, batch_name, used, pdf=pdf)
            status = (result.get("validation") or {}).get("status", "ERROR")
            print(f"[{i + 1}/{len(pdfs)}] {pdf.name} -> {status} ({dt:.1f}s) -> {out_path}", flush=True)
            results[i] = result

    await asyncio.gather(*(one(i, pdf) for i, pdf in enumerate(pdfs)))
    shutdown_cpu_pool()
    return [r for r in results if r is not None]


_RED = PatternFill("solid", fgColor="FFC7CE")
_YELLOW = PatternFill("solid", fgColor="FFEB9C")
_GREEN = PatternFill("solid", fgColor="C6EFCE")
_HEADER_FILL = PatternFill("solid", fgColor="4472C4")


def _header_row(ws, headers: list[str]) -> None:
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")


def _fmt_check(c: dict) -> str:
    parts = [c.get("rule", "")]
    if c.get("item") is not None:
        parts.append(f"item {c['item']}")
    if c.get("field"):
        parts.append(c["field"])
    msg = c.get("message", "")
    return " | ".join(parts) + (f": {msg}" if msg else "")


def _build_excel_report(results: list[dict], folder: Path) -> Path:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Summary"
    _header_row(ws1, [
        "File", "Is Invoice", "Shipment Type", "Overall Status",
        "Errors (count)", "Warnings (count)", "Error Summary", "Warning Summary",
    ])
    ws2 = wb.create_sheet("All Findings")
    _header_row(ws2, ["File", "Severity", "Rule", "Item #", "Field", "Expected", "Actual", "Message"])

    for data in results:
        name = data.get("source_file", "unknown")
        validation = data.get("validation") or {}
        status = validation.get("status", "UNKNOWN")
        errors = validation.get("errors") or []
        warnings_v = validation.get("warnings") or []
        plain_warnings = data.get("warnings") or []

        err_summary = "; ".join(_fmt_check(c) for c in errors)
        warn_parts = [_fmt_check(c) for c in warnings_v] + list(plain_warnings if not warnings_v else [])
        warn_summary = "; ".join(warn_parts)

        ws1.append([
            name, data.get("is_invoice"), data.get("shipment_type") or "", status,
            len(errors), len(warnings_v) + (len(plain_warnings) if not warnings_v else 0),
            err_summary, warn_summary,
        ])
        r = ws1.max_row
        for col in range(1, 9):
            ws1.cell(row=r, column=col).alignment = Alignment(wrap_text=True, vertical="top")
        ws1.cell(row=r, column=4).fill = _GREEN if validation.get("valid") else (_RED if errors else _YELLOW)

        for c in errors:
            ws2.append([name, "ERROR", c.get("rule", ""), c.get("item"), c.get("field", ""),
                        c.get("expected"), c.get("actual"), c.get("message", "")])
            ws2.cell(row=ws2.max_row, column=2).fill = _RED
        for c in warnings_v:
            ws2.append([name, "WARNING", c.get("rule", ""), c.get("item"), c.get("field", ""),
                        c.get("expected"), c.get("actual"), c.get("message", "")])
            ws2.cell(row=ws2.max_row, column=2).fill = _YELLOW
        if not warnings_v:
            for w in plain_warnings:
                ws2.append([name, "WARNING (note)", "", None, "", "", "", w])
                ws2.cell(row=ws2.max_row, column=2).fill = _YELLOW
        if not errors and not warnings_v and not plain_warnings:
            ws2.append([name, "PASS", "", None, "", "", "", "No errors or warnings"])
            ws2.cell(row=ws2.max_row, column=2).fill = _GREEN

    for i, w in enumerate([26, 10, 12, 14, 12, 14, 60, 60], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w
    for i, w in enumerate([26, 14, 24, 8, 16, 14, 14, 70], 1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws1.freeze_panes = "A2"
    ws2.freeze_panes = "A2"

    safe_name = "".join(c if c.isalnum() or c in " _-" else "_" for c in folder.name).strip()
    reports_dir = Path(__file__).resolve().parent / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = reports_dir / f"{safe_name}_Validation_Report.xlsx"
    wb.save(out_path)
    return out_path


def main() -> None:
    args = _parse_args()
    folder = Path(args.folder)
    if not folder.exists():
        print(f"Folder not found: {folder}")
        sys.exit(1)

    shipment_type = args.shipment_type or SHIPMENT_TYPE_OVERRIDE or _infer_shipment_type(folder)

    results = asyncio.run(_run(folder, shipment_type, args.model, args.concurrency))
    if not results:
        print("No PDFs found -- nothing to do.")
        return

    passed = sum(1 for r in results if (r.get("validation") or {}).get("valid"))
    print(f"\nDONE: {passed}/{len(results)} passed validation.")
    print(f"JSON results saved under: results/validation_success/{folder.name}/ "
          f"and results/validation_failed/{folder.name}/")

    report_path = _build_excel_report(results, folder)
    print(f"Excel report: {report_path}")


if __name__ == "__main__":
    main()

 