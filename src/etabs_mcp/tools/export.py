"""Export ETABS database tables to CSV/XLSX and native model formats (.e2k, .xlsx, .xml)."""

from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape

from .. import com
from ..app import tool
from ..etabs_client import session, units
from .query import split_table

# CSI ETABS eFileTypeIO enum values (verified from comtypes.gen.ETABSv1)
_FILE_TYPE_IO = {
    "text_e2k": 1,       # eFileTypeIO_TextFile
    "etabs_excel": 2,    # eFileTypeIO_DBTablesExcel
    "db_text": 4,        # eFileTypeIO_DBTablesText
    "db_xml": 5,         # eFileTypeIO_DBTablesXML
}


def _col_letter(idx_1based: int) -> str:
    letters = []
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _sanitize_sheet_name(name: str, used: set[str]) -> str:
    clean = re.sub(r"[:\\/?*\[\]]", "_", name).strip() or "Sheet"
    base = clean[:31]
    candidate = base
    i = 2
    while candidate.lower() in used:
        suffix = f"_{i}"
        candidate = f"{base[: 31 - len(suffix)]}{suffix}"
        i += 1
    used.add(candidate.lower())
    return candidate


def _write_xlsx(path: Path, sheets: list[tuple[str, list[str], list[dict[str, str]]]]) -> None:
    """Write a clean, valid OOXML .xlsx workbook using Python stdlib only."""
    used_names: set[str] = set()
    sheet_entries: list[tuple[str, str]] = []

    def build_sheet_xml(fields: list[str], rows: list[dict[str, str]]) -> str:
        lines = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
            "<sheetData>",
        ]
        all_rows = [fields] + [[str(r.get(f, "") if r.get(f) is not None else "") for f in fields] for r in rows]
        for r_idx, vals in enumerate(all_rows, start=1):
            cells = []
            for c_idx, val in enumerate(vals, start=1):
                ref = f"{_col_letter(c_idx)}{r_idx}"
                if r_idx > 1 and val != "":
                    try:
                        num = float(val)
                        if num == num and abs(num) != float("inf"):
                            cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                            continue
                    except ValueError:
                        pass
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(val)}</t></is></c>')
            lines.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        lines.append("</sheetData></worksheet>")
        return "".join(lines)

    for raw_name, fields, rows in sheets:
        sname = _sanitize_sheet_name(raw_name, used_names)
        sheet_entries.append((sname, build_sheet_xml(fields, rows)))

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    for i in range(1, len(sheet_entries) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )

    wb_sheets = "".join(
        f'<sheet name="{escape(sname)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (sname, _xml) in enumerate(sheet_entries, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheet_entries) + 1)
        )
        + "</Relationships>"
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        for i, (_sname, sxml) in enumerate(sheet_entries, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", sxml)


@tool(modifies_model=False, touches_gui=True, writes_disk=True, destructive=True, idempotent=False)
def export_model(
    mode: Literal["tables_xlsx", "tables_csv", "text_e2k", "etabs_excel", "db_text", "db_xml"],
    output_path: str,
    table_keys: list[str] | None = None,
    load_cases: list[str] | None = None,
    load_combinations: list[str] | None = None,
    overwrite: bool = False,
) -> dict:
    """Export selected ETABS database tables to Excel (.xlsx) / CSV, or export the model via
    ETABS File.ExportFile (.e2k text model, ETABS DB Excel, DB text, or DB XML).

    For `tables_xlsx` / `tables_csv`, pass `table_keys` (from `list_tables`).
    When `mode='tables_csv'` with multiple tables, `output_path` is treated as a directory.
    Note: CSI ETABS 22 OAPI does not expose SAFE `.f2k` export; use `tables_xlsx` to
    export foundation reactions + slab/column geometry or export `.f2k` via ETABS File > Export.
    ETABS reports the exported .e2k as the model file afterwards; the server keeps treating
    the open model as the .EDB (pin, `model_file`, in-place save_model).
    """
    out = Path(output_path).expanduser().resolve()

    if mode in _FILE_TYPE_IO:
        if out.exists() and not overwrite:
            raise com.EtabsError(f"File exists: {out}. Ask the user, then pass overwrite=true.")
        out.parent.mkdir(parents=True, exist_ok=True)
        model = com.sap_model()
        try:
            before = session.resolve_model_path(model)
        except Exception:
            before = None
        com.check(model.File.ExportFile(str(out), _FILE_TYPE_IO[mode]), f"File.ExportFile({mode})")
        result = {
            **units.screen_units_metadata(model),
            "mode": mode,
            "output_path": str(out),
            "exists": out.exists(),
            "bytes": out.stat().st_size if out.exists() else 0,
        }
        try:
            renamed_to = session.remember_export_rename(before, model)
        except Exception:
            renamed_to = None
        if renamed_to:
            result["model_file"] = before
            result["etabs_reports_model_file"] = renamed_to
            result["note"] = (
                "ETABS now reports the exported file as the model file. This server still treats the "
                "open model as the .EDB (pin, in-place save_model). Saving with ETABS File > Save may "
                "go to the exported file: use save_model or File > Save As .EDB."
            )
        return result

    if not table_keys:
        raise com.EtabsError(f"`table_keys` is required for mode='{mode}'.")

    sheets: list[tuple[str, list[str], list[dict[str, str]]]] = []
    model = com.sap_model()
    with units.units_guard(model) as prev_units:
        db = model.DatabaseTables
        if load_cases is not None:
            com.check(db.SetLoadCasesSelectedForDisplay(list(load_cases)), "SetLoadCasesSelectedForDisplay")
        if load_combinations is not None:
            com.check(db.SetLoadCombinationsSelectedForDisplay(list(load_combinations)), "SetLoadCombinationsSelectedForDisplay")

        for tk in table_keys:
            _in_fields, _ver, fields, count, data = com.check(
                db.GetTableForDisplayArray(tk, [], "All"),
                f"GetTableForDisplayArray({tk})",
            )
            field_list = list(fields or ())
            rows = split_table(field_list, int(count or 0), data)
            sheets.append((tk, field_list, rows))

    if mode == "tables_xlsx":
        if out.suffix.lower() != ".xlsx":
            raise com.EtabsError("`output_path` must end with .xlsx for mode='tables_xlsx'.")
        if out.exists() and not overwrite:
            raise com.EtabsError(f"File exists: {out}. Ask the user, then pass overwrite=true.")
        _write_xlsx(out, sheets)
        return {
            **units.units_metadata(prev_units, in_guard=True),
            "mode": mode,
            "output_path": str(out),
            "sheets": [{"table": name, "rows": len(rows), "columns": len(fields)} for name, fields, rows in sheets],
            "bytes": out.stat().st_size,
        }

    # mode == "tables_csv"
    written: list[dict] = []
    if len(sheets) == 1 and out.suffix.lower() == ".csv":
        if out.exists() and not overwrite:
            raise com.EtabsError(f"File exists: {out}. Ask the user, then pass overwrite=true.")
        out.parent.mkdir(parents=True, exist_ok=True)
        name, fields, rows = sheets[0]
        with out.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        written.append({"table": name, "path": str(out), "rows": len(rows)})
    else:
        out.mkdir(parents=True, exist_ok=True)
        for name, fields, rows in sheets:
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "table"
            fpath = out / f"{safe}.csv"
            if fpath.exists() and not overwrite:
                raise com.EtabsError(f"File exists: {fpath}. Ask the user, then pass overwrite=true.")
            with fpath.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            written.append({"table": name, "path": str(fpath), "rows": len(rows)})
    return {**units.units_metadata(prev_units, in_guard=True), "mode": mode, "files": written}
