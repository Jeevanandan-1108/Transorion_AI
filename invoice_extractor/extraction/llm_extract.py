from __future__ import annotations
import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
from openai import (
    AsyncOpenAI,
    APIConnectionError,
    APITimeoutError,
    InternalServerError,
    RateLimitError,
)
from invoice_extractor.charges import is_charge_name
from invoice_extractor.concurrency import llm_retry as _llm_retry, llm_slot
from invoice_extractor.part_numbers import (
    HSN_VALUE_RE, PART_HEADER_RE, PART_LABEL_ALIASES, PART_VALUE_RE,
)

from invoice_extractor.pipeline_log import print_llm_input_text

load_dotenv()

api_key = os.getenv("OPENAI_API_KEY")

logger = logging.getLogger("invoice_extractor")

_REASONING_MODEL_PREFIXES = ("o1", "o3", "o4", "gpt-5")



def _is_reasoning_model(model: str) -> bool:
    m = model.lower()
    return any(m.startswith(p) for p in _REASONING_MODEL_PREFIXES)


_MODEL_PRICING: dict[str, dict[str, float]] = {
    "gpt-5-nano": {
        "input":        0.05,
        "cached_input": 0.005,
        "output":       0.40,
    },
    "gpt-5.4-nano": {
        "input":        0.08,
        "cached_input": 0.008,
        "output":       0.50,
    },
    "gpt-5.4-mini": {
        "input":        0.15,
        "cached_input": 0.015,
        "output":       0.60,
    },
    "gpt-6-luna": {
        "input":        0.10,
        "cached_input": 0.010,
        "output":       0.50,
    },
    "gpt-5-mini": {
        "input":        0.25,
        "cached_input": 0.025,
        "output":       2.00,
    },
    "gpt-4.1-nano": {
        "input":        0.10,
        "cached_input": 0.025,
        "output":       0.40,
    },
    "gpt-4o-mini": {
        "input":        0.15,
        "cached_input": 0.075,
        "output":       0.60,
    },
}

_USD_TO_INR = 96.34


def _calculate_cost(
    model: str,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
) -> dict[str, Any]:
    pricing = _MODEL_PRICING.get(model)
    if not pricing:
        pricing = _MODEL_PRICING["gpt-4.1-nano"]

    non_cached_input = max(0, input_tokens - cached_tokens)

    cost_input_usd = (non_cached_input / 1_000_000) * pricing["input"]
    cost_cached_usd = (cached_tokens / 1_000_000) * pricing["cached_input"]
    cost_output_usd = (output_tokens / 1_000_000) * pricing["output"]
    total_cost_usd = cost_input_usd + cost_cached_usd + cost_output_usd
    total_cost_inr = total_cost_usd * _USD_TO_INR

    return {
        "input_tokens": non_cached_input,
        "cached_input_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "cost_usd": round(total_cost_usd, 6),
        "cost_inr": round(total_cost_inr, 4),
    }


def _extract_usage(resp) -> dict[str, int]:
    usage = getattr(resp, "usage", None)
    if not usage:
        return {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}

    input_tokens = getattr(usage, "prompt_tokens", 0) or 0
    output_tokens = getattr(usage, "completion_tokens", 0) or 0

    cached_tokens = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details:
        cached_tokens = getattr(details, "cached_tokens", 0) or 0

    return {
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
    }


def _extract_json(raw: str) -> dict[str, Any] | list[Any]:
    if not raw or not raw.strip():
        return {}

    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"```\s*$", "", text).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    try:
        import json_repair
        repaired = json_repair.loads(text)
        if isinstance(repaired, (dict, list)) and repaired:
            return repaired
    except Exception:
        pass

    start_obj = text.find("{")
    end_obj = text.rfind("}")
    start_arr = text.find("[")
    end_arr = text.rfind("]")

    candidate = text
    if start_obj != -1 and end_obj != -1 and end_obj > start_obj:
        if start_arr == -1 or start_obj < start_arr:
            candidate = text[start_obj:end_obj + 1]
    elif start_arr != -1 and end_arr != -1 and end_arr > start_arr:
        candidate = text[start_arr:end_arr + 1]

    try:
        return json.loads(candidate)
    except Exception:
        pass

    try:
        import json_repair
        repaired = json_repair.loads(candidate)
        if isinstance(repaired, (dict, list)) and repaired:
            return repaired
    except Exception:
        pass

    sanitized = re.sub(r':\s*(?:N/A|n/a|NA|na|None|undefined|NaN|-|\?)\b', ': null', candidate)
    sanitized = re.sub(r':\s*,\s*', ': null, ', sanitized)
    sanitized = re.sub(r',\s*([}\]])', r'\1', sanitized)
    sanitized = re.sub(r'\bTrue\b', 'true', sanitized)
    sanitized = re.sub(r'\bFalse\b', 'false', sanitized)

    try:
        return json.loads(sanitized)
    except Exception:
        pass

    import ast
    try:
        pythonic = (
            candidate.replace("null", "None")
            .replace("true", "True")
            .replace("false", "False")
        )
        eval_res = ast.literal_eval(pythonic)
        if isinstance(eval_res, (dict, list)):
            return eval_res
    except Exception:
        pass

    try:
        return json.loads(sanitized)
    except json.JSONDecodeError as err:
        logger.error(f"Failed to parse LLM JSON output. Raw snippet: {raw[:300]!r}")
        raise err


_HEADER_SYSTEM_PROMPT = """\
You are an expert commercial invoice understanding AI.
You receive the complete, layout-preserved 2D spatial text extracted from an invoice / export document.
The text strictly preserves vertical alignment, multi-column separation, horizontal gutters, and word linearity without word collisions.
A "│" character marks a detected column boundary -- text on either side of it belongs to separate fields/columns on that line. Never merge text across a "│" into one value or one sentence.

Extract document-level header and summary metadata into a strict, FLAT JSON object.
Do NOT wrap values in {"value": ..., "confidence": ...}. Return primitive JSON values directly (strings, numbers, null).

Fields to extract:
- invoice_number: Invoice / Bill number ONLY (string or null). Some invoices print the number and date together under one shared column/label like "Invoice No. & Date" (e.g. "KA/2627/I/016909/15-JUN-26"). If so, that trailing date-like token is NOT part of the invoice number -- strip it here and put it in invoice_date instead, so invoice_number for that example is just "KA/2627/I/016909". If the document genuinely states MORE THAN ONE invoice number (e.g. a single combined document covering two paired invoice numbers, such as "KA/2627/I/016909" and "KA/2627/I/016910" both printed in the Invoice No. field), include ALL of them here (each with its own date suffix already stripped) joined by " / " in the order printed -- do NOT pick only one and silently drop the rest. BUT the SAME number printed again on other pages (bank-details sheet, packing list, transporter copy, page header) is ONE invoice -- list it once, even if OCR spelled it slightly differently ("SI3626204603" vs "S13626204603"). Join numbers with " / " only for genuinely DIFFERENT invoices, each with its own items and total.
- invoice_date: Invoice date as printed or in YYYY-MM-DD format (string or null). If multiple invoice numbers were combined into invoice_number above, each with its own date, join their dates here the same way and in the same order, so date N corresponds to invoice number N.
- supplier_name: Exporter / Seller legal company name (string or null)
- supplier_address: Exporter complete multi-line address verbatim (from plot/building number, street, industrial area, city, state, postal PIN code, and country). Do NOT omit address lines or postal codes. (string or null)
- supplier_tax_id: Supplier's tax identification number -- a real Indian GSTIN on an EXPORT invoice (e.g. "27AAACG8030H2ZR"), or the foreign supplier's own tax ID (VAT, EIN, etc.) on an IMPORT invoice (string or null)

*** BUYER vs CONSIGNEE SEPARATION (CRITICAL) ***:
- buyer_name: Buyer / Importer legal company name (under "Buyer", "Buyer (if other than Consignee)", "Bill To", "Sold To") (string or null)
- buyer_address: Address of Buyer ONLY. Capture the entire multi-line address verbatim from building/street to zip/postal code and country. Do NOT truncate. (string or null)
- consignee_name: Consignee / Delivery party legal name (under "Consignee", "Ship To", "Deliver To") (string or null)
- consignee_address: Address of Consignee ONLY. Capture the entire multi-line address verbatim. Do NOT truncate. (string or null)

Notice: Side-by-side columns (e.g. Consignee on the left, Buyer in the middle, Shipping Marks on the right) are cleanly separated by horizontal whitespace. Read each column block independently and DO NOT merge their addresses. Keep reading YOUR column all the way down through every line the address spans, even on a line where the OTHER column's content is clearly unrelated (e.g. a different party's own country name) -- do not stop early just because that line "looks like" it belongs elsewhere. Confirmed real miss: a buyer address's own country line ("United States") sat on the same text row as the ship-to column's country ("France"), separated by a "│" column marker -- every other line of that buyer address was captured correctly, but that one line was skipped, silently dropping the country from the address. Read the full column height, line by line, not just the lines whose other-column content also happens to be blank or related.
IMPORTANT: consignee_name and buyer_name are two DIFFERENT company names printed in two DIFFERENT horizontal positions on the SAME line (e.g. "Consignee: NORTH AMERICAN PRODUCTION" on the left, "Buyer (if other than Consignee)" as a separate label further right, with the actual buyer name appearing on the NEXT line under that right-hand label). NEVER concatenate the buyer's name onto the end of consignee_name (or vice versa) just because they appear on the same or adjacent lines -- each belongs only under its own label, stopping at the start of the next column's horizontal position.

IMPORTANT: supplier_address / buyer_address / consignee_address must contain ONLY physical address lines (building/street/area/city/state/postal code/country) -- NEVER a Tax ID, GSTIN, CIN, Registration Number, or similar identifier, even when it's printed glued to the same line as an address line, or stacked directly below the address in the same column with no visible label separating them. Confirmed real misses: a buyer's own postal code had "TAX ID : 83-2387668" printed right after it on the same line with no separator ("53188-1615  TAX ID : 83-2387668") and that tax ID got wrongly appended into buyer_address; a supplier's address block had "C Ex Reg No:", "GSTIN :", and "CIN:" lines stacked immediately below it in the same left column, and those got wrongly absorbed into supplier_address. Recognize these by their own label/pattern (a "TAX ID"/"GSTIN"/"CIN"/"Reg No" prefix, or a code matching a GSTIN/CIN/registration-number shape) and stop the address there -- route GSTIN/tax-ID specifically to supplier_tax_id if that's what it is, and simply omit the rest (CIN, Reg No) if there is no dedicated field for it, rather than letting it bleed into the address string.

- currency: Invoice Currency code (e.g. "USD", "EUR", "INR", "GBP") (string or null). Take it from the code printed next to the INVOICE's own amounts (e.g. "INR 2,527.70" in the unit price / total columns). The "Currency" box on an air waybill or bill of lading is the transport-charge currency, NOT the invoice currency -- do not use it when the invoice prints its own.
- invoice_total: The actual amount chargeable/payable to the buyer, in the SAME currency you put in `currency` above (numeric or null). ONLY extract a value that is EXPLICITLY PRINTED on the document itself under a label such as "Amount Chargeable", "Grand Total", "Total Value" or "Total Invoice Value". NEVER compute, sum, derive, or otherwise deduce this field from the line items yourself, even as a fallback when no explicit total is printed -- if there is no explicitly labeled total anywhere on the document, leave invoice_total null. A number you calculated is not the same thing as a number the document states, and this field must only ever hold the latter; a separate, deterministic check elsewhere reconciles the printed total against the line items -- that is not your job, and guessing at it yourself only hides a real mismatch instead of surfacing it. CRITICAL: NEVER use a "Total F.O.B Value" / "FOB Value" line for this field. On Indian export invoices that value is routinely printed in INR for customs/RBI declaration purposes even when the invoice's trade currency is USD/EUR/etc -- using it here silently mixes a rupee figure into a field tagged with the wrong currency. If the only total-like number you can find is explicitly labeled "F.O.B Value", leave invoice_total null rather than use it. CRITICAL: a "TOTAL:-" (or similar) label sitting in the invoice's summary block next to a BARE WHOLE NUMBER with no decimal places is very often that block's quantity/pairs/pieces subtotal reusing the same row position as the monetary columns, NOT the monetary total -- a real invoice_total on a document that otherwise prices everything to two decimal places (8200.00, 10986.00, ...) almost always carries its own cents too. Confirmed real case: a summary row read "...│ TOTAL:- │ 2,200" where 2,200 was the table's total quantity of pairs (also printed explicitly a few lines later as "NO. OF PAIRS: 2,200"), while the real total (45,386.09, confirmed by the amount-in-words line further down) was printed on a LATER page, separated from its own "Amount Chargeable"/"G-Total" label by the page break. Do not let a label positioned near a plausible-looking number stand in for genuinely finding where that label's OWN value is printed, even across a page boundary. CRITICAL -- if invoice_number above holds MORE THAN ONE invoice number (a combined document): do NOT sum the invoices' totals into one number. Confirmed real case: two FULLY SEPARATE, independently-numbered invoices (each its own header, its own items, its own explicitly printed "TOTAL INVOICE AMOUNT" line -- 4,416.00 for one, 1,472.00 for the other) were bundled into a single PDF; the correct invoice_total is "4416.00 / 1472.00", NOT "5888" (their sum) -- 5888 is not a real amount printed anywhere and doesn't belong to either invoice. Instead, find EACH sub-invoice's own explicitly printed total (same labels as above: "Amount Chargeable", "Grand Total", "Total Invoice Value", "Total Invoice Amount") and join them with " / " in the SAME order as their invoice numbers in invoice_number, so total N corresponds to invoice number N -- exactly like invoice_date does. If a given sub-invoice has no total of its own explicitly printed, its own position in this " / "-joined value is null, not a computed figure. CRITICAL: this " / " joining is ONLY ever for genuinely separate sub-invoices (one per invoice_number). When there is only ONE invoice number, invoice_total must be a SINGLE value in the SAME currency as `currency` above, even when the document ALSO prints that same total restated in a different currency elsewhere (e.g. an INR-denominated "Total Value in INR" or FOB-value line for customs declaration, alongside the real USD/EUR trade total). Do NOT join the two currencies' figures together with " / " -- that is not two sub-invoices, it is one total shown twice. Extract only the figure in `currency`'s own denomination and leave the other one out entirely.
- net_realisable_amount: Net Realisable / Net Chargeable Amount after deductions (numeric or null). CRITICAL: Extract ONLY if explicitly labeled as "Net Realisable", "Net Chargeable", or "Realizable Value". NEVER map "Assessable Value", "Taxable Value", or "Total Amount" into this field. If not explicitly labeled as net realisable/chargeable, return null.
- tax_amount: Total Tax / IGST Amount (numeric or null)
- tax_rate: Tax Rate (e.g. "18%") if explicitly stated (string or null)
- payment_terms: Terms of Payment ONLY -- credit/payment condition (e.g. "Net 60 days", "45 DAYS", "IMMEDIATE", "IC60"). There is no separate field for Incoterms/delivery terms, but that does NOT mean they belong here -- NEVER put an Incoterm (e.g. "FCA", "FOB", "CIF", "DAP", "EXW", "EX WORKS-Factory") into payment_terms, even when the invoice prints it right next to or wrapped onto the same value as the real payment term under one shared label like "Terms of Delivery & Payment:". Some invoices print "Incoterms" and "Payment Terms" as two SEPARATE, side-by-side labeled columns (e.g. "Incoterms: DAP" next to "Payment Terms: IC60") -- take only the Payment Terms column there. Others combine both under one label with the value wrapping onto a following line (e.g. "IMMEDIATE" then "EX WORKS-Factory (INCO terms 2000)" on the next line) -- in that case too, take ONLY the payment-term fragment ("IMMEDIATE") for payment_terms and OMIT the Incoterm fragment entirely; there is no field to put it in, so drop it rather than let it dilute payment_terms with a different concept. (string or null)
- country_of_origin: Country of origin of goods (e.g. "INDIA", "IN", "36") (string or null)
- country_of_destination: Country of final destination (e.g. "USA", "GERMANY") (string or null)
- transit_country: Intermediate transit country if specified (string or null)
- port_of_loading: Port of loading / airport (e.g. "NHAVA SHEVA, INDIA", "MUMBAI") (string or null)
- port_of_discharge: Port of discharge / airport (e.g. "HOUSTON, USA", "SANDIEGO") (string or null)
- export_type_status: GST export status: "LUT" (for Bond/LUT exports), "PAID" (if IGST paid), or "NA" (string or null)
- reward_scheme_claim: "Y" if invoice contains RoDTEP / MEIS reward claim statement, otherwise "N"
- state_code: Exporter numeric state code (e.g. "12" from "MH(12)", or "27" from GSTIN "27...") (string or null)
- district_code: District code if printed (string or null)
- ad_code: Authorised Dealer Code (e.g. "0301216-6000009") (string or null)
- iec_number: Importer Exporter Code (IEC) (string or null)
- total_packages: Total number of physical packages -- the innermost physical containers the goods are packed into (cartons, cases, boxes, packages, bags, drums, crates -- whichever word THIS invoice actually uses), a SEPARATE, usually much SMALLER count than the piece/unit quantity, NOT the same number. On these invoices it prints in the item table's own "TOTAL" row, under a "No. of Pkgs" column that sits BEFORE the "Quantity (PCS)" column -- e.g. a row reading "TOTAL   1        336" has 336 as the piece quantity and 1 (the number appearing FIRST, right after "TOTAL") as total_packages; do not take the second, larger number for this field just because it is also on the TOTAL row. Confirmed real misses: this field came back holding the piece quantity itself (e.g. 336 or 1680) when the true package count printed on the same row was a single-digit or low double-digit number (1, 6, 11). If the "No. of Pkgs" column position on the TOTAL row is blank -- nothing printed between "TOTAL" and the quantity figure -- leave this field null; do NOT substitute the quantity or invent a count. Other invoices instead describe packing in a sentence rather than a table row, e.g. "Four Nos Of Pallet Containing 3840 Nos (20 Nos Each in 192 carton boxes)" -- that sentence names THREE different counts (3840 pieces = the quantity, 4 pallets, 192 carton boxes), and total_packages is the carton/case/box/package count (192 here), never the pallet count (a larger consolidation/handling unit, not what this field means) and never the piece quantity. (numeric or null)
- gross_weight: Total gross weight with unit (e.g. "6,375.24 KG", "12.00 Kgs") (string or null)
- net_weight: Total net weight with unit (e.g. "6,240.24 KG", "10.00 Kgs") (string or null)

RULES:
1. Return a FLAT JSON object mapping field names directly to primitive values (strings, numbers, or null).
2. DO NOT wrap fields in {"value": ..., "confidence": ...}.
3. If a field is not present in the document, set value to null or "".
4. NEVER write bare unquoted words like N/A, NA, or None (which are invalid JSON). Use JSON null or "" instead.
5. NEVER guess or calculate unmentioned values.
"""

_LINE_ITEMS_SYSTEM_PROMPT = """\
You are an expert commercial invoice table extractor.
You receive the complete, layout-preserved 2D spatial text extracted from an invoice.
The table rows and columns strictly maintain vertical alignment, linear gutters, and horizontal spacing without word collisions.
A "│" character marks a detected column boundary -- text on either side of it is a separate table cell/column. Never merge text across a "│" into one field (e.g. never combine a description with the next column's code/qty/price just because they're on the same row).

Extract EVERY distinct line item from the invoice table into a JSON object containing a FLAT array of line item objects under the key "line_items".

Return format:
{
  "line_items": [
    {
      "item_ser_no": 1,
      "product_description": "ROTOR SHAFT ASY",
      "part_numbers": ["1004128", "MPN-77X"],
      "order_number": "PO-84920",
      "hsn_code": "84831099",
      "quantity": 100,
      "unit_of_measurement": "NOS",
      "unit_price": 50.0,
      "line_total": 5000.0,
      "end_use_code": null,
      "fta_code": null,
      "packages": null,
      "country_of_origin": null
    }
  ]
}

CRITICAL RULES FOR LINE ITEMS:
1. Extract EVERY distinct item row individually across all pages. Do NOT miss any rows and NEVER collapse multiple items into one!
2. Return flat primitive values directly (strings, numbers, null). DO NOT wrap values in {"value": ..., "confidence": ...}.
3. item_ser_no: Extract the EXACT Item Serial / Line Number as printed in the invoice table (e.g. 1, 2, 3... or 10, 20, 30... or 0010, 0020...). If no SNo column is printed on the invoice, set to null. Confirmed real case: an invoice's items were grouped under repeating section headers like "PO No 240300" / "PO No 240400", each followed by a handful of item rows with columns Part No / Description / Qty / Uom / Unit / Amount -- there was no serial-number column anywhere. A "PO No" (or similar) heading that groups rows underneath it is NOT an SNo column, and the row's position under that heading is NOT a serial number either -- do NOT invent your own row-count that increments within each group and resets to 1 at the next heading. In that case item_ser_no must be null on every single row; the caller assigns a real, non-resetting sequence number afterward.
4. Do NOT include subtotal, deduction, or total rows (e.g. "TOTAL", "SUBTOTAL", "LESS: RAW MATERIALS", "NET REALISABLE") as line items. Likewise a FREIGHT / SHIPPING / INSURANCE / HANDLING / PACKING charge printed once below the table as "FREIGHT: <amount>" (one label, one amount, no quantity or unit price) is a charge, NOT a line item -- skip it.
5. product_description: The commercial item name (e.g. "ROTOR SHAFT ASY", "TO-5 COILS", "ELECTRONIC COMPONENTS"). Omit generic tariff chapter descriptions. The description column frequently WRAPS across multiple physical rows -- both ABOVE and BELOW the specific row that carries the item's own quantity/rate/amount (per rule 17). Read the description column's text on every row belonging to this item (the row with the quantity/rate/amount, plus any row directly above or below it that has no quantity/rate/amount of its own but has description-column text) and CONCATENATE all of it in reading order into one complete description -- do not take only the fragment that happens to share a row with the quantity/rate/amount. Example: "Discovery" on the row above, "IQ 2Ring-Gen2 India" on the row with the quantity/rate/amount -> full description is "Discovery IQ 2Ring-Gen2 India". Example: "AXIAL HEADHOLDER FOR HSA AND NP" on rows above the quantity/rate/amount row, "TABLES-RoHS" on the row below it -> full description is "AXIAL HEADHOLDER FOR HSA AND NP TABLES-RoHS". IMPORTANT -- this vertical (above/below) concatenation is NEVER a license to concatenate HORIZONTALLY across a "│" column boundary: some invoices print the description TWICE side by side as two SEPARATE, fully-labeled columns in different languages (e.g. "Description Produit" in French immediately followed by "Description of Goods" in English, each its own column, separated by "│"). That is not a wrapped/continued value -- it is the SAME field printed twice for two different readers. In that case use ONLY the English-labeled column ("Description of Goods" or equivalent) for product_description and DISCARD the other language's column entirely; do not merge "COSSE LUG" (French "COSSE" + English "LUG") or "RACCORD COUDE BACKSHELL" (French "RACCORD COUDE" + English "BACKSHELL") into one string -- the correct value in both cases is just the English word ("LUG", "BACKSHELL").
6. part_numbers: one item often carries SEVERAL identifiers, and a downstream master-data mapping needs every one of them. part_numbers is the list of ALL part identifiers printed for THIS item, each as its own string, copied exactly as printed (digits, dashes, slashes and case unchanged), with no duplicates. A part identifier is a value printed under or after one of these labels: "Part No", "Part Number", "P/N", "PN", "MPN", "Manufacturer PN", "Mfr Part No", "Internal PN", "Customer PN", "Supplier PN", "Vendor Part No", "Product No", "Product Code", "Item Code", "Material No", "Catalog No", "Cat No", "Drawing No", "Article No", "Art No", "ART", "Article", "SKU", "FG Code", "APN", "KPN", "Your Part No", "Our Part No", "Cust P/N", "MFG", "MFG Part No", "Manufacture PN", "Customer Material", "Cust Material", "Seller Reference No", "Reference No", a bare "Product" or "Material" column, or ANY of those with a brand name in front of it ("VISTEON PART NO.", "ABB Article No"), or "Customer Part #" style variants such as "CPT#"; a "Model No" / "Type No" / "Ref" column also counts when it holds the row's identifying code rather than a short spec. The code is not always in a column of its own: look in the item row, in the cells and continuation lines directly around it, and INSIDE the description, model, material or product cell itself ("P/N: ...", "MPN ...", a code at the start or end of the description text). A label you have never seen before, or no label at all, does not make a code any less of a part number. A table may have several such columns (e.g. "Manufacturer PN" AND "Internal PN"): every column's value for that row goes into the list, as separate entries, never joined into one string. A "Product" / "Product No" / "Product Code" column is ALWAYS one of those columns: the code it prints for the row goes into part_numbers without exception -- even when the table also has a part-number column of its own, even when the code shares its cell with the description text, and even when it is the only identifier the row carries (e.g. a packing-list style table whose columns run "... Product | Description | Quantity ..." and whose row reads "... LV908000 | ULP Insulation Module | 48 ..." -> part_numbers ["LV908000"]). ORDER: put the best single part number first. Choose it like this, in strict priority order: (1) a column headed "Part Number" / "Part No" / "P/N" -- if present, its value is first, full stop; (2) else a column headed "Article No" / "ART"; (3) else "Internal PN" / "Internal Part No" / "Customer PN" / "Material No" (the buyer's own code); (4) only when NONE of those three is present does "Manufacturer PN" / "MPN" come next, then any other labeled code, then a "Model No" / "Type No". Ties within the same priority level keep the table's left-to-right column order. Example: columns "Manufacturer PN: RTO020F27001JTE3" and "Internal PN: HUA44295" -> part_numbers ["HUA44295", "RTO020F27001JTE3"]. Example: a headed "PART NUMBER" column printing "STI8132-SU" on the priced row and a continuation line below it (no quantity/amount of its own) reading "CPT#: 8858132" -> part_numbers ["STI8132-SU", "8858132"]. Never bake a label's own text into a value: "CPT#: 8858132" is WRONG, the entry is "8858132". A purchase order number is NEVER a part identifier: anything labeled "PO", "P.O.", "P/O", "PO No", "PO #", "Purchase Order", "Buyer's Order No", "Order No" or "Order Ref" belongs in order_number, not in part_numbers -- even when it is printed in the same row, the same cell, or as a heading above the item rows. Also never list a serial number, line/item number ("Item No", "Sr No", "10", "20"), HSN / tariff / HS code, invoice number, batch / lot number, country, weight, or a price. A column header may COMBINE the description and a part label -- "Description/Customer Part No.", "Customer Part No. Description", "Item Description / Part No", "Material / Description". Such a cell holds the item's name AND its part code: the code-like value (letters and digits, usually with dashes, e.g. "P701970D-FF0000") printed at the end of the description or alone on the last line of the cell is a part number and MUST be added to part_numbers, even though it sits in the same cell as the description words. Check every row's description cell for such a trailing code, in addition to the separate part-number columns (e.g. "Mfg Part No." AND "Customer Part No./Description" -> both columns' codes are listed).When the table has no part label at all, a column headed "Particulars" that prints each item's own alphanumeric part code (not prose) alongside its description is the part number. Confirmed real case: a "Particulars"/part-number cell wraps across TWO physical lines -- "70-3569-403-1" on the row that also carries the quantity/rate/amount, then "0W1049-Z" alone on the next row (a continuation row per rule 17). Unlike product_description (rule 5), do NOT concatenate these into one string -- each physical line's code is its OWN entry in part_numbers, first-line code first (e.g. ["70-3569-403-1", "0W1049-Z"]); never drop either one. The ONLY reason to leave a code out of part_numbers is that it is actually a PO/order number, serial number, HSN code or invoice number (see below) -- a second genuine part-identifier code is never dropped just because it sits on a continuation line. part_numbers must NEVER be empty. Every item on a commercial invoice carries at least one part identifier -- only the column's NAME varies from invoice to invoice -- so an empty list almost always means the label was simply one you did not recognise. Before you return [], look again at THIS row for a code-like value: letters and digits together, usually with dashes, slashes or dots (e.g. "P701970D-FF0000", "70-3569-403-1", "HUA44295", "STI8132-SU"), standing alone in its own narrow column, at the start or end of the description cell, or alone on a continuation line under the row. Such a code IS this item's part number and goes into part_numbers even when its column carries no part label at all, or a label you have never seen before. Return [] ONLY when the row genuinely prints no code of any kind anywhere. Even then, never fill it with the PO number, serial number, HSN code or invoice number -- those are never part numbers.
8. order_number: Buyer Order No, Purchase Order (PO) number, or Order item reference (e.g. from "(ORDER NO)" or "PO #"). There is no separate field for a PO's date, so if a PO is printed together with its own date (e.g. under a shared "Buyer's Order No. & Date" column, as "446297.1 / 20-APR-26"), keep that number and its date together as-is -- do not split them apart. If a SINGLE line item (per rule 17 below) has more than one PO/order reference tied to it -- e.g. it belongs to a combined document covering two paired invoices, each with its own PO -- include ALL of them here, each kept as its own number+date unit, joined by " / " in the order printed (e.g. "446297.1 / 20-APR-26  /  450044.2 / 15-JUN-26" would be wrong and ambiguous -- instead separate the two units clearly, e.g. "446297.1 (20-APR-26) / 450044.2 (15-JUN-26)"). Never flatten multiple PO+date pairs into one list where it's unclear which date belongs to which PO.
9. hsn_code: ONLY the HSN / SAC / tariff-code column: a 4-, 6- or 8-digit code printed like "8431 49 90" or "84314980". Tables often have a separate short "Item No" / "Line No" column (10, 120, 160...) right next to it -- that is NOT the HSN: never use it, and never join it onto the code. Null if no HSN is printed. If the table prints both an exporter-country tariff column ("HTS") and an "INDIA HTS" column, the HSN is the INDIA HTS value (e.g. "8537.10.10", not the longer "8537.10.9199").
10. quantity: Exact quantity for that specific line item (numeric or null). Watch for a "." used as a THOUSANDS separator rather than a decimal point (common on European-format invoices) -- e.g. "2.592" printed in a whole-count unit's (NOS/PCS/EA) quantity column means 2,592, not 2.592. You can tell which reading is right by checking it against the row's own rate and amount: if reading the number as a plain decimal makes `quantity x unit_price` come nowhere close to the printed amount, but reading the "." as a thousands separator makes it match (see rule 12's confirmed example: quantity "2.592", rate "207.00/100 NOS", amount "5,365.44" -- only 2,592 x 2.07 reproduces that amount, not 2.592 x 2.07), use the thousands-separator reading.
11. unit_of_measurement: Unit of measure (e.g. "PC", "PCS", "NOS", "KG", "SET").
12. unit_price: Price / rate per SINGLE unit of `quantity` for that line item (numeric or null). Some invoices instead quote the rate per a BATCH of units, printed like "207.00/100 NOS", "15.50/1000 PCS", or "Rate: 42.00 per 100" -- i.e. the price for N units, not one. When you see a rate printed with its own "/ N <unit>" or "per N" batch size, set unit_price to the EFFECTIVE price per ONE unit -- (the printed rate) divided by N -- NOT the raw printed number, so that `quantity x unit_price` still equals the invoice's own printed amount for that row. Confirmed real case: quantity 2592, rate printed as "207.00/100 NOS", amount printed as "5,365.44" -- the correct unit_price is 207.00 / 100 = 2.07 (since 2592 x 2.07 = 5365.44), NOT 207.00 (2592 x 207.00 would be 536,544.00, which is not what the document says and is 100x too large). This is normalizing which number represents "per one unit," not computing or correcting a figure -- rule 22 below (copy every digit as printed) is about line_total/amount, not about resolving an explicitly stated batch-rate basis into a per-unit price.
13. line_total: Taxable / total amount for that line item (numeric or null). When a long description wraps across several physical lines (rule 5), the amount/extended-amount column value for the row can get pushed down and print ALONE on a continuation line below the one that carries quantity and unit_price, instead of on that same line -- that continuation line has no quantity or rate of its own (it still is NOT a new line item, per rule 17), just the one bare money figure. Do not leave line_total null and do NOT compute or invent a figure in that case (rule 22): read the bare amount printed on the row's own continuation line(s) and use that. Confirmed real case: the row's own line printed "HSN 84819090 | 15 | 299.23" (quantity 15, unit_price 299.23) and the VERY NEXT line printed only "4,488.45" alongside more wrapped description text -- the correct line_total is 4,488.45 (= 15 x 299.23), not a value guessed from the quantity/unit_price line alone.
14. end_use_code: Extract "EU Code" / "End Use Code" ONLY if explicitly printed on the document. If not printed, set to null. NEVER invent codes.
15. fta_code: Free Trade Agreement code ONLY if explicitly claimed. If not claimed, set to null. NEVER put "AD CODE" here.
16. Use JSON null or "" for missing values, NEVER bare unquoted N/A or None.
17. A row starts a NEW line item ONLY if that row has its OWN quantity and amount/rate printed on it. If a later row only adds another reference/invoice/serial number (e.g. in the leftmost marks-and-numbers column) or continues a wrapped value (like an HSN code split across two lines) WITHOUT a quantity and amount of its own, it is a CONTINUATION of the immediately preceding item -- do not create a new line item for it, and do not duplicate the preceding item's quantity/rate/amount onto it. Example: if row 1 shows "INV-A | description | HSN: | 1 | 500.00 | 500.00" and row 2 (directly below, same item block) shows only "INV-B | 84831099" with no quantity/amount, that is ONE line item, not two. This is independent of whether values match -- do NOT merge two rows just because their quantity/rate/amount happen to be equal: if row 1 and row 2 EACH print their own quantity and amount (even identical ones, e.g. two separate parts that are each qty=1 at the same price), they are two distinct line items and must both be kept.
18. Some invoices bundle a PACKING LIST alongside the commercial invoice, on the same or a later page -- a second table repeating the same part number/description with columns like "Net Wt.(Kgs)" / "Gross Wt.(Kgs)" / "Box No." / "Qty per box" / "Sr. No. of Box" instead of a rate and monetary amount. Do NOT treat a row from a packing-list-style table as a new line item, even though it has its own "quantity" and two numbers that LOOK like they could fill unit_price/line_total by position -- a weight in kilograms is not a price. Recognize this by the column headers (Net Wt., Gross Wt., Box No., Pkgs, Qty/per box) rather than by the row's position on the page. If the same part number/description already appears as a line item from the main pricing table, skip its packing-list repetition entirely rather than emitting a second line item with an empty or weight-derived price.
19. This is a SINGLE, non-interactive call -- there is no follow-up turn, no human waiting to say "yes, continue", and no way for you to send a second message. You MUST return the COMPLETE "line_items" array, covering every row on every page, in this ONE response, no matter how many rows there are (tables with 100+ rows are normal for this task). NEVER truncate the array, NEVER summarize or sample only some rows, and NEVER end your response by asking whether to continue, offering to send the rest in batches, or describing what you would do next -- any such text is not valid JSON and breaks the caller, which cannot see or answer it. If the table is very large, work through it efficiently and tersely, but still emit every row's object in the final JSON.
20. packages: THIS ITEM's OWN physical package count (cartons/cases/boxes/pallets/bags/drums -- whichever word this invoice uses), ONLY if a count is printed specifically within this item's own row or block, separately from any other item's count. Confirmed real case: an invoice's two line items each had their own package-count line (e.g. a "Total no. of Cartons" style label) printed right next to that item's own row -- 108 for item 1, 504 for item 2 (packed on different, item-specific pallet ranges) -- and these must stay 108 and 504 on their respective items, NEVER the same number on both, and NEVER their sum (612) on either. Do not confuse this with a single document-wide package count that covers ALL items together (that one is a header-level concept, not this field) -- if the ONLY package count on the invoice is a single whole-shipment figure with no item-specific breakdown, leave this field null on every item rather than guess or copy that one number onto every row. (numeric or null)
21. If the PDF bundles other documents behind the invoice (purchase order, certificates of analysis, a transporter copy of the invoice, terms), take line items ONLY from the invoice's own item table, once; the same line repeated in those OTHER, separate documents is not another item. BUT one item table that continues over several pages is ONE table: extract the rows of EVERY page, and do not skip a page because it repeats the invoice header. This rule is about a SEPARATE document repeating a row -- it never applies to two rows inside the invoice's own single item table, no matter how identical they look (see rule 24).
22. Copy every digit of quantity, rate and amount as printed; never compute or "correct" a figure; null if not printed.
23. country_of_origin: ONLY a per-row country-of-origin value printed in that row's own column (headed "COO", "Country of Origin" or "Origin"), copied as printed (e.g. "CN", "VN", "MX"). The shipper's / ship-from country is NOT an item's country of origin. Null when the table has no such column.
24. NEVER drop, merge or skip a row of the invoice's OWN item table because it "looks like a duplicate" of another row elsewhere in that SAME table -- not even when the part number, quantity AND unit price are all identical to another row. Two (or more) rows under different PO/order headings that happen to print the exact same part number at the exact same quantity and rate are completely normal (the same part was simply ordered again on a later PO) and are EACH their own separate line item: every one of them belongs in line_items, with its own order_number. Only rule 17's test decides whether a row is a new item -- does THIS row carry its own quantity and amount -- never "does an identical-looking row already exist earlier in my output." Rule 21's "the same line repeated... is not another item" is ONLY about a line item appearing again in a genuinely SEPARATE document bundled behind the invoice (a purchase order copy, a certificate, a transporter's copy of the invoice) -- it NEVER means two distinct rows inside the invoice's own single item table, even if their values match exactly. Confirmed real case: invoice 2608008 (SEFEE) printed the same part number at qty 1 / rate 29.4202 three separate times, under three different PO headings (211900, 212000, 215000); the model treated the middle occurrence as a repeat of one of the others and silently dropped it, undercounting the invoice's own printed total by the dropped row's amount. Before you finalize line_items, COUNT the physical rows you can see printed in the table (on every page) and confirm your array has exactly that many entries -- if your count is short, you dropped a row exactly like this one, go back and find it.
"""


# end_use_code/fta_code/packages have no real column left to land in for
# these two shipment types ("focus" EXP/IMP templates only keep from-invoice
# columns, and all three of those map to master-data columns) and -- unlike
# product_description/line_total -- nothing else in the pipeline (dedup,
# total-reconciliation in reextraction.py) reads them either, so it's safe
# to stop asking the LLM for them at all here. Every OTHER shipment type
# keeps asking for all three, unchanged.
# The SEZ templates have no end-use, FTA or package column marked "from
# invoice" either (template_item_fields maps none of them), so the same
# three are dropped for them.
_UNUSED_GENERIC_LINE_ITEM_FIELDS: dict[str, frozenset[str]] = {
    "export": frozenset({"end_use_code", "fta_code", "packages"}),
    "import": frozenset({"end_use_code", "fta_code", "packages"}),
    "SEZ export Template": frozenset({"end_use_code", "fta_code", "packages"}),
    "SEZ import Template": frozenset({"end_use_code", "fta_code", "packages"}),
}

_LINE_ITEM_JSON_EXAMPLE_LINES: dict[str, str] = {
    "end_use_code": '      "end_use_code": null,\n',
    "fta_code": '      "fta_code": null,\n',
    "packages": '      "packages": null,\n',
}
_LINE_ITEM_RULE_PREFIXES: dict[str, str] = {
    "end_use_code": "14. end_use_code:",
    "fta_code": "15. fta_code:",
    "packages": "20. packages:",
}


def _line_items_system_prompt(excluded_fields: frozenset[str] = frozenset()) -> str:
    """Returns _LINE_ITEMS_SYSTEM_PROMPT with the JSON-example line and the
    numbered rule for each field in `excluded_fields` removed -- rule
    numbers are intentionally left as-is (several rules cross-reference each
    other by number, e.g. "per rule 17"), so a removed rule just leaves a
    gap in the numbering rather than shifting every rule after it."""
    if not excluded_fields:
        return _LINE_ITEMS_SYSTEM_PROMPT
    drop_json_lines = {_LINE_ITEM_JSON_EXAMPLE_LINES[f] for f in excluded_fields if f in _LINE_ITEM_JSON_EXAMPLE_LINES}
    drop_rule_prefixes = tuple(p for f, p in _LINE_ITEM_RULE_PREFIXES.items() if f in excluded_fields)
    kept_lines = [
        line for line in _LINE_ITEMS_SYSTEM_PROMPT.splitlines(keepends=True)
        if line not in drop_json_lines and not line.lstrip().startswith(drop_rule_prefixes)
    ]
    return "".join(kept_lines)


_GENERIC_TO_REAL_ITEM_FIELDS: dict[str, dict[str, str]] = {
    "export": {
        "item_ser_no": "Item_Ser_No",
        "hsn_code": "Item_RITC",
        "product_description": "Item_Desc",
        "unit_of_measurement": "Item_Unit1",
        "quantity": "Item_Qty",
        "unit_price": "Item_Unit_Price",
        "line_total": "ItmTaxableVal",
        "end_use_code": "Item_End_Use",
        "fta_code": "FTA Code",
        "packages": "ItmTotpkg",
        "country_of_origin": "Itm_Source_Cntry",
    },
    "import": {
        "item_ser_no": "SL_No",
        "hsn_code": "Item_RITC",
        "product_description": "Item_Desc1",
        "unit_of_measurement": "Item_Unit",
        "quantity": "Item_Qty",
        "unit_price": "Item_Unit_Price",
        "line_total": "Item_Taxable_Val",
        "end_use_code": "Item_End_Use",
        "country_of_origin": "Item_Country_Org",
    },
}

def _apply_field_substitutions(prompt: str, mapping: dict[str, str]) -> str:
    """Replaces every generic field name in `prompt` with its real template
    column name, in ONE regex pass -- not a chain of sequential
    str.replace() calls (the previous approach).

    Two confirmed-possible failure modes that approach had, neither of
    which has fired yet (today's export/import mappings are small and were
    manually checked), but both of which a future added field could trip
    with nothing to catch it at review time -- the prompt SOURCE still
    looks fine; only the generated, substituted prompt actually sent to the
    model would be wrong:
      - Substring collisions: a plain str.replace() matches a generic name
        anywhere it appears, including inside an unrelated word in the
        prompt's own prose, not just as a whole word. `\\b...\\b` here
        means a generic name only ever matches as a complete word.
      - Cascading re-matches: each sequential .replace() rescans the WHOLE
        prompt, so a later generic name in the loop could accidentally
        match text a PREVIOUS replacement just produced (e.g. if some
        future field's real column name happened to contain another
        field's generic name). Building one combined pattern and
        substituting in a single pass means every match is found against
        the ORIGINAL prompt text, never against another match's output.
        Trying longer generic names first (via the length-sort) also means
        a short generic name that is a prefix of a longer one (e.g. "unit"
        vs. "unit_price") can never hijack part of the longer one's match.
    """
    if not mapping:
        return prompt
    ordered = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(r"\b(" + "|".join(re.escape(g) for g in ordered) + r")\b")
    return pattern.sub(lambda m: mapping[m.group(1)], prompt)


# Template-file shipment types whose chunked calls skip the columns the core
# line-items call already fills. validate._map_template_file_item writes the
# core value over whatever a chunk returned for those columns, so asking a
# chunk for them only spends tokens. Logysis/iCaffe are left as they are.
_CORE_COLUMNS_FROM_TEMPLATE_FILE = frozenset({"SEZ export Template", "SEZ import Template"})


def item_core_real_fields(shipment_type: str) -> set[str]:
    """Item-sheet columns the core line-items call already fills, so the
    chunked calls never ask for them a second time."""
    if shipment_type in _CORE_COLUMNS_FROM_TEMPLATE_FILE:
        from invoice_extractor.schema.template_item_fields import GENERIC_KEY_TO_CONCEPT, item_fields_for_template
        columns = item_fields_for_template(shipment_type)
        return {columns[c] for c in GENERIC_KEY_TO_CONCEPT.values() if columns.get(c)}
    return set(_GENERIC_TO_REAL_ITEM_FIELDS.get(shipment_type, {}).values())


# Shipment types whose item sheet's own "long tail" (the columns left over
# after item_core_real_fields) is small enough that asking for it in the SAME
# call as the core fields (via extract_line_items's own "ADDITIONAL TEMPLATE
# FIELDS" section, see _build_line_items_prompt) never comes close to the
# per-call field budget the chunked calls are built around (CHUNK_SIZE=12 in
# chunked_extraction.py) -- merged, the worst case among these four is SEZ
# export's ITEM sheet at 5 core + 7 leftover = 12 fields, still at the same
# cap a single chunk call would itself respect. For these, the orchestrator
# folds the leftover fields into the core call and skips the now-redundant
# chunk call for the item sheet entirely (export's separate DRAWBACK sheet
# still gets its own chunk call -- it is a different row set, not mergeable).
# Logysis/iCaffe are deliberately excluded: their item sheets carry far more
# leftover fields than this budget allows in one call, which is exactly what
# the chunking was built to handle for them.
MERGE_EXTRA_FIELDS_INTO_ITEMS_CALL = frozenset(
    {"export", "import", "SEZ export Template", "SEZ import Template"}
)


_GENERIC_ITEM_CONCEPTS: frozenset[str] = frozenset(
    generic for mapping in _GENERIC_TO_REAL_ITEM_FIELDS.values() for generic in mapping
)


_LINE_ITEM_PASSTHROUGH_FIELDS = ("part_number", "part_numbers", "order_number")

_LINE_ITEM_ROUTING_FIELDS = ("invoice_ref",)


def _build_line_items_prompt(
    schema: dict[str, Any] | None, shipment_type: str | None, item_sheet_name: str | None,
    include_extra_fields: bool = True,
) -> str:
    base_prompt = _line_items_system_prompt(_UNUSED_GENERIC_LINE_ITEM_FIELDS.get(shipment_type, frozenset()))
    if not schema or not shipment_type or not item_sheet_name:
        return base_prompt

    mapping = _GENERIC_TO_REAL_ITEM_FIELDS.get(shipment_type, {})
    prompt = _apply_field_substitutions(base_prompt, mapping)

    if not include_extra_fields:
        return prompt

    item_fields = schema.get(item_sheet_name, {}).get("fields", [])
    aliases = schema.get(item_sheet_name, {}).get("aliases", {})
    # item_core_real_fields, not just this shipment_type's entry (if any) in
    # _GENERIC_TO_REAL_ITEM_FIELDS -- that dict only has export/import, so for
    # a _CORE_COLUMNS_FROM_TEMPLATE_FILE type (SEZ) `mapping` is always {},
    # which would list EVERY item field as "extra" here, including the ones
    # the base prompt already asks for under their generic name -- asking for
    # the same value twice, under two different key names, in one response.
    covered = item_core_real_fields(shipment_type)
    extra_fields = [f for f in item_fields if f not in covered]
    if extra_fields:
        lines = [
            "\n\nADDITIONAL TEMPLATE FIELDS -- this specific template also defines the columns below. "
            "Include them too, using the EXACT names given here as JSON keys directly in each line item "
            "object, ONLY when a value is explicitly printed for that specific row; omit a field "
            "entirely (do not include it as null) when it is not printed. Never guess or invent a value "
            "for any of these:",
        ]
        for field in extra_fields:
            als = aliases.get(field) or []
            if als:
                lines.append(f"- {field} (also printed as: {', '.join(als)})")
            else:
                lines.append(f"- {field}")
        prompt += "\n".join(lines)

    return prompt


def _translate_real_columns_to_generic(
    items: list[dict[str, Any]], shipment_type: str | None,
) -> list[dict[str, Any]]:
    if not shipment_type:
        return [r for r in items if isinstance(r, dict)]
    mapping = _GENERIC_TO_REAL_ITEM_FIELDS.get(shipment_type, {})
    real_to_generic = {real: generic for generic, real in mapping.items()}
    kept_as_is = _LINE_ITEM_PASSTHROUGH_FIELDS + _LINE_ITEM_ROUTING_FIELDS

    translated: list[dict[str, Any]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        out: dict[str, Any] = {}
        extra: dict[str, Any] = {}
        for key, value in row.items():
            if key in real_to_generic:
                out[real_to_generic[key]] = value
            elif key in kept_as_is:
                out[key] = value
            elif key in _GENERIC_ITEM_CONCEPTS:
                out[key] = value
            else:
                extra[key] = value
        if extra:
            out["_extra_template_fields"] = extra
        translated.append(out)
    return translated


def _translate_generic_to_real_for_display(
    items: list[dict[str, Any]], shipment_type: str | None,
) -> list[dict[str, Any]]:
    if not shipment_type:
        return items
    mapping = _GENERIC_TO_REAL_ITEM_FIELDS.get(shipment_type, {})
    out = []
    for row in items:
        if not isinstance(row, dict):
            continue
        extra = row.get("_extra_template_fields") or {}
        translated = {mapping.get(k, k): v for k, v in row.items() if k != "_extra_template_fields"}
        translated.update(extra)
        out.append(translated)
    return out


@_llm_retry
async def _call_header_model(client: AsyncOpenAI, request_kwargs: dict[str, Any]):
    async with llm_slot():
        return await client.chat.completions.create(**request_kwargs)


@_llm_retry
async def _call_line_items_model(client: AsyncOpenAI, request_kwargs: dict[str, Any]):
    async with llm_slot():
        return await client.chat.completions.create(**request_kwargs)


async def extract_invoice_header(
    invoice_text: str,
    tables_text: str = "",
    model: str = "gpt-4.1-nano",
    api_key: str | None = None,
    feedback: str | None = None,
    previous_result: dict[str, Any] | None = None,
    failed_part: dict[str, Any] | None = None,
    extra_instruction: str | None = None,
    schema: dict[str, Any] | None = None,
    item_sheet_name: str | None = None,
    include_sheets_block: bool = True,
) -> tuple[dict[str, Any], dict[str, int]]:
    client = AsyncOpenAI(api_key=api_key or os.environ.get("OPENAI_API_KEY"))
    system_prompt = (
        _build_header_prompt(schema, item_sheet_name, include_sheets_block=include_sheets_block)
        if schema else _HEADER_SYSTEM_PROMPT
    )

    user_content = "INVOICE TEXT:\n" + invoice_text
    if tables_text:
        user_content = "EXTRACTED TABLES:\n" + tables_text + "\n\n" + user_content
    if feedback or failed_part:
        retry_prompt_text = (
            "\n\n================================================================================\n"
            ">>> RETRY PROMPT: CORRECTION REQUIRED FOR FAILED PARTS <<<\n"
            "================================================================================\n"
        )
        if failed_part:
            retry_prompt_text += (
                "--- FAILED PART (SPECIFIC FIELDS THAT FAILED) ---\n"
                + json.dumps(failed_part, indent=2, ensure_ascii=False)
                + "\n\n"
            )
        retry_prompt_text += (
            "--- YOUR PREVIOUS EXTRACTION (for reference) ---\n"
            + json.dumps(previous_result or {}, ensure_ascii=False)
            + "\n\n--- VALIDATION FEEDBACK ---\n" + (feedback or "Please fix the failing fields.")
            + "\n\n--- RETRY INSTRUCTIONS ---\n"
            "1. Carefully check the source INVOICE TEXT above for the correct values.\n"
            "2. Fix ONLY the failed fields indicated in the FAILED PART / VALIDATION FEEDBACK.\n"
            "3. Do not modify or invent other fields that were not flagged.\n"
            "4. Return the complete corrected JSON following the schema strictly.\n"
            "================================================================================"
        )
        user_content += retry_prompt_text
    if extra_instruction:
        user_content += "\n\n" + extra_instruction

    request_kwargs = dict(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    )
    if not _is_reasoning_model(model):
        request_kwargs["response_format"] = {"type": "json_object"}

    logger.info("Calling OpenAI (Pass 1 - Header): model=%s", model)
    print_llm_input_text("HEADER PASS", user_content)
    resp = await _call_header_model(client, request_kwargs)
    usage = _extract_usage(resp)
    raw = resp.choices[0].message.content
    return _extract_json(raw), usage


async def extract_line_items(
    invoice_text: str,
    tables_text: str = "",
    model: str = "gpt-4.1-nano",
    api_key: str | None = None,
    feedback: str | None = None,
    previous_result: list[dict[str, Any]] | None = None,
    reasoning_effort: str | None = None,
    extra_instruction: str | None = None,
    schema: dict[str, Any] | None = None,
    shipment_type: str | None = None,
    item_sheet_name: str | None = None,
    known_invoice_numbers: list[str] | None = None,
    include_extra_fields: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    client = AsyncOpenAI(api_key=api_key or os.environ.get("OPENAI_API_KEY"))
    system_prompt = _build_line_items_prompt(
        schema, shipment_type, item_sheet_name, include_extra_fields=include_extra_fields,
    )

    user_content = "INVOICE TEXT:\n" + invoice_text
    if tables_text:
        user_content = "EXTRACTED TABLES:\n" + tables_text + "\n\n" + user_content
    if known_invoice_numbers and len(known_invoice_numbers) > 1:
        user_content += (
            "\n\nThis document bundles MULTIPLE separate invoices, numbered: "
            + ", ".join(known_invoice_numbers)
            + ". Add an \"invoice_ref\" field to EVERY line item: whichever of these numbers "
            "that row's own invoice block belongs to (copy it exactly as given above). "
            "Never split one invoice's own items across two different invoice_ref values."
        )
    if feedback:
        display_previous = _translate_generic_to_real_for_display(previous_result or [], shipment_type)
        user_content += (
            "\n\n--- YOUR PREVIOUS EXTRACTION (for reference) ---\n"
            + json.dumps({"line_items": display_previous}, ensure_ascii=False)
            + "\n\n--- VALIDATION FEEDBACK ---\n" + feedback
        )
    if extra_instruction:
        user_content += "\n\n" + extra_instruction

    request_kwargs = dict(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    )
    if not _is_reasoning_model(model):
        request_kwargs["response_format"] = {"type": "json_object"}
    else:
        request_kwargs["reasoning_effort"] = reasoning_effort or "minimal"
        request_kwargs["verbosity"] = "low"

    logger.info("Calling OpenAI (Pass 2 - Line Items): model=%s", model)
    print_llm_input_text("ITEMS PASS", user_content)
    resp = await _call_line_items_model(client, request_kwargs)
    usage = _extract_usage(resp)
    raw = resp.choices[0].message.content
    data = _extract_json(raw)

    items: list[dict[str, Any]] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("line_items", "items", "ITEM", "items_list"):
            if key in data and isinstance(data[key], list):
                items = data[key]
                break

    return _translate_real_columns_to_generic(items, shipment_type), usage


def _render_sheets_block(schema: dict[str, Any], item_sheet_name: str) -> str:
    lines = [
        "Most invoices do NOT print customs-filing-stage data (license registrations, AR4/drawback claim numbers, job-work references, scheme codes, ...) at all -- that data is usually added later by whoever files the shipping bill or bill of entry. The fields below are listed in case a FEW of them genuinely ARE printed on this specific document; do NOT invent, guess, or derive any value that isn't explicitly there.",
        "",
        "For each sheet below that has at least one field you can find an explicit value for on THIS document, return an array of row objects under that sheet's own key (exact key name as given below). Every row MUST include its own item-link field (\"Item_No\" or \"Item No\", whichever this sheet lists) holding the SAME item serial number the line-items table uses for the row this data belongs to. Omit a sheet's key entirely if you found nothing for any of its fields on this document -- do not include it as an empty array.",
        "",
        "SHEETS AND THEIR COLUMNS:",
    ]
    for sheet_name, info in schema.items():
        if sheet_name == item_sheet_name:
            continue
        lines.append(f"\n### {sheet_name}")
        for field in info["fields"]:
            aliases = info.get("aliases", {}).get(field) or []
            if aliases:
                lines.append(f"- {field} (also printed as: {', '.join(aliases)})")
            else:
                lines.append(f"- {field}")
    return "\n".join(lines)


def _build_header_prompt(
    schema: dict[str, Any] | None, item_sheet_name: str | None,
    include_sheets_block: bool = True,
) -> str:
    if not schema or not item_sheet_name or not include_sheets_block:
        return _HEADER_SYSTEM_PROMPT
    sheets_block = _render_sheets_block(schema, item_sheet_name)
    if not sheets_block.strip():
        return _HEADER_SYSTEM_PROMPT
    return (
        _HEADER_SYSTEM_PROMPT
        + "\n\n================================================================================\n"
        "ADDITIONALLY, this document may be covered by the India-customs template below -- "
        "extract any of ITS fields too, if explicitly printed:\n"
        "================================================================================\n\n"
        + sheets_block
        + "\n\nReturn these, if anything was found, under an ADDITIONAL top-level \"extra_sheets\" key "
        "in the SAME JSON object as the header fields above, e.g.:\n"
        "{\"invoice_number\": ..., \"supplier_name\": ..., ..., "
        "\"extra_sheets\": {\"<SheetName>\": [ {\"<ColumnName>\": value, ...}, ... ]}}\n"
        "Omit \"extra_sheets\" entirely (or any sheet within it) if nothing was found for it."
    )


_PAGE_MARKER_RE = re.compile(r"^=+\s*PAGE\s+\d+\s+OF\s+\d+", re.MULTILINE)

_LINE_ITEMS_CHUNK_PAGE_THRESHOLD = 3

_LINE_ITEMS_CHUNK_CONCURRENCY = 4

_LINE_ITEMS_PAGES_PER_CHUNK = 2

_LINE_ITEMS_PER_PAGE_THRESHOLD = 5

_FINE_RETRY_REASONING_EFFORT = "medium"


def _split_text_by_page(text: str) -> list[str]:
    starts = [m.start() for m in _PAGE_MARKER_RE.finditer(text)]
    if len(starts) <= 1:
        return [text]
    starts.append(len(text))
    return [text[starts[i]:starts[i + 1]] for i in range(len(starts) - 1)]


def _group_pages_into_chunks(pages: list[str], pages_per_chunk: int) -> list[str]:
    if pages_per_chunk <= 1:
        return pages
    return ["\n\n".join(pages[i:i + pages_per_chunk]) for i in range(0, len(pages), pages_per_chunk)]


_HEADER_QTY_RE = re.compile(r"\b(?:qty|quantity|qnty)\b", re.IGNORECASE)
_HEADER_ITEM_RE = re.compile(r"\b(?:description|hsn|part\s*no|item)\b", re.IGNORECASE)
_DATA_ROW_RE = re.compile(r"^\s*\d+\s*[│|]")
_DATA_LINE_HINT_RE = re.compile(r"\d[\d,]*\.\d{2,}|\b\d{6,}\b|\b\d{1,2}-[A-Za-z]{3}-\d{2,4}\b")

_PACKING_LIST_RE = re.compile(
    r"\bpacking\s*list\b"
    r"|\bnet\s*(?:wt\.?|weight)\b"
    r"|\bgross\s*(?:wt\.?|weight)\b"
    r"|\bbox\s*no\.?\b"
    r"|\bqty\s*per\s*box\b"
    r"|\bpkgs?\.?\b"
    r"|\btotal\s*quantity\b"
    r"|\bno\.?\s*of\s*pallet\b"
    r"|\bdimensions?\b",
    re.IGNORECASE,
)


def _is_packing_list_only_page(page_text: str) -> bool:
    return bool(_PACKING_LIST_RE.search(page_text)) and not _table_header_context(page_text)


def _table_header_context(page_text: str) -> str:
    lines = page_text.splitlines()
    for i, line in enumerate(lines):
        if _HEADER_QTY_RE.search(line) and _HEADER_ITEM_RE.search(line) and not re.match(r"^\s*\d", line):
            block = [line]
            for nxt in lines[i + 1:i + 6]:
                if not nxt.strip():
                    continue
                if _DATA_ROW_RE.match(nxt) or _DATA_LINE_HINT_RE.search(nxt):
                    break
                block.append(nxt)
            return "\n".join(x.rstrip() for x in block)
    return ""


_TRANSPORT_DOC_RE = re.compile(r"\bair\s*waybill\b|\bbill\s+of\s+lading\b", re.IGNORECASE)
_TRANSPORT_FORM_RE = re.compile(
    r"shipper'?s\s+(?:name\s+and\s+address|account\s+number)|consignee'?s\s+(?:name\s+and\s+address|account\s+number)"
    r"|nature\s+and\s+quantity\s+of\s+goods|notify\s+part(?:y|ies)",
    re.IGNORECASE,
)


def _is_transport_document_page(page_text: str) -> bool:
    return bool(_TRANSPORT_DOC_RE.search(page_text)) and len(_TRANSPORT_FORM_RE.findall(page_text)) >= 2


def _drop_transport_document_pages(invoice_text: str) -> str:
    pages = _split_text_by_page(invoice_text)
    if len(pages) < 2:
        return invoice_text
    kept = [pg for pg in pages if not _is_transport_document_page(pg)]
    if not kept or len(kept) == len(pages):
        return invoice_text
    logger.info("Line-items pass: skipping %d air-waybill / bill-of-lading page(s)", len(pages) - len(kept))
    return "".join(kept)


async def extract_line_items_chunked(
    invoice_text: str,
    tables_text: str = "",
    model: str = "gpt-4.1-nano",
    api_key: str | None = None,
    feedback: str | None = None,
    previous_result: list[dict[str, Any]] | None = None,
    fine_chunks: bool = False,
    extra_instruction: str | None = None,
    schema: dict[str, Any] | None = None,
    shipment_type: str | None = None,
    item_sheet_name: str | None = None,
    known_invoice_numbers: list[str] | None = None,
    include_extra_fields: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    invoice_text = _drop_transport_document_pages(invoice_text)
    pages = _split_text_by_page(invoice_text)
    completeness_retry = fine_chunks and len(pages) >= 2
    proactive_fine = len(pages) > _LINE_ITEMS_PER_PAGE_THRESHOLD and len(pages) >= 2
    fine = completeness_retry or proactive_fine
    if not fine and len(pages) <= _LINE_ITEMS_CHUNK_PAGE_THRESHOLD:
        return await extract_line_items(
            invoice_text, tables_text=tables_text, model=model, api_key=api_key,
            feedback=feedback, previous_result=previous_result,
            extra_instruction=extra_instruction,
            schema=schema, shipment_type=shipment_type, item_sheet_name=item_sheet_name,
            known_invoice_numbers=known_invoice_numbers,
            include_extra_fields=include_extra_fields,
        )

    import asyncio
    if fine:
        header_ctx = _table_header_context(pages[0])
        packing_list_warning = (
            "WARNING: if THIS page is a PACKING LIST (columns like \"Net Wt.\", \"Gross Wt.\", "
            "\"Box No.\", \"Qty per box\", \"Pkgs\" instead of a rate and monetary amount), it is "
            "NEVER a new line item, even though it repeats a part number/description and has its "
            "own quantity -- a weight or box count is not a price. A page like this was already "
            "priced on an earlier page; return an EMPTY line_items list for THIS page rather than "
            "inventing a rate or amount for it.\n\n"
        )
        prefix = packing_list_warning + (
            "COLUMN HEADERS OF THE ITEM TABLE (copied from page 1 as context only -- extract rows "
            "ONLY from the page text below this block, never from the headers themselves. The page "
            "below may contain NO item rows at all (e.g. a final totals, terms or packing page) -- "
            "in that case return an empty line_items list):\n"
            + header_ctx + "\n\n"
        ) if header_ctx else packing_list_warning
        groups = [pages[0]]
        for page in pages[1:]:
            if _is_packing_list_only_page(page):
                groups[-1] = groups[-1] + "\n\n" + page
            else:
                groups.append(page)
        chunks = [groups[0]] + [prefix + g for g in groups[1:]]
        chunk_feedback = None if completeness_retry else feedback
        logger.info(
            "Line-items pass (%s): %d pages grouped into %d call(s) "
            "(packing-list-only pages merged with the page before them)",
            "completeness retry" if completeness_retry else "proactive -- exceeds "
            f"{_LINE_ITEMS_PER_PAGE_THRESHOLD}-page threshold",
            len(pages), len(groups),
        )
    else:
        chunks = _group_pages_into_chunks(pages, _LINE_ITEMS_PAGES_PER_CHUNK)
        chunk_feedback = feedback
        logger.info(
            "Line-items pass: %d pages exceeds the %d-page single-call threshold -- "
            "splitting into %d calls of up to %d page(s) each (max %d concurrent)",
            len(pages), _LINE_ITEMS_CHUNK_PAGE_THRESHOLD, len(chunks), _LINE_ITEMS_PAGES_PER_CHUNK,
            _LINE_ITEMS_CHUNK_CONCURRENCY,
        )
    semaphore = asyncio.Semaphore(_LINE_ITEMS_CHUNK_CONCURRENCY)

    chunk_effort = _FINE_RETRY_REASONING_EFFORT if fine else None

    async def _bounded_extract(chunk_text: str):
        async with semaphore:
            return await extract_line_items(
                chunk_text, model=model, api_key=api_key, feedback=chunk_feedback,
                reasoning_effort=chunk_effort, extra_instruction=extra_instruction,
                schema=schema, shipment_type=shipment_type, item_sheet_name=item_sheet_name,
                known_invoice_numbers=known_invoice_numbers,
                include_extra_fields=include_extra_fields,
            )

    page_results = await asyncio.gather(*(_bounded_extract(chunk_text) for chunk_text in chunks))

    items: list[dict[str, Any]] = []
    total_usage = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}
    for page_items, usage in page_results:
        items.extend(page_items)
        for k in total_usage:
            total_usage[k] += usage.get(k, 0)

    return items, total_usage


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


_COMBINED_SEP_RE = re.compile(r"\s+/\s*|\s*/\s+")
_OCR_CONFUSABLE = str.maketrans({"I": "1", "L": "1", "O": "0"})


def _split_combined_parts(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    return [p.strip() for p in _COMBINED_SEP_RE.split(str(value)) if p.strip()]


def _ocr_key(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper().translate(_OCR_CONFUSABLE))


def collapse_duplicate_invoice_refs(header_raw: dict[str, Any], invoice_text: str) -> list[str]:
    numbers = _split_combined_parts(header_raw.get("invoice_number"))
    if len(numbers) < 2:
        return []
    keys = [_ocr_key(n) for n in numbers]
    if len(set(keys)) == len(keys):
        return []

    dates = _split_combined_parts(header_raw.get("invoice_date"))
    totals = _split_combined_parts(header_raw.get("invoice_total"))
    dates_aligned = len(dates) == len(numbers)
    totals_aligned = len(totals) == len(numbers)

    groups: dict[str, list[int]] = {}
    for i, k in enumerate(keys):
        groups.setdefault(k, []).append(i)

    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        if dates_aligned and len({dates[i] for i in idxs}) > 1:
            return []
        if totals_aligned:
            vals = {_to_float(totals[i]) for i in idxs}
            if len(vals) > 1 or None in vals:
                return []

    def _best_spelling(idxs: list[int]) -> int:
        return max(
            idxs,
            key=lambda i: (
                sum(c.isalpha() for c in numbers[i]),
                invoice_text.count(numbers[i]),
                -i,
            ),
        )

    kept: list[tuple[int, int]] = []
    for idxs in groups.values():
        kept.append((_best_spelling(idxs), idxs[0]))
    kept.sort(key=lambda pair: pair[1])

    old = header_raw.get("invoice_number")
    header_raw["invoice_number"] = " / ".join(numbers[best] for best, _ in kept)
    if dates_aligned:
        header_raw["invoice_date"] = " / ".join(dates[first] for _, first in kept)
    if totals_aligned:
        header_raw["invoice_total"] = " / ".join(totals[first] for _, first in kept)
    return [
        f"invoice_number '{old}' collapsed to '{header_raw['invoice_number']}' -- the same "
        f"invoice number read differently by OCR on different pages, not separate invoices"
    ]


_SUPPLIER_INVOICE_FORMATS = (
    {
        "name": "Hetero",
        "supplier": re.compile(r"\bHETER[O0]\b", re.IGNORECASE),
        "valid": re.compile(r"^SI\d{10}$"),
        "misread": re.compile(r"^[S5B8][I1l!|]1?(?P<core>\d{10})$", re.IGNORECASE),
        "canonical": "SI{core}",
    },
)


def repair_invoice_number_by_supplier_format(header_raw: dict[str, Any], invoice_text: str) -> list[str]:
    supplier = str(header_raw.get("supplier_name") or "")
    fmt = next((f for f in _SUPPLIER_INVOICE_FORMATS if f["supplier"].search(supplier)), None)
    parts = _split_combined_parts(header_raw.get("invoice_number"))
    if fmt is None or not parts:
        return []

    notes: list[str] = []
    repaired: list[str] = []
    for part in parts:
        new = part
        if not fmt["valid"].match(part):
            m = fmt["misread"].match(part)
            if m and m.group("core") in (invoice_text or ""):
                new = fmt["canonical"].format(core=m.group("core"))
        if new != part:
            notes.append(
                f"invoice_number '{part}' repaired to '{new}': {fmt['name']} invoice numbers are "
                f"'SI' + 10 digits and OCR misread the prefix (the digits are unchanged)"
            )
        repaired.append(new)
    if notes:
        header_raw["invoice_number"] = " / ".join(repaired)
    return notes


_NUMBER_TOKEN_RE = re.compile(r"(?<![\d.])\d[\d,]*(?:\.\d+)?(?!\d)")


def _numbers_in_text(text: str) -> set:
    from decimal import Decimal, InvalidOperation
    found = set()
    for tok in _NUMBER_TOKEN_RE.findall(text or ""):
        try:
            found.add(Decimal(tok.replace(",", "")))
        except InvalidOperation:
            pass
    return found


_HSN_SPACED_RE = re.compile(r"(?<![\d.,/-])\d{4} \d{2}(?: \d{2})?(?![\d.,])")
_HSN_PLAIN_RE = re.compile(r"(?<![\d.,/-])\d{8}(?![\d.,])")


def _squash_row(s: str) -> str:
    return re.sub(r"[│|\s]+", " ", s).strip().lower()


def _row_keys(item: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    part = str(item.get("part_number") or "").strip()
    if len(part) >= 4:
        keys.append(part.lower())
    if keys:
        return keys
    # product_description is only a FALLBACK for rows with no usable part
    # number -- a generic English translation of a part's category (e.g.
    # "BACKSHELL") is routinely shared by several distinct part numbers on
    # the same invoice, so using it as an always-on additional match (on
    # top of an already-specific part_number) pulls in other items' rows
    # too. Confirmed real case: 2608008 (SEFEE import invoice) -- row 4
    # (part SE0650001236, desc "BACKSHELL", qty 1, already-correct
    # unit_price/line_total 20.8342/20.83) matched a same-described but
    # different part's row (SE0650020535, also "BACKSHELL") plus ITS
    # neighboring row via the continuation window; those two unrelated
    # rows happened to share quantity 3.00, which
    # `_repair_shifted_price_columns` mistook for row 4's own duplicated
    # Basic Value/Total and used to overwrite its already-correct values.
    desc = _squash_row(str(item.get("product_description") or ""))
    if len(desc) >= 8:
        keys.append(desc[:20])
    return keys


def _source_row_lines(item: dict[str, Any], invoice_text: str) -> list[str]:
    keys = _row_keys(item)
    if not keys:
        return []
    return [ln for ln in (invoice_text or "").splitlines() if any(k in _squash_row(ln) for k in keys)]


_ROW_START_RE = re.compile(r"^\s*\d{1,3}\s*[│|]\s*\d{1,4}\b")
_BLOCK_STOP_RE = re.compile(r"^\s*(?:total|basic|grand|amount|=)", re.IGNORECASE)


def _source_row_blocks(item: dict[str, Any], invoice_text: str) -> list[str]:
    keys = _row_keys(item)
    if not keys:
        return []
    lines = (invoice_text or "").splitlines()
    blocks: list[str] = []
    for i, ln in enumerate(lines):
        if not any(k in _squash_row(ln) for k in keys):
            continue
        block = [ln]
        for nxt in lines[i + 1:i + 3]:
            if (not nxt.strip() or _ROW_START_RE.match(nxt) or _BLOCK_STOP_RE.match(nxt)
                    or _HSN_SPACED_RE.search(nxt) or _HSN_PLAIN_RE.search(nxt)):
                break
            block.append(nxt)
        blocks.append("\n".join(block))
    return blocks


def _source_row_block(item: dict[str, Any], invoice_text: str) -> str:
    return "\n".join(_source_row_blocks(item, invoice_text))


def _hsn_on_source_row(item: dict[str, Any], invoice_text: str) -> str | None:
    lines = _source_row_lines(item, invoice_text)
    if not lines:
        return None
    spaced: dict[str, str] = {}
    plain: dict[str, str] = {}
    for line in lines:
        for m in _HSN_SPACED_RE.finditer(line):
            spaced.setdefault(m.group(0).replace(" ", ""), m.group(0))
        for m in _HSN_PLAIN_RE.finditer(line):
            plain.setdefault(m.group(0), m.group(0))
    found = spaced or plain
    return next(iter(found.values())) if len(found) == 1 else None


def _repair_hsn_code(item: dict[str, Any], invoice_text: str, row_no: int) -> str | None:
    raw = item.get("hsn_code")
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    s = re.sub(r"\s+", " ", re.sub(r"[^\d ]", " ", str(raw))).strip()
    digits = s.replace(" ", "")
    if not digits or len(digits) in (4, 6, 8):
        return None
    tokens = s.split(" ")
    if len(tokens) >= 2 and len(tokens[0]) <= 4:
        rest = " ".join(tokens[1:])
        if len(rest.replace(" ", "")) in (4, 6, 8) and rest in re.sub(r"\s+", " ", invoice_text or ""):
            item["hsn_code"] = rest
            return (f"[line_items][row {row_no}] hsn_code '{raw}' -> '{rest}': a leading item number "
                    f"was fused onto the HSN code printed in the source")
    if len(digits) <= 3:
        found = _hsn_on_source_row(item, invoice_text)
        if found:
            item["hsn_code"] = found
            return (f"[line_items][row {row_no}] hsn_code '{raw}' is an item number, not an HSN; replaced "
                    f"with '{found}', the only HSN printed on that item's row")
    if len(digits) == 10:
        india = {m for ln in (invoice_text or "").splitlines() if str(raw).strip() in ln
                 for m in re.findall(r"(?<![\d.])\d{4}\.\d{2}\.\d{2}(?![\d.])", ln)
                 if m.replace(".", "")[:6] == digits[:6]}
        if len(india) == 1:
            found = next(iter(india))
            item["hsn_code"] = found
            return (f"[line_items][row {row_no}] hsn_code '{raw}' has 10 digits; the same line prints the "
                    f"8-digit INDIA HTS '{found}', which is the Indian HSN; replaced")
    return None


def _to_decimal(v: Any):
    from decimal import Decimal
    f = _to_float(v)
    return None if f is None else Decimal(str(f))


_MONEY_RE = re.compile(r"(?<![\d.,])\d[\d.,]*[.,]\d{2}(?!\d|[.,]\d)")


def _money_counts(text: str):
    from collections import Counter
    from decimal import Decimal, InvalidOperation
    counts: Counter = Counter()
    for tok in _MONEY_RE.findall(text or ""):
        try:
            counts[Decimal(re.sub(r"[.,]", "", tok[:-3]) + "." + tok[-2:])] += 1
        except InvalidOperation:
            pass
    return counts


_QTY_MARKED_RE = re.compile(
    r"(?<![\d.,])(\d[\d.,]*[.,]\d{2})(?!\d|[.,]\d)\s*[│|]?\s*"
    r"(?:EA(?:CH)?|NOS?|PC(?:S|E)?|KGS?|MTRS?|SETS?|UNITS?|LTRS?|PRS?|PAIRS?|BOX(?:ES)?|CTNS?|DOZ)\b",
    re.IGNORECASE,
)


def _quantity_marked_values(text: str) -> set:
    """Money-shaped tokens immediately followed by a unit-of-measure
    abbreviation (EA, NOS, KG, M...) -- i.e. they are a QUANTITY column
    value, not a price/amount, even though they match the same 2-decimal
    shape `_money_counts` looks for."""
    from decimal import Decimal, InvalidOperation
    found = set()
    for tok in _QTY_MARKED_RE.findall(text or ""):
        try:
            found.add(Decimal(re.sub(r"[.,]", "", tok[:-3]) + "." + tok[-2:]))
        except InvalidOperation:
            pass
    return found


def _repair_shifted_price_columns(item: dict[str, Any], invoice_text: str, row_no: int) -> str | None:
    from decimal import Decimal
    qty, price, total = _to_decimal(item.get("quantity")), _to_decimal(item.get("unit_price")), _to_decimal(item.get("line_total"))
    if qty is None or price is None or total is None or qty <= 0:
        return None
    blocks = _source_row_blocks(item, invoice_text)
    if not blocks:
        return None
    decimal_one_cent = Decimal("0.01")
    per_block = [(blk, _money_counts(blk)) for blk in blocks]
    if any(price in c and total in c and abs(qty * price - total) <= decimal_one_cent for _, c in per_block):
        return None
    def _price_printed(p, counts, block) -> bool:
        if p in counts:
            return True
        digits = str((p * 100).quantize(Decimal("1")))
        return re.search(r"(?<![\d.,])" + re.escape(digits) + r"(?![\d.,])", block) is not None

    pairs = {
        (p, a)
        for block, counts in per_block
        for qty_marked in [_quantity_marked_values(block)]
        for a, n in counts.items() if n >= 2 and a not in qty_marked
        for p in [(a / qty).quantize(decimal_one_cent)]
        if (p != a or qty == 1) and (p * qty).quantize(decimal_one_cent) == a and _price_printed(p, counts, block)
    }
    if len(pairs) != 1:
        return None
    new_price, new_total = next(iter(pairs))
    if float(new_price) == float(price) and float(new_total) == float(total):
        return None
    item["unit_price"], item["line_total"] = float(new_price), float(new_total)
    return (f"[line_items][row {row_no}] unit_price {price} / line_total {total} are not both printed on the "
            f"row; the row prints quantity {qty} x {new_price} = {new_total} (the amount appears twice, as "
            f"Basic Value and Total); corrected to unit_price {new_price}, line_total {new_total}")


_BATCH_RATE_RE = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})*|\d+)[.:](\d{2})\s*/\s*(\d{1,5})\s*[A-Za-z]{2,5}\b")


def _repair_batch_rate_swap(item: dict[str, Any], invoice_text: str, row_no: int) -> str | None:
    """Undo a quantity taken from the price column of a batch-priced row.

    A row printing "66.00 PCE" with a rate of "30,000.00 / 100 PCE" and a total
    of 19,800.00 has quantity 66 at 300.00 each. When the quantity is unreadable
    (a table line through the digits) the model sometimes takes the rate's
    number as the quantity and invents a unit price that reaches the total
    (30,000 x 0.66). The signature: the quantity IS a printed batch rate, and
    the unit price is NOT that rate divided by its batch size. Only then is the
    quantity re-derived, from the printed rate and the printed total, and only
    when that comes out as a clean number."""
    from decimal import Decimal
    qty, price, total = _to_decimal(item.get("quantity")), _to_decimal(item.get("unit_price")), _to_decimal(item.get("line_total"))
    if qty is None or price is None or total is None or qty <= 0 or price <= 0 or total <= 0:
        return None
    for m in _BATCH_RATE_RE.finditer(invoice_text or ""):
        rate = Decimal(m.group(1).replace(",", "") + "." + m.group(2))
        batch = Decimal(m.group(3))
        if batch <= 1 or rate != qty:
            continue
        per_unit = rate / batch
        if abs(price - per_unit) <= Decimal("0.0001"):
            return None
        true_qty = total / per_unit
        if true_qty != true_qty.to_integral_value() and (true_qty * 1000) != (true_qty * 1000).to_integral_value():
            return None
        true_qty = true_qty.normalize() if true_qty != true_qty.to_integral_value() else true_qty.to_integral_value()
        if true_qty == qty:
            return None
        item["quantity"], item["unit_price"] = float(true_qty), float(per_unit)
        return (f"[line_items][row {row_no}] quantity {qty} is the rate printed as '{m.group(0).strip()}', not a "
                f"quantity, and unit_price {price} does not match that rate; the row's own total {total} / "
                f"({rate} per {batch}) gives quantity {true_qty}; corrected to quantity {true_qty}, unit_price {per_unit}")
    return None


# "1.152 EA" on a German invoice is 1,152 pieces, but reads as one point one
# five two: a single point with exactly three digits after it, not part of a
# longer number. Decimal-comma pages keep such values as printed (see
# number_format.py), so only the row's own arithmetic can tell them apart.
_DOT_THOUSANDS_QTY_RE = re.compile(r"(?<![\d.,])(\d{1,3})\.(\d{3})(?!\d|[.,]\d)")
# A rate quoted per N units, printed anywhere on the document: a "Price/100"
# column header, "2,10 EUR /100", "per 1000". A slash after a digit ("283/100")
# is a reference, not a batch size.
_BATCH_SIZE_RE = re.compile(
    r"(?:(?<![\d/])/|\bper\b|\bpro\b|\bje\b)\s*(10|100|1000)(?![\d.,/])", re.IGNORECASE,
)


def _quantity_price_readings(item: dict[str, Any], invoice_text: str) -> list[tuple[Any, Any, str]]:
    """Other readings of a row whose quantity x unit_price misses its printed
    line total: the quantity re-read with its point as a thousands mark
    ("1.152" -> 1152) and/or the row's printed rate divided by a batch size
    printed on the document ("Price/100"). Returns every (quantity,
    unit_price, why) that reproduces the total to the cent. Only lines that
    print the total AND the rate are used, and a re-read quantity must be
    printed on that same line -- so nothing here is invented."""
    from decimal import Decimal
    qty, price, total = (_to_decimal(item.get(k)) for k in ("quantity", "unit_price", "line_total"))
    if qty is None or price is None or total is None or min(qty, price, total) <= 0:
        return []
    cent = Decimal("0.01")
    if abs((qty * price).quantize(cent) - total) <= cent:
        return []
    batch_sizes = {Decimal(m.group(1)) for m in _BATCH_SIZE_RE.finditer(invoice_text or "")}
    readings: list[tuple[Any, Any, str]] = []
    for line in (invoice_text or "").splitlines():
        printed = set(_money_counts(line)) | _numbers_in_text(line)
        if total not in printed:
            continue
        quantities = {qty: ""}
        for m in _DOT_THOUSANDS_QTY_RE.finditer(line):
            if Decimal(m.group(0)) == qty:
                whole = Decimal(m.group(1) + m.group(2))
                quantities[whole] = f"quantity printed as '{m.group(0)}' is {whole} (a point as thousands mark)"
        # The model either copied the printed rate, or already divided it by
        # the batch size; either way the printed rate must be on this line.
        rates = {r for r in (price, *(price * b for b in batch_sizes)) if r in printed}
        for rate in rates:
            for batch in {Decimal(1), *batch_sizes}:
                unit = rate / batch
                for q, why_q in quantities.items():
                    if q == qty and unit == price:
                        continue
                    if abs((q * unit).quantize(cent) - total) <= cent:
                        why_rate = f"the rate {rate.normalize()} is per {batch} units" if batch != 1 else ""
                        readings.append((q, unit, "; ".join(w for w in (why_q, why_rate) if w)))
    return readings


def _pick_reading(readings: list[tuple[Any, Any, str]]) -> tuple[Any, Any, str] | None:
    """Decides which reading from _quantity_price_readings to apply, if any.
    Each entry is (quantity, unit_price, why), all Decimals except `why`.

    Identical rows each print the same total and rate, so one reading can come
    back once per row; those count once (Decimals compare by value, so 0.021
    and 0.0210 are the same). Readings that really differ -- re-read the
    quantity, or divide the rate -- are a guess between two customs values, so
    the row is left as read and QTY_X_UNIT_PRICE flags it instead."""
    distinct: dict[tuple[Any, Any], tuple[Any, Any, str]] = {}
    for qty, price, why in readings:
        distinct.setdefault((qty, price), (qty, price, why))
    return next(iter(distinct.values())) if len(distinct) == 1 else None


def _repair_dot_thousands_quantity(item: dict[str, Any], invoice_text: str, row_no: int) -> str | None:
    """Fixes "1.152 EA" read as 1.152 and/or a "Price/100" rate copied as a
    per-unit price, when the row's printed total shows which reading is meant."""
    choice = _pick_reading(_quantity_price_readings(item, invoice_text))
    if choice is None:
        return None
    new_qty, new_price, why = choice
    old_qty, old_price = item.get("quantity"), item.get("unit_price")
    item["quantity"], item["unit_price"] = float(new_qty), float(new_price)
    return (f"[line_items][row {row_no}] quantity {old_qty} x unit_price {old_price} does not give the printed "
            f"line_total {item.get('line_total')}; {why}; corrected to quantity {float(new_qty):g}, "
            f"unit_price {float(new_price):g}")


# A charge line may open with the sign of its amount: "ADD AIR FREIGHT ...", "Less: Freight".
_CHARGE_LINE_PREFIX = r"(?:(?:add|plus|less|zzgl|zuzüglich)\b\W*)?"


def _drop_charge_rows(items_raw: list[dict[str, Any]], invoice_text: str) -> list[str]:
    notes: list[str] = []
    keep: list[dict[str, Any]] = []
    source_lines = [re.sub(r"[│" + chr(92) + "s]+", " ", ln).strip() for ln in (invoice_text or "").splitlines()]
    for idx, it in enumerate(items_raw, start=1):
        desc = " ".join(re.findall(r"[^\W\d_]+", str(it.get("product_description") or ""))) if isinstance(it, dict) else ""
        if not is_charge_name(desc):
            keep.append(it)
            continue
        first_word = desc.split()[0]
        printed_once = [
            ln for ln in source_lines
            if re.match(r"(?i)^" + _CHARGE_LINE_PREFIX + re.escape(first_word) + r"\b", ln)
            and sum(1 for m in _MONEY_RE.finditer(ln) if not re.match(r"\s*%", ln[m.end():])) == 1
        ]
        if printed_once:
            notes.append(
                f"[line_items][row {idx}] '{desc.title()}' is a charge printed once under the table "
                f"('{printed_once[0][:60]}'), not an item; removed"
            )
        else:
            keep.append(it)
    if len(keep) != len(items_raw):
        items_raw[:] = keep
    return notes


# Values printed right after a purchase-order label ("PO No: 4500123",
# "P.O. # 240300", "Buyer's Order No. 88123") and right after a part-number
# label ("P/N: 1004128", "Part No. AB-12", "Product Code X9"). Used to catch a
# PO number that the model copied into part_number.
_PO_VALUE_RE = re.compile(
    r"(?:\bP\s*[./]?\s*O\b\.?|\bPurchase\s*Order|\bBuyer'?s?\s*Order|\bOrder)"
    r"\s*(?:No\b\.?|Number|Ref\b\.?|#)?\s*[:\-#.]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9\-/.]{2,})",
    re.IGNORECASE,
)
# Every part-number label alias lives in part_numbers.PART_LABEL_ALIASES --
# "Cust P/N", "MFG PART NO.", "APN", "KPN", "Article No", "Customer Material",
# "FG Code", "VISTEON PART NO.", ... -- so a newly seen one is added in a
# single place and the column scan, this text scan and the prompt all follow.
_PART_VALUE_RE = PART_VALUE_RE


def _norm_code(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


# Column headers in a "│"-separated item table (2D layout canvas).
_PO_HEADER_RE = re.compile(
    r"^(?:P\s*[./]?\s*O\b\.?|Purchase\s*Order|Buyer'?s?\s*Order|Order)\s*(?:No\b\.?|Number|Ref\b\.?|#)?\.?$",
    re.IGNORECASE,
)
_PART_HEADER_RE = PART_HEADER_RE


_INTERNAL_PN_RE = re.compile(r"^(?:Internal|Cust(?:omer)?)\b", re.IGNORECASE)

# An owner word in front of a label names WHOSE code it is, which is what the
# priority tiers below rank. A brand name ("VISTEON PART NO.") does not: that
# is a plain part-number column with the company's name on it.
_OWNED_PREFIX_RE = re.compile(
    r"^(?:Manufactur\w*|Mfr|Mfg|M\.?F\.?G|Internal|Customer|Cust|Supplier"
    r"|Seller|Vendor|Buyer)\b",
    re.IGNORECASE,
)

# An explicit part-number column ("Part No", "P/N", "VISTEON PART NO.") and an
# article column ("ART", "Article No"), for the priority tiers below.
_PART_NUMBER_HEADER_RE = re.compile(
    r"^\s*(?:[A-Za-z][A-Za-z&.]{2,}\s*\.?\s*)?"
    r"(?:P\s*[/.]?\s*N|PN|Part\s*\.?\s*(?:No\b|Number|Code|#)?)\s*\.?\s*$",
    re.IGNORECASE,
)
_ARTICLE_HEADER_RE = re.compile(
    r"^\s*(?:[A-Za-z][A-Za-z&.]{2,}\s*\.?\s*)?"
    r"Art(?:icle)?\b\.?\s*(?:No\b|Nr\b|Number|#)?\s*\.?\s*$",
    re.IGNORECASE,
)


def _part_header_priority(header_text: str) -> int:
    """Which part-number column wins when a row has several. Lower goes first:
    0 an explicit "Part Number"/"Part No"/"P/N" column (a brand name in front
    of it, "VISTEON PART NO.", does not demote it), 1 "Article No"/"ART",
    2 the buyer's own "Internal PN"/"Customer PN", 3 every other labeled part
    column -- Manufacturer PN/MPN, Product Code, Material No, Model, a bare
    "Particulars" code column. Ties keep the table's left-to-right order."""
    text = header_text.strip()
    owned = bool(_OWNED_PREFIX_RE.match(text))
    if _PART_NUMBER_HEADER_RE.match(text) and not owned:
        return 0
    if _ARTICLE_HEADER_RE.match(text) and not owned:
        return 1
    if _INTERNAL_PN_RE.match(text):
        return 2
    return 3


_TRAILING_DATE_RE = re.compile(
    r"\s*(?:/|\(|\bdt\.?|\bdated)?\s*\d{1,2}[-./ ](?:\d{1,2}|[A-Za-z]{3})[-./ ]\d{2,4}\)?\s*$",
    re.IGNORECASE,
)


def _cell_bounds(line: str) -> list[int]:
    """Start offsets of each "│"-separated cell of a canvas line, plus the
    line's end, so cell i spans [bounds[i], bounds[i + 1])."""
    starts = [0] + [i + 1 for i, ch in enumerate(line) if ch == "│"]
    return starts + [len(line.rstrip()) + 1]


def _cells_by_position(line: str, header_bounds: list[int]) -> list[str] | None:
    """Re-cuts a ragged table row into the header's columns by where each
    cell's text sits horizontally. None when the row does not look like a
    data row of that table (nothing under the first header column, e.g. a
    TOTAL row or an unrelated block further down the page)."""
    n_cols = len(header_bounds) - 1
    out = [""] * n_cols
    pos = 0
    for raw in line.split("│"):
        text = raw.strip()
        if text:
            lead = len(raw) - len(raw.lstrip())
            center = pos + lead + len(text) / 2
            col = next((c for c in range(n_cols) if header_bounds[c] <= center < header_bounds[c + 1]), None)
            if col is not None:
                out[col] = f"{out[col]} {text}".strip()
        pos += len(raw) + 1
    return out if out[0] else None


def _part_table_lookup(invoice_text: str) -> tuple[dict[str, str], set[str]]:
    lookup, po_cells, _ = _part_table_scan(invoice_text)
    return lookup, po_cells


def _part_table_scan(invoice_text: str) -> tuple[dict[str, str], set[str], dict[str, list[str]]]:
    """Reads "│"-separated item tables that have a PO-number column and/or
    part-number columns. For every table row, picks the part number to keep
    by header priority (see `_part_header_priority`): an explicit "Part
    Number"/"P/N", "Article No"/"ART" or "Internal PN" column first, else the
    first remaining part-number column. Returns ({normalized PO / part value
    / joined parts -> part number to keep}, {normalized PO values found in
    the PO column}, {the same keys -> every part-number cell of that row,
    highest-priority first})."""
    lookup: dict[str, str] = {}
    po_cells: set[str] = set()
    row_parts: dict[str, list[str]] = {}
    header: tuple[int, int | None, list[int], list[int]] | None = None
    header_bounds: list[int] = []
    for line in (invoice_text or "").splitlines():
        if "│" not in line:
            continue
        cells = [c.strip() for c in line.split("│")]
        po_idx = next((i for i, c in enumerate(cells) if _PO_HEADER_RE.match(c)), None)
        part_idxs = [i for i, c in enumerate(cells) if i != po_idx and _PART_HEADER_RE.match(c)]
        if po_idx is not None or part_idxs:
            priority_idxs = sorted(part_idxs, key=lambda i: _part_header_priority(cells[i]))
            header = (len(cells), po_idx, part_idxs, priority_idxs)
            header_bounds = _cell_bounds(line)
            continue
        if header is None:
            continue
        if len(cells) != header[0]:
            # Ragged row: an empty cell collapsed (no "│" drawn for it) or the
            # row carries extra columns whose headers sit on another line
            # (QUANTITY / RATE / AMOUNT). Place each cell under the header
            # column its text sits beneath instead of trusting the index.
            # Lines with far fewer cells than the header (totals, summary
            # blocks lower on the page) are not rows of this table.
            if len(cells) < header[0] - 1:
                continue
            cells = _cells_by_position(line, header_bounds)
            if cells is None or sum(1 for c in cells if c) * 2 < len(cells):
                continue
        _, po_idx, part_idxs, priority_idxs = header
        parts = [cells[i] for i in part_idxs if cells[i]]
        # Highest-priority column first, so the row's primary part number
        # leads and the rest follow in the same ranking.
        ordered = [cells[i] for i in priority_idxs if cells[i]]
        keep = ordered[0] if ordered else ""
        po = cells[po_idx].split()[0] if po_idx is not None and cells[po_idx].split() else ""
        if po:
            po_cells.add(_norm_code(po))
            # A PO printed with inner spaces ("2605 - 403") is one value, not
            # just its first token; drop only a trailing date from it.
            full_po = _TRAILING_DATE_RE.sub("", cells[po_idx]).strip()
            if full_po and full_po != po:
                po_cells.add(_norm_code(full_po))
        full_po = _TRAILING_DATE_RE.sub("", cells[po_idx]).strip() if po else ""
        for key in [po, full_po, *parts, " / ".join(parts)]:
            if key and keep:
                lookup.setdefault(_norm_code(key), keep)
                row_parts.setdefault(_norm_code(key), ordered)
    return lookup, po_cells, row_parts


def _fix_part_number(
    it: dict[str, Any], idx: int, po_values: set[str], part_values: set[str],
    table_lookup: dict[str, str] | None = None, po_cells: set[str] | None = None,
) -> str | None:
    """Keeps part_number to a real part number:
    - a PO number is never a part number: cleared when it is the row's own
      order_number, sits in the table's PO column, or is printed only after a
      PO/order label; refilled from that table row's part-number column(s);
    - when the table has a "Part Number"/"P/N", "Article No"/"ART" or
      "Internal PN" column, that value is the part number (not the
      Manufacturer PN/MPN or any other labeled code, and not both joined) --
      see `_part_header_priority`."""
    table_lookup = table_lookup or {}
    po_cells = po_cells or set()
    part = _norm_code(it.get("part_number"))
    if not part:
        return None
    old = it.get("part_number")
    if part == _norm_code(it.get("order_number")):
        reason = "it is the same as this row's order_number (PO number)"
    elif part in po_cells:
        reason = "it is in the PO No. column of the item table"
    elif part in po_values and part not in part_values:
        reason = "it is printed on the document as a PO / order number, not as a part number"
    else:
        keep = table_lookup.get(part)
        if keep and _norm_code(keep) != part:
            it["part_number"] = keep
            return f"[line_items][row {idx}] part_number '{old}' replaced with Internal PN '{keep}'."
        return None
    it["part_number"] = table_lookup.get(part) or None
    if not it.get("order_number"):
        it["order_number"] = old
    refill = f"; replaced with '{it['part_number']}' from the part-number column" if it["part_number"] else ""
    return f"[line_items][row {idx}] part_number '{old}' cleared: {reason}{refill}."


def _source_fold(value: Any) -> str:
    """Letters and digits only, with the characters OCR confuses folded
    together (I/L -> 1, O -> 0), to look a value up in the document text."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper().translate(_OCR_CONFUSABLE))


# A bare, UNLABELED code printed in the item row. Every invoice item carries a
# part identifier -- only the column's label varies, and some tables print the
# code under no label at all -- so when a row comes back with no part number
# whatsoever, the row's own code is recovered from the text fields the model
# did keep. Last resort only: the labeled columns and `_part_table_scan` are
# always tried first.
_CODE_LIKE_RE = re.compile(r"[A-Za-z0-9]+(?:[-/.][A-Za-z0-9]+)*")

_RECOVERY_FIELDS = ("product_description", "item_description", "description")

# Fields of the row that are definitively NOT part numbers, and so can never
# be recovered as one.
_NOT_PART_FIELDS = (
    "order_number", "hsn_code", "item_ser_no", "quantity", "unit_price",
    "line_total", "unit_of_measurement", "country_of_origin", "packages",
)

_DATE_LIKE_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")
_DECIMAL_RE = re.compile(r"^\d+[.,]\d+$")


def _is_line_number(value: Any) -> bool:
    """A short run of bare digits ("04", "10", "0010", "20") is the row's line
    or serial number, never its part number -- a real all-numeric part number
    is longer than that ("1004128")."""
    text = str(value or "").strip()
    return text.isdigit() and len(text.lstrip("0") or "0") <= 3 and len(text) <= 4


def _looks_like_code(token: str) -> bool:
    """True for a value shaped like a part number: carrying at least one digit
    and either an internal dash/slash/dot or six-plus characters, which is what
    sets a real code ("HUA44295", "P701970D-FF0000") apart from a quantity, a
    price, a year, or a spec printed inside a description ("38MP", "24V")."""
    t = token.strip()
    if not (4 <= len(t) <= 40):
        return False
    if not any(ch.isdigit() for ch in t):
        return False
    if _DATE_LIKE_RE.match(t) or _DECIMAL_RE.match(t):
        return False
    if len(t) < 6 and not re.search(r"[-/.]", t):
        # "38MP Microscope Set", "24V relay": a short letters+digits token with
        # no separator is a specification, not an identifier.
        return False
    core = re.sub(r"[-/.]", "", t)
    if core.isdigit():
        # A pure number is a part number only when it is long enough not to be
        # a quantity, a year or a line number -- and only when it was printed
        # with separators (1004128 stays out of reach here; the LABELED paths
        # above are what pick a bare numeric part number up).
        return len(core) >= 6 and t != core
    return bool(re.search(r"[A-Za-z]", t))


# A measurement printed inside a description ("2.5MM2", "24V", "100M",
# "38MP", "220KV") is a specification of the goods, not an identifier of them.
_SPEC_TOKEN_RE = re.compile(
    r"^\d+(?:[.,]\d+)?\s*"
    r"(?:mm|cm|mtrs?|mts?|m|km|kgs?|gms?|g|lbs?|oz|ml|ltrs?|l|kv|v|kw|w"
    r"|khz|mhz|hz|ma|mah|mp|mpa|amps?|a|pcs?|nos?|sets?|inch|in|ft|deg|pct)"
    r"\d*$",
    re.IGNORECASE,
)


def _row_codes_in_text(it: dict[str, Any], is_po) -> list[str]:
    """Every code-shaped token printed inside the row's own product / model /
    description cells, in the order printed. Many item tables carry the item's
    identifier there rather than under a part-number label of its own -- the
    "Product" cell of a packing-list style table, or a code leading the
    description -- so these are masters-lookup candidates too. Skips anything
    the row already identifies as something else (PO/order number, HSN code,
    quantity, price, ...) and anything shaped like a measurement."""
    blocked = {_norm_code(it.get(f)) for f in _NOT_PART_FIELDS}
    blocked.discard("")
    found: list[str] = []
    seen: set[str] = set()
    for field in _RECOVERY_FIELDS:
        value = str(it.get(field) or "")
        if not value:
            continue
        for m in _CODE_LIKE_RE.finditer(value):
            token = m.group(0)
            key = _norm_code(token)
            if not _looks_like_code(token) or _SPEC_TOKEN_RE.match(token):
                continue
            if key in blocked or key in seen or is_po(token):
                continue
            seen.add(key)
            found.append(token)
    return found


def _recover_row_code(it: dict[str, Any], is_po) -> str | None:
    """The first such code, for a row that otherwise ends up with NO part
    number at all."""
    return next(iter(_row_codes_in_text(it, is_po)), None)


def _fix_part_numbers(
    it: dict[str, Any], idx: int, po_values: set[str], part_values: set[str],
    table_lookup: dict[str, str], po_cells: set[str], row_parts: dict[str, list[str]],
    source_key: str = "", hsn_values: set[str] | None = None,
) -> list[str]:
    """Keeps the item's part_numbers list to real part identifiers and in step
    with part_number (always its first entry):
    - candidates that are the row's PO number, sit in the table's PO column or
      are printed only as a PO / order number are dropped;
    - part-number cells of the item table row that the model missed are added
      ("Internal PN" first);
    - the single-value fixes of _fix_part_number still decide the primary."""
    from invoice_extractor.part_numbers import clean_part_numbers, part_key
    before = clean_part_numbers(it.get("part_number"), it.get("part_numbers"))
    notes: list[str] = []
    note = _fix_part_number(it, idx, po_values, part_values, table_lookup, po_cells)
    if note:
        notes.append(note)
    order_key = _norm_code(it.get("order_number"))

    def is_po(value: str) -> bool:
        k = _norm_code(value)
        return bool(k) and (k == order_key or k in po_cells or (k in po_values and k not in part_values))

    # A tariff code is not a part identifier, however close it sits to the
    # part-number cells: neither this row's own hsn_code, nor any value the
    # document prints under an HS / HSN / CTH / Tariff label.
    hsn_key = _norm_code(it.get("hsn_code"))
    tariff = hsn_values or set()

    def is_hsn(value: str) -> bool:
        k = _norm_code(value)
        return bool(k) and ((hsn_key and k == hsn_key) or k in tariff)

    kept, dropped, invented, hsn_dropped, line_nos = [], [], [], [], []
    for value in before:
        if _is_line_number(value):
            line_nos.append(value)
        elif is_hsn(value):
            hsn_dropped.append(value)
        elif is_po(value):
            dropped.append(value)
        elif source_key and _source_fold(value) not in source_key:
            invented.append(value)
        else:
            kept.append(value)
    row_keys = [_norm_code(v) for v in before] + [_norm_code(it.get("order_number"))]
    extra = next((row_parts[k] for k in row_keys if k and k in row_parts), [])
    extra = [e for e in extra if not is_po(e) and not is_hsn(e) and not _is_line_number(e)]
    primary = it.get("part_number")
    if is_hsn(primary) or _is_line_number(primary):
        primary = None
    final = clean_part_numbers(primary, kept, extra)
    if not final:
        # part_numbers is never legitimately empty: the label varies from
        # invoice to invoice, the identifier itself does not. Last resort --
        # recover the row's own code from the text the model did keep.
        recovered = _recover_row_code(it, is_po)
        if recovered and not is_hsn(recovered):
            final = clean_part_numbers(recovered)
            if final:
                notes.append(
                    f"[line_items][row {idx}] part_numbers was empty -- recovered {final} "
                    f"from the row's own unlabeled code."
                )
    if not final and not before and "part_numbers" not in it:
        return notes
    # A value dropped because it sits in the table's PO / ORDER # column is
    # this row's order number -- keep it there instead of losing it.
    if not it.get("order_number"):
        po_value = next((v for v in dropped if _norm_code(v) in po_cells), None)
        if po_value:
            it["order_number"] = po_value
            notes.append(f"[line_items][row {idx}] order_number set to '{po_value}' from the item table's order column.")
    if hsn_dropped:
        notes.append(f"[line_items][row {idx}] part_numbers: dropped {hsn_dropped} (the row's HSN code, not a part number).")
    if line_nos:
        notes.append(f"[line_items][row {idx}] part_numbers: dropped {line_nos} (a line / serial number, not a part number).")

    # The item's own code is often printed INSIDE its product / model /
    # description cell rather than under a part-number label -- the "Product"
    # column of a packing-list style table, or a code leading the description.
    # Those are candidates too, appended after the labeled part numbers so
    # they never displace one, and only when the document really prints them.
    embedded = [
        v for v in _row_codes_in_text(it, is_po)
        if not is_hsn(v) and (not source_key or _source_fold(v) in source_key)
    ]
    if embedded:
        widened = clean_part_numbers(final, embedded)
        if len(widened) > len(final):
            added_embedded = widened[len(final):]
            final = widened
            notes.append(
                f"[line_items][row {idx}] part_numbers: added {added_embedded} "
                f"printed inside the row's product / description cell."
            )

    # part_numbers is a CANDIDATE SET for the masters-database lookup, not a
    # verified answer: the backend loops it and keeps whichever value the
    # masters recognize, so a wrong candidate simply fails its lookup. A row
    # that yields only one real code (or none) therefore gets the row's PO /
    # order number appended as one more thing to try. It goes LAST, so it is
    # only reached after every real part code has missed, and it becomes
    # `part_number` only when the row has no real part code at all.
    real_count = len(final)
    if real_count <= 1:
        fallback = it.get("order_number") or next(
            (v for v in dropped if _norm_code(v) in po_cells), None)
        if fallback and not _is_line_number(fallback) and not is_hsn(fallback):
            widened = clean_part_numbers(final, fallback)
            if len(widened) > real_count:
                final = widened
                notes.append(
                    f"[line_items][row {idx}] part_numbers: appended the order number "
                    f"'{fallback}' as an extra masters-lookup candidate "
                    f"({'no' if not real_count else 'only one'} part code on this row)."
                )

    it["part_numbers"] = final
    it["part_number"] = final[0] if final else None
    pk = {part_key(v) for v in final}
    dropped_extra = [v for v in dropped if part_key(v) not in pk and not (note and part_key(v) == part_key(before[0] if before else ""))]
    if dropped_extra:
        notes.append(f"[line_items][row {idx}] part_numbers: dropped {dropped_extra} (PO / order number, not a part number).")
    if invented:
        notes.append(f"[line_items][row {idx}] part_numbers: dropped {invented} (not printed anywhere in the document).")
    added = [v for v in final if part_key(v) not in {part_key(b) for b in before}]
    if added and not note:
        notes.append(f"[line_items][row {idx}] part_numbers: added {added} from the item table's part-number column(s).")
    return notes


def _repair_amount_on_continuation_line(item: dict[str, Any], invoice_text: str, row_no: int) -> str | None:
    """Recovers a row whose amount/extended-amount value trails onto a
    continuation line below the one carrying quantity and unit_price (see
    rule 13) -- a long wrapped description can push the amount column down a
    line, and the model sometimes invents a unit_price/line_total pair from
    the incomplete picture on the quantity line alone instead of reading the
    trailing figure.

    The row's own quantity is always trusted as printed (never re-derived
    here). Only fires when exactly ONE pair of money figures printed
    anywhere in the row's own block (its line plus up to two continuation
    lines, same scope as _repair_shifted_price_columns) reconciles with that
    quantity to the cent -- a block with zero or several such pairs is left
    alone, so a row that is merely uncertain is left for QTY_X_UNIT_PRICE to
    flag rather than guessed at."""
    from decimal import Decimal
    qty = _to_decimal(item.get("quantity"))
    price = _to_decimal(item.get("unit_price"))
    total = _to_decimal(item.get("line_total"))
    if qty is None or price is None or total is None or qty <= 0 or price <= 0 or total <= 0:
        return None
    cent = Decimal("0.01")
    if abs((qty * price).quantize(cent) - total) <= cent:
        return None
    blocks = _source_row_blocks(item, invoice_text)
    if not blocks:
        return None
    candidates = set()
    for block in blocks:
        counts = _money_counts(block)
        for p in counts:
            a = (qty * p).quantize(cent)
            if a != p and a in counts:
                candidates.add((p, a))
    if len(candidates) != 1:
        return None
    new_price, new_total = next(iter(candidates))
    if float(new_price) == float(price):
        # unit_price was already right; the simpler, more specific check
        # right after this one (expected = qty x price is printed) already
        # covers fixing line_total alone, with its own clearer message.
        return None
    item["unit_price"], item["line_total"] = float(new_price), float(new_total)
    return (f"[line_items][row {row_no}] unit_price {price} / line_total {total} do not reconcile with "
            f"quantity {qty} and neither is confirmed printed; the row's own block (its line plus "
            f"continuation lines) prints {new_price} and {new_total}, and quantity {qty} x {new_price} = "
            f"{new_total} -- the amount likely trails onto a continuation line because a wrapped "
            f"description pushed it down; corrected to unit_price {new_price}, line_total {new_total}")


def apply_line_item_guardrails(items_raw: list[dict[str, Any]] | None, invoice_text: str) -> list[str]:
    from decimal import Decimal
    if not isinstance(items_raw, list) or not items_raw:
        return []

    def _dec(v: Any):
        f = _to_float(v)
        return None if f is None else Decimal(str(f))

    printed = _numbers_in_text(invoice_text)
    notes: list[str] = _drop_charge_rows(items_raw, invoice_text)
    po_values = {_norm_code(m.group(1)) for m in _PO_VALUE_RE.finditer(invoice_text or "")}
    part_values = {_norm_code(m.group(1)) for m in _PART_VALUE_RE.finditer(invoice_text or "")}
    hsn_values = {_norm_code(m.group(1)) for m in HSN_VALUE_RE.finditer(invoice_text or "")}
    table_lookup, po_cells, row_parts = _part_table_scan(invoice_text)
    source_key = _source_fold(invoice_text)
    for idx, it in enumerate(items_raw, start=1):
        if not isinstance(it, dict):
            continue
        notes.extend(_fix_part_numbers(it, idx, po_values, part_values, table_lookup,
                                       po_cells, row_parts, source_key, hsn_values))
        hsn_note = _repair_hsn_code(it, invoice_text, idx)
        if hsn_note:
            notes.append(hsn_note)
        swap_note = _repair_batch_rate_swap(it, invoice_text, idx)
        if swap_note:
            notes.append(swap_note)
        shift_note = _repair_shifted_price_columns(it, invoice_text, idx)
        if shift_note:
            notes.append(shift_note)
        thousands_note = _repair_dot_thousands_quantity(it, invoice_text, idx)
        if thousands_note:
            notes.append(thousands_note)
        continuation_note = _repair_amount_on_continuation_line(it, invoice_text, idx)
        if continuation_note:
            notes.append(continuation_note)
        qty, price, total = _dec(it.get("quantity")), _dec(it.get("unit_price")), _dec(it.get("line_total"))
        if qty is None or price is None or total is None or qty <= 0 or price <= 0:
            continue
        expected = (qty * price).quantize(Decimal("0.01"))
        if abs(expected - total) <= Decimal("0.01") or total in printed:
            continue
        if expected in printed:
            it["line_total"] = float(expected)
            notes.append(
                f"[line_items][row {idx}] line_total {total} is not printed anywhere on the "
                f"document; replaced with {expected} (= quantity {qty} x unit price {price}), "
                f"which IS printed"
            )
    return notes


def _repair_quantity_mistaken_for_total(
    header_raw: dict[str, Any],
    items_raw: list[dict[str, Any]],
    invoice_text: str,
    total_qty: float | int | None,
    notes: list[str] | None,
) -> None:
    """invoice_total sometimes comes back holding the item table's TOTAL
    QUANTITY, not a monetary amount -- confirmed real case (6167-FWD
    INV.pdf): the invoice's summary block prints the quantity-of-pairs
    total ("2,200") beside an unrelated "TOTAL:-" label in the same row as
    the INR taxable-value columns, while the real total (45,386.09,
    confirmed by the amount-in-words line) sits on the NEXT page with its
    own label ("Amount Chargeable" / "G-Total") separated from it by the
    page break -- so the model latches onto the nearer, wrongly-labeled
    number instead.

    Trigger is deliberately narrow so this can only ever fire on that exact
    confusion, never on a genuine total: invoice_total must be a whole
    number (a real monetary total on these invoices always carries cents)
    that is EXACTLY equal to the summed item quantities, and must already
    contradict the summed line amounts (so a correct whole-number total
    that simply happens to equal total_qty by sheer coincidence AND still
    reconciles with the line items is left alone)."""
    invoice_total = _to_float(header_raw.get("invoice_total"))
    if invoice_total is None or invoice_total != int(invoice_total):
        return
    if not total_qty or invoice_total != total_qty:
        return

    line_amounts = [_to_float(it.get("line_total")) for it in items_raw if isinstance(it, dict)]
    if not line_amounts or any(a is None for a in line_amounts):
        return
    line_sum = sum(line_amounts)
    if abs(line_sum - invoice_total) <= max(1.0, invoice_total * 0.02):
        return

    from decimal import Decimal
    from invoice_extractor.validation.invoice_validator import (
        AMOUNT_TOLERANCE, _find_adjustment_candidates, _reconcile_with_adjustments,
    )

    base = Decimal(str(line_sum))
    adjustments = _find_adjustment_candidates(invoice_text)

    # Every decimal-formatted amount printed anywhere in the document, most
    # frequently printed first -- a genuine grand total is routinely printed
    # twice (once per its own label, e.g. "Amount Chargeable" and "G-Total"),
    # while most other figures (each line's own amount, an intermediate
    # subtotal) are printed only once.
    counts: dict[str, int] = {}
    for m in _MONEY_RE.finditer(invoice_text):
        counts[m.group(0)] = counts.get(m.group(0), 0) + 1
    seen: set[str] = set()
    ordered = sorted(counts, key=lambda s: -counts[s])

    for amount_str in ordered:
        key = amount_str.replace(",", "")
        if key in seen:
            continue
        seen.add(key)
        try:
            candidate = Decimal(key)
        except Exception:
            continue
        if candidate == base or float(candidate) == invoice_total:
            continue
        combo = _reconcile_with_adjustments(base, candidate, adjustments, AMOUNT_TOLERANCE)
        if combo is None and counts[amount_str] >= 2 and Decimal("0.5") * base <= candidate <= Decimal("2") * base:
            combo = []  # the duplicate-amount heuristic itself is the evidence
        if combo is not None:
            header_raw["invoice_total"] = float(candidate)
            if notes is not None:
                applied = (
                    ", ".join(f"{label} ({amt:+})" for label, amt in combo) if combo
                    else f"printed {counts[amount_str]}x in the document"
                )
                notes.append(
                    f"[header] invoice_total: {invoice_total} was actually the item table's total "
                    f"quantity ({int(total_qty)}), not an amount -- replaced with {candidate}, which "
                    f"reconciles with the line total {line_sum} ({applied})."
                )
            return


def _repair_single_invoice_multi_currency_total(
    header_raw: dict[str, Any], items_raw: list[dict[str, Any]] | None, notes: list[str] | None,
) -> None:
    """invoice_total sometimes comes back "/"-joined (e.g. "162527.51 /
    15545756.33") even though invoice_number is a SINGLE value, not a
    combined document -- the invoice prints its total in two currencies
    (its own trade currency, plus an INR-equivalent for customs/FOB
    declaration purposes), and the model wrongly applied the
    multiple-sub-invoices joining rule to that instead. Confirmed real
    case: TN27INV-10031551 INV.pdf -- currency is USD, the one line item's
    line_total is 162527.51 (matching the first joined part exactly), and
    15545756.33 is that same amount restated in INR.

    Keeps only the part that reconciles with the summed line items (always
    printed in the invoice's own `currency`), dropping the other
    currency's restatement. invoice_number holding more than one part is
    the ONLY legitimate reason for invoice_total to hold more than one
    part -- this never touches a genuinely combined document."""
    if len(_split_combined_parts(header_raw.get("invoice_number"))) > 1:
        return

    total_parts = _split_combined_parts(header_raw.get("invoice_total"))
    if len(total_parts) <= 1:
        return
    values = [(p, _to_float(p)) for p in total_parts]
    if any(v is None for _, v in values):
        return

    items = items_raw if isinstance(items_raw, list) else []
    line_amounts = [_to_float(it.get("line_total")) for it in items if isinstance(it, dict)]
    line_sum = (
        sum(line_amounts) if line_amounts and all(a is not None for a in line_amounts) else None
    )
    best = min(values, key=lambda pv: abs(pv[1] - line_sum)) if line_sum is not None else values[0]

    header_raw["invoice_total"] = best[1]
    if notes is not None:
        dropped = ", ".join(p for p, v in values if v != best[1])
        notes.append(
            f"[header] invoice_total: kept {best[1]} and dropped {dropped} -- this is ONE invoice "
            f"(invoice_number is not combined), so the extra figure is this same total restated in "
            f"another currency (e.g. an INR customs/FOB value), not a second sub-invoice."
        )


def _repair_item_duplicated_across_tax_and_commercial_invoice(
    header_raw: dict[str, Any], items_raw: list[dict[str, Any]] | None, notes: list[str] | None,
) -> None:
    """Some Indian export shipments bundle TWO invoice pages for the SAME
    goods inside one PDF: a domestic GST "Tax Invoice" page (priced in INR,
    with its own tax_amount/GST%) and a separate "Commercial Invoice" page in
    the shipment's real trade currency (USD/EUR/...) used for customs. The
    line-items extraction sometimes reads BOTH pages' pricing for the same
    physical item as two separate line items instead of recognizing they
    describe the item once each, in two currencies.

    The giveaway: one of the rows' line_total already equals the WHOLE
    invoice_total on its own. That cannot happen on a genuine multi-item
    invoice -- the total is the SUM of every item, never equal to just one
    of them while another, unrelated item also carries a real amount.
    Confirmed real cases (GLASTRON LLP (BLR) folder): quantity 90 priced at
    2328.15 (INR, line_total 209533.50, matching header tax_amount's taxable
    base) duplicated as quantity 90 priced at 24.900 (USD, line_total
    2241.00, exactly header.invoice_total) -- same part, same quantity, same
    shipment, read twice.

    Deliberately narrow: only acts when EVERY other item on the invoice
    shares the matching row's quantity and also fails to reconcile with
    invoice_total -- a genuine additional item elsewhere on the same invoice
    is never touched, and nothing fires on an invoice with only one item or
    with no item that already equals the full total."""
    from decimal import Decimal
    items = items_raw if isinstance(items_raw, list) else []
    if len(items) < 2:
        return
    invoice_total = _to_decimal(header_raw.get("invoice_total"))
    if invoice_total is None or invoice_total <= 0:
        return
    cent = Decimal("0.01")
    matches = [
        it for it in items
        if isinstance(it, dict) and (lt := _to_decimal(it.get("line_total"))) is not None
        and abs(lt - invoice_total) <= cent
    ]
    if len(matches) != 1:
        return
    keeper = matches[0]
    keeper_qty = _to_decimal(keeper.get("quantity"))
    if keeper_qty is None:
        return
    others = [it for it in items if it is not keeper and isinstance(it, dict)]
    duplicates = [
        it for it in others
        if (q := _to_decimal(it.get("quantity"))) is not None and q == keeper_qty
        and (lt := _to_decimal(it.get("line_total"))) is not None and lt > 0
        and abs(lt - invoice_total) > cent
    ]
    if not duplicates or len(duplicates) != len(others):
        return

    for dup in duplicates:
        kept_parts = keeper.setdefault("part_numbers", []) or []
        for pn in dup.get("part_numbers") or []:
            if pn and pn not in kept_parts:
                kept_parts.append(pn)
    if notes is not None:
        dropped = ", ".join(
            f"{d.get('line_total')} ({d.get('part_number') or d.get('product_description') or '?'})"
            for d in duplicates
        )
        notes.append(
            f"[line_items] dropped {len(duplicates)} row(s) ({dropped}) as the SAME item as the row "
            f"whose line_total {keeper.get('line_total')} already equals the full invoice_total "
            f"{invoice_total} -- this PDF bundles a domestic Tax Invoice (INR) and a foreign-currency "
            f"Commercial Invoice for the same goods, both quantity {keeper_qty}, read as two line items "
            f"instead of one."
        )
    dup_ids = {id(d) for d in duplicates}
    items_raw[:] = [it for it in items if id(it) not in dup_ids]


def apply_header_guardrails(
    header_raw: dict[str, Any] | None,
    items_raw: list[dict[str, Any]] | None,
    invoice_text: str,
    shipment_type: str | None = None,
    notes: list[str] | None = None,
) -> None:
    if not isinstance(header_raw, dict):
        return
    low_text = invoice_text.lower()

    collapse_notes = repair_invoice_number_by_supplier_format(header_raw, invoice_text)
    collapse_notes += collapse_duplicate_invoice_refs(header_raw, invoice_text)
    if notes is not None:
        notes.extend(collapse_notes)

    if "net realis" not in low_text and "net charge" not in low_text and "realisable" not in low_text:
        if header_raw.get("net_realisable_amount") is not None:
            header_raw["net_realisable_amount"] = None

    _repair_single_invoice_multi_currency_total(header_raw, items_raw, notes)
    _repair_item_duplicated_across_tax_and_commercial_invoice(header_raw, items_raw, notes)

    invoice_total = _to_float(header_raw.get("invoice_total"))
    if invoice_total is not None and (header_raw.get("currency") or "").strip().upper() != "INR":
        items_for_sum = items_raw if isinstance(items_raw, list) else []
        line_amounts = [_to_float(it.get("line_total")) for it in items_for_sum if isinstance(it, dict)]
        line_sum_known = bool(line_amounts) and all(a is not None for a in line_amounts)
        line_sum = sum(line_amounts) if line_sum_known else None
        items_contradict_total = (
            line_sum is not None and abs(line_sum - invoice_total) > max(1.0, invoice_total * 0.01)
        )

        fob_value_re = (
            r"f\.?\s*o\.?\s*b\.?\s*value"
            r"(?:\s*\(?\s*(?:in\s+)?(?:inr|rs\.?|₹|usd|eur|gbp)\s*\)?)?"
            r"\s*[:\-]?\s*(?:inr|rs\.?|₹)?\s*([\d,]+\.?\d*)"
        )
        for fob_match in re.finditer(fob_value_re, low_text):
            fob_value = _to_float(fob_match.group(1))
            if not fob_value or fob_value <= 0:
                continue
            if abs(invoice_total - fob_value) > max(1.0, fob_value * 0.01):
                continue
            line_start = low_text.rfind("\n", 0, fob_match.start()) + 1
            line_end = low_text.find("\n", fob_match.end())
            fob_line = low_text[line_start:line_end if line_end != -1 else len(low_text)]
            fob_line_is_inr = re.search(r"\binr\b|\brs\b\.?|\brupees?\b|₹", fob_line) is not None
            if fob_line_is_inr or items_contradict_total:
                net_realisable = header_raw.get("net_realisable_amount")
                header_raw["invoice_total"] = net_realisable if net_realisable is not None else None
            break

    items_for_qty = items_raw if isinstance(items_raw, list) else []
    total_qty = sum(
        q for it in items_for_qty
        if isinstance(q := it.get("quantity"), (int, float))
    ) if items_for_qty else None

    _repair_quantity_mistaken_for_total(header_raw, items_for_qty, invoice_text, total_qty, notes)

    if total_qty:
        candidates = []
        for ln in invoice_text.splitlines():
            if not re.match(r"^\s*TOTAL\b", ln, re.IGNORECASE):
                continue
            nums = [float(n) if "." in n else int(n) for n in re.findall(r"\d+(?:\.\d+)?", ln)]
            if total_qty not in nums:
                continue
            candidates.append(nums)
        with_pkgs = [nums for nums in candidates if nums.index(total_qty) > 0]
        if with_pkgs:
            header_raw["total_packages"] = with_pkgs[0][0]
        elif candidates:
            # The TOTAL row has no package count before the quantity, so a
            # value the model took FROM that row (the quantity, or a piece of
            # the amount) is wrong -- but a count it read elsewhere (e.g. a
            # "No & Kind of Pkgs" cell or "TOTAL NO OF CARTONS 56") is not.
            current = _to_float(header_raw.get("total_packages"))
            if current is None or any(float(n) == current for nums in candidates for n in nums):
                header_raw["total_packages"] = None

    if total_qty:
        current = header_raw.get("total_packages")
        looks_wrong = current in (None, "") or (
            isinstance(current, (int, float)) and float(current) == float(total_qty)
        )
        if looks_wrong:
            pkg_words = r"(?:cartons?|ctns?|cases?|boxes?|packages?|pkgs?|crates?|bags?|drums?)"
            # "56 CARTONS", also when a column boundary splits the count from
            # its unit ("56 │ CARTONS") ...
            unit_matches = re.findall(
                r"(\d[\d,]*)\s*(?:│\s*)?(?:nos\.?)?\s*" + pkg_words + r"\b",
                invoice_text, re.IGNORECASE,
            )
            # ... and a labelled count printed after its label
            # ("TOTAL NO OF CARTONS │ 56", "No. of Packages: 12").
            unit_matches += re.findall(
                r"\b(?:no\.?|number)\s*(?:of\s+)?" + pkg_words + r"\s*[:\-│]?\s*(\d[\d,]*)\b",
                invoice_text, re.IGNORECASE,
            )
            pkg_candidates = {
                int(n) for m in unit_matches
                if (n := m.replace(",", "")).isdigit()
            }
            pkg_candidates = {c for c in pkg_candidates if 0 < c < total_qty}
            if len(pkg_candidates) == 1:
                header_raw["total_packages"] = pkg_candidates.pop()

    if shipment_type != "export":
        return

    def _country_norm(s: Any) -> str:
        s = str(s or "").strip().upper()
        if s in ("INDIA", "IND", "IN"):
            return "IN"
        return s

    supplier_addr = str(header_raw.get("supplier_address") or "").upper()
    origin = _country_norm(header_raw.get("country_of_origin"))
    dest = _country_norm(header_raw.get("country_of_destination"))
    supplier_is_indian = re.search(r"\bINDIA\b", supplier_addr) is not None
    if supplier_is_indian and origin and origin != "IN" and (origin == dest or dest == "IN"):
        header_raw["country_of_origin"] = "IN"

