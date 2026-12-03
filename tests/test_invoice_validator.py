from __future__ import annotations

from decimal import Decimal

from invoice_extractor.validation.invoice_validator import (
    validate_invoice,
    validate_line_items,
    validate_totals,
    validate_taxes,
    validate_required_fields,
    validate_cross_fields,
    validate_source_consistency,
    validate_format_and_types,
    build_retry_feedback,
    _parse_header_total,
    RETRYABLE_RULES,
)


def _export_result(item_overrides: dict | None = None, header_overrides: dict | None = None) -> dict:
    item = {
        "Item_Ser_No": 1,
        "Item_Desc": "BOTTLED CHEMICAL",
        "Item_Qty": 5184,
        "Item_Unit_Price": 9.87,
        "line_total": 51166.08,
        "Item_Unit1": "BOT",
        "Qty Tariff": 5184,
        "Unit Tariff": "BOT",
        "part_number": "1904945",
        "order_number": "4500907422",
        "Itm_Source_Cntry": "IN",
        "State Code": "",
        "ItmTotpkg": "",
    }
    if item_overrides:
        item.update(item_overrides)
    header = {
        "invoice_total": 51166.08,
        "currency": "USD",
        "country_of_origin": "IN",
        "country_of_destination": "USA",
        "invoice_number": "INV-1",
        "invoice_date": "2026-08-08",
        "supplier_tax_id": "03AABCS7623P1Z3",
    }
    if header_overrides:
        header.update(header_overrides)
    return {"header": header, "sheets": {"ITEM": [item]}}


def _import_result(item_overrides: dict | None = None, header_overrides: dict | None = None) -> dict:
    item = {
        "SL_No": 1,
        "Item_Desc1": "ASSEMBLY UNIT",
        "Item_Qty": 1,
        "Item_Unit": "SET",
        "Item_Unit_Price": 1116596.07,
        "Qty_Tariff": 1,
        "Unit_Tariff": "SET",
        "Item_Country_Org": "GERMANY",
        "COO Country": "GERMANY",
        "part_number": "100-046567-001",
        "order_number": "IN66265187",
        }
    if item_overrides:
        item.update(item_overrides)
    header = {
        "invoice_total": 1116596.07,
        "currency": "USD",
        "country_of_origin": "GERMANY",
        "invoice_number": "IMP-1",
        "invoice_date": "2026-08-08",
    }
    if header_overrides:
        header.update(header_overrides)
    return {"header": header, "sheets": {"BOE": [item]}}


def _find(checks, rule, item=None):
    for c in checks:
        if c.rule == rule and c.item == item:
            return c
    return None


def test_correct_qty_x_rate_passes():
    items = [{"Item_Qty": 5184, "Item_Unit_Price": 9.87, "line_total": 51166.08}]
    checks = validate_line_items(items, "export")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "PASS"


def test_incorrect_qty_x_rate_errors():
    items = [{"Item_Qty": 5184, "Item_Unit_Price": 9.87, "line_total": 51000}]
    checks = validate_line_items(items, "export")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "ERROR"
    assert c.retryable is True
    assert "Quantity" in c.message and "Unit Price" in c.message


def test_comma_formatted_unit_price_is_still_treated_as_numeric():
    """Confirmed real failure without this: a template with no hand-tuned
    item mapper (e.g. iCaffe import Template) never routes its item fields
    through validate.py's _coerce_number() -- _map_generic_item() copies
    _extra_template_fields straight through, so a value like "1,753.000"
    reaches the validator exactly as the LLM printed it, comma and all.
    _to_decimal() must strip that comma itself rather than reporting a
    perfectly legitimate number as FORMAT_TYPE "not numeric"."""
    items = [{"Item_Qty": "16.000", "Item_Unit_Price": "1,753.000", "line_total": "28,048.00"}]
    checks = validate_line_items(items, "export")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "PASS"

    checks = validate_format_and_types({}, items, "export")
    c = next(c for c in checks if c.rule == "FORMAT_TYPE" and c.field == "Item_Unit_Price")
    assert c.status == "PASS"


# ── 3 & 4: Header total vs line totals ──────────────────────────────────

def test_correct_header_total_passes():
    header = {"invoice_total": 51166.08}
    items = [{"line_total": 51166.08}]
    checks = validate_totals(header, items, "export")
    c = _find(checks, "HEADER_LINE_TOTAL")
    assert c.status == "PASS"


def test_incorrect_header_total_fails_but_is_not_retryable():
    header = {"invoice_total": 51166.08}
    items = [{"line_total": 51166.08}, {"line_total": 27216.00}]
    checks = validate_totals(header, items, "export")
    c = _find(checks, "HEADER_LINE_TOTAL")
    assert c.status == "ERROR"
    assert c.retryable is False
    assert "HEADER_LINE_TOTAL" not in RETRYABLE_RULES
    assert c.expected == Decimal("78382.08")
    assert c.actual == Decimal("51166.08")
    assert c.difference == Decimal("27216.00")
    assert "78382.08" in c.message and "51166.08" in c.message and "27216.00" in c.message


def test_rounding_difference_within_tolerance_passes():
    items = [{"Item_Qty": 100, "Item_Unit_Price": 9.876, "line_total": 987.62}]
    checks = validate_line_items(items, "export")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "PASS"
    assert c.difference == Decimal("0.02")


def test_difference_beyond_tolerance_errors():
    items = [{"Item_Qty": 100, "Item_Unit_Price": 9.876, "line_total": 988.00}]
    checks = validate_line_items(items, "export")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "ERROR"


def test_import_correct_qty_x_rate_passes():
    items = [{"Item_Qty": 10, "Item_Unit_Price": 1.0199, "line_total": 10.20}]
    checks = validate_line_items(items, "import")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "PASS"


def test_import_incorrect_qty_x_rate_errors():
    items = [{"Item_Qty": 10, "Item_Unit_Price": 1.0199, "line_total": 5.00}]
    checks = validate_line_items(items, "import")
    c = _find(checks, "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "ERROR"
    assert c.retryable is True


def test_import_correct_header_total_passes():
    header = {"invoice_total": 18.36}
    items = [{"line_total": 10.20}, {"line_total": 8.16}]
    checks = validate_totals(header, items, "import")
    c = _find(checks, "HEADER_LINE_TOTAL")
    assert c.status == "PASS"


def test_import_tax_reconciliation_stays_not_checked():
    items = [{"line_total": 10.20}]
    checks = validate_taxes(items, "import")
    c = _find(checks, "TAX_RECONCILIATION")
    assert c.status == "NOT_CHECKED"


def test_missing_required_field_errors():
    items = [{"Item_Ser_No": 1, "Item_Desc": "X", "Item_Qty": "", "Item_Unit1": "PCS", "Item_Unit_Price": 5}]
    checks = validate_required_fields(items, "export")
    c = _find(checks, "REQUIRED_FIELD_MISSING", item=1)
    qty_check = next(c for c in checks if c.item == 1 and c.field == "Item_Qty")
    assert qty_check.status == "ERROR"
    assert qty_check.retryable is True


def test_all_required_fields_present_passes():
    items = [{"Item_Ser_No": 1, "Item_Desc": "X", "Item_Qty": 5, "Item_Unit1": "PCS", "Item_Unit_Price": 5}]
    checks = validate_required_fields(items, "export")
    assert all(c.status == "PASS" for c in checks if c.item == 1)


def test_missing_unit_is_not_flagged_or_retried():
    items = [{"Item_Ser_No": 1, "Item_Desc": "X", "Item_Qty": 5, "Item_Unit1": "", "Item_Unit_Price": 5}]
    checks = validate_required_fields(items, "export")
    assert not any(c.field == "Item_Unit1" for c in checks)


def test_part_number_matches_source_passes():
    items = [{"Product Desc": "ITEM P/N: 100-046567-001", "part_number": "100-046567-001", "order_number": ""}]
    checks = validate_source_consistency(items, "Logysis import Template", invoice_text="")
    c = _find(checks, "PART_NUMBER_SOURCE_MATCH", item=1)
    assert c.status == "PASS"


def test_part_number_mismatch_errors():
    items = [{"Product Desc": "ITEM P/N: 100-046567-001", "part_number": "100-046567-002", "order_number": ""}]
    checks = validate_source_consistency(items, "Logysis import Template", invoice_text="")
    c = _find(checks, "PART_NUMBER_SOURCE_MATCH", item=1)
    assert c.status == "ERROR"
    assert c.retryable is True
    assert c.expected == "100-046567-001"
    assert c.actual == ["100-046567-002"]


def test_correct_boe_extraction_has_no_errors():
    result = _import_result()
    validation = validate_invoice(result, invoice_text="P/O: IN66265187", shipment_type="import")
    assert validation.valid is True
    assert validation.errors == []
    qty_price_checks = [c for c in validation.checks if c.rule == "QTY_X_UNIT_PRICE"]
    assert all(c.status == "NOT_CHECKED" for c in qty_price_checks)


def test_incorrect_boe_quantity_vs_tariff_quantity_errors():
    result = _import_result(item_overrides={"Item_Qty": 5, "Qty_Tariff": 1})
    validation = validate_invoice(result, invoice_text="", shipment_type="import")
    assert validation.valid is False
    c = _find(validation.checks, "QTY_VS_TARIFF_QTY", item=1)
    assert c.status == "ERROR"


def test_country_of_origin_mismatch_is_warning():
    header = {"country_of_origin": "IN"}
    items = [{"Itm_Source_Cntry": "GERMANY"}]
    checks = validate_cross_fields(header, items, "export")
    c = _find(checks, "COUNTRY_OF_ORIGIN_CONSISTENCY", item=1)
    assert c.status == "WARNING"


def test_country_of_origin_match_passes():
    header = {"country_of_origin": "IN"}
    items = [{"Itm_Source_Cntry": "IN"}]
    checks = validate_cross_fields(header, items, "export")
    c = _find(checks, "COUNTRY_OF_ORIGIN_CONSISTENCY", item=1)
    assert c.status == "PASS"


def test_unit_vs_tariff_unit_mismatch_is_warning():
    items = [{"Item_Unit1": "PCS", "Qty Tariff": 1, "Unit Tariff": "KG", "Item_Qty": 1}]
    checks = validate_cross_fields({}, items, "export")
    c = _find(checks, "UNIT_VS_TARIFF_UNIT", item=1)
    assert c.status == "WARNING"


def test_package_counts_reconcile_by_sum_when_items_have_their_own_counts():
    header = {"total_packages": 612}
    items = [{"ItmTotpkg": 108}, {"ItmTotpkg": 504}]
    checks = validate_cross_fields(header, items, "export")
    c = _find(checks, "PACKAGE_COUNT_CONSISTENCY")
    assert c.status == "PASS"


def test_package_counts_pass_when_every_row_is_the_same_header_copy_fallback():
    header = {"total_packages": 6}
    items = [{"ItmTotpkg": 6}, {"ItmTotpkg": 6}]
    checks = validate_cross_fields(header, items, "export")
    c = _find(checks, "PACKAGE_COUNT_CONSISTENCY")
    assert c.status == "PASS"


def test_package_counts_warn_on_genuine_mismatch():
    header = {"total_packages": 250}
    items = [{"ItmTotpkg": 100}, {"ItmTotpkg": 200}]
    checks = validate_cross_fields(header, items, "export")
    c = _find(checks, "PACKAGE_COUNT_CONSISTENCY")
    assert c.status == "WARNING"
    assert c.actual == Decimal("300")


def test_package_counts_not_checked_when_no_item_has_one():
    header = {"total_packages": 612}
    items = [{"ItmTotpkg": ""}, {"ItmTotpkg": ""}]
    checks = validate_cross_fields(header, items, "export")
    c = _find(checks, "PACKAGE_COUNT_CONSISTENCY")
    assert c.status == "NOT_CHECKED"


def test_validate_invoice_flags_header_total_mismatch_as_invalid_but_not_retryable_end_to_end():
    result = _export_result()
    result["sheets"]["ITEM"].append({
        **result["sheets"]["ITEM"][0],
        "Item_Ser_No": 2,
        "line_total": 27216.00,
        "Item_Qty": 100,
        "Item_Unit_Price": 272.16,
        "Qty Tariff": 100,
    })
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert validation.valid is False
    c = _find(validation.checks, "HEADER_LINE_TOTAL")
    assert c.status == "ERROR"
    assert c.difference == Decimal("27216.00")
    assert c not in validation.retryable_errors


def test_not_checked_returned_when_inputs_missing_not_error():
    header = {"invoice_total": None}
    items = [{"line_total": None}]
    checks = validate_totals(header, items, "export")
    c = _find(checks, "HEADER_LINE_TOTAL")
    assert c.status == "NOT_CHECKED"


def test_zero_line_amount_with_real_price_is_a_non_retryable_warning():
    items = [{"Item_Qty": 5, "Item_Unit_Price": 10.0, "line_total": 0}]
    c = _find(validate_line_items(items, "export"), "QTY_X_UNIT_PRICE", item=1)
    assert c.status == "WARNING"
    assert c.retryable is False
    assert "free-of-cost" in c.message


def test_free_of_cost_line_does_not_fail_validation_end_to_end():
    result = _export_result()
    foc = dict(result["sheets"]["ITEM"][0], Item_Ser_No=2, line_total=0)
    result["sheets"]["ITEM"].append(foc)
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert not any(c.rule == "QTY_X_UNIT_PRICE" and c.status == "ERROR" for c in validation.checks)


def test_header_total_not_checked_against_a_partial_line_sum():
    header = {"invoice_total": 78382.08}
    items = [{"line_total": 51166.08}, {"line_total": None}]
    c = _find(validate_totals(header, items, "export"), "HEADER_LINE_TOTAL")
    assert c.status == "NOT_CHECKED"
    assert "1 of 2" in c.message


def test_header_total_includes_zero_value_lines_in_the_sum():
    header = {"invoice_total": 51166.08}
    items = [{"line_total": 51166.08}, {"line_total": 0}]
    c = _find(validate_totals(header, items, "export"), "HEADER_LINE_TOTAL")
    assert c.status == "PASS"


def test_single_invoice_total_not_split_when_combined_document_hallucinates_sum():
    header = {"invoice_number": "944624267 / 944624264", "invoice_total": "5888"}
    items = [{"line_total": None}, {"line_total": None}]
    checks = validate_totals(header, items, "export")
    c = _find(checks, "MULTI_INVOICE_TOTAL_SPLIT")
    assert c.status == "ERROR"
    assert c.expected == "2 '/'-separated total(s), one per sub-invoice"
    assert c.actual == "5888"


def test_correctly_split_multi_invoice_total_passes():
    header = {"invoice_number": "IN2604006721 / IN2604006722", "invoice_total": "10721.49 / 29812.90"}
    items = [{"line_total": None}]
    checks = validate_totals(header, items, "export")
    assert _find(checks, "MULTI_INVOICE_TOTAL_SPLIT") is None


def test_single_invoice_number_with_single_total_is_unaffected():
    header = {"invoice_number": "944624267", "invoice_total": 5888}
    items = [{"line_total": None}]
    checks = validate_totals(header, items, "export")
    assert _find(checks, "MULTI_INVOICE_TOTAL_SPLIT") is None


def test_slashes_inside_a_single_invoice_number_are_not_a_combined_document():
    for number in ("KA/2627/I/033552", "EXPU2/2627/0612"):
        header = {"invoice_number": number, "invoice_total": 4416.0}
        checks = validate_totals(header, [{"line_total": None}], "export")
        assert _find(checks, "MULTI_INVOICE_TOTAL_SPLIT") is None, number


def test_combined_document_of_slashed_invoice_numbers_counts_sub_invoices_correctly():
    header = {
        "invoice_number": "KA/2627/I/000431 / KA/2627/I/000433",
        "invoice_total": "4416.00 / 1472.00",
    }
    checks = validate_totals(header, [{"line_total": None}], "export")
    assert _find(checks, "MULTI_INVOICE_TOTAL_SPLIT") is None
    assert _parse_header_total(header) == Decimal("5888.00")


def test_combined_document_of_slashed_invoice_numbers_still_flags_single_total():
    header = {"invoice_number": "KA/2627/I/000431 / KA/2627/I/000433", "invoice_total": "5888"}
    checks = validate_totals(header, [{"line_total": None}], "export")
    assert _find(checks, "MULTI_INVOICE_TOTAL_SPLIT").status == "ERROR"


def test_slashed_single_invoice_with_slashed_total_is_not_summed():
    header = {"invoice_number": "KA/2627/I/033552", "invoice_total": "100/200"}
    assert _parse_header_total(header) is None


def test_multi_invoice_total_split_mismatch_fails_validation_end_to_end():
    result = _export_result(header_overrides={
        "invoice_number": "944624267 / 944624264", "invoice_total": "5888",
    })
    result["sheets"]["ITEM"][0]["line_total"] = None
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert validation.valid is False
    c = _find(validation.checks, "MULTI_INVOICE_TOTAL_SPLIT")
    assert c.status == "ERROR"
    assert c in validation.retryable_errors


def test_build_retry_feedback_routes_header_and_item_errors_separately():
    result = _export_result()
    result["sheets"]["ITEM"][0]["line_total"] = 999999
    result["header"]["invoice_number"] = ""
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert validation.valid is False

    header_fb, items_fb = build_retry_feedback(validation)
    assert header_fb is not None and "REQUIRED_FIELD_MISSING" in header_fb
    assert items_fb is not None and "QTY_X_UNIT_PRICE" in items_fb
    assert "Do not invent missing information" in header_fb


def test_build_retry_feedback_returns_none_when_no_retryable_errors():
    result = _export_result()
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert validation.valid is True
    header_fb, items_fb = build_retry_feedback(validation)
    assert header_fb is None and items_fb is None


def test_combined_invoice_total_is_summed_when_invoice_number_matches():
    header = {"invoice_number": "IN2604006721 / IN2604006722", "invoice_total": "10721.49 / 29812.90"}
    assert _parse_header_total(header) == Decimal("40534.39")


def test_stray_slash_in_total_not_summed_on_a_single_invoice():
    header = {"invoice_number": "INV-1", "invoice_total": "10721.49 / 29812.90"}
    assert _parse_header_total(header) is None


def test_combined_invoice_total_reconciles_against_summed_line_items():
    header = {"invoice_number": "A / B", "invoice_total": "51166.08 / 27216.00"}
    items = [{"line_total": 51166.08}, {"line_total": 27216.00}]
    checks = validate_totals(header, items, "export")
    c = next(c for c in checks if c.rule == "HEADER_LINE_TOTAL")
    assert c.status == "PASS"


def test_export_supplier_tax_id_wrong_shape_warns():
    header = {"supplier_tax_id": "NOT-A-GSTIN"}
    checks = validate_format_and_types(header, [], "export")
    c = next(c for c in checks if c.rule == "FORMAT_TYPE" and c.field == "supplier_tax_id")
    assert c.status == "WARNING"


def test_import_foreign_vat_in_supplier_tax_id_field_is_not_checked():
    header = {"supplier_tax_id": "DE123456789"}
    checks = validate_format_and_types(header, [], "import")
    c = next(c for c in checks if c.rule == "FORMAT_TYPE" and c.field == "supplier_tax_id")
    assert c.status == "NOT_CHECKED"


def test_each_items_po_is_matched_against_every_po_in_the_document():
    text = "Order No: PO-111 ... later section ... Order No: PO-222"
    items = [
        {"Item_Desc": "A", "order_number": "PO-111"},
        {"Item_Desc": "B", "order_number": "PO-222"},
    ]
    checks = [c for c in validate_source_consistency(items, "export", text)
              if c.rule == "ORDER_NUMBER_SOURCE_MATCH"]
    assert [(c.item, c.status) for c in checks] == [(1, "PASS"), (2, "PASS")]


def test_a_po_that_matches_none_of_the_documents_pos_is_still_an_error():
    text = "Order No: PO-111 ... Order No: PO-222"
    items = [{"Item_Desc": "A", "order_number": "PO-999"}]
    c = next(c for c in validate_source_consistency(items, "export", text)
             if c.rule == "ORDER_NUMBER_SOURCE_MATCH")
    assert c.status == "ERROR" and c.retryable is True
    assert "PO-111" in c.message and "PO-222" in c.message


def test_order_number_with_dates_still_matches_by_containment():
    text = "P/O: 446297.1 and P/O: 450044.2"
    items = [{"Item_Desc": "A", "order_number": "446297.1 (20-APR-26) / 450044.2 (15-JUN-26)"}]
    c = next(c for c in validate_source_consistency(items, "export", text)
             if c.rule == "ORDER_NUMBER_SOURCE_MATCH")
    assert c.status == "PASS"


def test_order_check_is_not_checked_when_the_document_has_no_po_label():
    items = [{"Item_Desc": "A", "order_number": "PO-111"}]
    c = next(c for c in validate_source_consistency(items, "export", "no labels here")
             if c.rule == "ORDER_NUMBER_SOURCE_MATCH")
    assert c.status == "NOT_CHECKED"


_ADJUSTED_TOTALS_TEXT = """\
HSN CODE │ ORDER #     │ ART #
64061020 │2606 - 407 │Fire Fighter GTX III U│Black │Boot Uppers  │ Cow         │         10   │   77.60      │      776.00
64061020 │2607 - 405 │ Oslo GTX 3.0 Carbon U│Black │Shoe Uppers  │ Cow         │         400   │  33.06     │     13224.00
                                      TOTAL:-                               │                               14000.00
                                      LESS  TRADE  DISCOUNT   0.25% IN EURO:-                 │                 35.00
                                      TOTAL:-                               │                               13965.00
                                      ADD  AIR FREIGHT   50% IN EURO:-                    │                    531.28
FOREIGN  AGENT   COMM   8% IN EURO:1120.00
Amount Chargeable                        │       G-Total    │   14,496.28
"""


def _totals_check(header, items, text):
    return _find(validate_totals(header, items, "export", invoice_text=text), "HEADER_LINE_TOTAL")


def test_total_reconciles_through_printed_discount_and_freight():
    items = [{"line_total": 776.0}, {"line_total": 13224.0}]
    c = _totals_check({"invoice_total": 14496.28}, items, _ADJUSTED_TOTALS_TEXT)
    assert c.status == "PASS"
    assert "TRADE DISCOUNT" in c.message and "FREIGHT" in c.message
    assert c.difference == 0


def test_discount_only_invoice_reconciles():
    text = "TOTAL:-   │   58525.71\nLESS  TRADE  DISCOUNT   0.25% IN EURO:-   │   146.31\n"
    c = _totals_check({"invoice_total": 58379.40}, [{"line_total": 58525.71}], text)
    assert c.status == "PASS"


def test_commission_line_is_never_added_to_the_total():
    items = [{"line_total": 14000.0}]
    c = _totals_check({"invoice_total": 14496.28}, items, _ADJUSTED_TOTALS_TEXT)
    assert c.status == "PASS" and "COMM" not in c.message


def test_mismatch_the_printed_adjustments_cannot_explain_is_still_an_error():
    items = [{"line_total": 14000.0}]
    checks = validate_totals({"invoice_total": 15000.00}, items, "export", invoice_text=_ADJUSTED_TOTALS_TEXT)
    c = _find(checks, "LINE_ITEMS_INCOMPLETE")
    assert c.status == "ERROR" and _find(checks, "HEADER_LINE_TOTAL") is None


def test_adjustment_lines_without_amounts_do_not_explain_a_mismatch():
    text = "TOTAL:-\nLESS TRADE   DISCOUNT   0.25% IN EURO:-\nADD  AIR FREIGHT   50% IN EURO:-\n"
    checks = validate_totals({"invoice_total": 45386.09}, [{"line_total": 44698.0}], "export", invoice_text=text)
    assert _find(checks, "LINE_ITEMS_INCOMPLETE").status == "ERROR"


def test_mismatch_with_no_adjustment_lines_at_all_is_still_an_error():
    items = [{"line_total": 51166.08}, {"line_total": 27216.00}]
    c = _totals_check({"invoice_total": 51166.08}, items, "Grand Total 51,166.08\n")
    assert c.status == "ERROR"


def test_without_source_text_behaviour_is_unchanged():
    items = [{"line_total": 14000.0}]
    c = _find(validate_totals({"invoice_total": 14496.28}, items, "export"), "LINE_ITEMS_INCOMPLETE")
    assert c.status == "ERROR"


def test_exact_match_never_needs_the_adjustment_lines():
    text = "LESS DISCOUNT 35.00\nADD FREIGHT 531.28\n"
    c = _totals_check({"invoice_total": 14000.0}, [{"line_total": 14000.0}], text)
    assert c.status == "PASS" and c.message == ""


_PACKING_AND_CUSTOMS_TEXT = """\
     7E-0297   │   SPITZE_RUND_80   62.000  pcs   2.10  EUR  /100   1302.00  EUR
                                         Subtotal              │       6.363.00   EUR
                                         Packing               │          25.00   EUR
                                         Customs   Clearance   │          55.00   EUR
                                         Total  Amount         │        6443.00   EUR
"""


def test_packing_and_customs_clearance_explain_the_gap():
    items = [{"line_total": t} for t in (1302.0, 1302.0, 1218.0, 1218.0, 661.5, 661.5)]
    c = _totals_check({"invoice_total": 6443.0}, items, _PACKING_AND_CUSTOMS_TEXT)
    assert c.status == "PASS"
    assert "Packing" in c.message and "Customs Clearance" in c.message


def test_tax_added_on_top_of_the_items_explains_the_gap():
    text = "Taxable Value │ 10,000.00\nIGST @ 18% │ 1,800.00\nGrand Total │ 11,800.00\n"
    c = _totals_check({"invoice_total": 11800.0}, [{"line_total": 6000.0}, {"line_total": 4000.0}], text)
    assert c.status == "PASS"


def test_tax_set_out_in_a_table_reconciles_through_the_extracted_tax_amount():
    text = "Taxable Value │ IGST Rate │ IGST Amount\n10,000.00 │ 18% │ 1,800.00\nGrand Total │ 11,800.00\n"
    items = [{"line_total": 10000.0}]
    checks = validate_totals({"invoice_total": 11800.0}, items, "export", invoice_text=text)
    assert _find(checks, "LINE_ITEMS_INCOMPLETE").status == "ERROR"
    c = _totals_check({"invoice_total": 11800.0, "tax_amount": 1800.0}, items, text)
    assert c.status == "PASS" and "tax_amount" in c.message


_GST_ROUNDED_TOTAL_TEXT = (
    "Taxable Amount(Rs) │ Tax Rate GST % │ TCS Amount │ Inv. Total\n"
    "443005.00 │ 18 % │ 79740.90 │ 0.00 │ 522746.00\n"
    "243112.50 │ 18 % │ 43760.25 │ 0.00 │ 286873.00\n"
    "Total │ 686117.50 │ 123501.15 │ 0.00 │ 809619.00\n"
)


def test_tax_amount_explains_the_gap_within_a_whole_unit_rounding_allowance():
    """Real case: 686117.50 (taxable) + 123501.15 (tax) = 809618.65, but the
    invoice prints its own Inv. Total as 809619.00 -- a 0.35 gap from rounding
    the grand total to the nearest rupee, with no "Round Off" line printed to
    explain it. tax_amount is still the right adjustment; the residual is
    just rounding, not a sign that a row was skipped."""
    header = {"invoice_total": 809619.0, "tax_amount": 123501.15}
    items = [{"line_total": 443005.0}, {"line_total": 243112.5}]
    c = _totals_check(header, items, _GST_ROUNDED_TOTAL_TEXT)
    assert c.status == "PASS"
    assert "tax_amount" in c.message and "rounding allowance" in c.message
    assert abs(float(c.difference) - 0.35) < 1e-6


def test_rounding_allowance_never_applies_with_no_charge_candidate_at_all():
    """The widened tolerance only ever kicks in on top of a real, printed
    charge/tax amount that is itself matched -- a bare unexplained gap (no
    tax_amount, no freight/discount line) must still fail, even when it is
    well under one currency unit, so a genuinely wrong line amount is never
    waved through as "just rounding"."""
    items = [{"line_total": 1000.0}]
    checks = validate_totals({"invoice_total": 1000.40}, items, "export", invoice_text="Grand Total 1000.40\n")
    assert _find(checks, "LINE_ITEMS_INCOMPLETE").status == "ERROR"
    assert _find(checks, "HEADER_LINE_TOTAL") is None


def test_rounding_allowance_does_not_stretch_past_one_currency_unit():
    """A leftover bigger than the rounding allowance (here 1.50, picked so it
    clears AMOUNT_TOLERANCE yet still exceeds ROUNDING_TOLERANCE) is still a
    real mismatch, not rounding, even with a genuine tax_amount candidate."""
    header = {"invoice_total": 11801.50, "tax_amount": 1800.0}
    text = "Taxable Value │ IGST Amount\n10,000.00 │ 1,800.00\nGrand Total │ 11,801.50\n"
    checks = validate_totals(header, [{"line_total": 10000.0}], "export", invoice_text=text)
    assert _find(checks, "LINE_ITEMS_INCOMPLETE").status == "ERROR"
    assert _find(checks, "HEADER_LINE_TOTAL") is None


def test_german_packing_freight_and_vat_explain_the_gap():
    text = "Zwischensumme │ 1000.00\nVerpackung │ 25.00\nFracht │ 50.00\nMwSt 19% │ 204.25\nGesamtbetrag │ 1279.25\n"
    c = _totals_check({"invoice_total": 1279.25}, [{"line_total": 600.0}, {"line_total": 400.0}], text)
    assert c.status == "PASS"


def test_a_skipped_item_row_never_explains_its_own_absence():
    text = (
        "1 │ HYDRAULIC PUMP      │ 2  │ 450.00 │ 900.00\n"
        "2 │ HEAVY DUTY FILTER   │ 10 │ 5.00   │ 50.00\n"
        "Total │ 950.00\n"
    )
    checks = validate_totals({"invoice_total": 950.0}, [{"line_total": 900.0}], "export", invoice_text=text)
    assert _find(checks, "LINE_ITEMS_INCOMPLETE").status == "ERROR"


def test_adjusted_total_passes_validation_end_to_end():
    result = _export_result(header_overrides={"invoice_total": 14496.28})
    item = result["sheets"]["ITEM"][0]
    item.update(Item_Qty=1, Item_Unit_Price=14000.0, line_total=14000.0)
    validation = validate_invoice(result, invoice_text=_ADJUSTED_TOTALS_TEXT, shipment_type="export")
    c = _find(validation.checks, "HEADER_LINE_TOTAL")
    assert c.status == "PASS"


def test_lines_short_of_the_printed_total_are_reported_as_incomplete_and_retryable():
    result = _export_result(header_overrides={"invoice_total": 10289.76})
    item = result["sheets"]["ITEM"][0]
    item.update(Item_Qty=1, Item_Unit_Price=5992.54, line_total=5992.54)
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    c = _find(validation.checks, "LINE_ITEMS_INCOMPLETE")
    assert c.status == "ERROR" and c in validation.retryable_errors
    assert "4297.22" in c.message and "EVERY page" in c.message
    assert _find(validation.checks, "HEADER_LINE_TOTAL") is None


def test_lines_over_the_printed_total_stay_a_non_retryable_header_mismatch():
    items = [{"line_total": 51166.08}, {"line_total": 27216.00}]
    checks = validate_totals({"invoice_total": 51166.08}, items, "export")
    assert _find(checks, "HEADER_LINE_TOTAL").status == "ERROR"
    assert _find(checks, "LINE_ITEMS_INCOMPLETE") is None
    result = _export_result(header_overrides={"invoice_total": 51166.08})
    result["sheets"]["ITEM"].append(dict(result["sheets"]["ITEM"][0], Item_Ser_No=2, line_total=27216.0, Item_Unit_Price=5.25, Item_Qty=5184))
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert not any(c.rule == "HEADER_LINE_TOTAL" for c in validation.retryable_errors)


def test_incomplete_item_list_feedback_goes_to_the_items_pass_only():
    result = _export_result(header_overrides={"invoice_total": 60000.00})
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    header_fb, items_fb = build_retry_feedback(validation)
    assert header_fb is None and items_fb is not None and "LINE_ITEMS_INCOMPLETE" in items_fb


def _hsn_checks(value):
    items = [{"Item_RITC": value}]
    return [c for c in validate_format_and_types({}, items, "export") if c.rule == "HSN_FORMAT"]


def test_item_numbers_are_not_valid_hsn_codes():
    for bad in ("160", "10", "120", 250):
        (c,) = _hsn_checks(bad)
        assert c.status == "ERROR" and c.retryable is True, bad
        assert "item or line number" in c.message


def test_real_hsn_codes_pass_in_any_printed_style():
    for ok in ("8481 80 90", "84314980", "8431.49.90", "4016 93 40", "8431", "843149"):
        assert _hsn_checks(ok)[0].status == "PASS", ok


def test_blank_hsn_is_never_checked():
    assert _hsn_checks("") == [] and _hsn_checks(None) == []


def test_unusual_length_hsn_is_only_a_warning():
    for odd in ("8431499012", "84314"):
        (c,) = _hsn_checks(odd)
        assert c.status == "WARNING" and not c.retryable, odd


def test_a_line_number_in_the_hsn_column_fails_validation_end_to_end():
    result = _export_result()
    result["sheets"]["ITEM"][0]["Item_RITC"] = "160"
    validation = validate_invoice(result, invoice_text="", shipment_type="export")
    assert not validation.valid
    assert any(c.rule == "HSN_FORMAT" for c in validation.retryable_errors)
    _, items_fb = build_retry_feedback(validation)
    assert items_fb and "HSN Code" in items_fb


# ── a header number must come from its own column ────────────────────────

from invoice_extractor.validation.invoice_validator import (  # noqa: E402
    validate_header_number_sources,
)

# The Schneider Batam layout: a header block whose "Shipment Number" column
# sits above 150210, and a wide item-table header whose "Shipment No:" and
# "Invoice Number" columns sit side by side above 0000150210 and 2221921400.
_TWO_COLUMN_TEXT = (
    "    Shipment of  | Shipment Date Shipment Type  |  Shipment Number   Freight Term\n"
    "      2Pallets   |   11-Aug-26       Air        |       150210  | FCA SINGAPORE\n"
    "\n"
    "  S/N  Product   Description            Quantity UM  Shipment No: Invoice Number Price\n"
    "    4  LV908000  ULP Insulation Module  48 PC       0000150210   2221921400     49.77\n"
)


def _check(number: str, text: str = _TWO_COLUMN_TEXT):
    return validate_header_number_sources({"invoice_number": number}, text)[0]


def test_the_invoice_numbers_own_column_passes():
    assert _check("2221921400").status == "PASS"


def test_the_shipment_number_read_as_the_invoice_number_is_an_error():
    c = _check("150210")
    assert c.status == "ERROR" and c.retryable
    assert c.rule == "INVOICE_NUMBER_SOURCE" and c.field == "invoice_number"
    assert "shipment number" in c.message


def test_the_leading_zeros_of_a_table_cell_do_not_hide_the_same_number():
    assert _check("0000150210").status == "ERROR"


def test_a_number_from_the_customer_code_is_an_error():
    text = "  Sold to code  |  10013821\n  Customer      |  ACME LTD\n"
    c = validate_header_number_sources({"invoice_number": "10013821"}, text)[0]
    assert c.status == "ERROR" and "customer" in c.message


def test_a_number_printed_under_both_labels_is_not_flagged():
    """Some suppliers number the shipment after the invoice. The value is
    printed as the invoice number too, so it is not a misread."""
    text = (
        "  Invoice No   Shipment No\n"
        "  2221921400   2221921400\n"
    )
    assert validate_header_number_sources(
        {"invoice_number": "2221921400"}, text)[0].status == "PASS"


def test_a_number_the_document_never_labels_as_the_invoice_number_warns():
    c = _check("9AD1600")
    assert c.status == "WARNING" and "2221921400" in c.message


def test_a_document_with_no_invoice_label_at_all_passes():
    assert validate_header_number_sources(
        {"invoice_number": "ABC-123"}, "no labels here at all\njust prose\n")[0].status == "PASS"


def test_nothing_to_check_without_a_number_or_text():
    assert validate_header_number_sources({}, _TWO_COLUMN_TEXT)[0].status == "NOT_CHECKED"
    assert validate_header_number_sources({"invoice_number": "X1"}, "")[0].status == "NOT_CHECKED"


def test_the_rule_is_retryable():
    assert "INVOICE_NUMBER_SOURCE" in RETRYABLE_RULES
