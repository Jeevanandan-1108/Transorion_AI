from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, UploadFile, File, HTTPException, Query
from fastapi.responses import JSONResponse
import uvicorn

from invoice_extractor.schema.schema import load_template_schema
from invoice_extractor.pdf.reader import extract_text, SCAN_QUALITY_REJECTED
from invoice_extractor.extraction.reextraction import extract_and_validate, MAX_REEXTRACTION_ATTEMPTS
from invoice_extractor.extraction.orchestrator import extract_and_validate_orchestrated
from invoice_extractor.detect_type import detect_shipment_type
from invoice_extractor.invoice_classifier import classify_document
from invoice_extractor.concurrency import configure_cpu_pool, default_pdf_workers, run_cpu, shutdown_cpu_pool
from invoice_extractor.number_format import normalize_decimal_commas
from invoice_extractor.invoice_llm_check import (
    NON_INVOICE_PAGE_TYPES, check_contains_invoice, detect_invoice_kinds, invoice_kind_label, item_pages, keep_pages,
    pdf_page_numbers,
)
from invoice_extractor.schema.templates_config import TEMPLATE_PATH, TYPE_ALIASES
from invoice_extractor.schema.template_item_fields import template_direction
from invoice_extractor.output_shape import apply_output_shape
from invoice_extractor.pipeline_log import print_pdf_received, print_extraction_result
from invoice_extractor import credit_tracker
import re
# Accepts an alias (e.g. "Focus export Template") in ?type=/shipment_type=
# right alongside its canonical registered name ("export") -- _process_pdf
# resolves it back to the canonical name immediately, before anything else
# (schema lookup, hand-tuned dispatch in validate.py/llm_extract.py) ever
# sees it, so this is the ONLY place an alias needs to be recognized.
_TYPE_PATTERN = "^(" + "|".join(re.escape(t) for t in sorted(set(TEMPLATE_PATH) | set(TYPE_ALIASES))) + ")$"

logger = logging.getLogger("invoice_extractor")
logging.basicConfig(level=logging.INFO)

DEFAULT_MODEL = os.environ.get("EXTRACTOR_MODEL", "gpt-5-nano")


# Files of one /save-pdf request processed at once. Requests are independent, so
# several requests (two /docs tabs, several users) also run at once.
API_DOC_CONCURRENCY = max(1, int(os.environ.get("API_DOC_CONCURRENCY", "4")))

SAVE_DIR = Path(os.environ.get("EXTRACTOR_SAVE_DIR", Path(__file__).resolve().parent / "results"))

RECEIVED_PDF_DIR = Path(os.environ.get("EXTRACTOR_PDF_DIR", Path(__file__).resolve().parent / "received_pdfs"))

_schemas: dict[str, dict] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    for shipment_type, path in TEMPLATE_PATH.items():
        if not path.exists():
            raise RuntimeError(f"Template not found at {path}")
        _schemas[shipment_type] = load_template_schema(path)
    configure_cpu_pool(int(os.environ.get("PDF_PROCESS_WORKERS", default_pdf_workers())))
    try:
        yield
    finally:
        shutdown_cpu_pool()


app = FastAPI(
    title="Invoice Extractor API",
    description="Extracts invoice PDFs into the customs export/import template schema.",
    lifespan=lifespan,
)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "templates": {t: list(s.keys()) for t, s in _schemas.items()},
        "default_model": DEFAULT_MODEL,
    }


_ZERO_USAGE = {
    "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0,
    "total_tokens": 0, "cost_usd": 0.0, "cost_inr": 0.0,
}


def _pdf_page(position: int, pdf_pages: list[int]) -> int:
    """The PDF page number of the page at this position in the extracted text
    (a blank page leaves no banner, so the two can differ)."""
    return pdf_pages[position - 1] if 0 < position <= len(pdf_pages) else position


def _check_info(check, pdf_pages: list[int]) -> dict | None:
    """The invoice check for the response, with pages named by PDF page number."""
    if check is None:
        return None
    info = check.as_dict()
    info["page_types"] = {str(_pdf_page(int(p), pdf_pages)): label for p, label in info["page_types"].items()}
    info["invoice_pages"] = [_pdf_page(p, pdf_pages) for p in info["invoice_pages"]]
    return info


def _invoice_llm_check_enabled() -> bool:
    return os.environ.get("INVOICE_LLM_CHECK", "1").strip().lower() not in ("0", "false", "no", "off")


def _add_usage(base: dict | None, extra: dict | None) -> dict:
    total = dict(base or {})
    for key, value in (extra or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total[key] = round(total.get(key, 0) + value, 6)
    return total


async def _process_pdf(
    tmp_path: str, filename: str, model: str, requested_type: str | None, force_ocr: bool | None = None,
    max_retries: int = MAX_REEXTRACTION_ATTEMPTS, orchestrate: bool = True,
) -> dict:
    """Thin wrapper around `_process_pdf_impl` whose only job is recording
    this call's OpenAI spend into credit_tracker's running ledger -- exactly
    once per call, on every path (success, a REJECTED-but-returned result,
    or a raised HTTPException), so the ledger reflects total spend
    regardless of which gate the file was stopped at.

    On success, the ledger gets the final result's own token_usage (which
    already folds in every LLM call made along the way -- invoice-content
    check, header, line items, chunks). On an exception, only the
    page-labelling check's cost (if that ran) is recoverable via
    `_usage_sink` -- a cost already spent mid-way through a FAILED
    extraction call itself is not separately recorded, since that call
    raises without exposing any partial usage to its caller.
    """
    usage_sink: list[dict | None] = []
    try:
        result = await _process_pdf_impl(
            tmp_path, filename, model, requested_type, force_ocr=force_ocr,
            max_retries=max_retries, orchestrate=orchestrate, _usage_sink=usage_sink,
        )
    except Exception:
        cost_usd = sum((u or {}).get("cost_usd", 0) or 0 for u in usage_sink)
        cost_inr = sum((u or {}).get("cost_inr", 0) or 0 for u in usage_sink)
        credit_tracker.record_usage(cost_usd, cost_inr)
        raise
    usage = result.get("token_usage") or {}
    credit_tracker.record_usage(usage.get("cost_usd"), usage.get("cost_inr"))
    return result


async def _process_pdf_impl(
    tmp_path: str, filename: str, model: str, requested_type: str | None, force_ocr: bool | None = None,
    max_retries: int = MAX_REEXTRACTION_ATTEMPTS, orchestrate: bool = True,
    _usage_sink: list[dict | None] | None = None,
) -> dict:
    # An alias (e.g. "Focus export Template") resolves to its canonical
    # name ("export") here, before anything else sees it -- see
    # TYPE_ALIASES' own docstring for why this must happen exactly once,
    # this early.
    selected_template = requested_type
    requested_type = TYPE_ALIASES.get(requested_type, requested_type)
    start_time = time.perf_counter()
    print_pdf_received(filename)
    text, tables_text, method, ocr_time_seconds, scan_quality = await run_cpu(
        extract_text, tmp_path, force_ocr=force_ocr,
    )

    if method == SCAN_QUALITY_REJECTED:
        logger.warning(
            "'%s' rejected before extraction due to confirmed scan quality failure: %s",
            filename, scan_quality["reasons"],
        )
        return {
            "is_invoice": None,
            "source_file": filename,
            "shipment_type": None,
            "detection": None,
            "extraction_method": method,
            "ocr_time_seconds": ocr_time_seconds,
            "scan_quality": scan_quality,
            "model": None,
            "complexity": None,
            "models_used": [],
            "extraction_time_seconds": round(time.perf_counter() - start_time, 2),
            "token_usage": {
                "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0,
                "total_tokens": 0, "cost_usd": 0.0, "cost_inr": 0.0,
            },
            "header": {}, "sheets": {},
            "warnings": [f"scan quality: {reason}" for reason in scan_quality["reasons"]],
            "validation": {"valid": False, "status": "REJECTED", "errors": [], "warnings": []},
            "attempts": 0,
            "extraction_status": "failed",
        }

    if not text:
        raise HTTPException(
            status_code=422,
            detail=f"No text could be extracted from '{filename}', even with OCR.",
        )
    print_extraction_result(method, text)

    scan_warnings: list[str] = []
    if scan_quality and not scan_quality["valid"]:
        scan_warnings = [f"scan quality: {reason}" for reason in scan_quality["reasons"]]

    # Gate on document CONTENT, not just scan quality: a clean, in-focus scan
    # of a packing list, a certificate, or a blank page is still not an
    # invoice and must not be sent on to shipment-type detection or any LLM
    # call. This never raises -- like the SCAN_QUALITY_REJECTED branch above,
    # it returns a normal (but REJECTED/is_invoice=False) result so batch and
    # callback flows degrade gracefully instead of erroring out the whole job.
    text, comma_decimals = normalize_decimal_commas(text)
    if comma_decimals:
        scan_warnings.append("numbers use decimal commas (e.g. 742,50) -- read as decimal points")

    classification = classify_document(text)
    if not classification.is_invoice:
        logger.warning(
            "'%s' rejected before extraction -- not an invoice (guessed: %s): %s",
            filename, classification.document_type, classification.reason,
        )
        return {
            "is_invoice": False,
            "source_file": filename,
            "shipment_type": None,
            "detection": None,
            "extraction_method": method,
            "ocr_time_seconds": ocr_time_seconds,
            "scan_quality": scan_quality,
            "invoice_doc_type": classification.document_type,
            "model": None,
            "complexity": None,
            "models_used": [],
            "extraction_time_seconds": round(time.perf_counter() - start_time, 2),
            "token_usage": {
                "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0,
                "total_tokens": 0, "cost_usd": 0.0, "cost_inr": 0.0,
            },
            "header": {}, "sheets": {},
            "warnings": scan_warnings + [f"not an invoice: {classification.reason}"],
            "validation": {"valid": False, "status": "REJECTED", "errors": [], "warnings": []},
            "attempts": 0,
            "extraction_status": "failed",
        }

    pdf_pages = pdf_page_numbers(text)
    invoice_check = None
    check_warnings: list[str] = []
    if _invoice_llm_check_enabled():
        invoice_check = await check_contains_invoice(text)
        if invoice_check.error:
            check_warnings.append(f"invoice check skipped: {invoice_check.error}")
        elif not invoice_check.readable:
            check_warnings.append(f"invoice check: text too garbled to judge -- {invoice_check.reason}")
        elif not invoice_check.contains_invoice:
            found = ", ".join(invoice_check.document_types) or "unknown"
            logger.warning(
                "'%s' rejected before extraction -- no invoice page found (%s): %s",
                filename, found, invoice_check.reason,
            )
            return {
                "is_invoice": False,
                "source_file": filename,
                "shipment_type": None,
                "detection": None,
                "extraction_method": method,
                "ocr_time_seconds": ocr_time_seconds,
                "scan_quality": scan_quality,
                "invoice_doc_type": found,
                "invoice_check": _check_info(invoice_check, pdf_pages),
                "model": invoice_check.model,
                "complexity": None,
                "models_used": [invoice_check.model],
                "extraction_time_seconds": round(time.perf_counter() - start_time, 2),
                "token_usage": _add_usage(_ZERO_USAGE, invoice_check.token_usage),
                "header": {}, "sheets": {},
                "warnings": scan_warnings + [
                    f"not an invoice: {invoice_check.reason or 'no invoice page found'} (found: {found})"
                ],
                "validation": {"valid": False, "status": "REJECTED", "errors": [], "warnings": []},
                "attempts": 0,
                "extraction_status": "failed",
            }
    check_usage = invoice_check.token_usage if invoice_check else None
    check_info = _check_info(invoice_check, pdf_pages)
    invoice_kinds = detect_invoice_kinds(invoice_check, text)
    invoice_doc_type = invoice_kind_label(invoice_kinds) or classification.document_type
    if "proforma" in invoice_kinds:
        check_warnings.append("invoice kind: proforma invoice -- values may be provisional, not a final sale")
    if "no_commercial_value" in invoice_kinds:
        check_warnings.append(
            "invoice kind: no commercial value (free of charge, samples, returns or repairs) -- "
            "values are declared for customs only"
        )

    # Line items come only from the invoice's own pages when the check found
    # other documents (packing list, waybill, ...) in the PDF. The header and
    # the other template sheets still read every page: weights, package
    # counts and packing ranges are often printed only on the packing list.
    pages_for_items = item_pages(invoice_check, text)
    items_text = keep_pages(text, pages_for_items) if pages_for_items else None
    scope_warnings: list[str] = []
    if pages_for_items:
        first, last = _pdf_page(pages_for_items[0], pdf_pages), _pdf_page(pages_for_items[-1], pdf_pages)
        skipped = ", ".join(
            f"{_pdf_page(page, pdf_pages)} ({label.replace('_', ' ')})"
            for page, label in invoice_check.page_types.items() if page not in pages_for_items
        )
        scope_warnings.append(
            f"line items read from page{'' if first == last else 's'} "
            f"{first}{'' if first == last else f'-{last}'} only; skipped page(s) {skipped}"
        )

    # A tilted or cut-off scan of a packing list, waybill or certificate does
    # not stop the invoice; a tilted or cut-off invoice page does. Without
    # page labels from the invoice check, every bad page counts as an invoice page.
    bad_scan_pages = (scan_quality or {}).get("bad_pages") or []
    if bad_scan_pages:
        usable = invoice_check is not None and not invoice_check.error and invoice_check.readable
        labels = {_pdf_page(p, pdf_pages): label for p, label in invoice_check.page_types.items()} if usable else {}
        bad_invoice_pages = [p for p in bad_scan_pages if labels.get(p) not in NON_INVOICE_PAGE_TYPES]
        if bad_invoice_pages:
            pages_text = ", ".join(map(str, bad_invoice_pages))
            logger.warning("'%s' rejected -- invoice page(s) %s tilted or cut off", filename, pages_text)
            return {
                "is_invoice": True,
                "source_file": filename,
                "shipment_type": None,
                "detection": None,
                "extraction_method": method,
                "ocr_time_seconds": ocr_time_seconds,
                "scan_quality": scan_quality,
                "invoice_doc_type": invoice_doc_type,
                "invoice_check": check_info,
                "model": None,
                "complexity": None,
                "models_used": [invoice_check.model] if invoice_check else [],
                "extraction_time_seconds": round(time.perf_counter() - start_time, 2),
                "token_usage": _add_usage(_ZERO_USAGE, check_usage),
                "header": {}, "sheets": {},
                "warnings": scan_warnings + check_warnings + [
                    f"scan quality: invoice page(s) {pages_text} tilted or cut off at the page edge -- re-scan the document"
                ],
                "validation": {"valid": False, "status": "REJECTED", "errors": [], "warnings": []},
                "attempts": 0,
                "extraction_status": "failed",
            }
        scan_warnings.append(
            "scan quality: only pages that are not the invoice are tilted or cut off ("
            + ", ".join(f"page {p}: {labels[p].replace('_', ' ')}" for p in bad_scan_pages)
            + ") -- extracted anyway"
        )

    detection = None
    type_warnings: list[str] = []
    if requested_type in TEMPLATE_PATH:
        resolved_type = requested_type
        expected = template_direction(selected_template)
        if expected:
            detection = detect_shipment_type(text)
            if detection.shipment_type == "unknown":
                type_warnings.append(
                    f"template check: could not confirm this document is an {expected} invoice; "
                    f"extracted with '{selected_template}' as selected"
                )
            elif detection.shipment_type != expected:
                message = (
                    f"the selected template '{selected_template}' is for {expected} invoices, but this "
                    f"document looks like an {detection.shipment_type} invoice "
                    f"(export_score={detection.export_score}, import_score={detection.import_score})"
                )
                logger.warning("'%s' rejected before extraction -- template mismatch: %s", filename, message)
                return {
                    "is_invoice": True,
                    "source_file": filename,
                    "shipment_type": requested_type,
                    "detection": {
                        "export_score": detection.export_score, "import_score": detection.import_score,
                        "signal": detection.signal, "detected_type": detection.shipment_type,
                    },
                    "extraction_method": method,
                    "ocr_time_seconds": ocr_time_seconds,
                    "scan_quality": scan_quality,
                    "invoice_doc_type": invoice_doc_type,
                    "invoice_check": check_info,
                    "model": None,
                    "complexity": None,
                    "models_used": [],
                    "extraction_time_seconds": round(time.perf_counter() - start_time, 2),
                    "token_usage": _add_usage(_ZERO_USAGE, check_usage),
                    "header": {}, "sheets": {},
                    "warnings": scan_warnings + check_warnings + [f"template mismatch: {message}"],
                    "validation": {"valid": False, "status": "REJECTED", "errors": [], "warnings": []},
                    "attempts": 0,
                    "extraction_status": "failed",
                }
    else:
        detection = detect_shipment_type(text)
        if detection.shipment_type == "unknown":
            if _usage_sink is not None:
                _usage_sink.append(check_usage)
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Could not confidently determine whether '{filename}' is an import or "
                    f"export shipment (export_score={detection.export_score}, "
                    f"import_score={detection.import_score}). Auto-detection only distinguishes "
                    f"import vs. export -- resupply with an explicit ?type=, one of: "
                    f"{', '.join(sorted(TEMPLATE_PATH))}."
                ),
            )
        resolved_type = detection.shipment_type

    schema = _schemas[resolved_type]

    try:
        if orchestrate:
            extraction = await extract_and_validate_orchestrated(
                text, schema, resolved_type, tables_text=tables_text, max_retries=max_retries,
                items_text=items_text,
            )
        else:
            extraction = await extract_and_validate(
                text, schema, resolved_type, model=model, tables_text=tables_text, max_retries=max_retries,
                items_text=items_text,
            )
    except Exception as e:
        logger.exception(f"LLM extraction failed for '{filename}'")
        if _usage_sink is not None:
            _usage_sink.append(check_usage)
        raise HTTPException(
            status_code=502,
            detail=f"LLM extraction failed for '{filename}': {e}",
        )

    extraction_time_seconds = round(time.perf_counter() - start_time, 2)

    if extraction.get("rejection"):
        logger.warning("'%s' rejected -- %s", filename, extraction["rejection"])
        return {
            "is_invoice": True,
            "source_file": filename,
            "shipment_type": resolved_type,
            "detection": (
                {"export_score": detection.export_score, "import_score": detection.import_score, "signal": detection.signal}
                if detection else None
            ),
            "extraction_method": method,
            "ocr_time_seconds": ocr_time_seconds,
            "scan_quality": scan_quality,
            "invoice_doc_type": invoice_doc_type,
            "invoice_check": check_info,
            "item_pages": [_pdf_page(p, pdf_pages) for p in pages_for_items] if pages_for_items else None,
            "model": model if not orchestrate else extraction.get("models_used", [model])[-1],
            "complexity": extraction.get("complexity") if orchestrate else None,
            "models_used": extraction.get("models_used") if orchestrate else [model],
            "extraction_time_seconds": extraction_time_seconds,
            "token_usage": _add_usage(extraction["token_usage"], check_usage),
            "header": {}, "sheets": {},
            "warnings": scan_warnings + check_warnings + scope_warnings + type_warnings
            + [f"multiple invoices: {extraction['rejection']}"],
            "validation": {"valid": False, "status": "REJECTED", "errors": [], "warnings": []},
            "attempts": extraction["attempts"],
            "extraction_status": "failed",
        }

    return {
        "is_invoice": True,
        "source_file": filename,
        "shipment_type": resolved_type,
        "detection": (
            {"export_score": detection.export_score, "import_score": detection.import_score, "signal": detection.signal}
            if detection else None
        ),
        "extraction_method": method,
        "ocr_time_seconds": ocr_time_seconds,
        "scan_quality": scan_quality,
        "invoice_doc_type": invoice_doc_type,
        "invoice_check": check_info,
        "item_pages": [_pdf_page(p, pdf_pages) for p in pages_for_items] if pages_for_items else None,
        "model": model if not orchestrate else extraction.get("models_used", [model])[-1],
        "complexity": extraction.get("complexity") if orchestrate else None,
        "models_used": extraction.get("models_used") if orchestrate else [model],
        "extraction_time_seconds": extraction_time_seconds,
        "token_usage": _add_usage(extraction["token_usage"], check_usage),
        **(
            {"invoices": extraction["invoices"]} if "invoices" in extraction
            else {"header": extraction["header"], "sheets": extraction["sheets"]}
        ),
        "warnings": scan_warnings + check_warnings + scope_warnings + type_warnings + extraction["warnings"],
        "validation": extraction["validation"],
        "attempts": extraction["attempts"],
        "extraction_status": extraction["extraction_status"],
    }


def _save_result(result: dict, used: set[str] | None = None) -> None:
    try:
        stem = Path(str(result.get("source_file") or "unnamed")).stem or "unnamed"
        subdir = "validation_success" if result.get("validation", {}).get("valid") else "validation_failed"
        name, n = stem, 1
        while used is not None and f"{subdir}/{name}".lower() in used:
            n += 1
            name = f"{stem}_{n}"
        if used is not None:
            used.add(f"{subdir}/{name}".lower())
        folder = SAVE_DIR / subdir / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.json"
        path.write_text(json.dumps(apply_output_shape(result), indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info("Saved extraction -> %s", path)
    except Exception:
        logger.exception("Could not save extraction for %r to %s", result.get("source_file"), SAVE_DIR)


async def extract(
    file: UploadFile = File(...),
    model: str = Query(default=None),
    type: str | None = Query(default=None, pattern=_TYPE_PATTERN),
    force_ocr: bool | None = Query(default=None),
    max_retries: int = Query(default=MAX_REEXTRACTION_ATTEMPTS, ge=0,
                              description="Re-extraction attempts allowed after a validation failure."),
    orchestrate: bool = Query(default=True,
                               description="Use the LangGraph multi-model orchestrator (picks the "
                                            "model per attempt by PDF complexity, see orchestrator.py). "
                                            "False uses the single fixed `model` for every attempt instead."),
):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted.")

    model = model or DEFAULT_MODEL

    tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
    try:
        tmp.write(await file.read())
        tmp.close()
        result = await _process_pdf(
            tmp.name, file.filename, model, type, force_ocr=force_ocr,
            max_retries=max_retries, orchestrate=orchestrate,
        )
        _save_result(result)
    finally:
        try:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
        except Exception:
            pass

    return JSONResponse(apply_output_shape(result))


async def extract_batch(
    files: list[UploadFile] = File(...),
    model: str = Query(default=None),
    type: str | None = Query(default=None, pattern=_TYPE_PATTERN),
    force_ocr: bool | None = Query(default=None),
    max_retries: int = Query(default=MAX_REEXTRACTION_ATTEMPTS, ge=0,
                              description="Re-extraction attempts allowed after a validation failure."),
    orchestrate: bool = Query(default=True,
                               description="Use the LangGraph multi-model orchestrator (picks the "
                                            "model per attempt by PDF complexity, see orchestrator.py). "
                                            "False uses the single fixed `model` for every attempt instead."),
):
    model = model or DEFAULT_MODEL
    results = []
    used_names: set[str] = set()

    for file in files:
        if not file.filename.lower().endswith(".pdf"):
            results.append({"source_file": file.filename, "error": "not a PDF, skipped"})
            continue
        tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        try:
            tmp.write(await file.read())
            tmp.close()
            result = await _process_pdf(
                tmp.name, file.filename, model, type, force_ocr=force_ocr,
                max_retries=max_retries, orchestrate=orchestrate,
            )
            _save_result(result, used_names)
            results.append(apply_output_shape(result))
        except HTTPException as e:
            results.append({"source_file": file.filename, "error": e.detail})
        except Exception as e:
            results.append({"source_file": file.filename, "error": str(e)})
        finally:
            try:
                if os.path.exists(tmp.name):
                    os.unlink(tmp.name)
            except Exception:
                pass
    return JSONResponse({"results": results})


def _document_type(extraction_method: str | None) -> str | None:
    if not extraction_method or extraction_method == SCAN_QUALITY_REJECTED:
        return None
    return "selectable" if extraction_method == "2d_layout_canvas" else "scanned"


def _callback_config() -> tuple[str, dict[str, str]]:
    url = os.environ.get("EXTRACTOR_CALLBACK_URL", "https://api-medha.colanapps.in/process_invoices/")
    headers = {"Content-Type": "application/json"}
    if os.environ.get("EXTRACTOR_CALLBACK_API_KEY"):
        headers["X-API-KEY"] = os.environ["EXTRACTOR_CALLBACK_API_KEY"]
    if os.environ.get("EXTRACTOR_CALLBACK_BEARER_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["EXTRACTOR_CALLBACK_BEARER_TOKEN"]
    return url, headers


def _invoice_counts(results: list[dict]) -> dict:
    valid = invalid = rejected = failed = 0
    for r in results:
        if not (r.get("validation") or {}).get("status"):
            failed += 1
            continue
        for inv in r.get("invoices") or [r]:
            status = str((inv.get("validation") or {}).get("status") or "").upper()
            if status == "REJECTED":
                rejected += 1
            elif status == "VALID":
                valid += 1
            else:
                invalid += 1
    return {
        "total_invoices": valid + invalid,
        "valid_invoices": valid,
        "invalid_invoices": invalid,
        "rejected_pdf_count": rejected,
        "failed_pdf_count": failed,
    }


async def _send_results_callback(
    job_id: int, results: list[dict],
    started_at: datetime | None = None, ended_at: datetime | None = None,
) -> dict:
    url, headers = _callback_config()
    if not url:
        return {"sent": False, "reason": "callback disabled (EXTRACTOR_CALLBACK_URL is empty)"}
    payload = {
        "job_id": job_id,
        "started_at": started_at.isoformat() if started_at else None,
        "ended_at": (ended_at or datetime.now(timezone.utc)).isoformat(),
        **_invoice_counts(results),
        "results": results,
    }
    print("=" * 70)
    print(f"[callback] POST {url}")
    print(f"[callback] headers: {headers}")
    print(f"[callback] payload:\n{json.dumps(payload, indent=2, ensure_ascii=False)}")
    print("=" * 70)
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(url, headers=headers, content=json.dumps(
                payload, ensure_ascii=False).encode("utf-8"))
        ok = resp.is_success
        if not ok:
            logger.warning("Results callback for job %s got HTTP %s: %s", job_id, resp.status_code, resp.text[:300])
        else:
            logger.info("Results callback for job %s -> HTTP %s", job_id, resp.status_code)
        return {"sent": ok, "status_code": resp.status_code, **({} if ok else {"response": resp.text[:300]})}
    except Exception as e:
        logger.exception("Results callback for job %s failed", job_id)
        return {"sent": False, "error": str(e)}


@app.post("/save-pdf")
async def save_pdf(
    files: list[UploadFile] = File(...),
    job_id: int = Query(...),
    shipment_type: str = Query(..., pattern=_TYPE_PATTERN),
):
    started_at = datetime.now(timezone.utc)
    job_folder = RECEIVED_PDF_DIR / str(job_id)
    job_folder.mkdir(parents=True, exist_ok=True)

    entries: list[dict] = []
    used_names: set[str] = set()
    for file in files:
        if not file.filename:
            continue
        original_filename = Path(file.filename).name
        entry = {
            "job_id": job_id,
            "file_name": original_filename,
            "saved_path": None,
            "document_type": None,
            "extracted_json": None,
            "error": None,
        }
        entries.append(entry)
        try:
            if not original_filename.lower().endswith(".pdf"):
                entry["error"] = "Only PDF files are accepted."
                continue
            stem, suffix = Path(original_filename).stem, Path(original_filename).suffix
            n, name = 1, original_filename
            while name.lower() in used_names:
                n += 1
                name = f"{stem}_{n}{suffix}"
            used_names.add(name.lower())
            pdf_path = job_folder / name
            pdf_path.write_bytes(await file.read())
            entry["saved_path"] = str(pdf_path)
        except Exception as e:
            logger.exception("save-pdf could not save %r", original_filename)
            entry["error"] = f"Could not save the file: {e}"
        finally:
            await file.close()

    used_result_names: set[str] = set()
    slots = asyncio.Semaphore(API_DOC_CONCURRENCY)

    async def extract_entry(entry: dict) -> None:
        if not entry["saved_path"]:
            return
        async with slots:
            try:
                extraction = await _process_pdf(
                    entry["saved_path"], entry["file_name"], DEFAULT_MODEL, shipment_type,
                    force_ocr=None, max_retries=MAX_REEXTRACTION_ATTEMPTS,
                )
                # job_id ahead of "source_file" -- the first key in the saved
                # JSON, the callback payload, and the HTTP response's own
                # extracted_json (not just the outer {"job_id": ..., "results":
                # [...]} wrapper _send_results_callback builds separately).
                extraction = {"job_id": job_id, **extraction}
                entry["extracted_json"] = extraction
                entry["document_type"] = _document_type(extraction.get("extraction_method"))
                _save_result(extraction, used_result_names)
            except HTTPException as e:
                entry["error"] = str(e.detail)
            except Exception as e:
                logger.exception("save-pdf extraction failed for %r", entry["file_name"])
                entry["error"] = str(e)

    # Every file of the request is extracted at once (up to API_DOC_CONCURRENCY);
    # each is independent, and a failure stays in its own entry.
    await asyncio.gather(*(extract_entry(e) for e in entries))

    callback_results = [
        {**e["extracted_json"], "document_type": e["document_type"]} if e["extracted_json"] is not None
        else {"source_file": e["file_name"], "document_type": None, "error": e["error"]}
        for e in entries
    ]
    callback = await _send_results_callback(
        job_id, callback_results, started_at=started_at, ended_at=datetime.now(timezone.utc),
    )

    shaped_entries = [
        {**e, "extracted_json": apply_output_shape(e["extracted_json"])} if e["extracted_json"] is not None else e
        for e in entries
    ]
    return JSONResponse({"job_id": job_id, "shipment_type": shipment_type, "results": shaped_entries, "callback": callback})

if __name__ == "__main__":
    uvicorn.run(
        "api:app",
        host ="0.0.0.0",
        port = 8111
    )
