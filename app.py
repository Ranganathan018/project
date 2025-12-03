import os
import re
from dotenv import load_dotenv

from utils.s3_utils import upload_to_s3
from utils.textract_reader import textract_extract
from flask import Flask, request, jsonify, send_from_directory
import tempfile
import json
import datetime

app = Flask(__name__)

load_dotenv()

AWS_REGION_TEXTRACT = os.getenv("AWS_REGION_TEXTRACT")
S3_BUCKET = os.getenv("S3_BUCKET_NAME")


def split_section_label(value):
    if not isinstance(value, str):
        return ("", "")
    match = re.match(r"\s*(.*?)\s*(?:\(([^)]*)\))?\s*$", value)
    if not match:
        return (value.strip(), "")
    name = match.group(1).strip()
    note = (match.group(2) or "").strip()
    return (name, note)


SIZE_KEYS = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "XXXL"]

COLOR_KEYWORDS = {
    "ArcticSilk": ("arctic", "silk"),
    "Aster": ("aster",),
    "Black": ("black",),
    "Forage": ("forage",),
}


def _split_plain_and_table_sections(full_text):
    """
    Textract output contains the raw text followed by a TABLE_DATA appendix.
    Separate them so we can keep the archive intact while parsing.
    """
    if "TABLE_DATA:" not in full_text:
        return full_text.strip(), ""
    plain, table = full_text.split("TABLE_DATA:", 1)
    return plain.strip(), table.strip()


def _iterate_tables(table_section):
    """
    Parse the rendered markdown chunk so each TABLE n: block can be processed.
    """
    tables = []
    current = None
    for line in table_section.splitlines():
        stripped = line.strip()
        if stripped.startswith("TABLE ") and stripped.endswith(":"):
            if current:
                tables.append(current)
            current = {"title": stripped, "lines": []}
        elif current:
            current["lines"].append(line)
    if current:
        tables.append(current)
    return tables


def _is_separator_row(cells):
    return all(not cell or set(cell.replace("-", "").strip()) == set() for cell in cells)


def _looks_like_subheader(cells):
    if not cells:
        return False
    if all(not cell.strip() for cell in cells):
        return False

    keywords = (
        "colour",
        "color",
        "season",
        "sheet",
        "size",
        "qty",
        "inventory",
        "method",
        "alternatives",
        "change",
    )
    if not cells[0].strip():
        return True
    return any(any(keyword in cell.lower() for keyword in keywords) for cell in cells if cell)


def _combine_headers(main, sub):
    max_len = max(len(main), len(sub))
    headers = []
    current_base = ""
    for idx in range(max_len):
        raw_base = main[idx].strip() if idx < len(main) else ""
        if raw_base:
            current_base = raw_base
        base = current_base
        extra = sub[idx].strip() if sub and idx < len(sub) else ""

        if base and extra:
            name = f"{base} - {extra}"
        elif base:
            name = base
        elif extra:
            name = extra
        else:
            name = f"Column {idx + 1}"
        headers.append(name)
    return headers


def _parse_markdown_table(table_lines):
    rows = []
    for line in table_lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        rows.append(cells)

    if not rows:
        return [], []

    header_main = rows.pop(0)
    while rows and _is_separator_row(rows[0]):
        rows.pop(0)

    header_sub = []
    if rows and _looks_like_subheader(rows[0]):
        header_sub = rows.pop(0)

    column_names = _combine_headers(header_main, header_sub)
    data_rows = []
    for row in rows:
        if not any(cell.strip() for cell in row):
            continue
        if row[0].strip().lower().startswith("displaying"):
            continue
        data_rows.append(row)

    return column_names, data_rows


def _row_to_dict(column_names, row_cells):
    padded = row_cells + [""] * (len(column_names) - len(row_cells))
    result = {}
    for name, value in zip(column_names, padded):
        name = name.strip()
        if not name:
            continue
        result[name] = value.strip()
    return result


def _normalize_numeric_string(value):
    if value is None:
        return ""
    value = value.strip()
    if not value:
        return ""
    if value.lower() == "o":
        return "0"
    return value


def _normalize_text_field(value):
    if value is None:
        return ""
    value = value.strip()
    if not value or value.lower() == "o":
        return ""
    return value


def _blank_size_map():
    return {key: "" for key in SIZE_KEYS}


def _normalize_size_key(label):
    if not label:
        return None
    normalized = label.replace(" ", "").replace("$", "").upper()
    if normalized in SIZE_KEYS:
        return normalized
    return None


def _is_section_header_row(row_dict):
    return all(not value for key, value in row_dict.items() if key != "Placement")


def _extract_color_from_row(row_dict, color_key):
    colour = ""
    season = ""
    normal_key = color_key.lower().replace(" ", "")
    for column, value in row_dict.items():
        lowered = column.lower().replace(" ", "")
        if normal_key in lowered:
            if "colourseason" in lowered:
                season = value
            elif "colour" in lowered or "color" in lowered:
                colour = value
    return colour, season


def _build_colors_from_row(row_dict):
    colors = {
        "ArcticSilk": {"Colour": "", "Colour Season": ""},
        "Aster": {"Colour": "", "Colour Season": ""},
        "Black": {"Colour": "", "Colour Season": ""},
        "Forage": {"Colour": "", "Colour Season": ""},
        "Color Change": row_dict.get("Color - Change", "") or row_dict.get("Color Change", ""),
    }

    for color_key in ("ArcticSilk", "Aster", "Black", "Forage"):
        colour, season = _extract_color_from_row(row_dict, color_key)
        colors[color_key]["Colour"] = _normalize_text_field(colour)
        colors[color_key]["Colour Season"] = _normalize_text_field(season)

    # Capture any additional color columns (beyond the standard four) into Color Change
    extra_color_bits = []
    handled_prefixes = ("arcticsilk", "aster", "black", "forage")
    for column, value in row_dict.items():
        lowered = column.lower().replace(" ", "")
        if "colour" in lowered or "color" in lowered:
            if any(prefix in lowered for prefix in handled_prefixes):
                continue
            if value and _normalize_text_field(value):
                extra_color_bits.append(f"{column}={value.strip()}")

    if extra_color_bits:
        base = colors["Color Change"] or ""
        suffix = "; ".join(extra_color_bits)
        colors["Color Change"] = f"{base}; {suffix}".strip("; ").strip()

    return colors


def _get_first(row_dict, keys):
    for key in keys:
        if key in row_dict and row_dict[key]:
            return row_dict[key]
    return ""


def _extract_metadata(plain_section, table_section):
    season = ""
    model = ""

    def clean(value):
        if value is None:
            return ""
        stripped = value.strip()
        if not stripped:
            return ""
        lowered = stripped.lower()
        if lowered in {"season", "model"}:
            return ""
        return stripped

    season_match = re.search(r"\bSeason\s*\n([^\n]+)", plain_section)
    if season_match:
        season = clean(season_match.group(1))

    model_match = re.search(r"\bModel\s*\n([^\n]+)", plain_section)
    if model_match:
        model = clean(model_match.group(1))

    if season and model:
        return season, model

    for line in table_section.splitlines():
        if not season:
            match = re.match(r"\|\s*Season\s*\|\s*([^|]+)\|", line, re.IGNORECASE)
            if match:
                season = clean(match.group(1))
        if not model:
            match = re.match(r"\|\s*Model\s*\|\s*([^|]+)\|", line, re.IGNORECASE)
            if match:
                model = clean(match.group(1))
        if season and model:
            break

    return season, model


def _extract_placement_rows(tables):
    placements = []
    current_section_name = ""
    current_section_note = ""

    for table in tables:
        column_names, data_rows = _parse_markdown_table(table["lines"])
        if not column_names:
            continue
        if not column_names[0].lower().startswith("placement"):
            continue

        for row_cells in data_rows:
            row_dict = _row_to_dict(column_names, row_cells)
            placement_value = row_dict.get("Placement", "")
            if not placement_value:
                continue
            if placement_value.lower().startswith("displaying"):
                continue

            if _is_section_header_row(row_dict):
                current_section_name, current_section_note = split_section_label(placement_value)
                continue

            placements.append(
                {
                    "SectionName": current_section_name,
                    "SectionNote": current_section_note,
                    "Row": row_dict,
                }
            )

    return placements


def _extract_qty_rows(tables):
    qty_entries = []
    for table in tables:
        column_names, data_rows = _parse_markdown_table(table["lines"])
        if not column_names:
            continue

        qty_columns = [name for name in column_names if name.lower().startswith("qty -")]
        size_columns = [name for name in column_names if name.lower().startswith("size -")]
        yield_column = next((name for name in column_names if name.lower().startswith("yield")), None)

        if not qty_columns or not size_columns:
            continue

        for row_cells in data_rows:
            row_dict = _row_to_dict(column_names, row_cells)
            if all(not row_dict.get(col, "") for col in qty_columns + size_columns):
                continue

            qty_map = _blank_size_map()
            for col in qty_columns:
                size_label = col.split("-", 1)[-1].strip()
                normalized_key = _normalize_size_key(size_label)
                if normalized_key:
                    qty_map[normalized_key] = _normalize_numeric_string(row_dict.get(col, ""))

            size_map = _blank_size_map()
            for col in size_columns:
                size_label = col.split("-", 1)[-1].strip()
                normalized_key = _normalize_size_key(size_label)
                if normalized_key:
                    size_map[normalized_key] = row_dict.get(col, "")

            qty_entries.append(
                {
                    "Qty": qty_map,
                    "Size": size_map,
                    "YieldChange": row_dict.get(yield_column, "") if yield_column else "",
                }
            )

    return qty_entries


def _attach_qty_to_placements(placements, qty_entries):
    if len(qty_entries) < len(placements):
        qty_entries.extend(
            [{"Qty": _blank_size_map(), "Size": _blank_size_map(), "YieldChange": ""}]
            * (len(placements) - len(qty_entries))
        )

    for idx, placement in enumerate(placements):
        qty_entry = qty_entries[idx]
        placement["Qty"] = qty_entry["Qty"]
        placement["Size"] = qty_entry["Size"]
        placement["YieldChange"] = qty_entry["YieldChange"]


def _normalize_placement_row(placement_entry):
    row = placement_entry["Row"]
    normalized = {
        "SectionName": placement_entry["SectionName"],
        "SectionNote": placement_entry["SectionNote"],
        "Placement": row.get("Placement", ""),
        "Description": row.get("Description", ""),
        "LineSheetLayer": _get_first(row, ["Lam - Sheet Layer #", "Lam Sheet Layer #", "Lam"]),
        "Comment": row.get("Comment", ""),
        "Product": row.get("Product", ""),
        "RM#": _normalize_text_field(_get_first(row, ["RM #", "RM#"])),
        "TAS Sized RM#": _normalize_text_field(_get_first(row, ["TAS - Sized RM #", "TAS Sized RM#", "Sized RM #", "TAS"])),
        "UOM (Inventory)": _normalize_text_field(_get_first(row, ["UOM - (Inventory)", "UOM (Inventory)", "UOM"])),
        "Cut Method": _normalize_text_field(_get_first(row, ["Cut - Method", "Cut Method", "Cut"])),
        "Cut Qty": _normalize_numeric_string(_get_first(row, ["Cut - Qty", "Cut Qty"])),
        "Only for Product Alternatives": _normalize_text_field(
            _get_first(row, ["Only for - Product Alternatives", "Only for Product Alternatives"])
        ),
        "Colors": _build_colors_from_row(row),
        "Qty": _blank_size_map(),
        "Size": _blank_size_map(),
        "YieldChange": "",
    }
    return normalized


def parse_bom_from_text(extracted_text):
    plain_section, table_section = _split_plain_and_table_sections(extracted_text)
    if not table_section:
        raise ValueError("No TABLE_DATA section found in extracted text")

    tables = _iterate_tables(table_section)
    placement_entries = _extract_placement_rows(tables)
    if not placement_entries:
        raise ValueError("No placement rows detected in TABLE_DATA")

    qty_entries = _extract_qty_rows(tables)

    normalized_placements = [_normalize_placement_row(entry) for entry in placement_entries]
    _attach_qty_to_placements(normalized_placements, qty_entries)

    season, model = _extract_metadata(plain_section, table_section)

    return {
        "Season": season,
        "Model": model,
        "Placements": normalized_placements,
    }

def _detect_expected_rows(extracted_text):
    match = re.search(r"Displaying\s+\d+\s*-\s*\d+\s*of\s*(\d+)\s*results", extracted_text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def process_pdf(pdf_path):
    print("Uploading to S3...")
    key = upload_to_s3(pdf_path, S3_BUCKET)

    print("Extracting text using Textract...")
    extracted_text = textract_extract(S3_BUCKET, key, AWS_REGION_TEXTRACT)

    extracted_dir = os.path.join(os.path.dirname(__file__), 'extracted_texts')
    os.makedirs(extracted_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(pdf_path))[0]
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    txt_filename = f"{base}_{timestamp}_extracted.txt"
    txt_path = os.path.join(extracted_dir, txt_filename)
    with open(txt_path, 'w', encoding='utf-8') as f:
        f.write(extracted_text)

    print("Parsing structured tables...")
    normalized_output = parse_bom_from_text(extracted_text)

    expected_rows = _detect_expected_rows(extracted_text)
    placement_count = len(normalized_output.get("Placements", []))
    print("Placement count:", placement_count, "Expected:", expected_rows or "Unknown")

    if expected_rows and placement_count != expected_rows:
        raise ValueError(f"Detected {placement_count} placements but expected {expected_rows}")

    return normalized_output, txt_path


@app.route("/")
def home():
    return send_from_directory(os.path.join(os.path.dirname(__file__), 'static'), 'index.html')


@app.route("/upload", methods=["POST"])
def upload():
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400

    with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
        file.save(tmp.name)
        json_result, txt_path = process_pdf(tmp.name)

    # Save result as a temporary JSON file to enable file download
    with tempfile.NamedTemporaryFile(delete=False, suffix='.json', mode='w', encoding='utf-8') as outjson:
        import json
        json.dump(json_result, outjson, indent=2, ensure_ascii=False)
        outjson.flush()
        outjsonname = outjson.name

    # Now return both the downloadable JSON and a link to download the extracted text from permanent location
    response = {
        'json_file_url': f'/download/json/{os.path.basename(outjsonname)}',
        'text_file_url': f'/download/text/{os.path.basename(txt_path)}'
    }
    return jsonify(response)

@app.route('/download/json/<filename>')
def download_json(filename):
    tempdir = tempfile.gettempdir()
    return send_from_directory(tempdir, filename, mimetype='application/json', as_attachment=True, download_name='result.json')

@app.route('/download/text/<filename>')
def download_text(filename):
    import os
    extracted_dir = os.path.join(os.path.dirname(__file__), 'extracted_texts')
    return send_from_directory(extracted_dir, filename, mimetype='text/plain', as_attachment=True, download_name='extracted.txt')


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
