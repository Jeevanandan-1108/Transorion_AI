"""Which template columns are extracted: only those a template's annotation
row marks as coming from the invoice."""
from __future__ import annotations

import openpyxl

from invoice_extractor.extraction.chunked_extraction import FieldChunk
from invoice_extractor.extraction.llm_extract import _build_line_items_prompt, item_core_real_fields
from invoice_extractor.schema.pydantic_models import static_row_model_for, row_model_for_chunk
from invoice_extractor.schema.schema import load_template_schema
from invoice_extractor.schema.templates_config import TEMPLATE_PATH


def _workbook(path, sheets):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


def test_focus_style_notes_keep_only_the_from_invoice_columns(tmp_path):
    # FOCUS IMPORT MASTER TEMPLATE phrasing: FROM INVOICE / FROM MASTER FILE /
    # DEFAULT / "It defaults to blank" -- the old reader missed this row and
    # kept every column.
    path = _workbook(tmp_path / "focus.xlsx", {
        "BOE": [
            ["SL_No", "Item_SchemeCode", "Item_RITC", "Item_Desc1", "Item_Qty", "Brand Name", "TTA_Ntfn", "Manufacturer"],
            [1, 21, 90279090, "CYCLOSIL", 1, "NA", None, "MUNRO BV."],
            ["FROM INVOICE", "FROM MASTER FILE", "FROM MASTER FILE", "FROM MASTER FILE", "FROM INVOICE",
             "DEFAULT", "It defaults to blank", "FROM INVOICE"],
        ],
        "InfoType": [["Item_No", "IT_Slno", "IT_Type"]],
    })
    schema = load_template_schema(path)
    assert schema == {"BOE": schema["BOE"]}
    assert schema["BOE"]["fields"] == ["SL_No", "Item_Qty", "Manufacturer"]


def test_sez_style_notes_keep_inv_and_as_per_the_inv_but_not_master_or_defaults(tmp_path):
    path = _workbook(tmp_path / "sez.xlsx", {
        "ITEM": [
            ["Item_Ser_No", "Item_Scheme_Code", "Item_RITC", "Item_JNoti_No", "ItmIGSTstatus", "State Code", "FTA Code"],
            [1, "00", 6029090, "N", "LUT", 19, "NCPTI"],
            ["from inv", "from mastr data / Inv", "from invoice", "It defaults to N", "from invoice",
             "AS PER THE INV", None],
        ],
        "DRAWBACK": [["Item_No", "Schedule No", "Drawback Qty"]],
    })
    schema = load_template_schema(path)
    assert list(schema) == ["ITEM"]
    assert schema["ITEM"]["fields"] == ["Item_Ser_No", "Item_RITC", "ItmIGSTstatus", "State Code"]


def test_a_template_without_notes_keeps_every_column(tmp_path):
    path = _workbook(tmp_path / "plain.xlsx", {
        "ITEMS": [["Sr no", "Product Desc", "Quantity"], [1, "Widget", 4]],
    })
    assert load_template_schema(path)["ITEMS"]["fields"] == ["Sr no", "Product Desc", "Quantity"]


_EXPECTED_FROM_INVOICE = {
    "export": {
        "ITEM": ["Item_Ser_No", "Item_RITC", "Item_Unit1", "Item_Unit2", "PER", "Item_Qty",
                 "Item_Unit_Price", "Itm_Source_Cntry", "Itm_Transit_Cntry", "ItmIGSTstatus", "Qty Tariff"],
        "DRAWBACK": ["Item_No", "Drawback Qty"],
    },
    "import": {
        "BOE": ["SL_No", "Item_RITC", "Item_Country_Org", "Item_Qty", "Item_Unit",
                "Item_Unit_Price", "Qty_Tariff", "Manufacturer"],
    },
    "SEZ export Template": {
        "ITEM": ["Item_Ser_No", "Item_RITC", "Item_Desc", "Item_Unit1", "Item_Unit2", "PER", "Item_Qty",
                 "Item_Unit_Price", "ItmIGSTstatus", "State Code", "District Code", "Qty Tariff", "Unit Tariff"],
    },
    "SEZ import Template": {
        "BOE": ["SL_No", "Item_RITC", "Item_Desc1", "Item_Country_Org", "Item_Qty", "Item_Unit",
                "Item_Unit_Price", "Qty_Tariff", "Unit_Tariff", "Manufacturer"],
    },
}


def test_each_shipment_type_extracts_only_its_from_invoice_columns():
    for shipment_type, expected in _EXPECTED_FROM_INVOICE.items():
        schema = load_template_schema(TEMPLATE_PATH[shipment_type])
        assert {sheet: info["fields"] for sheet, info in schema.items()} == expected, shipment_type


def test_the_column_list_does_not_depend_on_the_template_file_on_disk(tmp_path):
    # Any file carrying the SEZ IMPORT name -- here one with no notes and
    # extra sheets -- still gives the fixed from-invoice columns.
    path = _workbook(tmp_path / "SEZ IMPORT.xlsx", {
        "BOE": [["SL_No", "Item_SchemeCode", "Brand Name"], [1, "00", "NA"]],
        "License": [["Item_No", "Lic_Serial_Number"]],
    })
    schema = load_template_schema(path)
    assert {sheet: info["fields"] for sheet, info in schema.items()} == _EXPECTED_FROM_INVOICE["SEZ import Template"]


def test_only_the_focus_templates_drop_the_description_column():
    from invoice_extractor.validation.invoice_validator import validate_source_consistency, _item_field

    # Focus marks it "FROM MASTER FILE"; SEZ marks it "from master data / Inv".
    assert _item_field("export", "description") is None
    assert _item_field("import", "description") is None
    assert _item_field("SEZ export Template", "description") == "Item_Desc"
    assert _item_field("SEZ import Template", "description") == "Item_Desc1"
    items = [{"Item_Desc1": "ITEM P/N: 100-046567-001", "part_numbers": ["ZZ-1"], "order_number": ""}]
    check = next(c for c in validate_source_consistency(items, "import", invoice_text="")
                 if c.rule == "PART_NUMBER_SOURCE_MATCH")
    assert check.status == "NOT_CHECKED"


def test_sez_chunk_calls_do_not_ask_again_for_columns_the_core_call_fills():
    assert item_core_real_fields("SEZ export Template") == {
        "Item_Ser_No", "Item_Desc", "Item_Qty", "Item_Unit1", "Item_Unit_Price", "Item_RITC",
    }
    assert item_core_real_fields("SEZ import Template") == {
        "SL_No", "Item_Desc1", "Item_Qty", "Item_Unit", "Item_Unit_Price", "Item_RITC",
    }
    # Unchanged for the focus templates and for the templates outside this scope.
    assert "Item_Taxable_Val" in item_core_real_fields("import")
    assert item_core_real_fields("Logysis export Template") == set()


def test_unused_core_fields_are_not_asked_for_on_sez_templates():
    for shipment_type in ("SEZ export Template", "SEZ import Template", "export", "import"):
        prompt = _build_line_items_prompt(None, shipment_type, None)
        assert "end_use_code" not in prompt and "fta_code" not in prompt and '"packages"' not in prompt
        assert "model_or_type" not in prompt
    assert "end_use_code" in _build_line_items_prompt(None, "Logysis export Template", None)


def _chunk(fields, link="Item_Ser_No"):
    return FieldChunk(sheet="ITEM", link_field=link, fields=tuple(fields), aliases={}, types={}, index=0)


def test_a_generated_model_is_used_only_while_it_matches_the_template(monkeypatch):
    from invoice_extractor.schema import pydantic_models

    current = _chunk(["PER", "Qty Tariff"])
    generated = row_model_for_chunk(current)
    monkeypatch.setattr(pydantic_models, "generated_chunk_models", lambda _t: {("ITEM", 0): generated})

    assert static_row_model_for(current, "SEZ export Template") is generated
    # The template gained a column since the model was generated.
    assert static_row_model_for(_chunk(["PER", "Qty Tariff", "State Code"]), "SEZ export Template") is None
