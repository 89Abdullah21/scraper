"""Tests for CSV / JSON / Excel exports, including spreadsheet-injection and XML safety."""

from __future__ import annotations

import copy
import csv
import io
import json
import unittest

from openpyxl import load_workbook

from scraper.engines.shopify import normalize_shopify_product
from tests.test_shopify import MUG, STORE, TRAIL_PACK


def build_products() -> list[dict]:
    pack = normalize_shopify_product(copy.deepcopy(TRAIL_PACK), STORE, "usd")
    mug = normalize_shopify_product(copy.deepcopy(MUG), STORE, "usd")
    assert pack is not None and mug is not None
    return [pack, mug]


def build_job() -> dict:
    return {
        "id": "abcdef1234567890",
        "url": "https://pinepeak.example/collections/all",
        "store_url": STORE,
        "store_name": "Pine & Peak",
        "platform": "shopify",
        "method": "products_json",
        "currency": "USD",
        "created_at": "2026-03-01T10:00:00+00:00",
        "finished_at": "2026-03-01T10:00:12+00:00",
        "stats": {
            "products": 2,
            "variants": 4,
            "images": 2,
            "in_stock": 2,
            "out_of_stock": 2,
            "on_sale": 1,
            "avg_price": 86.63,
            "min_price": 18.0,
            "max_price": 135.5,
            "duration_seconds": 12.0,
        },
    }


class CsvExportTests(unittest.TestCase):
    def test_csv_is_variant_level_with_bom(self) -> None:
        from scraper.exporter import export_csv, flatten_variant_rows

        products = build_products()
        columns, rows = flatten_variant_rows(products)
        self.assertEqual(len(rows), 4)  # 3 trail-pack variants + 1 mug variant
        data = export_csv(products)
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        parsed = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))
        self.assertEqual(parsed[0], columns)
        self.assertEqual(len(parsed), 5)

        header = parsed[0]
        idx = {name: i for i, name in enumerate(header)}
        first = parsed[1]
        self.assertEqual(first[idx["product_id"]], "1001")
        self.assertEqual(first[idx["variant_id"]], "10011")
        self.assertEqual(first[idx["variant_sku"]], "TP-FOR-M")
        self.assertEqual(float(first[idx["price"]]), 120.0)
        self.assertEqual(float(first[idx["regular_price"]]), 150.0)
        self.assertEqual(float(first[idx["sale_price"]]), 120.0)
        self.assertEqual(first[idx["currency"]], "USD")
        self.assertEqual(first[idx["on_sale"]], "true")
        self.assertEqual(first[idx["in_stock"]], "true")
        self.assertEqual(first[idx["option_1_name"]], "Color")
        self.assertEqual(first[idx["option_1_value"]], "Forest")
        self.assertEqual(first[idx["option_2_name"]], "Size")
        self.assertEqual(first[idx["option_2_value"]], "M")
        self.assertEqual(first[idx["option_3_name"]], "")
        self.assertEqual(first[idx["categories"]], "Backpacks")
        self.assertEqual(first[idx["tags"]], "hiking; bags")
        self.assertEqual(first[idx["product_image"]], "https://cdn.shopify.com/s/files/1/0001/pack-forest.jpg?v=1")
        self.assertEqual(first[idx["variant_image"]], "https://cdn.shopify.com/s/files/1/0001/pack-forest.jpg?v=1")
        self.assertEqual(float(first[idx["weight"]]), 900.0)
        self.assertEqual(first[idx["weight_unit"]], "g")
        self.assertIn("Roomy 30L pack.", first[idx["description"]])
        self.assertEqual(first[idx["product_url"]], STORE + "/products/trail-pack-30l")

        # Second variant has no variant image; falls back to featured image.
        second = parsed[2]
        self.assertEqual(second[idx["variant_sku"]], "TP-FOR-L")
        self.assertEqual(second[idx["in_stock"]], "false")
        self.assertEqual(second[idx["stock_status"]], "out_of_stock")
        self.assertEqual(second[idx["variant_image"]], "https://cdn.shopify.com/s/files/1/0001/pack-forest.jpg?v=1")

        mug_row = parsed[4]
        self.assertEqual(mug_row[idx["product_id"]], "1002")
        self.assertEqual(mug_row[idx["variant_id"]], "10021")
        self.assertEqual(float(mug_row[idx["price"]]), 18.0)
        self.assertEqual(mug_row[idx["stock_status"]], "out_of_stock")
        self.assertEqual(mug_row[idx["product_image"]], "")

    def test_synthetic_variant_when_product_has_no_variants(self) -> None:
        from scraper.exporter import flatten_variant_rows

        products = build_products()[:1]
        products[0] = copy.deepcopy(products[0])
        products[0]["variants"] = []
        _, rows = flatten_variant_rows(products)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][12], "")  # variant_id
        self.assertEqual(rows[0][13], "Default")

    def test_more_than_ten_options_overflow_into_extra_options(self) -> None:
        from scraper.exporter import flatten_variant_rows

        products = build_products()[:1]
        products[0] = copy.deepcopy(products[0])
        products[0]["variants"] = [copy.deepcopy(products[0]["variants"][0])]
        products[0]["variants"][0]["options"] = {f"Opt{i}": f"Val{i}" for i in range(1, 13)}
        columns, rows = flatten_variant_rows(products)
        self.assertEqual(columns.count("extra_options"), 1)
        self.assertEqual(columns[columns.index("option_10_value") + 1], "extra_options")
        row = rows[0]
        extra = row[columns.index("extra_options")]
        self.assertEqual(extra, "Opt11: Val11 | Opt12: Val12")
        self.assertEqual(row[columns.index("option_10_value")], "Val10")

    def test_formula_injection_is_neutralised(self) -> None:
        from scraper.exporter import export_csv, flatten_variant_rows

        products = build_products()[:1]
        products = copy.deepcopy(products)
        products[0]["title"] = "=HYPERLINK(\"http://evil.example\",\"click\")"
        products[0]["vendor"] = "+cmd|' /C calc'!A0"
        products[0]["tags"] = ["@SUM(A1:A2)", "-2+3", "\tTAB", "ok"]
        products[0]["description"] = "\r=1+1"
        columns, rows = flatten_variant_rows(products)
        idx = {name: i for i, name in enumerate(columns)}
        parsed = list(csv.reader(io.StringIO(export_csv(products).decode("utf-8-sig"), newline="")))
        header = parsed[0]
        self.assertEqual(header, columns)
        for row in parsed[1:]:
            self.assertTrue(row[idx["title"]].startswith("'=HYPERLINK"))
            self.assertTrue(row[idx["vendor"]].startswith("'+cmd"))
            self.assertTrue(row[idx["description"]].startswith("'\r=1+1"))
            # Only a dangerous leading character matters; the joined cell is prefixed once.
            self.assertEqual(row[idx["tags"]], "'@SUM(A1:A2); -2+3; \tTAB; ok")
        # Numeric cells are never escaped and plain text is untouched.
        self.assertIsInstance(rows[0][idx["price"]], float)
        self.assertEqual(parsed[1][idx["variant_sku"]], "TP-FOR-M")
        self.assertEqual(float(parsed[1][idx["price"]]), 120.0)


class JsonExportTests(unittest.TestCase):
    def test_json_payload(self) -> None:
        from scraper.exporter import export_json

        job = build_job()
        products = build_products()
        raw = export_json(job, products)
        payload = json.loads(raw.decode("utf-8"))
        self.assertIn("exported_at", payload)
        self.assertEqual(payload["job"]["id"], "abcdef1234567890")
        self.assertEqual(payload["job"]["platform"], "shopify")
        self.assertEqual(payload["job"]["store_name"], "Pine & Peak")
        self.assertEqual(payload["product_count"], 2)
        self.assertEqual(len(payload["products"]), 2)
        self.assertEqual(payload["products"][0]["variants"][0]["sku"], "TP-FOR-M")
        self.assertEqual(payload["products"][0]["currency"], "USD")
        # Round-trips losslessly, including non-ASCII titles.
        self.assertEqual(payload["products"][1]["title"], "Café Mug — 12oz")


class XlsxExportTests(unittest.TestCase):
    def test_workbook_structure_and_safety(self) -> None:
        from scraper.exporter import export_xlsx

        products = build_products()
        products = copy.deepcopy(products)
        products[0]["description"] = "bad\x00char\x0bhere and a long " + "x" * 40000
        products[0]["tags"] = ["=SUM(A1:A2)"]
        data = export_xlsx(build_job(), products)
        self.assertTrue(data.startswith(b"PK"))
        wb = load_workbook(io.BytesIO(data))
        self.assertEqual(wb.sheetnames, ["Summary", "Products", "Variants", "Images", "Attributes"])
        self.assertEqual(wb.properties.creator, "Cartograph")

        summary = wb["Summary"]
        self.assertEqual(summary["A1"].value, "Catalog export")
        labels = {summary.cell(row=r, column=1).value: summary.cell(row=r, column=2).value for r in range(4, 22)}
        self.assertEqual(labels["Store"], "Pine & Peak")
        self.assertEqual(labels["Platform"], "Shopify")
        self.assertEqual(labels["Products"], 2)
        self.assertEqual(labels["Variants"], 4)
        self.assertEqual(labels["Currency"], "USD")

        products_ws = wb["Products"]
        header = [c.value for c in products_ws[1]]
        self.assertEqual(products_ws.max_row, 3)
        self.assertEqual(products_ws.freeze_panes, "A2")
        self.assertEqual(products_ws.auto_filter.ref, "A1:AE3")
        self.assertEqual(header[0], "id")
        self.assertEqual(products_ws.cell(row=2, column=header.index("on_sale") + 1).value, "true")
        self.assertEqual(products_ws.cell(row=2, column=header.index("price_max") + 1).value, 135.5)
        self.assertEqual(products_ws.cell(row=3, column=header.index("title") + 1).value, "Café Mug — 12oz")
        tags_val = products_ws.cell(row=2, column=header.index("tags") + 1).value
        self.assertEqual(tags_val, "'=SUM(A1:A2)")
        desc = products_ws.cell(row=2, column=header.index("description") + 1).value
        self.assertNotIn("\x00", desc)
        self.assertNotIn("\x0b", desc)
        self.assertTrue(desc.endswith("…"))
        self.assertLessEqual(len(desc), 32760)

        variants_ws = wb["Variants"]
        self.assertEqual(variants_ws.max_row, 5)
        self.assertEqual(variants_ws.cell(row=2, column=5).value, "TP-FOR-M")
        self.assertEqual(variants_ws.cell(row=2, column=15).value, "Color: Forest; Size: M")

        images_ws = wb["Images"]
        self.assertEqual(images_ws.max_row, 3)  # 2 images on the pack, none on the mug
        attributes_ws = wb["Attributes"]
        self.assertEqual(attributes_ws.max_row, 1)  # no attributes in fixture

    def test_empty_catalog_export(self) -> None:
        from scraper.exporter import export_xlsx

        wb = load_workbook(io.BytesIO(export_xlsx(build_job(), [])))
        self.assertEqual(wb.sheetnames, ["Summary", "Products", "Variants", "Images", "Attributes"])
        self.assertEqual(wb["Products"].max_row, 1)
        self.assertIsNone(wb["Products"].auto_filter.ref)


class StreamingExportTests(unittest.TestCase):
    def test_csv_chunks_stream_and_match_the_single_buffer_export(self) -> None:
        from scraper.exporter import export_csv, iter_csv_chunks

        products = build_products()
        chunks = list(iter_csv_chunks(lambda: iter(products), chunk_size=64))
        self.assertGreater(len(chunks), 1, "expected the CSV to be split across several chunks")
        self.assertEqual(b"".join(chunks), export_csv(products))

    def test_json_chunks_stream_and_stay_valid(self) -> None:
        from scraper.exporter import export_json, iter_json_chunks

        job = build_job()
        products = build_products()
        chunks = list(iter_json_chunks(job, lambda: iter(products), len(products), chunk_size=128))
        self.assertGreater(len(chunks), 1, "expected the JSON to be split across several chunks")
        joined = b"".join(chunks)
        payload = json.loads(joined.decode("utf-8"))
        expected = json.loads(export_json(job, products).decode("utf-8"))
        payload.pop("exported_at")
        expected.pop("exported_at")
        self.assertEqual(payload, expected)
        self.assertTrue(joined.rstrip().endswith(b"}"))
        self.assertIn(b'"products": [', joined)

    def test_xlsx_can_be_written_to_a_stream(self) -> None:
        from scraper.exporter import write_xlsx

        products = build_products()
        buffer = io.BytesIO()
        write_xlsx(build_job(), lambda: iter(products), len(products), buffer)
        self.assertTrue(buffer.getvalue().startswith(b"PK"))
        wb = load_workbook(io.BytesIO(buffer.getvalue()))
        self.assertEqual(wb.sheetnames, ["Summary", "Products", "Variants", "Images", "Attributes"])
        self.assertEqual(wb["Products"].max_row, 3)
        self.assertEqual(wb["Variants"].max_row, 5)


class ExportJobDispatchTests(unittest.TestCase):
    def test_export_job_formats_and_filename(self) -> None:
        from scraper.exporter import export_job

        job = build_job()
        products = build_products()
        for fmt, ext, mime in (
            ("csv", "csv", "text/csv"),
            ("CSV", "csv", "text/csv"),
            ("json", "json", "application/json"),
            ("xlsx", "xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ):
            with self.subTest(fmt=fmt):
                data, mimetype, filename = export_job(job, products, fmt)
                self.assertTrue(data)
                self.assertTrue(mimetype.startswith(mime))
                self.assertEqual(filename, f"pinepeak.example_abcdef12_2-products.{ext}")

        with self.assertRaises(ValueError):
            export_job(job, products, "pdf")
        with self.assertRaises(ValueError):
            export_job(job, products, "xml")
        # A missing format defaults to CSV rather than failing.
        self.assertEqual(export_job(job, products, "")[2].rsplit(".", 1)[1], "csv")


if __name__ == "__main__":
    unittest.main()
