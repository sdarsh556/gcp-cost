from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import xlsxwriter

from .model import Block, Sheet

INR_2 = r"[>=10000000]##\,##\,##\,##0.00;[>=100000]##\,##\,##0.00;##,##0.00"
INR_0 = r"[>=10000000]##\,##\,##\,##0;[>=100000]##\,##\,##0;##,##0"
BORDER_COLOR = "#BFBFBF"
HEADER_FILL = "#1F3864"
TOTAL_FILL = "#D9E1F2"
GRAND_FILL = "#B4C6E7"
MAX_WIDTH = 60
UP_COLOR = "#C00000"
DOWN_COLOR = "#2E7D32"


class Formats:
    def __init__(self, workbook: xlsxwriter.Workbook):
        base = {"font_name": "Calibri", "font_size": 10}
        self.title = workbook.add_format({**base, "bold": True, "font_size": 14, "font_color": HEADER_FILL})
        self.subtitle = workbook.add_format({**base, "italic": True, "font_color": "#595959"})
        self.h2 = workbook.add_format({**base, "bold": True, "font_size": 11, "font_color": HEADER_FILL})
        self.note = workbook.add_format({**base, "italic": True, "font_color": "#595959"})
        self.text = workbook.add_format({**base})
        self.money = workbook.add_format({**base, "num_format": INR_2})
        self.money0 = workbook.add_format({**base, "num_format": INR_0})
        self.integer = workbook.add_format({**base, "num_format": "#,##0"})
        self.number = workbook.add_format({**base, "num_format": "#,##0.00"})
        self.percent = workbook.add_format({**base, "num_format": "0.0%"})
        self.date = workbook.add_format({**base, "num_format": "dd-mmm-yyyy"})
        border = {"border": 1, "border_color": BORDER_COLOR}
        self.mv_header = workbook.add_format({**base, **border, "bold": True, "font_color": "#FFFFFF", "bg_color": HEADER_FILL, "align": "center", "valign": "vcenter", "text_wrap": True})
        self.mv_group = workbook.add_format({**base, **border, "bold": True, "valign": "vcenter", "text_wrap": True})
        self.mv_line = workbook.add_format({**base, **border})
        self.mv_value = workbook.add_format({**base, **border, "num_format": INR_0})
        self.mv_total_label = workbook.add_format({**base, **border, "bold": True, "bg_color": TOTAL_FILL})
        self.mv_total_value = workbook.add_format({**base, **border, "bold": True, "bg_color": TOTAL_FILL, "num_format": INR_0})
        self.mv_grand_label = workbook.add_format({**base, **border, "bold": True, "bg_color": GRAND_FILL})
        self.mv_grand_value = workbook.add_format({**base, **border, "bold": True, "bg_color": GRAND_FILL, "num_format": INR_0})
        self._workbook = workbook
        self._base = base
        self._border = border
        self._pct_cache: dict[tuple[str, str], object] = {}

    def mv_pct(self, kind: str, direction: str):
        key = (kind, direction)
        if key not in self._pct_cache:
            spec = {**self._base, **self._border, "num_format": "+0.0%;-0.0%;0.0%", "align": "right"}
            if kind == "total":
                spec.update({"bold": True, "bg_color": TOTAL_FILL})
            elif kind == "grand":
                spec.update({"bold": True, "bg_color": GRAND_FILL})
            if direction == "up":
                spec["font_color"] = UP_COLOR
            elif direction == "down":
                spec["font_color"] = DOWN_COLOR
            self._pct_cache[key] = self._workbook.add_format(spec)
        return self._pct_cache[key]


def _cell(value):
    if value is None:
        return None
    if isinstance(value, (pd.Timestamp,)):
        if pd.isna(value):
            return None
        if value.tzinfo is not None:
            value = value.tz_convert(None)
        return value.to_pydatetime()
    if isinstance(value, (datetime, date)):
        if isinstance(value, datetime) and value.tzinfo is not None:
            return value.replace(tzinfo=None)
        return value
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return None if math.isnan(number) or math.isinf(number) else number
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if value is pd.NaT:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _text_length(value) -> int:
    if value is None:
        return 0
    if isinstance(value, float):
        return len(f"{value:,.2f}")
    if isinstance(value, (datetime, date)):
        return 11
    return len(str(value))


class SheetWriter:
    def __init__(self, workbook: xlsxwriter.Workbook, formats: Formats, name: str):
        self.workbook = workbook
        self.formats = formats
        self.sheet = workbook.add_worksheet(name[:31])
        self.row = 0
        self.widths: dict[int, int] = {}
        self.tables = 0

    def _track(self, column: int, length: int) -> None:
        self.widths[column] = min(MAX_WIDTH, max(self.widths.get(column, 8), length + 2))

    def title(self, text: str, subtitle: str | None = None) -> None:
        self.sheet.write(self.row, 0, text, self.formats.title)
        self.row += 1
        if subtitle:
            self.sheet.write(self.row, 0, subtitle, self.formats.subtitle)
            self.row += 1
        self.row += 1

    def block(self, block: Block, freeze: bool = False) -> None:
        f = self.formats
        if block.title:
            self.sheet.write(self.row, 0, block.title, f.h2)
            self.row += 1
        if block.note:
            self.sheet.write(self.row, 0, block.note, f.note)
            self.row += 1
        df = block.df
        if df is None or df.empty or len(df.columns) == 0:
            self.sheet.write(self.row, 0, "No data for this period.", f.note)
            self.row += 3
            return
        columns = [str(c) for c in df.columns]
        seen: dict[str, int] = {}
        headers = []
        for column in columns:
            count = seen.get(column.lower(), 0)
            seen[column.lower()] = count + 1
            headers.append(column if count == 0 else f"{column} ({count + 1})")
        money_format = f.money0 if block.whole_rupees else f.money
        specs = []
        for column in columns:
            if column in block.money:
                fmt = money_format
            elif column in block.integers:
                fmt = f.integer
            elif column in block.numbers:
                fmt = f.number
            elif column in block.percents:
                fmt = f.percent
            elif column in block.dates:
                fmt = f.date
            else:
                fmt = f.text
            specs.append(fmt)
        data = [[_cell(v) for v in record] for record in df.itertuples(index=False, name=None)]
        header_row = self.row
        self.sheet.add_table(
            header_row,
            0,
            header_row + len(data),
            len(columns) - 1,
            {
                "data": data,
                "columns": [{"header": h, "format": fmt} for h, fmt in zip(headers, specs)],
                "style": "Table Style Light 9",
                "autofilter": True,
            },
        )
        self.tables += 1
        for index, header in enumerate(headers):
            longest = max([len(header)] + [_text_length(row[index]) for row in data[:2000]])
            self._track(index, longest)
        if freeze:
            self.sheet.freeze_panes(header_row + 1, 0)
        if block.chart and block.chart.get("values") in columns and block.chart.get("category") in columns:
            chart = self.workbook.add_chart({"type": block.chart.get("type", "column")})
            category_index = columns.index(block.chart["category"])
            value_index = columns.index(block.chart["values"])
            chart.add_series(
                {
                    "name": block.chart.get("title", block.chart["values"]),
                    "categories": [self.sheet.name, header_row + 1, category_index, header_row + len(data), category_index],
                    "values": [self.sheet.name, header_row + 1, value_index, header_row + len(data), value_index],
                    "fill": {"color": "#2F5597"},
                }
            )
            chart.set_title({"name": block.chart.get("title", "")})
            chart.set_legend({"none": True})
            chart.set_y_axis({"num_format": INR_0, "major_gridlines": {"visible": True, "line": {"color": "#E0E0E0"}}})
            chart.set_size({"width": 900, "height": 320})
            self.sheet.insert_chart(header_row, len(columns) + 1, chart)
        self.row = header_row + len(data) + 3

    def finish(self) -> None:
        for column, width in self.widths.items():
            self.sheet.set_column(column, column, width)


def write_blocks(workbook: xlsxwriter.Workbook, formats: Formats, sheet: Sheet, title: str | None = None, subtitle: str | None = None) -> None:
    writer = SheetWriter(workbook, formats, sheet.name)
    if title:
        writer.title(title, subtitle)
    single = len(sheet.blocks) == 1 and not title
    for block in sheet.blocks:
        writer.block(block, freeze=single)
    writer.finish()


def write_sheets(path: Path, sheets: list[Sheet]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = xlsxwriter.Workbook(str(path), {"nan_inf_to_errors": True, "remove_timezone": True})
    formats = Formats(workbook)
    for sheet in sheets:
        write_blocks(workbook, formats, sheet)
    workbook.close()
    return path


def _write_management(workbook: xlsxwriter.Workbook, formats: Formats, report) -> None:
    from .analysis import MVRow
    from .changes import highlight, management_columns, row_change, visible_rows

    f = formats
    plan = report.plan
    sheet = workbook.add_worksheet("Management View")
    columns = management_columns(plan)
    sheet.write(0, 0, "GCP cost by portfolio", f.title)
    sheet.write(1, 0, f"{plan.describe()}. Usage cost in INR, {report.config.time_basis}, before credits; tax excluded.", f.subtitle)
    header_row = 3
    sheet.write(header_row, 0, "Portfolio", f.mv_header)
    sheet.write(header_row, 1, "Service / Line Item", f.mv_header)
    for index, column in enumerate(columns):
        sheet.write(header_row, 2 + index, column.header, f.mv_header)
    sheet.set_row(header_row, 30)

    rows: list[MVRow] = visible_rows(report.management, plan)
    segments: list[list[MVRow]] = []
    for row in rows:
        grouped = row.section not in ("central", "grand")
        if grouped and segments and segments[-1][0].section == row.section and segments[-1][0].group == row.group:
            segments[-1].append(row)
        else:
            segments.append([row])

    row_index = header_row + 1
    for segment in segments:
        first_row = row_index
        for row in segment:
            if row.kind == "grand":
                line_format, value_format = f.mv_grand_label, f.mv_grand_value
            elif row.kind == "total":
                line_format, value_format = f.mv_total_label, f.mv_total_value
            else:
                line_format, value_format = f.mv_line, f.mv_value
            sheet.write(row_index, 1, row.line, line_format)
            for index, column in enumerate(columns):
                if column.kind == "pct":
                    _, _, value, text = row_change(row, plan)
                    pct_format = f.mv_pct(row.kind, highlight(row, plan, report.config))
                    if value is None:
                        sheet.write_string(row_index, 2 + index, text, pct_format)
                    else:
                        sheet.write_number(row_index, 2 + index, value, pct_format)
                else:
                    sheet.write_number(row_index, 2 + index, row.values.get(column.label, 0.0), value_format)
            row_index += 1
        head = segment[0]
        group_format = f.mv_grand_label if head.kind == "grand" else f.mv_group
        if len(segment) > 1:
            sheet.merge_range(first_row, 0, row_index - 1, 0, head.group, group_format)
        else:
            sheet.write(first_row, 0, head.group, group_format)

    footnote = report.config.management_footnote
    if footnote:
        sheet.write(row_index + 1, 0, footnote, f.note)
    sheet.set_column(0, 0, 26)
    sheet.set_column(1, 1, 42)
    sheet.set_column(2, 1 + len(columns), 22)
    sheet.freeze_panes(header_row + 1, 0)
    sheet.set_landscape()
    sheet.fit_to_pages(1, 0)


def write_report(report, path: Path, exclude: tuple[str, ...] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = xlsxwriter.Workbook(str(path), {"nan_inf_to_errors": True, "remove_timezone": True})
    workbook.set_properties({"title": report.subject, "subject": "GCP cost report", "author": "gcp-cost-reporter"})
    formats = Formats(workbook)
    write_blocks(workbook, formats, report.summary, title="GCP Cost Report", subtitle=report.subject)
    _write_management(workbook, formats, report)
    for sheet in report.sheets:
        if sheet.name in exclude:
            continue
        write_blocks(workbook, formats, sheet)
    workbook.close()
    return path
