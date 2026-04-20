"""
exporter.py — DDR Multi-Format Export Module
=============================================
Converts a verified, insight-enriched DDRReport into three output formats:

  Format       | File          | Purpose
  -------------|---------------|----------------------------------------------
  JSON         | <stem>.json   | Flat, database-ready dict with evidence links
  Markdown     | <stem>.md     | Clean human-readable report for shift handover
  Excel        | <stem>.xlsx   | Multi-sheet operational workbook for managers

Each format is independently importable:

    from exporter import DDRExporter
    exp = DDRExporter(output_dir=Path("/data/output"))
    paths = exp.export_all(report, stem="TFT484_20211128_03")
    # → {"json": Path(...), "markdown": Path(...), "excel": Path(...)}

Excel workbook sheets
---------------------
  1. Summary          — header KPIs + validation status in dashboard style
  2. Time Log         — full 24-hr activity table with colour-coded sub-codes
  3. Bit & BHA        — bit run params + BHA string table
  4. Mud Checks       — all mud properties in two columns
  5. Geology          — formation intervals
  6. Risk & Compliance— all risk signals + compliance flags, sorted by severity
  7. Chemicals        — mud chemical usage table
  8. Personnel        — on-site crew table
  9. Raw JSON         — full JSON dump in a single cell (for audit trail)
"""

from __future__ import annotations

import json
import re
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ── openpyxl imports ──────────────────────────────────────────────────────────
try:
    import openpyxl
    from openpyxl import Workbook
    from openpyxl.styles import (
        Alignment, Border, Font, GradientFill, PatternFill, Side
    )
    from openpyxl.utils import get_column_letter
    _HAS_OPENPYXL = True
except ImportError:
    _HAS_OPENPYXL = False

from config import DDRReport, MudType


# ─────────────────────────────────────────────────────────────────────────────
# Colour palette (hex strings, no #)
# ─────────────────────────────────────────────────────────────────────────────

class _C:
    # Brand
    SONATRACH_GREEN  = "00703C"
    SONATRACH_GOLD   = "C9A84C"
    # Section headers
    HDR_DARK         = "1F3864"   # navy
    HDR_MID          = "2E75B6"   # blue
    HDR_LIGHT        = "D6E4F0"   # pale blue
    # Severity
    SEV_HIGH         = "FF0000"
    SEV_MED          = "FF8C00"
    SEV_LOW          = "00B050"
    SEV_HIGH_BG      = "FFCCCC"
    SEV_MED_BG       = "FFE4B5"
    SEV_LOW_BG       = "CCFFCC"
    # Sub-code
    SUB_P            = "E2EFDA"   # productive — light green
    SUB_N            = "FCE4D6"   # NPT — light red
    SUB_I            = "FFF2CC"   # ILT — light yellow
    SUB_F            = "DAEEF3"   # flat — light blue
    # Alternating rows
    ROW_ALT          = "F2F2F2"
    WHITE            = "FFFFFF"
    # Text
    TXT_WHITE        = "FFFFFF"
    TXT_BLACK        = "000000"


# ─────────────────────────────────────────────────────────────────────────────
# Style helpers
# ─────────────────────────────────────────────────────────────────────────────

def _fill(hex_color: str) -> PatternFill:
    return PatternFill("solid", fgColor=hex_color)


def _font(bold: bool = False, color: str = _C.TXT_BLACK,
          size: int = 10, italic: bool = False) -> Font:
    return Font(bold=bold, color=color, size=size, italic=italic)


def _border_thin() -> Border:
    s = Side(style="thin", color="BFBFBF")
    return Border(left=s, right=s, top=s, bottom=s)


def _align(h: str = "left", v: str = "center", wrap: bool = False) -> Alignment:
    return Alignment(horizontal=h, vertical=v, wrap_text=wrap)


def _write_header_row(ws, row: int, values: list, fill_color: str = _C.HDR_DARK,
                      font_color: str = _C.TXT_WHITE, bold: bool = True) -> None:
    """Write a styled header row across consecutive cells."""
    for col, val in enumerate(values, start=1):
        cell = ws.cell(row=row, column=col, value=val)
        cell.fill  = _fill(fill_color)
        cell.font  = _font(bold=bold, color=font_color)
        cell.border = _border_thin()
        cell.alignment = _align("center")


def _write_row(ws, row: int, values: list,
               fill_color: Optional[str] = None,
               bold: bool = False, wrap: bool = False) -> None:
    for col, val in enumerate(values, start=1):
        cell = ws.cell(row=row, column=col, value=val)
        if fill_color:
            cell.fill = _fill(fill_color)
        cell.font   = _font(bold=bold)
        cell.border = _border_thin()
        cell.alignment = _align(wrap=wrap)


def _set_col_widths(ws, widths: list[int]) -> None:
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _section_title(ws, row: int, title: str, n_cols: int,
                   fill_color: str = _C.HDR_MID) -> None:
    """Write a merged section title row."""
    ws.merge_cells(start_row=row, start_column=1,
                   end_row=row, end_column=n_cols)
    cell = ws.cell(row=row, column=1, value=title)
    cell.fill  = _fill(fill_color)
    cell.font  = _font(bold=True, color=_C.TXT_WHITE, size=11)
    cell.alignment = _align("center")


def _fmt(val, suffix: str = "", precision: int = 2,
         na: str = "—") -> str:
    if val is None:
        return na
    if isinstance(val, float):
        return f"{val:.{precision}f}{suffix}"
    return f"{val}{suffix}"


def _fmt_kd(val) -> str:
    if val is None:
        return "—"
    return f"{val:,.0f} KD"


def _sev_colors(severity: Optional[str]) -> tuple[str, str]:
    """Return (bg_color, font_color) for a severity string."""
    return {
        "HIGH":   (_C.SEV_HIGH_BG, _C.SEV_HIGH),
        "MEDIUM": (_C.SEV_MED_BG,  _C.SEV_MED),
        "LOW":    (_C.SEV_LOW_BG,  _C.SEV_LOW),
    }.get(severity or "", (_C.WHITE, _C.TXT_BLACK))


# ─────────────────────────────────────────────────────────────────────────────
# Markdown helpers
# ─────────────────────────────────────────────────────────────────────────────

def _md_table(headers: list[str], rows: list[list]) -> list[str]:
    """Produce a pipe-table block."""
    lines = ["| " + " | ".join(str(h) for h in headers) + " |"]
    lines.append("|" + "|".join("---" for _ in headers) + "|")
    for row in rows:
        lines.append("| " + " | ".join(str(c) if c is not None else "—" for c in row) + " |")
    return lines


def _clean_evidence(text: str, max_len: int = 180) -> str:
    """Strip asterisk noise and truncate evidence text for display."""
    cleaned = re.sub(r"\*{3,}", "", text).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "…"
    return cleaned


def _mud_type_label(mud_type) -> str:
    if hasattr(mud_type, "value"):
        return mud_type.value
    return str(mud_type)


# ─────────────────────────────────────────────────────────────────────────────
# Main exporter class
# ─────────────────────────────────────────────────────────────────────────────

class DDRExporter:
    """
    Exports a DDRReport to JSON, Markdown, and Excel.

    Parameters
    ----------
    output_dir : Path
        Directory where output files are written.
    """

    def __init__(self, output_dir: Path):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    # ─────────────────────────────────────────────────────────────────────────
    # Public API
    # ─────────────────────────────────────────────────────────────────────────

    def export_all(self, report: DDRReport, stem: str) -> dict[str, Path]:
        """
        Export all three formats.  Returns {format_name: Path}.
        Excel export is skipped gracefully if openpyxl is not installed.
        """
        paths: dict[str, Path] = {}
        paths["json"]     = self.export_json(report, stem)
        paths["markdown"] = self.export_markdown(report, stem)
        if _HAS_OPENPYXL:
            paths["excel"] = self.export_excel(report, stem)
        else:
            print("  [exporter] openpyxl not installed — Excel export skipped.")
        return paths

    # ─────────────────────────────────────────────────────────────────────────
    # JSON
    # ─────────────────────────────────────────────────────────────────────────

    def export_json(self, report: DDRReport, stem: str) -> Path:
        out = self.output_dir / f"{stem}.json"
        with open(out, "w", encoding="utf-8") as f:
            json.dump(report.to_flat_json(), f, indent=2, default=str, ensure_ascii=False)
        return out

    # ─────────────────────────────────────────────────────────────────────────
    # Markdown
    # ─────────────────────────────────────────────────────────────────────────

    def export_markdown(self, report: DDRReport, stem: str) -> Path:
        out = self.output_dir / f"{stem}.md"
        out.write_text(self._build_markdown(report), encoding="utf-8")
        return out

    def _build_markdown(self, report: DDRReport) -> str:
        h   = report.header
        b   = report.bit_data
        bha = report.bha
        m   = report.mud_checks
        tl  = report.time_log
        ops = report.operations_summary
        v   = report.validation
        ts  = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        rid = report.report_id or "N/A"
        well = h.well_name if h else "UNKNOWN"
        date = str(h.report_date) if h else "UNKNOWN"

        parts: list[str] = []

        # ── Title block ───────────────────────────────────────────────────────
        cov   = f"{v.extraction_coverage_pct}%" if v else "N/A"
        valid = "✅ Valid" if (v and v.is_valid) else "❌ Invalid"
        parts.append(f"# 🛢 Daily Drilling Report — {well}")
        parts.append(
            f"**Date:** {date} &nbsp;|&nbsp; "
            f"**Rig:** {h.rig_name if h else 'N/A'} &nbsp;|&nbsp; "
            f"**Day:** {h.day_number if h else '?'} &nbsp;|&nbsp; "
            f"**Report ID:** `{rid}`"
        )
        parts.append(
            f"*Extracted: {ts} &nbsp;|&nbsp; "
            f"Coverage: {cov} &nbsp;|&nbsp; {valid}*"
        )
        parts.append("")

        # ── 🚨 Alerts bar (HIGH only) ─────────────────────────────────────────
        highs = [r for r in report.risk_signals     if r.severity == "HIGH"] + \
                [f for f in report.compliance_flags if f.severity == "HIGH"]
        if highs:
            parts += ["---", "## 🚨 High-Severity Alerts", ""]
            for item in highs:
                if hasattr(item, "category"):          # RiskSignal
                    tag  = f"RISK/{item.category.value}"
                    desc = item.description
                    ev   = _clean_evidence(item.evidence_text, 120)
                else:                                   # ComplianceFlag
                    tag  = f"COMPLIANCE/{item.flag_type}"
                    desc = item.description
                    ev   = _clean_evidence(item.evidence_text, 120)
                parts.append(f"- 🔴 **[{tag}]** {desc}")
                parts.append(f"  > *Evidence:* {ev}")
            parts.append("")

        # ── 📊 Executive Snapshot ─────────────────────────────────────────────
        parts += ["---", "## 📊 Executive Snapshot", ""]
        if h:
            rows = [
                ["Well / Sidetrack", h.well_name],
                ["Report Date", date],
                ["Day #", h.day_number],
                ["Field", h.field_name or "—"],
                ["Supervisor", h.supervisor or "—"],
                ["Superintendent", h.superintendent or "—"],
                ["TMD / TVD", f"{_fmt(h.tmd_m, 'm')} / {_fmt(h.tvd_m, 'm')}"],
                ["Formation Top", f"{h.formation_top or '—'} @ {_fmt(h.formation_top_depth_m, ' m', 0)}"],
                ["**Daily Progress**", f"**{_fmt(h.daily_progress_m, ' m', 0)}**"],
                ["Rotating Hours", _fmt(h.rot_hours, " hr")],
                ["Day NPT", _fmt(h.day_drl_npt_hr, " hr")],
                ["Cum NPT", _fmt(h.cum_drl_npt_days, " days")],
                ["AFE", _fmt_kd(h.afe_kd)],
                ["Daily Cost", _fmt_kd(h.daily_cost_kd)],
                ["Cumulative Cost", _fmt_kd(h.cumulative_cost_kd)],
                ["Accident-Free Days", h.acc_free_days],
                ["Well Objective", h.well_objective or "—"],
                ["Incidents", h.incident_topics or "—"],
            ]
            parts += _md_table(["Field", "Value"], rows)
            parts.append("")

        # ── 📋 Operations Narrative ───────────────────────────────────────────
        parts += ["---", "## 📋 Operations Summary", ""]
        if ops:
            if ops.summary_24hr:
                parts += ["### 24-Hour Summary", "", ops.summary_24hr, ""]
            if ops.after_midnight_operations:
                parts += ["### After Midnight Operations", "", ops.after_midnight_operations, ""]
            if ops.current_operation:
                curr = ops.current_operation.split("\n")[0].strip()
                parts += ["### Current Operation", "", f"**{curr}**", ""]
            if ops.plan_next_24hr:
                parts += ["### Plan — Next 24 Hours", "", ops.plan_next_24hr, ""]

        # ── ⏱ Time Log ────────────────────────────────────────────────────────
        if tl and tl.entries:
            parts += ["---", "## ⏱ 24-Hour Time Log", ""]

            rows = []
            for e in tl.entries:
                sub_label = {"P": "Productive", "N": "NPT", "I": "ILT", "F": "Flat"}.get(
                    e.sub_code or "", e.sub_code or "?"
                )
                first_line = e.description.split("\n")[0][:55]
                rows.append([e.from_time, e.to_time, f"{e.duration_hr:.2f}",
                             e.phase, e.code, sub_label, first_line])

            parts += _md_table(
                ["From", "To", "Hrs", "Phase", "Code", "Sub", "Activity"],
                rows
            )
            npt_flag = " ⚠️" if (tl.npt_total_hr or 0) > 0 else ""
            parts += [
                "",
                f"**Total: {tl.total_hours} hr** &nbsp;|&nbsp; "
                f"Productive: {tl.productive_total_hr} hr &nbsp;|&nbsp; "
                f"NPT: {tl.npt_total_hr} hr{npt_flag}",
                "",
            ]

            parts += ["### Activity Detail", ""]
            for e in tl.entries:
                sub_label = {"P": "Productive", "N": "NPT", "I": "ILT", "F": "Flat"}.get(
                    e.sub_code or "", e.sub_code or "?"
                )
                parts.append(
                    f"**{e.from_time}–{e.to_time}** ({e.duration_hr:.2f} hr) "
                    f"| Code {e.code} | {sub_label} | {e.phase}"
                )
                for line in e.description.split("\n"):
                    s = line.strip()
                    if s:
                        parts.append(f"> {s}")
                depth_info = ""
                if e.depth_from_m is not None and e.depth_to_m is not None:
                    depth_info = f" | 📍 {e.depth_from_m}–{e.depth_to_m} m"
                bill_info = f" | Billed: {e.billable_to}" if e.billable_to else ""
                if depth_info or bill_info:
                    parts.append(f">{depth_info}{bill_info}")
                parts.append("")

        # ── 🔩 Bit Data ───────────────────────────────────────────────────────
        if b:
            parts += ["---", "## 🔩 Bit Data", ""]
            rows = [
                ["Bit # / Run",     f"{b.bit_number or '—'} / Run {b.bit_run_number or '—'}"],
                ["Size",            f"{_fmt(b.bit_size_in, chr(34), 3)}"],
                ["Manufacturer",    b.manufacturer or "—"],
                ["Type / IADC",     f"{b.bit_type or '—'} / {b.iadc_code or '—'}"],
                ["Serial #",        b.serial_number or "—"],
                ["Jets",            b.jets or "—"],
                ["TFA",             _fmt(b.tfa_in2, " in²", 3)],
                ["Depth In → Out",  f"{_fmt(b.depth_in_m, ' m', 1)} → {_fmt(b.depth_out_m, ' m', 1)}"],
                ["Cum Progress",    _fmt(b.cum_progress_m, " m", 1)],
                ["Cum Hours",       _fmt(b.cum_hours, " hr")],
                ["Cum ROP (WOC)",   _fmt(b.cum_rop_woc_m_hr, " m/hr")],
                ["WOB (min / max)", f"{_fmt(b.wob_min_tonne, ' t', 0)} / {_fmt(b.wob_max_tonne, ' t', 0)}"],
                ["RPM (min / max)", f"{b.rpm_min or '—'} / {b.rpm_max or '—'}"],
                ["HSI",             _fmt(b.hsi_hp_in2, " hp/in²")],
            ]
            parts += _md_table(["Parameter", "Value"], rows)
            parts.append("")

        # ── 🔧 BHA ────────────────────────────────────────────────────────────
        if bha and bha.components:
            parts += ["---", "## 🔧 Bottom Hole Assembly", ""]
            # Compute individual component lengths correctly
            # The BHA extractor positions are bottom-up; stated total is the full string
            rows = []
            for c in bha.components:
                rows.append([c.position, c.tool_type,
                             _fmt(c.od_in, '"', 3), c.quantity or 1,
                             _fmt(c.length_m, " m")])
            parts += _md_table(["Pos", "Tool", "OD (in)", "Qty", "Length (m)"], rows)

            computed_sum = sum(c.length_m for c in bha.components if c.length_m)
            parts += [
                "",
                f"**Stated Total BHA Length:** {_fmt(bha.total_bha_length_m, ' m')} &nbsp;|&nbsp; "
                f"Shock Sub: {'✅' if bha.shock_sub_present else '—'} &nbsp;|&nbsp; "
                f"Jar: {'✅' if bha.jar_present else '—'}",
                "",
            ]

        # ── 🧪 Mud Checks ─────────────────────────────────────────────────────
        if m:
            parts += ["---", "## 🧪 Mud Checks", ""]
            rows = [
                ["Mud Type",          _mud_type_label(m.mud_type)],
                ["Check Time",        m.check_time or "—"],
                ["Density",           _fmt(m.density_sg, " sg", 3)],
                ["ECD",               _fmt(m.ecd_sg, " sg", 3)],
                ["Fluid Temp",        _fmt(m.fl_temp_c, " °C", 1)],
                ["Funnel Viscosity",  _fmt(m.fun_vis_s_qt, " s/qt", 0)],
                ["PV",                _fmt(m.pv_cp, " cP", 0)],
                ["YP",                _fmt(m.yp_lbf_100ft2, " lbf/100ft²", 0)],
                ["Gel 10s / 10m",     f"{_fmt(m.gel_10s_lbf_100ft2, '', 0)} / {_fmt(m.gel_10m_lbf_100ft2, ' lbf/100ft²', 0)}"],
                ["API Fluid Loss",    _fmt(m.api_fl_cc_30min, " cc/30min", 1)],
                ["HPHT Fluid Loss",   _fmt(m.hpht_fl_cc_30min, " cc/30min", 1)],
                ["ES",                _fmt(m.es_volts, " V", 0)],
                ["Oil / H₂O",         f"{_fmt(m.oil_pct, '%', 0)} / {_fmt(m.h2o_pct, '%', 0)}"],
                ["LGS / HGS",         f"{_fmt(m.lgs_pct, '%', 2)} / {_fmt(m.hgs_pct, '%', 2)}"],
                ["K⁺",                _fmt(m.k_plus_g_l, " g/L", 1)],
                ["Ca²⁺",              _fmt(m.ca_plus_g_l, " g/L", 0)],
                ["MBT",               _fmt(m.mbt_kg_m3, " kg/m³", 1)],
                ["KCl",               _fmt(m.kcl_ppm, " ppm", 0)],
            ]
            parts += _md_table(["Parameter", "Value"], rows)
            parts.append("")

        # ── 🪨 Geology ────────────────────────────────────────────────────────
        if report.geology:
            parts += ["---", "## 🪨 Daily Geology", ""]
            rows = [[g.depth_from_m, g.depth_to_m, g.formation or "—",
                     _fmt(g.wc_percent, "%", 2), _fmt(g.woc_percent, "%", 2)]
                    for g in report.geology]
            parts += _md_table(["From (m)", "To (m)", "Formation", "W.C (%)", "W.O.C (%)"], rows)
            parts.append("")

        # ── 📐 Survey ─────────────────────────────────────────────────────────
        if report.surveys:
            parts += ["---", "## 📐 Survey Data", ""]
            rows = [[s.md_m, s.inc_deg, s.azi_deg, s.tvd_m,
                     s.ns_m, s.ew_m, s.dls_deg_30m] for s in report.surveys]
            parts += _md_table(
                ["MD (m)", "Inc (°)", "Azi (°)", "TVD (m)", "N/S (m)", "E/W (m)", "DLS (°/30m)"],
                rows
            )
            parts.append("")

        # ── 🧴 Mud Chemicals ──────────────────────────────────────────────────
        if report.mud_chemicals:
            parts += ["---", "## 🧴 Mud Chemical Usage", ""]
            rows = [[c.chemical_name, c.units or "—",
                     _fmt(c.used, "", 3), _fmt(c.on_location, "", 3)]
                    for c in report.mud_chemicals]
            parts += _md_table(["Chemical", "Unit", "Used Today", "On Location"], rows)
            parts.append("")

        # ── ⚠️ Risk Signals ───────────────────────────────────────────────────
        if report.risk_signals:
            parts += ["---", "## ⚠️ Risk Signals", ""]
            sorted_risks = sorted(
                report.risk_signals,
                key=lambda x: {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(x.severity or "LOW", 3)
            )
            for r in sorted_risks:
                emoji = {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🟢"}.get(r.severity or "", "⚪")
                parts += [
                    f"### {emoji} {r.risk_id}",
                    f"**Category:** {r.category.value} &nbsp;|&nbsp; "
                    f"**Severity:** {r.severity} &nbsp;|&nbsp; "
                    f"**Status:** {r.status} &nbsp;|&nbsp; "
                    f"**Confidence:** {r.confidence:.0%}",
                    "",
                    f"**{r.description}**",
                    "",
                    f"> *Evidence:* {_clean_evidence(r.evidence_text)}",
                    "",
                ]
                if r.mitigation_taken:
                    parts.append(f"✅ **Mitigation taken:** {r.mitigation_taken}")
                if r.mitigation_recommended:
                    parts.append(f"🔧 **Recommended action:** {r.mitigation_recommended}")
                if r.responsible_party:
                    parts.append(f"👤 **Responsible:** {r.responsible_party}")
                parts.append("")

        # ── 📋 Compliance Flags ───────────────────────────────────────────────
        if report.compliance_flags:
            parts += ["---", "## 📋 Compliance Flags", ""]
            sorted_flags = sorted(
                report.compliance_flags,
                key=lambda x: {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(x.severity or "LOW", 3)
            )
            for f in sorted_flags:
                emoji = {"HIGH": "🔴", "MEDIUM": "🟡", "LOW": "🟢"}.get(f.severity or "", "⚪")
                parts += [
                    f"### {emoji} {f.flag_id}",
                    f"**Type:** {f.flag_type} &nbsp;|&nbsp; "
                    f"**Severity:** {f.severity} &nbsp;|&nbsp; "
                    f"**Confidence:** {f.confidence:.0%}",
                    "",
                    f"**{f.description}**",
                    "",
                    f"> *Evidence:* {_clean_evidence(f.evidence_text)}",
                    "",
                ]

        # ── ✅ Validation ─────────────────────────────────────────────────────
        parts += ["---", "## ✅ Validation", ""]
        if v:
            status = "✅ VALID" if v.is_valid else "❌ INVALID"
            review = "⚠️ YES — escalated for human review" if v.human_review_required else "No"
            parts += _md_table(
                ["Check", "Result"],
                [
                    ["Status",        status],
                    ["Coverage",      f"{v.extraction_coverage_pct}%"],
                    ["Errors",        len(v.errors)],
                    ["Warnings",      len(v.warnings)],
                    ["Human Review",  review],
                ]
            )
            parts.append("")
            if v.errors:
                parts += ["**Errors:**", ""]
                for e in v.errors:
                    parts.append(f"- ❌ `{e.rule}` — {e.message}")
                parts.append("")
            if v.warnings:
                parts += ["**Warnings:**", ""]
                for w in v.warnings:
                    parts.append(f"- ⚠️ `{w.rule}` — {w.message}")
                parts.append("")

        # ── 📝 Remarks / Requirements ─────────────────────────────────────────
        if ops and ops.remarks:
            raw = ops.remarks
            # Strip the AI OPERATIONAL SUMMARY block from remarks for cleanliness
            raw = re.sub(r"=== AI OPERATIONAL SUMMARY ===.*", "", raw, flags=re.DOTALL).strip()
            if raw:
                parts += ["---", "## 📝 Remarks & Requirements", ""]
                for line in raw.split("\n"):
                    s = line.strip()
                    if not s or s in ("OpenWells Printed:", "") or re.match(r"^-{3,}$", s):
                        continue
                    if s.startswith("*"):
                        parts.append(f"- {s.lstrip('* ').strip()}")
                    elif re.match(r"^\*{5,}", s):
                        # Section divider — convert to heading
                        heading = re.sub(r"\*+", "", s).strip()
                        if heading:
                            parts += ["", f"**{heading}**", ""]
                    else:
                        parts.append(s)
                parts.append("")

        # ── Footer ────────────────────────────────────────────────────────────
        parts += [
            "---",
            f"*Generated by DDR Extraction & Insight System &nbsp;|&nbsp; {ts}*",
            "",
        ]

        return "\n".join(parts)

    # ─────────────────────────────────────────────────────────────────────────
    # Excel
    # ─────────────────────────────────────────────────────────────────────────

    def export_excel(self, report: DDRReport, stem: str) -> Path:
        """Build a multi-sheet Excel workbook and return the output path."""
        if not _HAS_OPENPYXL:
            raise ImportError("openpyxl is required for Excel export: pip install openpyxl")

        wb = Workbook()
        wb.remove(wb.active)   # remove default blank sheet

        self._sheet_summary(wb, report)
        self._sheet_time_log(wb, report)
        self._sheet_bit_bha(wb, report)
        self._sheet_mud_checks(wb, report)
        self._sheet_geology(wb, report)
        self._sheet_risks(wb, report)
        self._sheet_chemicals(wb, report)
        self._sheet_personnel(wb, report)
        self._sheet_raw_json(wb, report)

        out = self.output_dir / f"{stem}.xlsx"
        wb.save(out)
        return out

    # ── Sheet 1: Summary ──────────────────────────────────────────────────────

    def _sheet_summary(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Summary")
        h  = report.header
        v  = report.validation
        ws.column_dimensions["A"].width = 28
        ws.column_dimensions["B"].width = 35
        ws.column_dimensions["C"].width = 20
        ws.column_dimensions["D"].width = 25

        # Title banner
        ws.merge_cells("A1:D1")
        title = ws["A1"]
        title.value     = f"Daily Drilling Report — {h.well_name if h else 'UNKNOWN'}"
        title.font      = _font(bold=True, color=_C.TXT_WHITE, size=14)
        title.fill      = _fill(_C.SONATRACH_GREEN)
        title.alignment = _align("center")
        ws.row_dimensions[1].height = 28

        # Subtitle
        ws.merge_cells("A2:D2")
        sub = ws["A2"]
        sub.value     = (f"Date: {h.report_date if h else '—'}  |  "
                         f"Rig: {h.rig_name if h else '—'}  |  "
                         f"Day: {h.day_number if h else '—'}  |  "
                         f"Report ID: {report.report_id or '—'}")
        sub.font      = _font(italic=True, color=_C.TXT_WHITE, size=10)
        sub.fill      = _fill(_C.SONATRACH_GOLD)
        sub.alignment = _align("center")

        row = 4

        # ── Left column: Well & Cost KPIs ──
        left_kpis = []
        if h:
            left_kpis = [
                ("Well / Sidetrack",   h.well_name),
                ("Field",              h.field_name or "—"),
                ("Supervisor",         h.supervisor or "—"),
                ("Superintendent",     h.superintendent or "—"),
                ("TMD",                f"{_fmt(h.tmd_m, ' m', 1)}"),
                ("TVD",                f"{_fmt(h.tvd_m, ' m', 2)}"),
                ("Formation Top",      f"{h.formation_top or '—'} @ {_fmt(h.formation_top_depth_m, ' m', 0)}"),
                ("Daily Progress",     f"{_fmt(h.daily_progress_m, ' m', 0)}"),
                ("Rotating Hours",     f"{_fmt(h.rot_hours, ' hr', 2)}"),
                ("Day NPT",            f"{_fmt(h.day_drl_npt_hr, ' hr', 2)}"),
                ("Cumulative NPT",     f"{_fmt(h.cum_drl_npt_days, ' days', 2)}"),
                ("Accident-Free Days", str(h.acc_free_days or "—")),
                ("AFE",                _fmt_kd(h.afe_kd)),
                ("Daily Cost",         _fmt_kd(h.daily_cost_kd)),
                ("Cumulative Cost",    _fmt_kd(h.cumulative_cost_kd)),
                ("Well Objective",     h.well_objective or "—"),
                ("Incidents",          h.incident_topics or "—"),
            ]

        _section_title(ws, row, "WELL INFORMATION", 2, _C.HDR_DARK)
        row += 1
        for i, (label, val) in enumerate(left_kpis):
            bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
            _write_row(ws, row, [label, val], fill_color=bg)
            ws.cell(row=row, column=1).font = _font(bold=True)
            row += 1

        # ── Right column: Validation & Risk summary ──
        v_row = 4
        _section_title(ws, v_row, "VALIDATION STATUS", 2, _C.HDR_DARK)
        v_row += 1

        if v:
            val_rows = [
                ("Status",        "✅ VALID" if v.is_valid else "❌ INVALID"),
                ("Coverage",      f"{v.extraction_coverage_pct}%"),
                ("Errors",        str(len(v.errors))),
                ("Warnings",      str(len(v.warnings))),
                ("Human Review",  "YES ⚠️" if v.human_review_required else "No"),
            ]
            for i, (label, val) in enumerate(val_rows):
                bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
                lbl_cell = ws.cell(row=v_row, column=3, value=label)
                val_cell = ws.cell(row=v_row, column=4, value=val)
                lbl_cell.fill  = _fill(bg)
                val_cell.fill  = _fill(bg)
                lbl_cell.font  = _font(bold=True)
                lbl_cell.border = _border_thin()
                val_cell.border = _border_thin()
                v_row += 1

        v_row += 1
        _section_title(ws, v_row, "RISK & COMPLIANCE SUMMARY", 2, _C.HDR_DARK)
        ws.merge_cells(start_row=v_row, start_column=3, end_row=v_row, end_column=4)
        v_row += 1

        risk_summary = [
            ("Risk Signals (total)", len(report.risk_signals)),
            ("  HIGH",  sum(1 for r in report.risk_signals if r.severity == "HIGH")),
            ("  MEDIUM", sum(1 for r in report.risk_signals if r.severity == "MEDIUM")),
            ("  LOW",   sum(1 for r in report.risk_signals if r.severity == "LOW")),
            ("Compliance Flags (total)", len(report.compliance_flags)),
            ("  HIGH",  sum(1 for f in report.compliance_flags if f.severity == "HIGH")),
            ("  MEDIUM", sum(1 for f in report.compliance_flags if f.severity == "MEDIUM")),
            ("  LOW",   sum(1 for f in report.compliance_flags if f.severity == "LOW")),
        ]
        for i, (label, val) in enumerate(risk_summary):
            bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
            lbl = ws.cell(row=v_row, column=3, value=label)
            num = ws.cell(row=v_row, column=4, value=val)
            lbl.fill  = _fill(bg); num.fill  = _fill(bg)
            lbl.font  = _font(bold="total" in label.lower())
            num.font  = _font(bold="total" in label.lower())
            lbl.border = _border_thin(); num.border = _border_thin()
            v_row += 1

    # ── Sheet 2: Time Log ─────────────────────────────────────────────────────

    def _sheet_time_log(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Time Log")
        tl = report.time_log
        _set_col_widths(ws, [10, 10, 8, 10, 8, 14, 70, 14, 8, 12, 16])

        _section_title(ws, 1, "24-HOUR TIME LOG", 11, _C.SONATRACH_GREEN)
        ws.row_dimensions[1].height = 22

        if not tl or not tl.entries:
            ws.cell(row=2, column=1, value="No time log data available.")
            return

        headers = ["From", "To", "Hrs", "Phase", "Code", "Sub-Code",
                   "Description", "Depth From–To (m)", "NPT hr", "Billed To", "Evidence Page"]
        _write_header_row(ws, 2, headers, _C.HDR_DARK)

        SUB_COLORS = {"P": _C.SUB_P, "N": _C.SUB_N, "I": _C.SUB_I, "F": _C.SUB_F}
        SUB_LABELS = {"P": "Productive", "N": "NPT", "I": "ILT", "F": "Flat Time"}

        for i, e in enumerate(tl.entries):
            row = i + 3
            bg  = SUB_COLORS.get(e.sub_code or "", _C.WHITE)
            depth_str = (f"{e.depth_from_m}–{e.depth_to_m} m"
                         if e.depth_from_m is not None else "—")
            ev_page = e.evidence.page_number if e.evidence else "—"
            sub_label = SUB_LABELS.get(e.sub_code or "", e.sub_code or "—")

            vals = [
                e.from_time, e.to_time, e.duration_hr, e.phase, e.code,
                sub_label, e.description, depth_str,
                e.npt_hours or 0.0, e.billable_to or "—", ev_page,
            ]
            _write_row(ws, row, vals, fill_color=bg, wrap=True)
            ws.row_dimensions[row].height = max(
                30, min(120, 15 * len(e.description.split("\n")))
            )

        # Totals row
        tot_row = len(tl.entries) + 3
        ws.cell(row=tot_row, column=1, value="TOTAL").font = _font(bold=True)
        ws.cell(row=tot_row, column=3, value=tl.total_hours).font = _font(bold=True)
        ws.cell(row=tot_row, column=9, value=tl.npt_total_hr).font = _font(bold=True)
        for col in range(1, 12):
            ws.cell(row=tot_row, column=col).fill = _fill(_C.HDR_LIGHT)
            ws.cell(row=tot_row, column=col).border = _border_thin()

        ws.freeze_panes = "A3"

    # ── Sheet 3: Bit & BHA ────────────────────────────────────────────────────

    def _sheet_bit_bha(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Bit & BHA")
        b   = report.bit_data
        bha = report.bha

        _section_title(ws, 1, "BIT DATA", 4, _C.SONATRACH_GREEN)
        ws.merge_cells("A1:D1")
        ws.column_dimensions["A"].width = 22
        ws.column_dimensions["B"].width = 22
        ws.column_dimensions["C"].width = 22
        ws.column_dimensions["D"].width = 22

        row = 2
        if b:
            _write_header_row(ws, row, ["Parameter", "Value", "Parameter", "Value"],
                              _C.HDR_DARK)
            row += 1
            left_right = [
                ("Bit # / Run",     f"{b.bit_number or '—'} / Run {b.bit_run_number or '—'}",
                 "Depth In",        f"{_fmt(b.depth_in_m, ' m', 1)}"),
                ("Size",            f"{_fmt(b.bit_size_in, chr(34), 3)}",
                 "Depth Out",       f"{_fmt(b.depth_out_m, ' m', 1)}"),
                ("Manufacturer",    b.manufacturer or "—",
                 "Cum Progress",    f"{_fmt(b.cum_progress_m, ' m', 1)}"),
                ("Type",            b.bit_type or "—",
                 "Cum Hours",       f"{_fmt(b.cum_hours, ' hr')}"),
                ("IADC Code",       b.iadc_code or "—",
                 "Cum ROP (WOC)",   f"{_fmt(b.cum_rop_woc_m_hr, ' m/hr')}"),
                ("Serial #",        b.serial_number or "—",
                 "WOB (min/max)",   f"{_fmt(b.wob_min_tonne, 't', 0)} / {_fmt(b.wob_max_tonne, 't', 0)}"),
                ("Jets",            b.jets or "—",
                 "RPM (min/max)",   f"{b.rpm_min or '—'} / {b.rpm_max or '—'}"),
                ("TFA",             f"{_fmt(b.tfa_in2, ' in²', 3)}",
                 "HSI",             f"{_fmt(b.hsi_hp_in2, ' hp/in²')}"),
            ]
            for i, (l1, v1, l2, v2) in enumerate(left_right):
                bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
                for col, val in enumerate([l1, v1, l2, v2], start=1):
                    cell = ws.cell(row=row, column=col, value=val)
                    cell.fill   = _fill(bg)
                    cell.border = _border_thin()
                    if col in (1, 3):
                        cell.font = _font(bold=True)
                row += 1

        row += 1
        _section_title(ws, row, "BOTTOM HOLE ASSEMBLY", 4, _C.SONATRACH_GREEN)
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
        row += 1

        if bha and bha.components:
            _write_header_row(ws, row, ["Position", "Tool Type", "OD (in)", "Length (m)"],
                              _C.HDR_DARK)
            row += 1
            for i, c in enumerate(bha.components):
                bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
                _write_row(ws, row, [c.position, c.tool_type,
                                     c.od_in, c.length_m], fill_color=bg)
                row += 1
            # Totals
            ws.cell(row=row, column=1, value="STATED TOTAL").font = _font(bold=True)
            ws.cell(row=row, column=4, value=bha.total_bha_length_m).font = _font(bold=True)
            for col in range(1, 5):
                ws.cell(row=row, column=col).fill   = _fill(_C.HDR_LIGHT)
                ws.cell(row=row, column=col).border = _border_thin()
            row += 1
            ws.cell(row=row, column=1, value="Shock Sub").font = _font(bold=True)
            ws.cell(row=row, column=2, value="✅" if bha.shock_sub_present else "—")
            ws.cell(row=row, column=3, value="Jar")
            ws.cell(row=row, column=4, value="✅" if bha.jar_present else "—")

    # ── Sheet 4: Mud Checks ───────────────────────────────────────────────────

    def _sheet_mud_checks(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Mud Checks")
        m  = report.mud_checks
        ws.column_dimensions["A"].width = 26
        ws.column_dimensions["B"].width = 20
        ws.column_dimensions["C"].width = 26
        ws.column_dimensions["D"].width = 20

        _section_title(ws, 1, "MUD CHECKS", 4, _C.SONATRACH_GREEN)
        ws.merge_cells("A1:D1")

        if not m:
            ws.cell(row=2, column=1, value="No mud check data available.")
            return

        _write_header_row(ws, 2, ["Parameter", "Value", "Parameter", "Value"], _C.HDR_DARK)

        pairs = [
            ("Mud Type",         _mud_type_label(m.mud_type),
             "ES (Volts)",       _fmt(m.es_volts, " V", 0)),
            ("Check Time",       m.check_time or "—",
             "Oil / H₂O",       f"{_fmt(m.oil_pct, '%', 0)} / {_fmt(m.h2o_pct, '%', 0)}"),
            ("Density",          _fmt(m.density_sg, " sg", 3),
             "LGS / HGS",       f"{_fmt(m.lgs_pct, '%', 2)} / {_fmt(m.hgs_pct, '%', 2)}"),
            ("ECD",              _fmt(m.ecd_sg, " sg", 3),
             "K⁺",              _fmt(m.k_plus_g_l, " g/L", 1)),
            ("Fluid Temp",       _fmt(m.fl_temp_c, " °C", 1),
             "Ca²⁺",            _fmt(m.ca_plus_g_l, " g/L", 0)),
            ("Funnel Viscosity", _fmt(m.fun_vis_s_qt, " s/qt", 0),
             "MBT",             _fmt(m.mbt_kg_m3, " kg/m³", 1)),
            ("PV",               _fmt(m.pv_cp, " cP", 0),
             "KCl",             _fmt(m.kcl_ppm, " ppm", 0)),
            ("YP",               _fmt(m.yp_lbf_100ft2, " lbf/100ft²", 0),
             "Pf",              _fmt(m.pf_cc, " cc", 2)),
            ("Gel 10s",          _fmt(m.gel_10s_lbf_100ft2, " lbf/100ft²", 0),
             "Mf",              _fmt(m.mf_cc, " cc", 2)),
            ("Gel 10m",          _fmt(m.gel_10m_lbf_100ft2, " lbf/100ft²", 0),
             "Pm",              _fmt(m.pm_cc, " cc", 2)),
            ("API FL",           _fmt(m.api_fl_cc_30min, " cc/30min", 1),
             "pH",              _fmt(m.ph, "", 1)),
            ("HPHT FL",          _fmt(m.hpht_fl_cc_30min, " cc/30min", 1),
             "CaCl₂",          _fmt(m.cacl2_mg_l_mg_l, " mg/L", 1)),
        ]
        for i, (l1, v1, l2, v2) in enumerate(pairs):
            bg  = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
            row = i + 3
            for col, val in enumerate([l1, v1, l2, v2], start=1):
                cell = ws.cell(row=row, column=col, value=val)
                cell.fill   = _fill(bg)
                cell.border = _border_thin()
                if col in (1, 3):
                    cell.font = _font(bold=True)

    # ── Sheet 5: Geology ──────────────────────────────────────────────────────

    def _sheet_geology(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Geology")
        _set_col_widths(ws, [14, 14, 20, 14, 14, 40])
        _section_title(ws, 1, "DAILY GEOLOGY DATA", 6, _C.SONATRACH_GREEN)
        ws.merge_cells("A1:F1")
        _write_header_row(ws, 2,
            ["From (m)", "To (m)", "Formation", "W.C (%)", "W.O.C (%)", "Lithology"],
            _C.HDR_DARK)
        for i, g in enumerate(report.geology):
            bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
            _write_row(ws, i + 3, [
                g.depth_from_m, g.depth_to_m, g.formation or "—",
                g.wc_percent, g.woc_percent, g.lithology_description or "—"
            ], fill_color=bg)

    # ── Sheet 6: Risks & Compliance ───────────────────────────────────────────

    def _sheet_risks(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Risk & Compliance")
        _set_col_widths(ws, [28, 14, 10, 55, 55, 40, 40, 14, 14])
        _section_title(ws, 1, "RISK SIGNALS", 9, _C.SONATRACH_GREEN)
        ws.merge_cells("A1:I1")

        _write_header_row(ws, 2,
            ["Risk ID", "Category", "Severity", "Description",
             "Evidence Text", "Mitigation Taken", "Recommended Action",
             "Status", "Confidence"],
            _C.HDR_DARK)

        sorted_risks = sorted(
            report.risk_signals,
            key=lambda x: {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(x.severity or "LOW", 3)
        )
        for i, r in enumerate(sorted_risks):
            row    = i + 3
            bg, fc = _sev_colors(r.severity)
            vals   = [
                r.risk_id, r.category.value, r.severity,
                r.description,
                _clean_evidence(r.evidence_text, 300),
                r.mitigation_taken or "—",
                r.mitigation_recommended or "—",
                r.status or "OPEN",
                f"{r.confidence:.0%}",
            ]
            for col, val in enumerate(vals, start=1):
                cell = ws.cell(row=row, column=col, value=val)
                cell.fill      = _fill(bg)
                cell.border    = _border_thin()
                cell.alignment = _align(wrap=True)
                if col == 3:   # severity column gets coloured font
                    cell.font = _font(bold=True, color=fc)
            ws.row_dimensions[row].height = 45

        # Compliance flags section
        flags_start = len(sorted_risks) + 4
        _section_title(ws, flags_start, "COMPLIANCE FLAGS", 9, _C.HDR_DARK)
        ws.merge_cells(
            start_row=flags_start, start_column=1,
            end_row=flags_start, end_column=9
        )
        _write_header_row(ws, flags_start + 1,
            ["Flag ID", "Flag Type", "Severity", "Description",
             "Evidence Text", "—", "—", "—", "Confidence"],
            _C.HDR_MID)

        sorted_flags = sorted(
            report.compliance_flags,
            key=lambda x: {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(x.severity or "LOW", 3)
        )
        for i, f in enumerate(sorted_flags):
            row    = flags_start + 2 + i
            bg, fc = _sev_colors(f.severity)
            vals   = [
                f.flag_id, f.flag_type, f.severity,
                f.description,
                _clean_evidence(f.evidence_text, 300),
                "—", "—", "—",
                f"{f.confidence:.0%}",
            ]
            for col, val in enumerate(vals, start=1):
                cell = ws.cell(row=row, column=col, value=val)
                cell.fill      = _fill(bg)
                cell.border    = _border_thin()
                cell.alignment = _align(wrap=True)
                if col == 3:
                    cell.font = _font(bold=True, color=fc)
            ws.row_dimensions[row].height = 45

        ws.freeze_panes = "A3"

    # ── Sheet 7: Chemicals ────────────────────────────────────────────────────

    def _sheet_chemicals(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Chemicals")
        _set_col_widths(ws, [30, 10, 14, 14, 14])
        _section_title(ws, 1, "MUD CHEMICAL USAGE", 5, _C.SONATRACH_GREEN)
        ws.merge_cells("A1:E1")
        _write_header_row(ws, 2,
            ["Chemical", "Unit", "Received", "Used Today", "On Location"],
            _C.HDR_DARK)
        for i, c in enumerate(report.mud_chemicals):
            bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
            _write_row(ws, i + 3, [
                c.chemical_name, c.units or "—",
                c.received or "—", c.used or "—", c.on_location or "—"
            ], fill_color=bg)

    # ── Sheet 8: Personnel ────────────────────────────────────────────────────

    def _sheet_personnel(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Personnel")
        _set_col_widths(ws, [35, 8, 8, 50])
        _section_title(ws, 1, "PERSONNEL ON SITE", 4, _C.SONATRACH_GREEN)
        ws.merge_cells("A1:D1")
        _write_header_row(ws, 2, ["Company / Role", "Count", "Hours", "Names"],
                          _C.HDR_DARK)
        for i, p in enumerate(report.personnel):
            bg = _C.ROW_ALT if i % 2 == 0 else _C.WHITE
            _write_row(ws, i + 3, [
                p.company, p.count or "—", p.hours or "—", p.names or "—"
            ], fill_color=bg, wrap=True)
            ws.row_dimensions[i + 3].height = 20

    # ── Sheet 9: Raw JSON ─────────────────────────────────────────────────────

    def _sheet_raw_json(self, wb: Workbook, report: DDRReport) -> None:
        ws = wb.create_sheet("Raw JSON")
        ws.column_dimensions["A"].width = 120
        ws.cell(row=1, column=1,
                value="Full extracted DDR data (JSON) — for audit trail only").font = \
            _font(bold=True, color=_C.TXT_WHITE)
        ws.cell(row=1, column=1).fill = _fill(_C.HDR_DARK)

        raw = json.dumps(report.to_flat_json(), indent=2, default=str, ensure_ascii=False)
        # Split into lines so Excel can display the JSON in rows
        for i, line in enumerate(raw.split("\n"), start=2):
            cell = ws.cell(row=i, column=1, value=line)
            cell.font = Font(name="Courier New", size=9)
            cell.alignment = _align(wrap=False)


# ─────────────────────────────────────────────────────────────────────────────
# CLI smoke-test
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    import traceback
    import glob
    sys.path.insert(0, str(Path(__file__).parent))

    from extractor import DDRExtractor

    # ── Optional agents (require Ollama running locally) ──────────────────────
    _HAS_AGENTS = False
    _OLLAMA_WARNED = False
    try:
        from agents import VerificationAgent, InsightAgent, load_page_texts
        _HAS_AGENTS = True
    except Exception:
        pass   # Ollama not available — skip agent steps, still export

    # ── CLI argument parsing ───────────────────────────────────────────────────
    if len(sys.argv) < 2:
        print("Usage: python exporter.py <pdf_path_or_folder> [output_dir]")
        print("       pdf_path_or_folder : single .pdf/.PDF file OR a folder")
        print("                           (folder mode processes all PDFs inside)")
        print("       output_dir         : where to write outputs (default: ./results)")
        sys.exit(0)

    src_arg = sys.argv[1]
    out_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("./results")

    # ── Resolve source — single file or folder ────────────────────────────────
    src_path = Path(src_arg)
    if not src_path.exists():
        print(f"\n[ERROR] Path not found: {src_path}")
        print("  Check that the file/folder exists and the path has no typos.")
        print("  Tip: if the path contains spaces, wrap it in double quotes.")
        sys.exit(1)

    if src_path.is_dir():
        pdf_files = sorted(src_path.glob("**/*.pdf")) + sorted(src_path.glob("**/*.PDF"))
        pdf_files = list(dict.fromkeys(pdf_files))  # deduplicate
        if not pdf_files:
            print(f"[ERROR] No PDF files found under: {src_path}")
            sys.exit(1)
    else:
        pdf_files = [src_path]

    out_dir.mkdir(parents=True, exist_ok=True)

    # ── Process each file ─────────────────────────────────────────────────────
    total   = len(pdf_files)
    success = 0
    failed  = []

    for file_idx, pdf_path in enumerate(pdf_files, start=1):
        prefix = f"[{file_idx}/{total}]"
        print(f"\n{prefix} {pdf_path.name}")
        print(f"  Source : {pdf_path}")
        print(f"  Output : {out_dir}")

        try:
            # Step 1 — Extract
            print(f"  {prefix} Extracting…", end="", flush=True)
            report = DDRExtractor(pdf_path).extract()
            cov    = report.validation.extraction_coverage_pct if report.validation else "?"
            print(f"  OK  (coverage={cov}%, valid={report.validation.is_valid if report.validation else '?'})")

            if report.validation and report.validation.errors:
                for err in report.validation.errors:
                    print(f"    ⚠  {err.rule}: {err.message}")

            # Step 2 — Verify (optional — needs Ollama + model pulled)
            if _HAS_AGENTS:
                try:
                    print(f"  {prefix} Verifying…", end="", flush=True)
                    page_texts = load_page_texts(pdf_path)
                    report = VerificationAgent(page_texts, source_file=str(pdf_path)).run(report)
                    print("  OK")
                except Exception as agent_err:
                    err_s = str(agent_err)
                    if "404" in err_s or "model" in err_s.lower():
                        if not _OLLAMA_WARNED:
                            print(f"\n  NOTE: Ollama model not found. Run: ollama pull llama3")
                            print(f"        Skipping AI verification for all files.")
                            globals()["_OLLAMA_WARNED"] = True
                        else:
                            print(f"  SKIP (model not found)")
                    else:
                        print(f"  SKIP ({agent_err})")
            else:
                print(f"  {prefix} Verifying… SKIP (Ollama not available)")

            # Step 3 — Export
            print(f"  {prefix} Exporting…", end="", flush=True)
            exp   = DDRExporter(output_dir=out_dir)
            stem  = report.report_id or pdf_path.stem
            paths = exp.export_all(report, stem)
            print("  OK")

            for fmt, fpath in paths.items():
                size_kb = fpath.stat().st_size / 1024
                print(f"    ✓ {fmt.upper():10s} → {fpath.name}  ({size_kb:.1f} KB)")

            success += 1

        except Exception as exc:
            print(f"  FAILED: {exc}")
            if "--debug" in sys.argv:
                traceback.print_exc()
            failed.append((pdf_path.name, str(exc)))

    # ── Summary ───────────────────────────────────────────────────────────────
    print("\n" + "=" * 60)
    print(f"  DONE  {success}/{total} files exported to: {out_dir}")
    if failed:
        print(f"  FAILED ({len(failed)}):")
        for name, reason in failed:
            print(f"    ✗ {name}: {reason}")
    print("=" * 60)
    sys.exit(0 if not failed else 1)
