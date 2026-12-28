"""Export scraped catalogs as CSV (one row per variant), JSON, or multi-sheet Excel."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .common import METHOD_LABELS, PLATFORM_LABELS, domain_from_url, safe_filename, utc_now

MIME_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
EXTENSIONS = {"csv": "csv", "json": "json", "xlsx": "xlsx"}

ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
RISKY_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_text(value: Any) -> str:
    """Neutralise spreadsheet formula injection for CSV cells."""
    if value is None:
        return ""
    text = str(value)
    if text and (text.lstrip()[:1] in RISKY_PREFIXES or text[:1] in ("\t", "\r")):
        return "'" + text
    return text


def _excel_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return value
    text = ILLEGAL_XML.sub("", str(value))
    if len(text) > 32760:
        text = text[:32757] + "…"
    if text and (text.lstrip()[:1] in RISKY_PREFIXES or text[:1] in ("\t", "\r")):
        text = "'" + text
    return text


def _bool_text(value: Any) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return ""


def _synthetic_variant(product: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "",
        "title": "Default",
        "sku": product.get("sku") or "",
        "gtin": product.get("gtin") or "",
        "price": product.get("price"),
        "regular_price": product.get("regular_price"),
        "sale_price": product.get("sale_price"),
        "on_sale": product.get("on_sale"),
        "in_stock": product.get("in_stock"),
        "stock_status": product.get("stock_status") or "unknown",
        "stock_quantity": product.get("stock_quantity"),
        "options": {},
        "weight": product.get("weight"),
        "weight_unit": product.get("weight_unit"),
        "dimensions": product.get("dimensions"),
        "image": product.get("featured_image"),
    }


def _iter_variant_contexts(products: list[dict[str, Any]]):
    for product in products:
        variants = product.get("variants") or []
        if not variants:
            variants = [_synthetic_variant(product)]
        for index, variant in enumerate(variants):
            yield product, variant, index


def flatten_variant_rows(products: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    """Flatten products × variants into spreadsheet-friendly rows."""
    max_options = 0
    for _, variant, _ in _iter_variant_contexts(products):
        max_options = max(max_options, len(variant.get("options") or {}))
    option_columns = min(10, max(3, max_options))
    extra_options = max_options > option_columns

    columns = [
        "product_id",
        "title",
        "handle",
        "platform",
        "product_url",
        "vendor",
        "brand",
        "product_type",
        "categories",
        "tags",
        "product_sku",
        "gtin",
        "variant_id",
        "variant_title",
        "variant_sku",
        "variant_gtin",
        "price",
        "regular_price",
        "sale_price",
        "currency",
        "on_sale",
        "in_stock",
        "stock_status",
        "stock_quantity",
    ]
    for i in range(1, option_columns + 1):
        columns.extend([f"option_{i}_name", f"option_{i}_value"])
    if extra_options:
        columns.append("extra_options")
    columns.extend(
        [
            "weight",
            "weight_unit",
            "length",
            "width",
            "height",
            "product_image",
            "variant_image",
            "rating",
            "review_count",
            "created_at",
            "updated_at",
            "scraped_at",
            "short_description",
            "description",
        ]
    )

    rows: list[list[Any]] = []
    for product, variant, _index in _iter_variant_contexts(products):
        options = list((variant.get("options") or {}).items())
        dims = variant.get("dimensions") or product.get("dimensions") or {}
        if not isinstance(dims, dict):
            dims = {}
        weight = variant.get("weight") if variant.get("weight") is not None else product.get("weight")
        weight_unit = variant.get("weight_unit") or product.get("weight_unit") or ""
        image = variant.get("image") or product.get("featured_image") or ""

        row: list[Any] = [
            product.get("id") or "",
            product.get("title") or "",
            product.get("handle") or "",
            product.get("platform") or "",
            product.get("product_url") or "",
            product.get("vendor") or "",
            product.get("brand") or "",
            product.get("product_type") or "",
            "; ".join(product.get("categories") or []),
            "; ".join(product.get("tags") or []),
            product.get("sku") or "",
            product.get("gtin") or "",
            variant.get("id") or "",
            variant.get("title") or "",
            variant.get("sku") or "",
            variant.get("gtin") or product.get("gtin") or "",
            variant.get("price"),
            variant.get("regular_price"),
            variant.get("sale_price"),
            product.get("currency") or "",
            _bool_text(variant.get("on_sale")),
            _bool_text(variant.get("in_stock")),
            variant.get("stock_status") or "unknown",
            variant.get("stock_quantity"),
        ]
        for i in range(option_columns):
            if i < len(options):
                row.extend([options[i][0], options[i][1]])
            else:
                row.extend(["", ""])
        if extra_options:
            row.append(" | ".join(f"{k}: {v}" for k, v in options[option_columns:]))
        row.extend(
            [
                weight,
                weight_unit,
                dims.get("length"),
                dims.get("width"),
                dims.get("height"),
                product.get("featured_image") or "",
                image,
                product.get("rating"),
                product.get("review_count"),
                product.get("created_at") or "",
                product.get("updated_at") or "",
                product.get("scraped_at") or "",
                product.get("short_description") or "",
                product.get("description") or "",
            ]
        )
        rows.append(row)

    return columns, rows


def export_csv(products: list[dict[str, Any]]) -> bytes:
    columns, rows = flatten_variant_rows(products)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([value if isinstance(value, (int, float)) and not isinstance(value, bool) else _safe_text(value) for value in row])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def export_json(job: dict[str, Any], products: list[dict[str, Any]]) -> bytes:
    payload = {
        "exported_at": utc_now(),
        "job": {
            "id": job.get("id"),
            "url": job.get("url"),
            "store_url": job.get("store_url"),
            "store_name": job.get("store_name"),
            "platform": job.get("platform"),
            "method": job.get("method"),
            "currency": job.get("currency"),
            "created_at": job.get("created_at"),
            "finished_at": job.get("finished_at"),
            "settings": job.get("settings") or {},
            "stats": job.get("stats") or {},
        },
        "product_count": len(products),
        "products": products,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


# --------------------------------------------------------------------- xlsx
_HEADER_FILL = PatternFill("solid", fgColor="13231C")
_HEADER_FONT = Font(color="FFFFFF", bold=True, size=10, name="Calibri")
_ALT_FILL = PatternFill("solid", fgColor="F6F4ED")
_TITLE_FONT = Font(color="13231C", bold=True, size=18, name="Calibri")
_ACCENT_FONT = Font(color="6E8F1F", bold=True, size=10, name="Calibri")
_BODY_FONT = Font(color="1F2A24", size=10, name="Calibri")
_BOLD_BODY = Font(color="1F2A24", size=10, bold=True, name="Calibri")
_THIN_BORDER = Border(bottom=Side(style="thin", color="E4DFD3"))


def _write_table_sheet(
    wb: Workbook,
    title: str,
    columns: list[str],
    rows: list[list[Any]],
    *,
    wrap_columns: set[str] | None = None,
    max_width: int = 46,
) -> None:
    ws = wb.create_sheet(title=title)
    wrap_columns = wrap_columns or set()
    ws.append(columns)
    header_row = ws[1]
    for cell in header_row:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
    ws.row_dimensions[1].height = 26

    for row_index, row in enumerate(rows, start=2):
        ws.append([_excel_value(value) for value in row])
        for cell in ws[row_index]:
            cell.font = _BODY_FONT
            cell.alignment = Alignment(vertical="top")
            cell.border = _THIN_BORDER
            if row_index % 2 == 0:
                cell.fill = _ALT_FILL

    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"

    for col_index, name in enumerate(columns, start=1):
        width = len(str(name)) + 4
        for row in rows[:250]:
            value = row[col_index - 1]
            if value is not None and value != "":
                width = max(width, min(len(str(value)) + 2, max_width))
        if name in wrap_columns:
            width = max(width, 52)
            for row_index in range(2, len(rows) + 2):
                ws.cell(row=row_index, column=col_index).alignment = Alignment(vertical="top", wrap_text=True)
        ws.column_dimensions[get_column_letter(col_index)].width = max(10, min(width, 62))


def _build_summary_sheet(wb: Workbook, job: dict[str, Any], products: list[dict[str, Any]]) -> None:
    ws = wb.active
    ws.title = "Summary"
    stats = job.get("stats") or {}
    store_name = job.get("store_name") or stats.get("store_name") or domain_from_url(job.get("url") or "")
    rows: list[tuple[str, Any]] = [
        ("Store", store_name),
        ("Store URL", job.get("store_url") or job.get("url") or ""),
        ("Platform", PLATFORM_LABELS.get(job.get("platform") or "", job.get("platform") or "")),
        ("Collection method", METHOD_LABELS.get(job.get("method") or "", job.get("method") or "")),
        ("Currency", job.get("currency") or stats.get("currency") or ""),
        ("Finished at", job.get("finished_at") or ""),
        ("Products", stats.get("products", len(products))),
        ("Variants", stats.get("variants")),
        ("Images", stats.get("images")),
        ("In stock", stats.get("in_stock")),
        ("Out of stock", stats.get("out_of_stock")),
        ("On sale", stats.get("on_sale")),
        ("Average price", stats.get("avg_price")),
        ("Lowest price", stats.get("min_price")),
        ("Highest price", stats.get("max_price")),
        ("Duration (seconds)", stats.get("duration_seconds")),
        ("Job ID", job.get("id") or ""),
        ("Exported at", utc_now()),
    ]
    ws["A1"] = "Catalog export"
    ws["A1"].font = _TITLE_FONT
    ws["A2"] = f"{store_name} · {len(products)} products · {stats.get('variants', '')} variants"
    ws["A2"].font = _ACCENT_FONT
    ws.row_dimensions[1].height = 28

    for index, (label, value) in enumerate(rows, start=4):
        label_cell = ws.cell(row=index, column=1, value=label)
        value_cell = ws.cell(row=index, column=2, value=_excel_value(value))
        label_cell.font = _BOLD_BODY
        value_cell.font = _BODY_FONT
        label_cell.border = _THIN_BORDER
        value_cell.border = _THIN_BORDER
        value_cell.alignment = Alignment(vertical="top", wrap_text=label == "Store URL")
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 70


def export_xlsx(job: dict[str, Any], products: list[dict[str, Any]]) -> bytes:
    wb = Workbook()
    wb.properties.creator = "Cartograph"
    wb.properties.title = f"Catalog export — {job.get('store_name') or job.get('id') or ''}"
    _build_summary_sheet(wb, job, products)

    # Products sheet
    product_columns = [
        "id", "title", "handle", "platform", "product_url", "vendor", "brand", "product_type",
        "categories", "tags", "sku", "gtin", "price", "price_max", "regular_price", "sale_price",
        "currency", "on_sale", "in_stock", "stock_status", "stock_quantity", "total_sales",
        "variants_count", "rating", "review_count", "featured_image", "created_at", "updated_at",
        "scraped_at", "short_description", "description",
    ]
    product_rows: list[list[Any]] = []
    variant_rows: list[list[Any]] = []
    image_rows: list[list[Any]] = []
    attribute_rows: list[list[Any]] = []

    for product in products:
        variants = product.get("variants") or []
        product_rows.append(
            [
                product.get("id"),
                product.get("title"),
                product.get("handle"),
                product.get("platform"),
                product.get("product_url"),
                product.get("vendor"),
                product.get("brand"),
                product.get("product_type"),
                "; ".join(product.get("categories") or []),
                "; ".join(product.get("tags") or []),
                product.get("sku"),
                product.get("gtin"),
                product.get("price"),
                product.get("price_max"),
                product.get("regular_price"),
                product.get("sale_price"),
                product.get("currency"),
                _bool_text(product.get("on_sale")),
                _bool_text(product.get("in_stock")),
                product.get("stock_status"),
                product.get("stock_quantity"),
                product.get("total_sales"),
                len(variants),
                product.get("rating"),
                product.get("review_count"),
                product.get("featured_image"),
                product.get("created_at"),
                product.get("updated_at"),
                product.get("scraped_at"),
                product.get("short_description"),
                product.get("description"),
            ]
        )
        for variant in variants or [_synthetic_variant(product)]:
            dims = variant.get("dimensions") or product.get("dimensions") or {}
            if not isinstance(dims, dict):
                dims = {}
            options = variant.get("options") or {}
            variant_rows.append(
                [
                    product.get("id"),
                    product.get("title"),
                    variant.get("id"),
                    variant.get("title"),
                    variant.get("sku"),
                    variant.get("gtin") or product.get("gtin"),
                    variant.get("price"),
                    variant.get("regular_price"),
                    variant.get("sale_price"),
                    product.get("currency"),
                    _bool_text(variant.get("on_sale")),
                    _bool_text(variant.get("in_stock")),
                    variant.get("stock_status") or "unknown",
                    variant.get("stock_quantity"),
                    "; ".join(f"{k}: {v}" for k, v in options.items()),
                    variant.get("weight") if variant.get("weight") is not None else product.get("weight"),
                    variant.get("weight_unit") or product.get("weight_unit"),
                    dims.get("length"),
                    dims.get("width"),
                    dims.get("height"),
                    variant.get("image") or product.get("featured_image"),
                    product.get("product_url"),
                ]
            )
        for image in product.get("images") or []:
            image_rows.append(
                [
                    product.get("id"),
                    product.get("title"),
                    image.get("position"),
                    image.get("src"),
                    image.get("alt"),
                    ", ".join(image.get("variant_ids") or []),
                ]
            )
        for attribute in product.get("attributes") or []:
            attribute_rows.append(
                [
                    product.get("id"),
                    product.get("title"),
                    attribute.get("name"),
                    "; ".join(str(v) for v in (attribute.get("values") or [])),
                ]
            )

    _write_table_sheet(
        wb,
        "Products",
        product_columns,
        product_rows,
        wrap_columns={"description", "short_description", "featured_image", "product_url"},
    )
    _write_table_sheet(
        wb,
        "Variants",
        [
            "product_id", "product_title", "variant_id", "variant_title", "variant_sku", "gtin",
            "price", "regular_price", "sale_price", "currency", "on_sale", "in_stock", "stock_status",
            "stock_quantity", "options", "weight", "weight_unit", "length", "width", "height",
            "variant_image", "product_url",
        ],
        variant_rows,
        wrap_columns={"options", "variant_image", "product_url"},
    )
    _write_table_sheet(
        wb,
        "Images",
        ["product_id", "product_title", "position", "image_url", "alt", "variant_ids"],
        image_rows,
        wrap_columns={"image_url"},
    )
    _write_table_sheet(
        wb,
        "Attributes",
        ["product_id", "product_title", "attribute_name", "attribute_value"],
        attribute_rows,
    )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def export_job(job: dict[str, Any], products: list[dict[str, Any]], fmt: str) -> tuple[bytes, str, str]:
    fmt = (fmt or "csv").lower()
    if fmt not in EXTENSIONS:
        raise ValueError("Unsupported export format. Choose csv, json or xlsx.")
    if fmt == "csv":
        data = export_csv(products)
    elif fmt == "json":
        data = export_json(job, products)
    else:
        data = export_xlsx(job, products)
    domain = safe_filename(domain_from_url(job.get("url") or job.get("store_url") or "store"), "store")
    job_short = str(job.get("id") or "job")[:8]
    filename = f"{domain}_{job_short}_{len(products)}-products.{EXTENSIONS[fmt]}"
    return data, MIME_TYPES[fmt], filename
