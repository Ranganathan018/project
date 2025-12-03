import boto3
import time


def _get_text_for_block(block, block_map):
    text = []
    for relationship in block.get("Relationships", []):
        if relationship["Type"] == "CHILD":
            for child_id in relationship["Ids"]:
                child = block_map[child_id]
                if child["BlockType"] == "WORD":
                    text.append(child["Text"])
                elif child["BlockType"] == "SELECTION_ELEMENT" and child.get("SelectionStatus") == "SELECTED":
                    text.append("X")
    return " ".join(text).strip()


def _tables_to_text(blocks):
    block_map = {block["Id"]: block for block in blocks}
    tables = [block for block in blocks if block["BlockType"] == "TABLE"]

    lines = []
    for table_idx, table in enumerate(tables, start=1):
        lines.append(f"TABLE {table_idx}:")
        rows = {}

        for relationship in table.get("Relationships", []):
            if relationship["Type"] != "CHILD":
                continue
            for child_id in relationship["Ids"]:
                cell = block_map[child_id]
                if cell["BlockType"] != "CELL":
                    continue
                row_idx = cell["RowIndex"]
                col_idx = cell["ColumnIndex"]
                cell_text = _get_text_for_block(cell, block_map)
                rows.setdefault(row_idx, {})[col_idx] = cell_text

        # Write table as markdown, assuming row 1 is header
        if rows:
            row_idxs = sorted(rows.keys())
            max_col = max(max(r.keys()) for r in rows.values())
            header = [rows[row_idxs[0]].get(col, "") for col in range(1, max_col+1)]
            lines.append("| " + " | ".join(header) + " |")
            lines.append("|" + " --- |" * len(header))
            for row_idx in row_idxs[1:]:
                row = rows[row_idx]
                row_values = [row.get(col, "") for col in range(1, max_col + 1)]
                lines.append("| " + " | ".join(row_values) + " |")
            lines.append("")

    return "\n".join(lines).strip()


def textract_extract(bucket, key, region):
    client = boto3.client("textract", region_name=region)

    response = client.start_document_analysis(
        DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}},
        FeatureTypes=["TABLES"],
    )
    job_id = response["JobId"]

    blocks = []
    next_token = None

    while True:
        if next_token:
            result = client.get_document_analysis(JobId=job_id, NextToken=next_token)
        else:
            result = client.get_document_analysis(JobId=job_id)

        status = result["JobStatus"]
        if status == "FAILED":
            raise RuntimeError("Textract document analysis failed")

        blocks.extend(result.get("Blocks", []))
        next_token = result.get("NextToken")
        if status == "SUCCEEDED" and not next_token:
            break
        time.sleep(2)

    lines = [block["Text"] for block in blocks if block["BlockType"] == "LINE"]
    plain_text = "\n".join(lines)
    table_text = _tables_to_text(blocks)

    combined = plain_text
    if table_text:
        combined += "\n\nTABLE_DATA:\n" + table_text

    return combined
