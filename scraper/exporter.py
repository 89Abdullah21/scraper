"""Export scraped catalogs as CSV (one row per variant), JSON, or multi-sheet Excel.

All three formats stream with low memory use: CSV/JSON are generators that
read products one at a time from the store, and Excel is written directly as
SpreadsheetML XML into a ZIP archive (to a file or binary stream). Large
catalogs (25k+ products, 100k+ variants) therefore export without building the
whole file in RAM.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import zipfile
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator

from .common import METHOD_LABELS, PLATFORM_LABELS, domain_from_url, safe_filename, utc_now

MIME_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
EXTENSIONS = {"csv": "csv", "json": "json", "xlsx": "xlsx"}
STREAM_CHUNK_SIZE = 64 * 1024

RISKY_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

ProductFactory = Callable[[], Iterable[dict[str, Any]]]


def _safe_text(value: Any) -> str:
    """Neutralise spreadsheet formula injection for CSV cells."""
    if value is None:
        return ""
    text = str(value)
    if text and (text.lstrip()[:1] in RISKY_PREFIXES or text[:1] in ("\t", "\r")):
        return "'" + text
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


def _product_variants(product: dict[str, Any]) -> list[dict[str, Any]]:
    variants = product.get("variants") or []
    return variants or [_synthetic_variant(product)]


def _iter_variant_contexts(products: Iterable[dict[str, Any]]):
    for product in products:
        for index, variant in enumerate(_product_variants(product)):
            yield product, variant, index


# ------------------------------------------------------------------- CSV rows
def _product_max_options(product: dict[str, Any]) -> int:
    return max((len(variant.get("options") or {}) for variant in _product_variants(product)), default=0)


def _variant_columns(max_options: int) -> tuple[list[str], int, bool]:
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
    return columns, option_columns, extra_options


def _variant_row(
    product: dict[str, Any],
    variant: dict[str, Any],
    option_columns: int,
    extra_options: bool,
) -> list[Any]:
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
    return row


def flatten_variant_rows(products: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    """Flatten products × variants into spreadsheet-friendly rows."""
    max_options = max((_product_max_options(product) for product in products), default=0)
    columns, option_columns, extra_options = _variant_columns(max_options)
    rows = [
        _variant_row(product, variant, option_columns, extra_options)
        for product, variant, _ in _iter_variant_contexts(products)
    ]
    return columns, rows


def _csv_cell(value: Any) -> Any:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else _safe_text(value)


def iter_csv_chunks(
    products_factory: ProductFactory,
    *,
    chunk_size: int = STREAM_CHUNK_SIZE,
) -> Iterator[bytes]:
    """Yield UTF-8 (BOM-prefixed) CSV bytes chunk by chunk.

    ``products_factory`` is called twice: once to size the option columns and
    once to emit rows. It must return a fresh iterator each time.
    """
    max_options = max((_product_max_options(product) for product in products_factory()), default=0)
    columns, option_columns, extra_options = _variant_columns(max_options)

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(columns)
    first_chunk = True

    def take_buffer() -> bytes:
        nonlocal first_chunk
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        if first_chunk and text:
            text = "\ufeff" + text
            first_chunk = False
        return text.encode("utf-8")

    for product in products_factory():
        for variant in _product_variants(product):
            row = _variant_row(product, variant, option_columns, extra_options)
            writer.writerow([_csv_cell(value) for value in row])
            if buffer.tell() >= chunk_size:
                yield take_buffer()
    remaining = take_buffer()
    if remaining:
        yield remaining


def export_csv(products: list[dict[str, Any]]) -> bytes:
    return b"".join(iter_csv_chunks(lambda: iter(products)))


# ------------------------------------------------------------------------ JSON
def iter_json_chunks(
    job: dict[str, Any],
    products_factory: ProductFactory,
    product_count: int,
    *,
    chunk_size: int = STREAM_CHUNK_SIZE,
) -> Iterator[bytes]:
    head = {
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
        "product_count": int(product_count),
    }
    head_text = json.dumps(head, ensure_ascii=False, indent=2)
    # Replace the closing brace with the opening of the "products" array.
    prefix = head_text[:-2] + ',\n  "products": [\n'

    buffer = bytearray(prefix.encode("utf-8"))
    first = True
    for product in products_factory():
        text = json.dumps(product, ensure_ascii=False, indent=2)
        text = "\n".join(("    " + line) if line else line for line in text.split("\n"))
        buffer.extend((("" if first else ",\n") + text).encode("utf-8"))
        first = False
        if len(buffer) >= chunk_size:
            yield bytes(buffer)
            buffer.clear()
    buffer.extend(b"\n  ]\n}\n")
    if buffer:
        yield bytes(buffer)


def export_json(job: dict[str, Any], products: list[dict[str, Any]]) -> bytes:
    return b"".join(iter_json_chunks(job, lambda: iter(products), len(products)))


# ----------------------------------------------------------------------- xlsx
PRODUCT_COLUMNS = [
    "id", "title", "handle", "platform", "product_url", "vendor", "brand", "product_type",
    "categories", "tags", "sku", "gtin", "price", "price_max", "regular_price", "sale_price",
    "currency", "on_sale", "in_stock", "stock_status", "stock_quantity", "total_sales",
    "variants_count", "rating", "review_count", "featured_image", "created_at", "updated_at",
    "scraped_at", "short_description", "description",
]
VARIANT_COLUMNS = [
    "product_id", "product_title", "variant_id", "variant_title", "variant_sku", "gtin",
    "price", "regular_price", "sale_price", "currency", "on_sale", "in_stock", "stock_status",
    "stock_quantity", "options", "weight", "weight_unit", "length", "width", "height",
    "variant_image", "product_url",
]
IMAGE_COLUMNS = ["product_id", "product_title", "position", "image_url", "alt", "variant_ids"]
ATTRIBUTE_COLUMNS = ["product_id", "product_title", "attribute_name", "attribute_value"]

PRODUCT_WRAP = {"description", "short_description", "featured_image", "product_url"}
VARIANT_WRAP = {"options", "variant_image", "product_url"}
IMAGE_WRAP = {"image_url"}

_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
_XML_HEADER = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


_STYLES_XML = (
    _XML_HEADER
    + f'<styleSheet xmlns="{_MAIN_NS}">'
    + '<fonts count="5">'
    + '<font><sz val="10"/><color rgb="FF1F2A24"/><name val="Calibri"/><family val="2"/></font>'
    + '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/><family val="2"/></font>'
    + '<font><b/><sz val="18"/><color rgb="FF13231C"/><name val="Calibri"/><family val="2"/></font>'
    + '<font><b/><sz val="10"/><color rgb="FF6E8F1F"/><name val="Calibri"/><family val="2"/></font>'
    + '<font><b/><sz val="10"/><color rgb="FF1F2A24"/><name val="Calibri"/><family val="2"/></font>'
    + '</fonts>'
    + '<fills count="3">'
    + '<fill><patternFill patternType="none"/></fill>'
    + '<fill><patternFill patternType="gray125"/></fill>'
    + '<fill><patternFill patternType="solid"><fgColor rgb="FF13231C"/><bgColor indexed="64"/></patternFill></fill>'
    + '</fills>'
    + '<borders count="2">'
    + '<border><left/><right/><top/><bottom/><diagonal/></border>'
    + '<border><left/><right/><top/><bottom style="thin"><color rgb="FFE4DFD3"/></bottom><diagonal/></border>'
    + '</borders>'
    + '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    + '<cellXfs count="7">'
    + '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    + '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1">'
    + '<alignment horizontal="left" vertical="center" wrapText="1"/></xf>'
    + '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    + '<xf numFmtId="0" fontId="3" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    + '<xf numFmtId="0" fontId="4" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1">'
    + '<alignment vertical="top"/></xf>'
    + '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">'
    + '<alignment vertical="top"/></xf>'
    + '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">'
    + '<alignment vertical="top" wrapText="1"/></xf>'
    + '</cellXfs>'
    + '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    + '<dxfs count="0"/>'
    + '<tableStyles count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleLight16"/>'
    + '</styleSheet>'
)

_SHEET_NAMES = ["Summary", "Products", "Variants", "Images", "Attributes"]

_APP_XML = (
    _XML_HEADER
    + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
    + 'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
    + '<Application>Cartograph</Application></Properties>'
)

_ROOT_RELS = (
    _XML_HEADER
    + f'<Relationships xmlns="{_PKG_REL_NS}">'
    + '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
    + '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
    + '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
    + '</Relationships>'
)


def _content_types_xml() -> str:
    sheets = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, 6)
    )
    return (
        _XML_HEADER
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        + '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        + '<Default Extension="xml" ContentType="application/xml"/>'
        + '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        + sheets
        + '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        + '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        + '</Types>'
    )


def _workbook_xml() -> str:
    sheets = "".join(
        f'<sheet name="{name}" sheetId="{index}" r:id="rId{index}"/>'
        for index, name in enumerate(_SHEET_NAMES, 1)
    )
    return (
        _XML_HEADER
        + f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
        + '<bookViews><workbookView xWindow="0" yWindow="0" windowWidth="24000" windowHeight="12000"/></bookViews>'
        + f'<sheets>{sheets}</sheets>'
        + '</workbook>'
    )


def _workbook_rels_xml() -> str:
    rels = "".join(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, 6)
    )
    return (
        _XML_HEADER
        + f'<Relationships xmlns="{_PKG_REL_NS}">'
        + rels
        + '<Relationship Id="rId6" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        + '</Relationships>'
    )


def _core_xml(title: str, created: str) -> str:
    return (
        _XML_HEADER
        + '<cp:coreProperties '
        + 'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        + 'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        + 'xmlns:dcterms="http://purl.org/dc/terms/" '
        + 'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
        + 'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        + f'<dc:title>{_xml_text(title)}</dc:title>'
        + '<dc:creator>Cartograph</dc:creator>'
        + '<cp:lastModifiedBy>Cartograph</cp:lastModifiedBy>'
        + f'<dcterms:created xsi:type="dcterms:W3CDTF">{_xml_text(created)}</dcterms:created>'
        + f'<dcterms:modified xsi:type="dcterms:W3CDTF">{_xml_text(created)}</dcterms:modified>'
        + '</cp:coreProperties>'
    )


def _xml_text(value: Any) -> str:
    text = _XML_ILLEGAL.sub("", str(value))
    if "&" in text:
        text = text.replace("&", "&amp;")
    if "<" in text:
        text = text.replace("<", "&lt;")
    if ">" in text:
        text = text.replace(">", "&gt;")
    if "\r" in text:
        text = text.replace("\r", "&#13;")
    return text


def _col_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


@contextmanager
def _zip_stream(zf: zipfile.ZipFile, name: str):
    raw = zf.open(name, "w")
    text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n")
    try:
        yield text
        text.flush()
    finally:
        try:
            text.detach()
        except Exception:
            pass
        try:
            raw.close()
        except Exception:
            pass


_ILLEGAL_TRANS = {code: None for code in (*range(0, 9), 11, 12, *range(14, 32))}


def _write_row(
    out: Any,
    row_num: int,
    values: Iterable[Any],
    letters: list[str],
    *,
    style: int | None = None,
    styles: list[int] | None = None,
    height: int | None = None,
) -> None:
    row_ref = str(row_num)
    header = f'<row r="{row_ref}"' + (f' ht="{height}" customHeight="1"' if height else "") + ">"
    parts: list[str] = [header]
    append = parts.append
    for index, value in enumerate(values):
        cell_style = styles[index] if styles is not None else style
        s_attr = f' s="{cell_style}"' if cell_style else ""
        ref = letters[index] + row_ref
        if value is None:
            if cell_style:
                append(f'<c r="{ref}"{s_attr}/>')
            continue
        kind = type(value)
        if kind is str:
            text = value
        elif kind is bool:
            text = "true" if value else "false"
        elif kind is int or kind is float:
            if kind is float and not math.isfinite(value):
                text = str(value)
            else:
                append(f'<c r="{ref}"{s_attr}><v>{value}</v></c>')
                continue
        else:
            text = str(value)
        if not text:
            if cell_style:
                append(f'<c r="{ref}"{s_attr}/>')
            continue
        text = text.translate(_ILLEGAL_TRANS)
        if len(text) > 32760:
            text = text[:32757] + "\u2026"
        first = text[:1]
        if first in "=+-@\t\r":
            text = "'" + text
        elif first.isspace():
            stripped = text.lstrip()
            if stripped and stripped[0] in "=+-@\t\r":
                text = "'" + text
        if "&" in text:
            text = text.replace("&", "&amp;")
        if "<" in text:
            text = text.replace("<", "&lt;")
        if ">" in text:
            text = text.replace(">", "&gt;")
        if "\r" in text:
            text = text.replace("\r", "&#13;")
        append(
            f'<c r="{ref}"{s_attr} t="inlineStr"><is><t xml:space="preserve">'
            f'{text}</t></is></c>'
        )
    append("</row>")
    out.write("".join(parts))


def _sheet_views(frozen: bool) -> str:
    if frozen:
        return (
            '<sheetViews><sheetView workbookViewId="0">'
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>'
            '</sheetView></sheetViews>'
        )
    return '<sheetViews><sheetView workbookViewId="0"/></sheetViews>'


def _cols_xml(columns: list[str], wrap_columns: set[str]) -> str:
    parts = ["<cols>"]
    for index, name in enumerate(columns, 1):
        width = max(10, min(len(str(name)) + 4, 46))
        if name in wrap_columns:
            width = max(width, 52)
        width = max(10, min(width, 62))
        parts.append(f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>')
    parts.append("</cols>")
    return "".join(parts)


def _summary_rows(job: dict[str, Any], product_count: int) -> tuple[str, list[tuple[str, Any]], str]:
    stats = job.get("stats") or {}
    store_name = job.get("store_name") or stats.get("store_name") or domain_from_url(job.get("url") or "")
    rows: list[tuple[str, Any]] = [
        ("Store", store_name),
        ("Store URL", job.get("store_url") or job.get("url") or ""),
        ("Platform", PLATFORM_LABELS.get(job.get("platform") or "", job.get("platform") or "")),
        ("Collection method", METHOD_LABELS.get(job.get("method") or "", job.get("method") or "")),
        ("Currency", job.get("currency") or stats.get("currency") or ""),
        ("Finished at", job.get("finished_at") or ""),
        ("Products", stats.get("products", product_count)),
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
    subtitle = f"{store_name} ? {product_count} products ? {stats.get('variants', '')} variants"
    return store_name, rows, subtitle


def _write_summary_sheet(zf: zipfile.ZipFile, path: str, job: dict[str, Any], product_count: int) -> None:
    _store_name, rows, subtitle = _summary_rows(job, product_count)
    letters = ["A", "B"]
    with _zip_stream(zf, path) as out:
        out.write(_XML_HEADER)
        out.write(f'<worksheet xmlns="{_MAIN_NS}">')
        out.write(_sheet_views(False))
        out.write('<sheetFormatPr defaultRowHeight="15"/>')
        out.write(
            '<cols><col min="1" max="1" width="24" customWidth="1"/>'
            '<col min="2" max="2" width="70" customWidth="1"/></cols>'
        )
        out.write('<sheetData>')
        _write_row(out, 1, ["Catalog export"], letters, style=2, height=28)
        _write_row(out, 2, [subtitle], letters, style=3)
        out.write('<row r="3"/>')
        row_num = 4
        for label, value in rows:
            value_style = 6 if label == "Store URL" else 5
            _write_row(out, row_num, [label, value], letters, styles=[4, value_style])
            row_num += 1
        out.write('</sheetData></worksheet>')


def _write_table_sheet(
    zf: zipfile.ZipFile,
    path: str,
    columns: list[str],
    wrap_columns: set[str],
    products_factory: ProductFactory,
    rows_for_product: Callable[[dict[str, Any]], Iterable[list[Any]]],
) -> int:
    letters = [_col_letter(i) for i in range(1, len(columns) + 1)]
    last_col = letters[-1]
    count = 0
    with _zip_stream(zf, path) as out:
        out.write(_XML_HEADER)
        out.write(f'<worksheet xmlns="{_MAIN_NS}">')
        out.write(_sheet_views(True))
        out.write('<sheetFormatPr defaultRowHeight="15"/>')
        out.write(_cols_xml(columns, wrap_columns))
        out.write('<sheetData>')
        _write_row(out, 1, columns, letters, style=1, height=26)
        for product in products_factory():
            for values in rows_for_product(product):
                count += 1
                _write_row(out, count + 1, values, letters)
        out.write('</sheetData>')
        if count:
            out.write(f'<autoFilter ref="A1:{last_col}{count + 1}"/>')
        out.write('</worksheet>')
    return count


def _product_sheet_row(product: dict[str, Any], variants: list[dict[str, Any]]) -> list[Any]:
    return [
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


def _variant_sheet_row(product: dict[str, Any], variant: dict[str, Any]) -> list[Any]:
    dims = variant.get("dimensions") or product.get("dimensions") or {}
    if not isinstance(dims, dict):
        dims = {}
    options = variant.get("options") or {}
    return [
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


def _image_sheet_rows(product: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for image in product.get("images") or []:
        rows.append(
            [
                product.get("id"),
                product.get("title"),
                image.get("position"),
                image.get("src"),
                image.get("alt"),
                ", ".join(image.get("variant_ids") or []),
            ]
        )
    return rows


def _attribute_sheet_rows(product: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for attribute in product.get("attributes") or []:
        rows.append(
            [
                product.get("id"),
                product.get("title"),
                attribute.get("name"),
                "; ".join(str(v) for v in (attribute.get("values") or [])),
            ]
        )
    return rows


def write_xlsx(
    job: dict[str, Any],
    products_factory: ProductFactory,
    product_count: int,
    target: Any,
) -> None:
    """Write a multi-sheet workbook to ``target`` (path or binary file-like).

    The workbook is assembled directly into a ZIP stream so memory stays flat
    and no per-sheet temporary XML files are left behind, even for catalogs
    with 100k+ variants. Each table sheet makes its own pass over
    ``products_factory``.
    """
    stats = job.get("stats") or {}
    store_name = (
        job.get("store_name")
        or stats.get("store_name")
        or domain_from_url(job.get("url") or job.get("store_url") or "")
        or "Catalog"
    )
    title = f"Catalog export ? {store_name}"
    created = utc_now()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as zf:
        zf.writestr("[Content_Types].xml", _content_types_xml())
        zf.writestr("_rels/.rels", _ROOT_RELS)
        zf.writestr("docProps/core.xml", _core_xml(title, created))
        zf.writestr("docProps/app.xml", _APP_XML)
        zf.writestr("xl/workbook.xml", _workbook_xml())
        zf.writestr("xl/_rels/workbook.xml.rels", _workbook_rels_xml())
        zf.writestr("xl/styles.xml", _STYLES_XML)

        _write_summary_sheet(zf, "xl/worksheets/sheet1.xml", job, product_count)
        _write_table_sheet(
            zf,
            "xl/worksheets/sheet2.xml",
            PRODUCT_COLUMNS,
            PRODUCT_WRAP,
            products_factory,
            lambda product: [_product_sheet_row(product, _product_variants(product))],
        )
        _write_table_sheet(
            zf,
            "xl/worksheets/sheet3.xml",
            VARIANT_COLUMNS,
            VARIANT_WRAP,
            products_factory,
            lambda product: [
                _variant_sheet_row(product, variant) for variant in _product_variants(product)
            ],
        )
        _write_table_sheet(
            zf,
            "xl/worksheets/sheet4.xml",
            IMAGE_COLUMNS,
            IMAGE_WRAP,
            products_factory,
            _image_sheet_rows,
        )
        _write_table_sheet(
            zf,
            "xl/worksheets/sheet5.xml",
            ATTRIBUTE_COLUMNS,
            set(),
            products_factory,
            _attribute_sheet_rows,
        )


def export_xlsx(job: dict[str, Any], products: list[dict[str, Any]]) -> bytes:
    buffer = io.BytesIO()
    write_xlsx(job, lambda: iter(products), len(products), buffer)
    return buffer.getvalue()


# ------------------------------------------------------------------- dispatch
def normalize_format(fmt: str | None) -> str:
    value = (fmt or "csv").strip().lower()
    if value not in EXTENSIONS:
        raise ValueError("Unsupported export format. Choose csv, json or xlsx.")
    return value


def export_headers(job: dict[str, Any], fmt: str | None, product_count: int) -> tuple[str, str, str]:
    """Return ``(format, mimetype, filename)`` for an export."""
    normalized = normalize_format(fmt)
    domain = safe_filename(domain_from_url(job.get("url") or job.get("store_url") or "store"), "store")
    job_short = str(job.get("id") or "job")[:8]
    filename = f"{domain}_{job_short}_{product_count}-products.{EXTENSIONS[normalized]}"
    return normalized, MIME_TYPES[normalized], filename


def export_job(job: dict[str, Any], products: list[dict[str, Any]], fmt: str) -> tuple[bytes, str, str]:
    normalized, mimetype, filename = export_headers(job, fmt, len(products))
    if normalized == "csv":
        data = export_csv(products)
    elif normalized == "json":
        data = export_json(job, products)
    else:
        data = export_xlsx(job, products)
    return data, mimetype, filename
