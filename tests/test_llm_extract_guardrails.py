from __future__ import annotations

import asyncio

import invoice_extractor.extraction.llm_extract as llm_extract

_USAGE = {"input_tokens": 10, "cached_tokens": 0, "output_tokens": 10}


def test_total_packages_recovered_from_narrative_carton_description():
    text = "Four Nos Of Pallet Containing 3840 Nos (20 Nos Each in 192 carton boxes)\n"
    header = {"total_packages": 3840}
    items = [{"item_ser_no": 1, "quantity": 3840}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["total_packages"] == 192


def test_total_packages_recovered_when_missing_entirely():
    text = "Packed in 45 cartons, net weight 900 KG\n"
    header = {"total_packages": None}
    items = [{"item_ser_no": 1, "quantity": 900}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["total_packages"] == 45


def test_total_packages_left_alone_when_already_different_and_plausible():
    text = "Packed in 45 cartons\n"
    header = {"total_packages": 12}
    items = [{"item_ser_no": 1, "quantity": 900}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["total_packages"] == 12


def test_total_packages_not_guessed_from_ambiguous_multiple_candidates():
    text = "192 cartons on pallet A, 50 cases on pallet B\n"
    header = {"total_packages": 3840}
    items = [{"item_ser_no": 1, "quantity": 3840}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["total_packages"] == 3840


def test_total_packages_ignores_pallet_count():
    text = "Shipped as 4 pallets\n"
    header = {"total_packages": 3840}
    items = [{"item_ser_no": 1, "quantity": 3840}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["total_packages"] == 3840


def _swapped_origin_header(supplier_address):
    return {
        "supplier_address": supplier_address,
        "country_of_origin": "GERMANY", "country_of_destination": "GERMANY",
    }


def test_export_origin_equal_to_destination_is_corrected_to_india():
    header = _swapped_origin_header("Plot 4, MIDC, Pune 411019, Maharashtra, India")
    llm_extract.apply_header_guardrails(header, [], "", shipment_type="export")
    assert header["country_of_origin"] == "IN"


def test_import_origin_is_never_rewritten_even_if_supplier_mentions_india():
    header = {
        "supplier_address": "Shenzhen, China (India liaison office: Bengaluru, India)",
        "country_of_origin": "CHINA", "country_of_destination": "INDIA",
    }
    llm_extract.apply_header_guardrails(header, [], "", shipment_type="import")
    assert header["country_of_origin"] == "CHINA"


def test_supplier_in_indiana_is_not_treated_as_indian():
    header = {
        "supplier_address": "500 Main St, Indianapolis, Indiana 46204, USA",
        "country_of_origin": "USA", "country_of_destination": "INDIA",
    }
    llm_extract.apply_header_guardrails(header, [], "", shipment_type="export")
    assert header["country_of_origin"] == "USA"


def test_country_guardrail_skipped_when_shipment_type_not_given():
    header = _swapped_origin_header("Plot 4, MIDC, Pune 411019, Maharashtra, India")
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["country_of_origin"] == "GERMANY"


def test_apply_header_guardrails_is_a_noop_on_a_non_dict_header():
    llm_extract.apply_header_guardrails(None, [], "some text\n")
    llm_extract.apply_header_guardrails("not a dict", [], "some text\n")


def _page_marker(idx, total, name="inv.pdf"):
    return f"\n{'=' * 35} PAGE {idx} OF {total} ({name}) {'=' * 35}\n"


def test_split_text_by_page_splits_on_markers():
    text = (
        _page_marker(1, 3) + "page one content\n"
        + _page_marker(2, 3) + "page two content\n"
        + _page_marker(3, 3) + "page three content\n"
    )
    pages = llm_extract._split_text_by_page(text)
    assert len(pages) == 3
    assert "PAGE 1 OF 3" in pages[0] and "page one content" in pages[0]
    assert "PAGE 2 OF 3" in pages[1] and "page two content" in pages[1]
    assert "PAGE 3 OF 3" in pages[2] and "page three content" in pages[2]


def test_split_text_by_page_single_page_returns_unchanged():
    text = _page_marker(1, 1) + "only page\n"
    pages = llm_extract._split_text_by_page(text)
    assert pages == [text]


def test_split_text_by_page_no_markers_returns_unchanged():
    text = "plain text with no page markers at all\n"
    pages = llm_extract._split_text_by_page(text)
    assert pages == [text]


def test_chunked_extraction_below_threshold_makes_a_single_call(monkeypatch):
    calls = []

    async def fake_extract_line_items(text, **kwargs):
        calls.append(text)
        return [{"item_ser_no": 1}], dict(_USAGE)

    monkeypatch.setattr(llm_extract, "extract_line_items", fake_extract_line_items)

    text = (
        _page_marker(1, 2) + "page one\n"
        + _page_marker(2, 2) + "page two\n"
    )
    items, usage = asyncio.run(llm_extract.extract_line_items_chunked(text, model="gpt-5-nano"))
    assert len(calls) == 1
    assert calls[0] == text
    assert items == [{"item_ser_no": 1}]
    assert usage == _USAGE


def test_chunked_extraction_above_threshold_splits_and_merges_per_page(monkeypatch):
    import re

    calls = []

    async def fake_extract_line_items(text, **kwargs):
        calls.append(text)
        page_nums = [int(n) for n in re.findall(r"PAGE (\d+) OF", text)]
        return (
            [{"item_ser_no": n, "product_description": f"item from page {n}"} for n in page_nums],
            dict(_USAGE),
        )

    monkeypatch.setattr(llm_extract, "extract_line_items", fake_extract_line_items)

    n_pages = 5
    text = "".join(_page_marker(i, n_pages) + f"content {i}\n" for i in range(1, n_pages + 1))

    items, usage = asyncio.run(llm_extract.extract_line_items_chunked(text, model="gpt-5-nano"))

    expected_n_chunks = -(-n_pages // llm_extract._LINE_ITEMS_PAGES_PER_CHUNK)
    assert len(calls) == expected_n_chunks
    assert [it["item_ser_no"] for it in items] == [1, 2, 3, 4, 5]
    assert usage["input_tokens"] == _USAGE["input_tokens"] * expected_n_chunks
    assert usage["output_tokens"] == _USAGE["output_tokens"] * expected_n_chunks


def test_chunked_extraction_passes_feedback_to_every_chunk(monkeypatch):
    seen_feedback = []

    async def fake_extract_line_items(text, feedback=None, **kwargs):
        seen_feedback.append(feedback)
        return [], dict(_USAGE)

    monkeypatch.setattr(llm_extract, "extract_line_items", fake_extract_line_items)

    n_pages = 4
    text = "".join(_page_marker(i, n_pages) + f"content {i}\n" for i in range(1, n_pages + 1))
    asyncio.run(llm_extract.extract_line_items_chunked(text, model="gpt-5-nano", feedback="fix the totals"))

    expected_n_chunks = -(-n_pages // llm_extract._LINE_ITEMS_PAGES_PER_CHUNK)
    assert seen_feedback == ["fix the totals"] * expected_n_chunks


def test_group_pages_into_chunks_groups_by_size():
    pages = ["p1", "p2", "p3", "p4", "p5"]
    assert llm_extract._group_pages_into_chunks(pages, 2) == ["p1\n\np2", "p3\n\np4", "p5"]


def test_group_pages_into_chunks_size_one_is_noop():
    pages = ["p1", "p2", "p3"]
    assert llm_extract._group_pages_into_chunks(pages, 1) is pages


def test_fob_terms_invoice_keeps_its_correct_total():
    text = "Incoterms: FOB Chennai\nFOB Value: 5,000.00\nTotal Invoice Value USD 5,000.00\n"
    header = {"invoice_total": 5000.0, "currency": "USD"}
    items = [{"line_total": 3000.0}, {"line_total": 2000.0}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["invoice_total"] == 5000.0


def test_fob_equal_to_total_is_left_alone_without_any_evidence():
    text = "FOB Value: 5,000.00\n"
    header = {"invoice_total": 5000.0, "currency": "USD"}
    llm_extract.apply_header_guardrails(header, [], text)
    assert header["invoice_total"] == 5000.0


def test_fob_line_labeled_inr_on_a_usd_invoice_discards_the_total():
    text = "Total F.O.B Value (INR): 4,25,000.00\n"
    header = {"invoice_total": 425000.0, "currency": "USD"}
    llm_extract.apply_header_guardrails(header, [], text)
    assert header["invoice_total"] is None


def test_fob_line_labeled_rs_prefers_net_realisable_when_present():
    text = "FOB Value Rs. 4,25,000.00\nNet Realisable Amount 5,000.00\n"
    header = {"invoice_total": 425000.0, "currency": "USD", "net_realisable_amount": 5000.0}
    llm_extract.apply_header_guardrails(header, [], text)
    assert header["invoice_total"] == 5000.0


def test_fob_unlabeled_but_items_contradict_total_discards_it():
    text = "FOB Value 425,000.00\n"
    header = {"invoice_total": 425000.0, "currency": "USD"}
    items = [{"line_total": 3000.0}, {"line_total": 2000.0}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["invoice_total"] is None


def test_fob_on_an_inr_invoice_is_never_discarded():
    text = "FOB Value (INR): 4,25,000.00\n"
    header = {"invoice_total": 425000.0, "currency": "INR"}
    llm_extract.apply_header_guardrails(header, [], text)
    assert header["invoice_total"] == 425000.0


def test_partial_line_amounts_do_not_count_as_contradicting_the_total():
    text = "FOB Value: 5,000.00\n"
    header = {"invoice_total": 5000.0, "currency": "USD"}
    items = [{"line_total": 2000.0}, {"line_total": None}]
    llm_extract.apply_header_guardrails(header, items, text)
    assert header["invoice_total"] == 5000.0


def test_fob_guardrail_tolerates_a_combined_or_non_numeric_total():
    # With no invoice_number to show this is genuinely two sub-invoices, the
    # multi-currency-total repair resolves "4416.00 / 1472.00" to its first
    # part before the FOB check ever sees it (no line items here to pick a
    # better match by) -- the FOB guardrail then runs normally on that single
    # number and, as in every other test here, leaves it untouched.
    text = "FOB Value: 5,000.00\n"
    header = {"invoice_total": "4416.00 / 1472.00", "currency": "USD"}
    llm_extract.apply_header_guardrails(header, [], text)
    assert header["invoice_total"] == 4416.0


def test_fob_guardrail_tolerates_a_genuinely_combined_non_numeric_total():
    # A REAL combined document (two invoice numbers) must still pass a
    # multi-part invoice_total through untouched -- the FOB guardrail's own
    # _to_float() returns None for it either way, so it never crashes.
    text = "FOB Value: 5,000.00\n"
    header = {"invoice_number": "INV-A / INV-B", "invoice_total": "4416.00 / 1472.00", "currency": "USD"}
    llm_extract.apply_header_guardrails(header, [], text)
    assert header["invoice_total"] == "4416.00 / 1472.00"


def test_ocr_variant_of_one_invoice_number_collapses_to_one_invoice():
    header = {
        "invoice_number": "S13726201956 / SI3726201956",
        "invoice_date": "2026-08-28 / 2026-08-28",
        "invoice_total": "3120.00 / 3120.00",
    }
    notes = []
    llm_extract.apply_header_guardrails(header, [], "", notes=notes)
    assert header["invoice_number"] == "SI3726201956"
    assert header["invoice_date"] == "2026-08-28"
    assert header["invoice_total"] == "3120.00"
    assert notes and "collapsed" in notes[0]


def test_second_hetero_case_collapses_and_keeps_the_letter_spelling():
    header = {
        "invoice_number": "SI3626204603 / S13626204603",
        "invoice_date": "2026-08-26 / 2026-08-26",
        "invoice_total": "30875.00 / 30875.00",
    }
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["invoice_number"] == "SI3626204603"
    assert header["invoice_total"] == "30875.00"


def test_single_total_for_duplicate_numbers_is_left_as_is():
    header = {"invoice_number": "S13726201956 / SI3726201956", "invoice_total": "3120"}
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["invoice_number"] == "SI3726201956"
    assert header["invoice_total"] == "3120"


def test_genuinely_different_sub_invoices_are_never_merged():
    header = {
        "invoice_number": "KA/2627/I/000431 / KA/2627/I/000433",
        "invoice_total": "4416.00 / 1472.00",
    }
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["invoice_number"] == "KA/2627/I/000431 / KA/2627/I/000433"
    assert header["invoice_total"] == "4416.00 / 1472.00"


def test_duplicate_numbers_with_conflicting_totals_are_left_for_the_validator():
    header = {"invoice_number": "SI1001 / S11001", "invoice_total": "100.00 / 200.00"}
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["invoice_number"] == "SI1001 / S11001"


def test_a_single_number_containing_slashes_is_untouched():
    header = {"invoice_number": "KA/2627/I/033552", "invoice_total": 100.0}
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["invoice_number"] == "KA/2627/I/033552"


_PRINTED = "475.000 KG Net   65.00   30,875.00\nUSD 30,875.00\n"


def test_misread_line_total_is_replaced_by_the_amount_printed_on_the_page():
    items = [{"quantity": 475, "unit_price": 65.0, "line_total": 30775}]
    notes = llm_extract.apply_line_item_guardrails(items, _PRINTED)
    assert items[0]["line_total"] == 30875.0
    assert notes and "30775" in notes[0] and "30875" in notes[0]


def test_line_total_that_the_document_itself_prints_is_never_replaced():
    items = [{"quantity": 475, "unit_price": 65.0, "line_total": 30775}]
    text = "475.000 KG   65.00   30,775.00\nUSD 30,875.00\n"
    assert llm_extract.apply_line_item_guardrails(items, text) == []
    assert items[0]["line_total"] == 30775


def test_line_total_not_replaced_when_the_correct_amount_is_not_printed():
    items = [{"quantity": 475, "unit_price": 65.0, "line_total": 30775}]
    assert llm_extract.apply_line_item_guardrails(items, "475 KG 65.00\n") == []
    assert items[0]["line_total"] == 30775


def test_missing_line_total_is_never_filled_in():
    items = [{"quantity": 475, "unit_price": 65.0, "line_total": None}]
    assert llm_extract.apply_line_item_guardrails(items, _PRINTED) == []
    assert items[0]["line_total"] is None


def test_consistent_line_total_is_left_alone():
    items = [{"quantity": 475, "unit_price": 65.0, "line_total": 30875.0}]
    assert llm_extract.apply_line_item_guardrails(items, _PRINTED) == []
    assert items[0]["line_total"] == 30875.0


def test_line_guardrail_tolerates_junk_input():
    assert llm_extract.apply_line_item_guardrails(None, "x") == []
    assert llm_extract.apply_line_item_guardrails(["not a dict", {"quantity": "n/a"}], "x") == []


def _hetero(number, text, supplier="HETERO LABS LIMITED"):
    header = {"supplier_name": supplier, "invoice_number": number}
    notes = []
    llm_extract.apply_header_guardrails(header, [], text, notes=notes)
    return header["invoice_number"], notes


def test_hetero_prefix_misreads_are_repaired_without_touching_digits():
    for garbled, text_digits in [
        ("S13626204505", "3626204505"),
        ("SI13626102057", "3626102057"),
        ("813626102057", "3626102057"),
        ("513626204505", "3626204505"),
        ("SI13626102159", "3626102159"),
    ]:
        fixed, notes = _hetero(garbled, f"Invoice No. {garbled} Dt:22.08.2026")
        assert fixed == "SI" + text_digits, garbled
        assert notes and garbled in notes[0] and "digits are unchanged" in notes[0]


def test_hetero_correct_number_is_left_alone():
    fixed, notes = _hetero("SI3626204603", "SI3626204603 Dt:26.08.2026")
    assert fixed == "SI3626204603" and notes == []


def test_hetero_repair_needs_the_digits_to_be_in_the_text():
    fixed, notes = _hetero("S13626204505", "an unrelated page of text")
    assert fixed == "S13626204505" and notes == []


def test_hetero_repair_never_changes_a_digit():
    fixed, _ = _hetero("S13626204505", "S13626204505")
    assert fixed[2:] == "3626204505"


def test_format_rule_applies_only_to_hetero():
    fixed, notes = _hetero("S13626204505", "S13626204505", supplier="ACME EXPORTS PVT LTD")
    assert fixed == "S13626204505" and notes == []
    fixed, notes = _hetero("S13626204505", "S13626204505", supplier="")
    assert fixed == "S13626204505" and notes == []


def test_hetero_numbers_of_unexpected_shape_are_not_guessed_at():
    for odd in ("S1362620450", "SI36262045051234", "INV-2026-001", "S1ABC6204505"):
        fixed, notes = _hetero(odd, odd)
        assert fixed == odd and notes == [], odd


def test_hetero_collapse_then_repair_end_to_end():
    header = {
        "supplier_name": "HETERO LABS LIMITED",
        "invoice_number": "S13626204603 / 513626204603",
        "invoice_date": "2026-08-26 / 2026-08-26", "invoice_total": "30875.00 / 30875.00",
    }
    notes = []
    llm_extract.apply_header_guardrails(header, [], "S13626204603 and 513626204603", notes=notes)
    assert header["invoice_number"] == "SI3626204603"
    assert header["invoice_total"] == "30875.00"
    assert any("collapsed" in n for n in notes) and any("repaired" in n for n in notes)


def test_each_hetero_number_in_a_combined_list_is_repaired_separately():
    fixed, notes = _hetero("S13626204603 / SI3726201956", "S13626204603 SI3726201956")
    assert fixed == "SI3626204603 / SI3726201956" and len(notes) == 1


_JCB_ROWS = """\
SNo   Item │HSN  Code │ Part No   │   Description   │   Qty │UM │ Ship-to │ Basic │ Total
   No   │   Party's │ Weight
   1  │  160 │8481 80 90  │ 402/Y3499 MANUAL EVB W/O KPC W/O SE│2  │  NOS  │  4500573893  │  1,750.29  │  3,500.58
   2  │  150 │8431 49 90  │ 333/K2338│ABI-HEADER TANK JS145 │ 2 │ NOS │ 4500560852 │ 98.67 │ 197.34
   3  │  151 │4010 35 90  │ 320/08600│BELT.FRONT8PKtbaAR3#VM117 │ 1 │ NOS │ 4500565332 │ 29.99 │ 29.99
"""


def _hsn_item(hsn, part="", desc=""):
    return {"hsn_code": hsn, "part_number": part, "product_description": desc}


def test_item_number_in_hsn_is_replaced_by_the_hsn_printed_on_that_row():
    items = [_hsn_item("160", part="402/Y3499")]
    notes = llm_extract.apply_line_item_guardrails(items, _JCB_ROWS)
    assert items[0]["hsn_code"] == "8481 80 90"
    assert notes and "'160'" in notes[0] and "8481 80 90" in notes[0]


def test_row_is_found_by_description_when_there_is_no_part_number():
    items = [_hsn_item("160", desc="MANUAL EVB W/O KPC W/O SE")]
    llm_extract.apply_line_item_guardrails(items, _JCB_ROWS)
    assert items[0]["hsn_code"] == "8481 80 90"


def test_each_item_takes_the_hsn_from_its_own_row():
    items = [_hsn_item("150", part="333/K2338"), _hsn_item("151", part="320/08600")]
    llm_extract.apply_line_item_guardrails(items, _JCB_ROWS)
    assert [it["hsn_code"] for it in items] == ["8431 49 90", "4010 35 90"]


def test_item_number_fused_onto_the_hsn_by_ocr_is_stripped():
    text = "1 │ 420 4016 93 40 │ 332/Y3300 GASKET VALVE COVER\n3 │ 480 84314980 │ 400/F0345 TOOTH\n"
    items = [_hsn_item("420 4016 93 40"), _hsn_item("480 84314980")]
    notes = llm_extract.apply_line_item_guardrails(items, text)
    assert [it["hsn_code"] for it in items] == ["4016 93 40", "84314980"]
    assert len(notes) == 2 and "fused" in notes[0]


def test_a_valid_hsn_is_never_touched():
    for ok in ("8431 49 90", "84314980", "4016 93 40", "8431"):
        items = [_hsn_item(ok, part="333/K2338")]
        assert llm_extract.apply_line_item_guardrails(items, _JCB_ROWS) == []
        assert items[0]["hsn_code"] == ok


def test_fused_value_is_left_alone_when_the_hsn_is_not_in_the_source():
    items = [_hsn_item("420 4016 93 40")]
    assert llm_extract.apply_line_item_guardrails(items, "nothing relevant here") == []
    assert items[0]["hsn_code"] == "420 4016 93 40"


def test_short_value_is_left_alone_when_the_row_has_no_hsn_or_disagrees():
    items = [_hsn_item("160", part="402/Y3499")]
    no_hsn = "1 │ 160 │ │ 402/Y3499 MANUAL EVB │ 2 │ NOS\n"
    assert llm_extract.apply_line_item_guardrails(items, no_hsn) == [] and items[0]["hsn_code"] == "160"
    two = "1 │ 160 │ 8481 80 90 │ 402/Y3499 A\n2 │ 170 │ 7318 15 00 │ 402/Y3499 A\n"
    items = [_hsn_item("160", part="402/Y3499")]
    assert llm_extract.apply_line_item_guardrails(items, two) == [] and items[0]["hsn_code"] == "160"


def test_blank_or_missing_hsn_is_never_filled_in():
    for blank in ("", None):
        items = [_hsn_item(blank, part="402/Y3499")]
        assert llm_extract.apply_line_item_guardrails(items, _JCB_ROWS) == []
        assert items[0]["hsn_code"] == blank


def test_table_header_context_returns_the_header_lines_above_the_first_row():
    page = "Exporter ...\n" + _JCB_ROWS + "Total │ 5 │ 3,727.92\n"
    ctx = llm_extract._table_header_context(page)
    assert ctx.splitlines()[0].startswith("SNo") and "Party's" in ctx
    assert "402/Y3499" not in ctx


def test_table_header_context_is_empty_without_a_header():
    assert llm_extract._table_header_context("just some text\nwith no table\n") == ""


def test_is_packing_list_only_page_true_for_a_real_packing_list_page():
    page = (
        "PACKING LIST\n"
        "Pallet No. 612, 613 & 614   No of Pallet Total Quantity Gross\n"
        "Finished Pulley F00M.992.755\n"
        "Part No. F00M 992 755   2592 (Nos)   Dimensions (in mm)\n"
    )
    assert llm_extract._is_packing_list_only_page(page) is True


def test_is_packing_list_only_page_false_for_a_real_pricing_page():
    page = "Sr. No.   Description   Qty Nos.   Rate EUR   Amount EUR\n1   Widget   100   5.00   500.00\n"
    assert llm_extract._is_packing_list_only_page(page) is False


def test_is_packing_list_only_page_false_for_plain_text():
    assert llm_extract._is_packing_list_only_page("just some text\nwith no table\n") is False


def test_fine_chunks_makes_one_call_per_page_with_the_header_on_later_pages(monkeypatch):
    calls = []

    async def fake_extract_line_items(text, **kwargs):
        calls.append((text, kwargs.get("feedback")))
        return [{"item_ser_no": len(calls)}], dict(_USAGE)

    monkeypatch.setattr(llm_extract, "extract_line_items", fake_extract_line_items)
    text = _page_marker(1, 2) + _JCB_ROWS + _page_marker(2, 2) + "15 │ 350 │ 8483 90 00 │ 332/Y8134 PLATE │ 12 │ NOS\n"

    items, usage = asyncio.run(llm_extract.extract_line_items_chunked(
        text, model="gpt-5-nano", feedback="your total is short", fine_chunks=True,
    ))

    assert len(calls) == 2
    assert "PAGE 1 OF 2" in calls[0][0] and "COLUMN HEADERS" not in calls[0][0]
    assert "COLUMN HEADERS OF THE ITEM TABLE" in calls[1][0] and "SNo" in calls[1][0]
    assert "15 │ 350" in calls[1][0]
    assert [c[1] for c in calls] == [None, None]
    assert len(items) == 2 and usage["input_tokens"] == _USAGE["input_tokens"] * 2


def test_fine_chunks_on_a_single_page_document_is_a_single_normal_call(monkeypatch):
    calls = []

    async def fake_extract_line_items(text, **kwargs):
        calls.append(kwargs)
        return [], dict(_USAGE)

    monkeypatch.setattr(llm_extract, "extract_line_items", fake_extract_line_items)
    asyncio.run(llm_extract.extract_line_items_chunked(
        _page_marker(1, 1) + "only page\n", model="gpt-5-nano", feedback="fb", fine_chunks=True,
    ))
    assert len(calls) == 1 and calls[0]["feedback"] == "fb"


_BELL_ROW = """\
   1  │  160 │8481 80 90  │ 402/Y3499 MANUAL EVB W/O KPC W/O SE│2  │  NOS  │  4500573893   │   40.000 (KG)│80.000   │   IN   │   1,750.29  │  3,500.58 │ 3,500.58
   Total   │   2   │   3,500.58 │ 3,500.58
"""


def _shift_item(qty=2, price=875.145, total=1750.29, part="402/Y3499"):
    return {"quantity": qty, "unit_price": price, "line_total": total, "part_number": part,
            "product_description": "MANUAL EVB W/O KPC W/O SE", "hsn_code": "8481 80 90"}


def test_unit_price_taken_for_the_line_amount_is_corrected_from_the_printed_row():
    items = [_shift_item()]
    notes = llm_extract.apply_line_item_guardrails(items, _BELL_ROW)
    assert items[0]["unit_price"] == 1750.29 and items[0]["line_total"] == 3500.58
    assert notes and "875.145" in notes[0] and "3500.58" in notes[0]


def test_shift_repair_works_when_the_row_is_found_by_description_alone():
    items = [_shift_item(part="")]
    llm_extract.apply_line_item_guardrails(items, _BELL_ROW)
    assert items[0]["line_total"] == 3500.58


def test_a_correct_row_is_never_touched():
    items = [_shift_item(price=1750.29, total=3500.58)]
    notes = llm_extract.apply_line_item_guardrails(items, _BELL_ROW)
    assert not any("unit_price" in n for n in notes)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (1750.29, 3500.58)


def test_a_printed_unit_price_is_never_second_guessed():
    row = "1 │ 150 │ 8431 49 90 │ 333/K2338 ABI-HEADER TANK │ 2 │ NOS │ 98.67 │ 197.34 │ 394.68\n"
    items = [{"quantity": 2, "unit_price": 98.67, "line_total": 197.34, "part_number": "333/K2338", "product_description": "ABI-HEADER TANK"}]
    assert llm_extract.apply_line_item_guardrails(items, row) == []
    assert items[0]["line_total"] == 197.34


def test_quantity_one_rows_are_not_shift_candidates():
    row = "1 │ 150 │ 8431 49 90 │ 333/K2338 ABI-HEADER TANK │ 1 │ NOS │ 98.67 │ 98.67\n"
    items = [{"quantity": 1, "unit_price": 98.67, "line_total": 98.67, "part_number": "333/K2338", "product_description": "ABI-HEADER TANK"}]
    assert llm_extract.apply_line_item_guardrails(items, row) == []


def test_shift_repair_needs_the_quantity_multiple_to_be_printed_on_the_row():
    row = "1 │ 160 │ 8481 80 90 │ 402/Y3499 MANUAL EVB │ 2 │ NOS │ 1,750.29\n"
    items = [_shift_item()]
    assert llm_extract.apply_line_item_guardrails(items, row) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (875.145, 1750.29)


def test_shift_repair_is_skipped_when_the_item_row_cannot_be_found():
    items = [_shift_item(part="NOPE-123")]
    items[0]["product_description"] = "SOMETHING ELSE ENTIRELY"
    notes = llm_extract.apply_line_item_guardrails(items, _BELL_ROW)
    assert not any("unit_price" in n for n in notes)


_FLOWSERVE_ROW = (
    "                               08-AUG-26   │  10     306637.CBZ.0 BGL ME_FG;DWGREV:  02;PLUG, MAXFLO 4, 4\",  │ 84819090       │       15      │      299.23\n"
    "                                                     00     │    CL 150/300, DN 100, PN 10/40, ECN 5801, ECN                        │                        4,488.45\n"
    "                                                                 71244, EN 10088-3, 1.4418, QT 900 (Martensitic\n"
)


def _flowserve_item(price=19.948666666666668, total=2984.23):
    return {"product_description": "BGL ME_FG;DWGREV: 02;PLUG, MAXFLO 4, 4\",",
            "quantity": 15.0, "unit_price": price, "line_total": total}


def test_amount_trailing_onto_a_continuation_line_is_recovered():
    """Real Flowserve case: the model divided the printed unit_price (299.23)
    by quantity to invent a wrong one (19.94...) and a garbled line_total,
    because the extended-amount value trails onto the line below (pushed
    down by a 5-line-wrapped description) instead of sharing the
    quantity/unit_price row."""
    items = [_flowserve_item()]
    notes = llm_extract.apply_line_item_guardrails(items, _FLOWSERVE_ROW)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (299.23, 4488.45)
    assert notes and "299.23" in notes[0] and "4488.45" in notes[0]


def test_continuation_line_repair_defers_to_the_simpler_check_when_price_is_already_right():
    """unit_price alone correct, only line_total wrong and printed elsewhere
    in the row's own block -- left to the simpler, more specific "expected is
    printed" check (with its own clearer message) instead of being relabeled
    by this repair."""
    items = [_flowserve_item(price=299.23, total=2984.23)]
    notes = llm_extract.apply_line_item_guardrails(items, _FLOWSERVE_ROW)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (299.23, 4488.45)
    assert notes and "not printed anywhere" in notes[0]


def test_continuation_line_repair_leaves_a_correct_row_untouched():
    items = [_flowserve_item(price=299.23, total=4488.45)]
    notes = llm_extract.apply_line_item_guardrails(items, _FLOWSERVE_ROW)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (299.23, 4488.45)
    assert notes == []


def test_continuation_line_repair_skipped_when_the_block_has_no_unique_reconciling_pair():
    row = "Part 306637.CBZ.00 BGL ME_FG some unrelated figure 12.34 and another 56.78\n"
    items = [_flowserve_item()]
    notes = llm_extract.apply_line_item_guardrails(items, row)
    assert not any("do not reconcile" in n for n in notes)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (19.948666666666668, 2984.23)


_ROW_4 = "4 │ 130 │ 8512 90 00 │ 402/T3156│WA REAR COMBI LAMP GUARD │ 3 │ NOS │ 4500576303 1010983380 │ 1.500 (KG) │ 4.500 │ IN │ 17.44 │ 52.32 │ 52.32\n"
_ROW_9 = "9 │ 140 │ 8482 40 00 │ 917/02400│NEEDLE ROLLER BRG │ 2 │ NOS │ 4500576303 1010983380 │ 0.070 (KG) │ 0.140 │ SK │ 30.32 │ 60.64 │ 60.64\n"
_ROW_22 = "22 │ 330 │ 7007 11 00 │ 334/Y0833│UPPER DOOR TINTED GLASS-RH │ 2 │ NOS │ 10182 │ 10.800 (KG) │ 21.600 │ IN │ 24.46 │ 48.92 │ 48.92\n"


def _wrong(part, desc, qty, price, total):
    return {"part_number": part, "product_description": desc, "quantity": qty, "unit_price": price, "line_total": total}


def test_total_weight_taken_as_the_unit_price_is_corrected():
    items = [_wrong("402/T3156", "WA REAR COMBI LAMP GUARD", 3.0, 4.5, 13.5)]
    llm_extract.apply_line_item_guardrails(items, _ROW_4)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (17.44, 52.32)


def test_an_invented_price_and_total_are_corrected():
    items = [_wrong("917/02400", "NEEDLE ROLLER BRG", 2.0, 0.38, 0.76)]
    llm_extract.apply_line_item_guardrails(items, _ROW_9)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (30.32, 60.64)


def test_basic_value_taken_as_the_unit_price_is_corrected():
    items = [_wrong("334/Y0833", "UPPER DOOR TINTED GLASS-RH", 2.0, 48.92, 97.84)]
    notes = llm_extract.apply_line_item_guardrails(items, _ROW_22)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (24.46, 48.92)
    assert notes and "24.46" in notes[0] and "Basic Value and Total" in notes[0]


def test_weight_columns_never_win_over_the_money_pair():
    items = [_wrong("334/Y0833", "UPPER DOOR TINTED GLASS-RH", 2.0, 10.8, 97.84)]
    llm_extract.apply_line_item_guardrails(items, _ROW_22)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (24.46, 48.92)


def test_a_weight_pair_taken_as_price_and_amount_is_corrected_to_the_money_pair():
    items = [_wrong("334/Y0833", "UPPER DOOR TINTED GLASS-RH", 2.0, 10.8, 21.6)]
    llm_extract.apply_line_item_guardrails(items, _ROW_22)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (24.46, 48.92)


def test_two_competing_printed_pairs_are_never_guessed_between():
    row = "1 │ 1 │ 8481 80 90 │ 402/Y3499 THING │ 2 │ NOS │ 5.00 │ 10.00 │ 10.00 │ 7.00 │ 14.00 │ 14.00\n"
    items = [_wrong("402/Y3499", "THING", 2.0, 99.0, 198.0)]
    assert llm_extract.apply_line_item_guardrails(items, row) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (99.0, 198.0)


def test_a_row_where_price_and_amount_are_both_printed_is_left_alone():
    items = [_wrong("402/T3156", "WA REAR COMBI LAMP GUARD", 3.0, 17.44, 52.32)]
    assert llm_extract.apply_line_item_guardrails(items, _ROW_4) == []


_SCAN = """\
   1 │ 420 4016 93 40 │ 332/Y3300 | GASKET VALVE COVER │ 12 │ NOS │ 29126 1010757421 │ 0.026 (KG) │ 0 ’ 312 │ IN 2,00
   24,00 │ 24,00
   2 │ 450 8511 50 00 │ 320/08680 | ALTERNATOR │ J │ NOS │ 29126 1010757421 │ 5.210 (KG) │ 5 ’ 210 │ IN 149,34
   149,34 │ 149,34
   3 │ 480 84314980 │ 400/F0345 | JCB Supertooth - RHS Side Cutter│10│NOS │ 29126| 1010757421 │ 4.870 (KG) │ 48,700 │ CN
   22,65 226,50 │ 226,50
   4 │ 630 |84314990 │ 400/F0345 | JCB Supertooth - RHS Side Cutter│12│|NOS │ 29126/ 1010757421 │ 4.870 (KG) │ 58,440 │ CN
   22,65 271,80 │ 271,80
   5 │ 640 4016 93 40 │ 332/Y3300 | GASKET VALVE COVER │ 6 │ NOS │ 29126| 1010757421 │ 0.026 (KG) │ 0 ,156 │ IN
   2,00 12,00 │ 12,00
   6 │ 641 8409 99 13 │ 320/03388 | PISTON RING.TOP │ 40 │ NOS │ 29126| 1010757380 │ 0.186 (KG) │ 7 ’ 440 │ IN 534
   213,60 │ 213,60
   7 │ 790 | 8511 50 00 │ 320/08680 | ALTERNATOR │ 2 │ NOS │ 29126/ 1010757380 │ 5.210 (KG) │ 10,420 │ IN 149,34 298,68
   298,68
   8 │ 791 8482 20 90 │ 907/08300 | TAPER ROLLER BEARING │ 15 │ NOS │ 29126| 1010757359 │ 0.626 (KG) │ 9 ’ 3590 │ us 20,95 314,25 │ 314,25
   9 │ 792 | 84314930 │ 402/P4714 | WA BOTTOM PIN KIP SIS │ 8 │ NOS │ 29126 1010758404 │ 0.001 (KG) │ 0,008 │ L 36,63 293,04 │ 293,04
   Total │ 106
   1.803,21 │ 1.803,21
"""


def test_money_amounts_are_read_in_both_decimal_conventions_and_weights_are_not():
    from collections import Counter
    from decimal import Decimal as D
    c = llm_extract._money_counts("1,750.29  22,65  1.803,21  3,500.58 3,500.58  48,700  5.210  29.07.2026  4500573893")
    assert c == Counter({D("1750.29"): 1, D("22.65"): 1, D("1803.21"): 1, D("3500.58"): 2})


def test_amount_wrapped_onto_the_next_line_is_found_and_used():
    items = [_wrong("400/F0345", "JCB Supertooth - RHS Side Cutter", 10, 226.5, 2265.0)]
    llm_extract.apply_line_item_guardrails(items, _SCAN)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (22.65, 226.5)


def test_row_4_and_row_9_of_the_scan_are_corrected_too():
    items = [
        _wrong("400/F0345", "JCB Supertooth - RHS Side Cutter", 12, 271.8, 3261.6),
        _wrong("402/P4714", "WA BOTTOM PIN KIP SIS", 8, 293.04, 293.04),
    ]
    llm_extract.apply_line_item_guardrails(items, _SCAN)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (22.65, 271.8)
    assert (items[1]["unit_price"], items[1]["line_total"]) == (36.63, 293.04)


def test_correct_scan_rows_are_left_alone():
    items = [
        _wrong("332/Y3300", "GASKET VALVE COVER", 12, 2.0, 24.0),
        _wrong("320/08680", "ALTERNATOR", 2, 149.34, 298.68),
        _wrong("907/08300", "TAPER ROLLER BEARING", 15, 20.95, 314.25),
    ]
    assert llm_extract.apply_line_item_guardrails(items, _SCAN) == []


def test_a_price_ocr_printed_without_its_decimal_is_not_guessed_at():
    items = [_wrong("320/03388", "PISTON RING.TOP", 40, 5.34, 213.6)]
    assert llm_extract.apply_line_item_guardrails(items, _SCAN) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (5.34, 213.6)


def test_a_continuation_line_never_borrows_the_next_rows_numbers():
    text = (
        "1 │ 10 │ 8481 80 90 │ AAA-1111 WIDGET ASSEMBLY │ 2 │ NOS\n"
        "2 │ 20 │ 8481 80 90 │ BBB-2222 GADGET ASSEMBLY │ 2 │ NOS │ 7.00 14.00 │ 14.00\n"
    )
    items = [_wrong("AAA-1111", "WIDGET ASSEMBLY", 2, 99.0, 198.0)]
    assert llm_extract.apply_line_item_guardrails(items, text) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (99.0, 198.0)


def test_the_hsn_lookup_does_not_use_continuation_lines():
    text = (
        "1 │ 10 │ │ AAA-1111 WIDGET ASSEMBLY │ 2 │ NOS\n"
        "2 │ 20 │ 7318 15 00 │ BBB-2222 GADGET ASSEMBLY │ 2 │ NOS\n"
    )
    items = [{"hsn_code": "10", "part_number": "AAA-1111", "product_description": "WIDGET ASSEMBLY"}]
    assert llm_extract.apply_line_item_guardrails(items, text) == []
    assert items[0]["hsn_code"] == "10"


def test_price_printed_without_its_decimal_separator_is_recovered_when_the_arithmetic_closes():
    for bad in [(213.6, 8544.0), (0.186, 7.44)]:
        items = [_wrong("320/03388", "PISTON RING.TOP", 40, *bad)]
        notes = llm_extract.apply_line_item_guardrails(items, _SCAN)
        assert (items[0]["unit_price"], items[0]["line_total"]) == (5.34, 213.6), bad
        assert notes


def test_a_bare_integer_is_not_taken_as_a_price_without_a_matching_amount():
    text = "1 │ 150 │ 8481 80 90 │ AAA-1111 WIDGET ASSEMBLY │ 2 │ NOS │ 9.99\n"
    items = [_wrong("AAA-1111", "WIDGET ASSEMBLY", 2, 1.5, 3.0)]
    assert llm_extract.apply_line_item_guardrails(items, text) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (1.5, 3.0)


def test_the_whole_scanned_invoice_reconciles_to_its_printed_total():
    wrong = [
        ("332/Y3300", "GASKET VALVE COVER", 12, 2.0, 24.0), ("320/08680", "ALTERNATOR", 1, 149.34, 149.34),
        ("400/F0345", "JCB Supertooth - RHS Side Cutter", 10, 4.87, 48.7), ("400/F0345", "JCB Supertooth - RHS Side Cutter", 12, 4.87, 58.44),
        ("332/Y3300", "GASKET VALVE COVER", 6, 0.026, 0.156), ("320/03388", "PISTON RING.TOP", 40, 0.186, 7.44),
        ("320/08680", "ALTERNATOR", 2, 5.21, 10.42), ("907/08300", "TAPER ROLLER BEARING", 15, 0.626, 9.359),
        ("402/P4714", "WA BOTTOM PIN KIP SIS", 8, 0.001, 0.008),
    ]
    items = [_wrong(*w) for w in wrong]
    llm_extract.apply_line_item_guardrails(items, _SCAN)
    assert round(sum(i["line_total"] for i in items), 2) == 1803.21


_ROW_QTY1 = "16 │ 880 │ 9032 89 00 │ 400/25617│DVS Electrohydraulic cont │ 1 │ NOS │ 4500578245 │ 550.000 (KG) │550.000 │ IN │ 173.01 │ 173.01 │ 173.01\n"


def test_weights_taken_as_price_and_amount_on_a_quantity_one_row_are_corrected():
    items = [_wrong("400/25617", "DVS Electrohydraulic cont", 1, 550.0, 550.0)]
    notes = llm_extract.apply_line_item_guardrails(items, _ROW_QTY1)
    assert (items[0]["unit_price"], items[0]["line_total"]) == (173.01, 173.01)
    assert notes


def test_a_correct_quantity_one_row_is_left_alone():
    items = [_wrong("400/25617", "DVS Electrohydraulic cont", 1, 173.01, 173.01)]
    assert llm_extract.apply_line_item_guardrails(items, _ROW_QTY1) == []


def test_quantity_one_row_with_an_amount_printed_only_once_is_not_touched():
    row = "1 │ 10 │ 8481 80 90 │ AAA-1111 WIDGET ASSEMBLY │ 1 │ NOS │ 550.000 (KG) │ 173.01\n"
    items = [_wrong("AAA-1111", "WIDGET ASSEMBLY", 1, 550.0, 550.0)]
    assert llm_extract.apply_line_item_guardrails(items, row) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (550.0, 550.0)


def test_quantity_one_row_with_two_different_repeated_amounts_is_not_guessed():
    row = "1 │ 10 │ 8481 80 90 │ AAA-1111 WIDGET ASSEMBLY │ 1 │ NOS │ 173.01 │ 173.01 │ 12.50 │ 12.50\n"
    items = [_wrong("AAA-1111", "WIDGET ASSEMBLY", 1, 550.0, 550.0)]
    assert llm_extract.apply_line_item_guardrails(items, row) == []


_FREIGHT_TEXT = (
    "1391539 │ LON-CM-12EC-020U_X4   PSC Board   1   INR   22,476.03   INR   22,476.03\n"
    "FREIGHT:   INR   674.28\n"
    "Total Value INR   23,150.31\n"
)


def test_freight_printed_once_under_the_table_is_removed_even_with_a_misread_quantity():
    items = [
        {"product_description": "PSC Board", "quantity": 1, "unit_price": 22476.03, "line_total": 22476.03},
        {"product_description": "FREIGHT", "quantity": 6, "unit_price": 74.28, "line_total": 445.68},
    ]
    notes = llm_extract.apply_line_item_guardrails(items, _FREIGHT_TEXT)
    assert [i["product_description"] for i in items] == ["PSC Board"]
    assert any("Freight" in n for n in notes)


def test_freight_row_with_no_quantity_is_removed():
    items = [
        {"product_description": "PSC Board", "quantity": 1, "unit_price": 22476.03, "line_total": 22476.03},
        {"product_description": "Freight:", "quantity": None, "unit_price": None, "line_total": 674.28},
    ]
    llm_extract.apply_line_item_guardrails(items, _FREIGHT_TEXT)
    assert len(items) == 1


def test_freight_row_is_kept_when_the_source_has_no_single_amount_freight_line():
    text = "9   Freight   1   LOT   500.00   500.00\n"
    items = [{"product_description": "Freight", "quantity": 1, "unit_price": 500.0, "line_total": 500.0}]
    llm_extract.apply_line_item_guardrails(items, text)
    assert len(items) == 1


def test_product_whose_name_merely_contains_freight_is_kept():
    items = [{"product_description": "Freight container lock", "quantity": 2, "unit_price": 5.0, "line_total": 10.0}]
    llm_extract.apply_line_item_guardrails(items, "FREIGHT: INR 3.50\n")
    assert len(items) == 1


def test_customs_clearance_printed_once_under_the_table_is_removed():
    text = (
        "7E-0297 │ SPITZE_RUND_80   62000 pcs   2.10 EUR /100   1302.00 EUR\n"
        "Packing              │   25.00 EUR\n"
        "Customs   Clearance  │   55.00 EUR\n"
        "Total Amount         │ 1382.00 EUR\n"
    )
    items = [
        {"product_description": "SPITZE_RUND_80", "quantity": 62000, "unit_price": 0.021, "line_total": 1302.0},
        {"product_description": "Customs Clearance", "quantity": None, "unit_price": None, "line_total": 55.0},
    ]
    notes = llm_extract.apply_line_item_guardrails(items, text)
    assert [i["product_description"] for i in items] == ["SPITZE_RUND_80"]
    assert any("Customs Clearance" in n for n in notes)


def test_freight_row_is_removed_when_the_printed_line_opens_with_add():
    text = (
        "64061020 │ VD 3500 GTX │ 8 │ 28.65 │ 229.20\n"
        "TOTAL:-                            │   229.20\n"
        "ADD  AIR FREIGHT  50% IN EURO:-    │    80.00\n"
    )
    items = [
        {"product_description": "VD 3500 GTX", "quantity": 8, "unit_price": 28.65, "line_total": 229.2},
        {"product_description": "AIR FREIGHT", "quantity": None, "unit_price": None, "line_total": 80.0},
    ]
    llm_extract.apply_line_item_guardrails(items, text)
    assert [i["product_description"] for i in items] == ["VD 3500 GTX"]


def test_product_named_with_a_charge_word_is_kept():
    items = [{"product_description": "HEAVY DUTY FILTER", "quantity": 10, "unit_price": 5.0, "line_total": 50.0}]
    llm_extract.apply_line_item_guardrails(items, "Customs duty │ 50.00\n")
    assert len(items) == 1


_AWB_PAGE = (
    "=== PAGE 1 OF 3 (x.pdf) ===\n"
    "Shipper's Name and Address   │   Shipper's Account Number   Not Negotiable\n"
    "Air Waybill   Issued by\nConsignee's Name and Address\n"
    "Nature and Quantity of Goods   Computer Equipment-454896\n"
)
_INVOICE_PAGE = "=== PAGE 2 OF 3 (x.pdf) ===\nCommercial Invoice: 454896\n1031580 │ QSFP28 CABLE │ 2 │ INR 8,123.66\n"
_PACKING_PAGE = "=== PAGE 3 OF 3 (x.pdf) ===\nPACKING LIST\n"


def test_air_waybill_page_is_dropped_from_the_line_items_text():
    out = llm_extract._drop_transport_document_pages(_AWB_PAGE + _INVOICE_PAGE + _PACKING_PAGE)
    assert "Computer Equipment" not in out
    assert "QSFP28 CABLE" in out and "PACKING LIST" in out


def test_a_document_that_is_only_a_waybill_is_left_alone():
    assert llm_extract._drop_transport_document_pages(_AWB_PAGE) == _AWB_PAGE


def test_invoice_page_that_merely_mentions_a_waybill_is_kept():
    page = "=== PAGE 1 OF 2 (x.pdf) ===\nInvoice. Air Waybill No. 123-4567\n1 │ WIDGET │ 2 │ 5.00\n"
    text = page + _PACKING_PAGE.replace("PAGE 3 OF 3", "PAGE 2 OF 2")
    assert llm_extract._drop_transport_document_pages(text) == text


_HTS_ROW = "1002760 │ AIP-NDAAFF0006 NDAAFF0006 QSFP28 Cable CN │ 8517.62.0000   8517.62.90   1   INR   2,454.08  INR   2,454.08\n"


def test_ten_digit_tariff_code_is_replaced_by_the_india_hts_printed_on_the_same_line():
    items = [{"product_description": "QSFP28 Cable", "part_number": "AIP-NDAAFF0006", "hsn_code": "8517.62.0000",
              "quantity": 1, "unit_price": 2454.08, "line_total": 2454.08}]
    notes = llm_extract.apply_line_item_guardrails(items, _HTS_ROW)
    assert items[0]["hsn_code"] == "8517.62.90"
    assert notes


def test_ten_digit_code_with_no_matching_india_code_is_left_alone():
    items = [{"product_description": "X", "part_number": "P", "hsn_code": "8517.62.0000",
              "quantity": 1, "unit_price": 5.0, "line_total": 5.0}]
    assert llm_extract.apply_line_item_guardrails(items, "P │ 8517.62.0000 │ 1 │ 5.00 │ 5.00\n") == []
    assert items[0]["hsn_code"] == "8517.62.0000"


_REPEATED_PART_TEXT = (
    "445-0788888  BRACKET - SR SLIDE │84734090│1010011111│ 3310000001 │  24.000  │  3.6600  │   87.84\n"
    "445-0788888  BRACKET - SR SLIDE │84734090│1010011111│ 3310000002 │ 100.000  │  6.4800  │  648.00\n"
    "445-0799999  EPP BRACKET ASSY   │84734090│1010011112│ 3310000003 │  96.000  │  6.7500  │  648.00\n"
)


def test_a_correct_row_is_not_repaired_from_another_row_with_the_same_part_number():
    items = [{"product_description": "BRACKET - SR SLIDE", "part_number": "445-0788888", "quantity": 24,
              "unit_price": 3.66, "line_total": 87.84}]
    assert llm_extract.apply_line_item_guardrails(items, _REPEATED_PART_TEXT) == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (3.66, 87.84)


def test_continuation_never_runs_into_the_next_rows_numbers():
    text = (
        "445-0700001  WIDGET A │84734090│1010011111│ 3310000001 │  5.000  │  1.0000  │   5.00\n"
        "445-0700002  WIDGET B │84734090│1010011112│ 3310000002 │  4.000  │  162.0000 │  648.00\n"
        "445-0700003  WIDGET C │84734090│1010011113│ 3310000003 │  4.000  │  162.0000 │  648.00\n"
    )
    blocks = llm_extract._source_row_blocks({"part_number": "445-0700001"}, text)
    assert len(blocks) == 1 and "648.00" not in blocks[0]


def test_build_header_prompt_without_schema_is_the_plain_fixed_prompt():
    assert llm_extract._build_header_prompt(None, None) == llm_extract._HEADER_SYSTEM_PROMPT


def test_build_header_prompt_excludes_the_item_sheet_but_includes_others():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["export"])
    prompt = llm_extract._build_header_prompt(schema, "ITEM")
    assert "### ITEM" not in prompt
    # Since c99366b the loader keeps only the annotated sheets of the focus
    # export template: ITEM and DRAWBACK.
    assert "### DRAWBACK" in prompt
    assert llm_extract._HEADER_SYSTEM_PROMPT in prompt


def test_build_header_prompt_lists_every_non_item_column_and_its_aliases():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["export"])
    prompt = llm_extract._build_header_prompt(schema, "ITEM")
    for field in schema["DRAWBACK"]["fields"]:
        assert field in prompt
    assert "also printed as:" in prompt
    assert "extra_sheets" in prompt


def test_build_header_prompt_adapts_to_the_import_template():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["import"])
    prompt = llm_extract._build_header_prompt(schema, "BOE")
    assert "### BOE" not in prompt
    # Since c99366b the loader keeps only BOE from the focus import template, so
    # no other sheet is listed -- in particular not the export template's DRAWBACK.
    assert "### DRAWBACK" not in prompt
    assert "### " not in prompt


def test_build_line_items_prompt_without_schema_is_the_plain_fixed_prompt():
    assert llm_extract._build_line_items_prompt(None, None, None) == llm_extract._LINE_ITEMS_SYSTEM_PROMPT


def test_build_line_items_prompt_substitutes_real_export_column_names():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["export"])
    prompt = llm_extract._build_line_items_prompt(schema, "export", "ITEM")
    assert "Item_Ser_No" in prompt and "Item_Desc" in prompt and "ItmTaxableVal" in prompt
    assert "item_ser_no" not in prompt


def test_build_line_items_prompt_substitutes_real_import_column_names():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["import"])
    prompt = llm_extract._build_line_items_prompt(schema, "import", "BOE")
    assert "SL_No" in prompt and "Item_Desc1" in prompt and "Item_Taxable_Val" in prompt


def test_build_line_items_prompt_appends_columns_with_no_generic_equivalent():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["export"])
    prompt = llm_extract._build_line_items_prompt(schema, "export", "ITEM")
    assert "ADDITIONAL TEMPLATE FIELDS" in prompt
    extra_block = prompt.split("ADDITIONAL TEMPLATE FIELDS", 1)[1]
    # Item_Unit2 is a "from invoice" ITEM column with no generic line-item key.
    assert "- Item_Unit2" in extra_block
    # Columns not marked "from invoice", such as Itm_Manu_Code, are no longer
    # loaded since c99366b, so the model is no longer asked for them.
    assert "Itm_Manu_Code" not in prompt


def test_build_line_items_prompt_keeps_an_existing_rule_attached_to_its_real_column():
    from invoice_extractor.schema.schema import load_template_schema
    from invoice_extractor.schema.templates_config import TEMPLATE_PATH
    schema = load_template_schema(TEMPLATE_PATH["export"])
    prompt = llm_extract._build_line_items_prompt(schema, "export", "ITEM")
    assert "CONTINUATION of the immediately preceding item" in prompt
    assert "Item_Qty and amount/rate printed on it" in prompt


def test_apply_field_substitutions_does_not_match_a_generic_name_inside_another_word():
    """Confirmed real risk (not yet a live bug -- today's export/import
    mappings don't collide): a plain str.replace() matches a generic name
    ANYWHERE it appears, including mid-word inside unrelated prose, not
    just as a standalone field name. "qty" must not also rewrite the "qty"
    inside "quantity" itself, and "unit" must not rewrite the "unit" inside
    "unit_price"."""
    prompt = llm_extract._apply_field_substitutions(
        "Extract the quantity and unit_price for this row.",
        {"qty": "REAL_QTY", "unit": "REAL_UNIT"},
    )
    assert prompt == "Extract the quantity and unit_price for this row."


def test_apply_field_substitutions_replaces_whole_word_matches():
    prompt = llm_extract._apply_field_substitutions(
        "Extract the quantity and unit_price for this row.",
        {"quantity": "Item_Qty", "unit_price": "Item_Unit_Price"},
    )
    assert prompt == "Extract the Item_Qty and Item_Unit_Price for this row."


def test_apply_field_substitutions_longer_name_wins_over_a_shorter_prefix():
    """A short generic name that is a PREFIX of a longer one (e.g. "unit"
    vs. "unit_price") must never hijack part of the longer one's own match
    -- "unit_price" is matched and replaced as a whole, never leaving a
    stray "_price" behind a partially-substituted "unit"."""
    prompt = llm_extract._apply_field_substitutions(
        "unit and unit_price are different fields.",
        {"unit": "REAL_UNIT", "unit_price": "REAL_UNIT_PRICE"},
    )
    assert prompt == "REAL_UNIT and REAL_UNIT_PRICE are different fields."


def test_apply_field_substitutions_does_not_rescan_its_own_output():
    """One pass over the ORIGINAL text only: a replacement's own output
    must never be matched again by a later generic name in the same
    mapping, which a chain of sequential str.replace() calls would risk if
    a real column name ever happened to contain another field's generic
    name as a substring."""
    prompt = llm_extract._apply_field_substitutions(
        "qty here", {"qty": "has_unit_in_it", "unit": "SHOULD_NOT_APPEAR"},
    )
    assert prompt == "has_unit_in_it here"


# ── translating between the generic vocabulary and real column names ──

def test_translate_real_columns_to_generic_for_export():
    items = [{"Item_Ser_No": 1, "Item_Desc": "WIDGET", "Item_Qty": 5, "part_number": "P-1"}]
    translated = llm_extract._translate_real_columns_to_generic(items, "export")
    assert translated == [{"item_ser_no": 1, "product_description": "WIDGET", "quantity": 5, "part_number": "P-1"}]


def test_translate_real_columns_to_generic_keeps_unmapped_columns_as_extra_fields():
    items = [{"Item_Ser_No": 1, "Itm_Manu_Code": "MC-9"}]
    translated = llm_extract._translate_real_columns_to_generic(items, "export")
    assert translated == [{"item_ser_no": 1, "_extra_template_fields": {"Itm_Manu_Code": "MC-9"}}]


def test_translate_real_columns_to_generic_without_shipment_type_passes_through():
    items = [{"Item_Ser_No": 1}]
    assert llm_extract._translate_real_columns_to_generic(items, None) == items


def test_translate_generic_to_real_for_display_round_trips():
    generic = [{"item_ser_no": 1, "product_description": "WIDGET", "_extra_template_fields": {"Itm_Manu_Code": "MC-9"}}]
    real = llm_extract._translate_generic_to_real_for_display(generic, "export")
    assert real == [{"Item_Ser_No": 1, "Item_Desc": "WIDGET", "Itm_Manu_Code": "MC-9"}]


# ── batch-priced rows: quantity must not be taken from the rate ──────────

_BATCH_TEXT = "Item No 51159557 30,000:00 / 100 PCE PCE Unnt 00.00 19,800.00 EUR FREE OF CHARGE 19,800.00 EUR"


def _batch_item(qty, price, total=19800.0):
    return {"product_description": "TAE_VQFN32_C2", "quantity": qty, "unit_price": price, "line_total": total}


def test_quantity_taken_from_the_batch_rate_is_rederived_from_rate_and_total():
    items = [_batch_item(30000.0, 0.66)]
    notes = llm_extract.apply_line_item_guardrails(items, _BATCH_TEXT)
    assert items[0]["quantity"] == 66.0 and items[0]["unit_price"] == 300.0 and items[0]["line_total"] == 19800.0
    assert any("quantity 66" in n for n in notes)


def test_correctly_read_batch_priced_row_is_left_alone():
    items = [_batch_item(66.0, 300.0)]
    notes = llm_extract.apply_line_item_guardrails(items, "66.00 PCE 30,000.00 / 100 PCE 19,800.00 EUR")
    assert items[0]["quantity"] == 66.0 and items[0]["unit_price"] == 300.0
    assert not any("rate printed" in n for n in notes)


def test_batch_rate_swap_is_not_guessed_when_total_does_not_divide_cleanly():
    items = [_batch_item(30000.0, 0.66, total=19801.37)]
    llm_extract.apply_line_item_guardrails(items, _BATCH_TEXT)
    assert items[0]["quantity"] == 30000.0


def test_quantity_equal_to_an_unrelated_number_is_left_alone():
    items = [_batch_item(500.0, 39.6)]
    llm_extract.apply_line_item_guardrails(items, "500 PCS 30,000.00 / 100 PCE 19,800.00")
    assert items[0]["quantity"] == 500.0


# A one-page export invoice (HABEEB TANNING 6076-CFWD style): the item
# sub-table's QUANTITY / RATE / AMOUNT headers sit on a separate line above,
# and rows without an ORDER # print no "│" for that empty cell -- so data rows
# have 8 or 9 cells against a 6-cell header.
_RAGGED_TABLE = (
    "                   MARKS & NOS./    │   No & Kind      │      DESCRIPTION OF GOODS            │           QUANTITY  │ RATE    │   AMOUNT\n"
    "                   INDIA             │            56     │    CARTONS CONTAINING 1016 PAIRS OF SHOE UPPERS,\n"
    "                   HSN CODE │ ORDER #      │     ART #    │   COLOUR   │   ITEM   │  LEATHER\n"
    "                    64061090       │      VD 3500 GTX Extended U│Black │Shoe Uppers │Synthetic        │       8   │   28.65      │     229.20\n"
    "                    64061020│2605 - 403 │FL 640 GTX BOA SMC U │Black │Half Boot Uppers│Cow         │         600   │  54.55     │    32730.00\n"
    "                                                              TOTAL:-                               │                               32959.20\n"
    "                    EX.RATE  │ AMOUNT     │     RATE           │           AMOUNT\n"
    "                    105.40  │  51,81,785    │   18.00%           │           9,32,721\n"
    "                                                                     TOTAL:-                │               608         │         32,959.20\n"
    "                   TOTAL  NO OF CARTONS             │             56            │            DIMENSION  76 X 40 X 48 - CMS-25 NOS.\n"
)


def _ragged_items():
    return [
        {"quantity": 8, "unit_price": 28.65, "line_total": 229.2, "hsn_code": "64061090",
         "part_numbers": ["VD 3500 GTX Extended U", "64061090"], "order_number": None},
        {"quantity": 600, "unit_price": 54.55, "line_total": 32730.0, "hsn_code": "64061020",
         "part_numbers": ["2605 - 403", "FL 640 GTX BOA SMC U", "64061020"], "order_number": None},
    ]


def test_total_packages_from_model_kept_when_total_row_has_no_package_count():
    header = {"total_packages": 56, "currency": "EUR"}
    llm_extract.apply_header_guardrails(header, _ragged_items(), _RAGGED_TABLE, "export")
    assert header["total_packages"] == 56


def test_total_packages_taken_from_total_row_is_replaced_by_labelled_carton_count():
    for wrong in (None, 608, 32):
        header = {"total_packages": wrong, "currency": "EUR"}
        llm_extract.apply_header_guardrails(header, _ragged_items(), _RAGGED_TABLE, "export")
        assert header["total_packages"] == 56, wrong


def test_part_table_scan_reads_art_column_and_ragged_rows_by_position():
    lookup, po_cells, _ = llm_extract._part_table_scan(_RAGGED_TABLE)
    assert lookup[llm_extract._norm_code("VD 3500 GTX Extended U")] == "VD 3500 GTX Extended U"
    assert lookup[llm_extract._norm_code("2605 - 403")] == "FL 640 GTX BOA SMC U"
    assert llm_extract._norm_code("2605 - 403") in po_cells
    # the art number of the row with an empty ORDER # cell is not a PO
    assert llm_extract._norm_code("VD 3500 GTX Extended U") not in po_cells
    # nothing from the totals / exchange-rate block below the table
    assert not {llm_extract._norm_code(v) for v in ("AMOUNT", "51,81,785", "56")} & (po_cells | set(lookup))


def test_hsn_and_order_number_are_moved_out_of_part_numbers():
    items = _ragged_items()
    llm_extract.apply_line_item_guardrails(items, _RAGGED_TABLE)
    # The HSN code goes in both rows; the order number moves to its own field
    # and is never the primary. It stays in the list behind the real code, as
    # one more candidate for the masters lookup, because each row has only one.
    assert items[0]["part_numbers"] == ["VD 3500 GTX Extended U"]
    assert items[0]["order_number"] is None
    assert items[1]["part_numbers"] == ["FL 640 GTX BOA SMC U", "2605 - 403"]
    assert items[1]["part_number"] == "FL 640 GTX BOA SMC U"
    assert items[1]["order_number"] == "2605 - 403"


# German invoice (EMKA, Schneider RS-40905055): "1.152 EA" is 1,152 pieces and
# the rate column is headed "Price/100". Text as it reaches the guardrails,
# after the decimal-comma page has been converted (538,47 -> 538.47).
_PER_100_TEXT = (
    "Item Item Description QuantityQU Price/100 Net\n"
    "10 1150-su0090 Swinghandle Pantone 355C Ronis 405E 1.152 EA 538.47 6203.17\n"
    "Subtotal 6203.17\n"
    "Total excl. VAT 6203.17\n"
)


def _per_100_item(qty, price, total=6203.17):
    return {"product_description": "Swinghandle Pantone 355C Ronis 405E", "part_number": "1150-su0090",
            "quantity": qty, "unit_price": price, "line_total": total}


def test_dot_thousands_quantity_and_per_100_rate_are_reread_from_the_printed_total():
    items = [_per_100_item(1.152, 538.47)]
    notes = llm_extract.apply_line_item_guardrails(items, _PER_100_TEXT)
    assert items[0]["quantity"] == 1152.0 and items[0]["unit_price"] == 5.3847
    assert items[0]["line_total"] == 6203.17
    assert any("'1.152'" in n and "per 100" in n for n in notes)


def test_rate_already_divided_so_only_the_quantity_is_reread():
    items = [_per_100_item(1.152, 5.3847)]
    llm_extract.apply_line_item_guardrails(items, _PER_100_TEXT)
    assert items[0]["quantity"] == 1152.0 and items[0]["unit_price"] == 5.3847


def test_quantity_right_but_per_100_rate_copied_undivided():
    items = [_per_100_item(1152.0, 538.47)]
    llm_extract.apply_line_item_guardrails(items, _PER_100_TEXT)
    assert items[0]["quantity"] == 1152.0 and items[0]["unit_price"] == 5.3847


def test_per_100_is_never_assumed_without_a_printed_batch_size():
    items = [_per_100_item(1.152, 538.47)]
    llm_extract.apply_line_item_guardrails(items, _PER_100_TEXT.replace("Price/100", "Price"))
    assert items[0]["quantity"] == 1.152 and items[0]["unit_price"] == 538.47


# MT.DERM INV4: "62.000 pcs" at "2,10 EUR /100". Two identical rows print the
# same total, so the same reading is found on two lines.
_INV4_TEXT = (
    "7E-0297 SPITZE_RUND_80_OT- 62.000 pcs 2.10 EUR /100 1302.00 EUR\n"
    "7E-0298 SPITZE RUND 80_UT- 62.000 pcs 2.10 EUR /100 1302.00 EUR\n"
)


def test_identical_rows_giving_the_same_reading_are_still_repaired():
    items = [{"product_description": "SPITZE_RUND_80_OT-", "quantity": 62.0, "unit_price": 2.1, "line_total": 1302.0}]
    llm_extract.apply_line_item_guardrails(items, _INV4_TEXT)
    assert items[0]["quantity"] == 62000.0 and items[0]["unit_price"] == 0.021


def test_consistent_row_with_a_three_decimal_quantity_is_left_alone():
    # Agilent: "1.000 EA" really is one unit; quantity x price already matches.
    text = "1000 G7980AA 280-DS Mechanical Qualification NLR 1.000 EA USD 10478.22 USD 10478.22\nPrice/100\n"
    items = [{"product_description": "280-DS Mechanical Qualification", "quantity": 1.0,
              "unit_price": 10478.22, "line_total": 10478.22}]
    notes = llm_extract.apply_line_item_guardrails(items, text)
    assert items[0]["quantity"] == 1.0 and items[0]["unit_price"] == 10478.22
    assert not any("thousands mark" in n for n in notes)


# -- a single invoice's total printed twice, in two currencies ------------

def test_single_invoice_total_in_two_currencies_keeps_the_matching_one():
    header = {"invoice_number": "TN27INV 10031551", "invoice_total": "162527.51 / 15545756.33", "currency": "USD"}
    items = [{"line_total": 162527.51}]
    notes = []
    llm_extract.apply_header_guardrails(header, items, "", notes=notes)
    assert header["invoice_total"] == 162527.51
    assert notes and "restated in another currency" in notes[0]


def test_single_invoice_total_with_no_line_items_keeps_the_first_printed_figure():
    header = {"invoice_number": "INV-1", "invoice_total": "4416.00 / 1472.00", "currency": "USD"}
    llm_extract.apply_header_guardrails(header, [], "")
    assert header["invoice_total"] == 4416.0


def test_genuinely_combined_document_total_is_never_touched_by_the_currency_repair():
    header = {"invoice_number": "INV-A / INV-B", "invoice_total": "4416.00 / 1472.00", "currency": "USD"}
    items = [{"line_total": 4416.00}, {"line_total": 1472.00}]
    llm_extract.apply_header_guardrails(header, items, "")
    assert header["invoice_total"] == "4416.00 / 1472.00"


def test_a_single_plain_invoice_total_is_left_alone():
    header = {"invoice_number": "INV-1", "invoice_total": 5000.0, "currency": "USD"}
    llm_extract.apply_header_guardrails(header, [{"line_total": 5000.0}], "")
    assert header["invoice_total"] == 5000.0


# -- an item duplicated across a bundled Tax Invoice (INR) + Commercial Invoice --

def test_duplicate_item_across_tax_and_commercial_invoice_is_dropped():
    """Real case (GLASTRON LLP (BLR), INNNNNN.pdf): the PDF bundles a GST Tax
    Invoice page (INR) and a Commercial Invoice page (USD) for the same 90
    NOS of one part; both got read as separate line items."""
    header = {"invoice_number": "EXPU2/2627/0576", "invoice_total": 2241.0,
              "tax_amount": 37716.03, "currency": "USD"}
    items = [
        {"quantity": 90.0, "unit_price": 2328.15, "line_total": 209533.5,
         "part_number": "714-196759-005", "part_numbers": ["714-196759-005"]},
        {"quantity": 90.0, "unit_price": 24.9, "line_total": 2241.0,
         "part_number": "714-196759-005-REV-A", "part_numbers": ["714-196759-005-REV-A"]},
    ]
    notes = []
    llm_extract.apply_header_guardrails(header, items, "", notes=notes)
    assert len(items) == 1
    assert items[0]["line_total"] == 2241.0
    assert "714-196759-005" in items[0]["part_numbers"]
    assert notes and "bundles a domestic Tax Invoice" in notes[0]


def test_duplicate_item_repair_requires_the_same_quantity():
    """A different quantity means it is not the same physical item restated
    in another currency -- two genuinely different items must both survive,
    even though one of them happens to equal the whole invoice_total."""
    header = {"invoice_total": 2241.0, "currency": "USD"}
    items = [
        {"quantity": 90.0, "unit_price": 2328.15, "line_total": 209533.5, "part_number": "A"},
        {"quantity": 5.0, "unit_price": 448.2, "line_total": 2241.0, "part_number": "B"},
    ]
    llm_extract.apply_header_guardrails(header, items, "")
    assert len(items) == 2


def test_duplicate_item_repair_never_touches_a_genuine_third_item():
    """Only acts when EVERY other item is the duplicate pattern -- a THIRD,
    unrelated item (different quantity) on the same invoice must block the
    repair entirely rather than guessing which of the other two to drop."""
    header = {"invoice_total": 2241.0, "currency": "USD"}
    items = [
        {"quantity": 90.0, "unit_price": 2328.15, "line_total": 209533.5, "part_number": "A"},
        {"quantity": 90.0, "unit_price": 24.9, "line_total": 2241.0, "part_number": "A-REV"},
        {"quantity": 3.0, "unit_price": 100.0, "line_total": 300.0, "part_number": "C"},
    ]
    llm_extract.apply_header_guardrails(header, items, "")
    assert len(items) == 3


def test_duplicate_item_repair_skipped_with_a_single_item():
    header = {"invoice_total": 2241.0, "currency": "USD"}
    items = [{"quantity": 90.0, "unit_price": 24.9, "line_total": 2241.0, "part_number": "A"}]
    llm_extract.apply_header_guardrails(header, items, "")
    assert len(items) == 1


# -- confirmed real case: 2608008 (SEFEE import invoice) -- a qty=1 row with
# an already-correct multi-decimal unit_price got overwritten because its
# generic English description ("BACKSHELL") was shared by a DIFFERENT part
# number elsewhere on the invoice, and/or a neighboring unrelated row's own
# quantity coincidentally matched another row's quantity --------------------

_SEFEE_ROW = (
    "SE0650001236 │ SI00650001236 │ RACCORD │ BACKSHELL │ 1.00 EA │ 20.8342 │ 20.83\n"
    "SE0650020535 │ SI00650020535 │ CAPOT SUB-D │ BACKSHELL │ 3.00 EA │ 29.4202 │ 88.26\n"
    "SE0650009399 │ SI00650009399 │ CONNECTEUR │ CONNECTOR │ 3.00 EA │ 32.6106 │ 97.83\n"
)


def test_a_description_shared_by_a_different_part_number_is_not_used_to_find_the_row():
    """part_number is specific and already found the row; a generic
    description it happens to share with a DIFFERENT part ("BACKSHELL" on
    both RACCORD and CAPOT SUB-D) must not additionally pull in that other
    part's row (and, through it, a third unrelated row) just because the
    description also matches."""
    items = [{"quantity": 1.0, "unit_price": 20.8342, "line_total": 20.83,
              "part_number": "SE0650001236", "product_description": "BACKSHELL"}]
    notes = llm_extract.apply_line_item_guardrails(items, _SEFEE_ROW)
    assert notes == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (20.8342, 20.83)


_SEFEE_SAME_PO_ROW = (
    "SE0650006702 │ SI00650006702 │ CONNECTEUR │ CONNECTOR │ 1.00 EA │ 42.3481 │ 42.35\n"
    "SE0650020535 │ SI00650020535 │ CAPOT SUB-D │ BACKSHELL │ 1.00 EA │ 29.4202 │ 29.42\n"
)


def test_two_different_rows_sharing_the_same_quantity_do_not_corrupt_each_other():
    """Two separate rows under the same PO heading, one right after the
    other with no blank line or new PO heading in between (no row-number
    column for `_source_row_blocks` to recognize as a new row): their
    quantities happen to coincide (1.00 EA each), but that quantity-column
    coincidence must never be mistaken for the current row's own
    unit_price/line_total printed twice as Basic Value and Total."""
    items = [{"quantity": 1.0, "unit_price": 42.3481, "line_total": 42.35,
              "part_number": "SE0650006702", "product_description": "CONNECTOR"}]
    notes = llm_extract.apply_line_item_guardrails(items, _SEFEE_SAME_PO_ROW)
    assert notes == []
    assert (items[0]["unit_price"], items[0]["line_total"]) == (42.3481, 42.35)
