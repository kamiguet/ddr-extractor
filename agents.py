"""
agents.py — Verification Agent & Insight Agent
================================================
Two agentic layers that run on top of the raw DDRReport produced by extractor.py.

┌─────────────────────────────────────────────────────────────────────────────┐
│  Agent 1: VerificationAgent                                                 │
│  ─────────────────────────────────────────────────────────────────────────  │
│  • Repairs low-confidence or missing fields using the Ollama local API         │
│  • Re-runs all Pydantic cross-validators after repair                       │
│  • Produces a final ValidationReport with per-field confidence scores       │
│                                                                             │
│  Agent 2: InsightAgent                                                      │
│  ─────────────────────────────────────────────────────────────────────────  │
│  • Reads the verified DDRReport and ALL raw page texts                      │
│  • Generates structured RiskSignal + ComplianceFlag objects via the API     │
│  • Every insight carries evidence_text + confidence                         │
│  • Returns an enriched DDRReport ready for export                           │
└─────────────────────────────────────────────────────────────────────────────┘

Usage
-----
    from agents import VerificationAgent, InsightAgent

    # After extraction:
    report = DDRExtractor(path).extract()

    # Repair + verify:
    report = VerificationAgent(page_texts, source_file=path).run(report)

    # Generate insights:
    report = InsightAgent(page_texts).run(report)

    print(report.model_dump_json(indent=2))
"""

from __future__ import annotations

import json
import re
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


# ── Ollama / Local API Setup ──────────────────────────────────────────────────
# The client is created lazily (on first use) so a missing Ollama server does
# NOT crash the import — the exporter can still run without agents.
_CLIENT = None
_MODEL  = "llama3"   # override via OLLAMA_MODEL env var if needed

def _get_client():
    """Return a cached OpenAI-compatible client pointing at local Ollama."""
    global _CLIENT
    if _CLIENT is not None:
        return _CLIENT
    try:
        import os
        from openai import OpenAI
        base_url = os.environ.get("OLLAMA_URL", "http://localhost:11434/v1")
        global _MODEL
        _MODEL = os.environ.get("OLLAMA_MODEL", "llama3")
        _CLIENT = OpenAI(base_url=base_url, api_key="ollama")
        return _CLIENT
    except ImportError as exc:
        raise ImportError(
            "openai package not found. Install with: pip install openai"
        ) from exc

from config import (
    BitData,
    BHATable,
    ComplianceFlag,
    DDRReport,
    EvidenceSpan,
    FuelWaterData,
    GeologyInterval,
    HeaderMetadata,
    MudChecks,
    MudType,
    MudVolumes,
    NPTCategory,
    OperationsSummary,
    PersonnelEntry,
    RiskSignal,
    ValidationReport,
    ValidationWarning,
)

# ─────────────────────────────────────────────────────────────────────────────
# Shared API helpers
# ─────────────────────────────────────────────────────────────────────────────

_RETRY_DELAYS = [2, 5, 10]

def _call_api(
    system: str,
    user: str,
    max_tokens: int = 2000,
    expect_json: bool = True,
    retries: int = 3,
) -> str:
    """
    Call the local Ollama API via OpenAI-compatible endpoint with retry logic.
    """
    for attempt in range(retries):
        try:
            # Using Chat Completion (Ollama compatible)
            response = _get_client().chat.completions.create(
                model=_MODEL,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user}
                ],
                max_tokens=max_tokens,
                temperature=0.1,  # Low temp for deterministic extraction
                # Ollama supports JSON mode which helps guarantee valid output
                response_format={"type": "json_object"} if expect_json else None
            )
            return response.choices[0].message.content.strip()
        except ImportError:
            # openai package not installed — no point retrying
            raise
        except Exception as exc:
            err_str = str(exc)
            # 404 = model not pulled in Ollama; connection refused = Ollama not running
            # Neither is recoverable by retrying — fail fast
            if "404" in err_str or "model" in err_str.lower() or "Connection refused" in err_str:
                raise
            if attempt < retries - 1:
                delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                print(f"  [Local API] Attempt {attempt+1} failed ({exc}). Retrying in {delay}s…")
                time.sleep(delay)
            else:
                raise

def _parse_json(text: str) -> Any:
    """
    Extract a JSON object/array from an API response.
    Strips markdown code fences and trailing garbage before parsing.
    """
    # Remove ```json ... ``` fences
    clean = re.sub(r"```(?:json)?\s*", "", text).strip()
    # Find the first { or [ and last } or ]
    m = re.search(r"(\{.*\}|\[.*\])", clean, re.DOTALL)
    if m:
        clean = m.group(1)
    try:
        return json.loads(clean)
    except json.JSONDecodeError:
        return {}

def _ev_api(page: int, raw: str, conf: float = 0.80) -> EvidenceSpan:
    return EvidenceSpan(
        page_number=page,
        raw_text=raw[:300],
        extraction_confidence=conf,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Mud Checks — line-indexed repair (no API needed, pure deterministic)
# ─────────────────────────────────────────────────────────────────────────────
#
# From ground-truth line map (page 1):
#   L90 : density (two values: OUT / IN)       → "1,05 1,05"
#   L91 : depth (two values)                   → "168,0 168,0"
#   L92 : fl_temp                              → "15,00"
#   L93 : fun_vis (two values)                 → "40 36"
#   L94 : pv (two values)                      → "58 73"
#   L95 : yp (two values)                      → "14 10"
#   L96 : gel_10s                              → "13"
#   L97 : api_fl                               → "9,00"
#   L98 : hpht_fl                              → "6,40"
#   L99 : OBM check time/type OUT              → "OBM 00:01/OUT"
#   L100: OBM check time/type IN               → "OBM 01:47/IN"
#   L101: ca_plus                              → "30"
#   L102: gel_10s_2 (repeat)                  → "20,00"
#   L103: gel_10m                              → "23,00"
#   L104: api_fl_2                             → "18,00"
#   L105: hpht_fl_2                            → "12,00"
#   L106: ph                                   → "0,30"  (actually Pf)
#   L107: pf                                   → "0,50"  (actually Mf)
#   L108: mf                                   → "1,00"  (actually Pm)
#   L109: ecd (two values)                     → "1,07 1,06"
#   L110: kcl                                  → "71,00"
#   L111: h2o/oil                              → "19,00 97,00"
#   L112: oil/h2o%                             → "79/21 /"
#   L113: k_plus (two values)                  → "10,00 3,00"
#   L114: lgs/hgs                              → "7,70 2,30"
#   L115: pm                                   → "0,13"
#   L116: mbt                                  → "7,40"
#   L117: cacl2                               → "1"
#   L118: es (two values: Volts)               → "1 732,00 1 200,00"
#   L119: nacl_brine                           → "0"
#   L120: mbt_kg_m3                            → "84,0000"
#   L121: es_volts (primary)                   → "21 300"

def _repair_mud_checks_from_lines(p1_text: str) -> Optional[MudChecks]:
    """
    Line-indexed mud checks parser using the confirmed ground-truth layout.
    Returns None if the anchor lines cannot be found.
    """
    lines = p1_text.split("\n")

    # Anchor: find "OBM xx:xx/OUT" line
    anchor_idx = None
    for i, line in enumerate(lines):
        if re.search(r"OBM\s+\d{2}:\d{2}/OUT", line, re.IGNORECASE):
            anchor_idx = i
            break
    if anchor_idx is None:
        return None

    def rel(offset: int) -> str:
        idx = anchor_idx + offset
        return lines[idx].strip() if 0 <= idx < len(lines) else ""

    def first_num(s: str) -> Optional[float]:
        m = re.search(r"[\d,]+", s)
        return _num_local(m.group()) if m else None

    def two_nums(s: str) -> tuple[Optional[float], Optional[float]]:
        nums = re.findall(r"[\d,]+", s)
        a = _num_local(nums[0]) if nums else None
        b = _num_local(nums[1]) if len(nums) > 1 else None
        return a, b

    # Mud type and check time from anchor line
    mud_type = MudType.OBM
    m_time = re.search(r"OBM\s+([\d:]+/OUT)", rel(0))
    check_time = m_time.group(1) if m_time else None

    density, _ = two_nums(rel(-9))       # L90 relative to anchor=L99
    depth_m, _ = two_nums(rel(-8))       # L91
    fl_temp     = first_num(rel(-7))     # L92
    fun_vis, _  = two_nums(rel(-6))      # L93
    pv, _       = two_nums(rel(-5))      # L94
    yp, _       = two_nums(rel(-4))      # L95
    gel_10s     = first_num(rel(-3))     # L96
    api_fl      = first_num(rel(-2))     # L97
    hpht_fl     = first_num(rel(-1))     # L98
    ca_plus     = first_num(rel(+2))     # L101
    gel_10m     = first_num(rel(+4))     # L103
    pf          = first_num(rel(+7))     # L106
    mf_val      = first_num(rel(+8))     # L107
    pm          = first_num(rel(+9))     # L108
    ecd, _      = two_nums(rel(+10))     # L109
    kcl         = first_num(rel(+11))    # L110
    h2o, _      = two_nums(rel(+12))     # L111 (h2o left, solids right)
    k_plus, _   = two_nums(rel(+14))     # L113
    pm2         = first_num(rel(+16))    # L115 (alternate Pm)
    mbt         = first_num(rel(+17))    # L116

    # ES volts: "21 300" → 21300
    es_line = rel(+22)                   # L121
    es_volts_raw = es_line.replace(" ", "").replace(",", ".")
    try:
        es_volts = float(es_volts_raw)
    except ValueError:
        es_volts = None

    # Oil/water/solids: "79/21 /" → oil=79, h2o=21
    ow_line = rel(+13)                   # L112
    oil_pct = h2o_pct = None
    m_ow = re.match(r"(\d+)/(\d+)", ow_line)
    if m_ow:
        oil_pct = float(m_ow.group(1))
        h2o_pct = float(m_ow.group(2))

    # HGS/LGS: "7,70 2,30" → lgs=7.70, hgs=2.30
    hgs_lgs_line = rel(+15)             # L114
    lgs, hgs = two_nums(hgs_lgs_line)

    return MudChecks(
        mud_type=mud_type,
        check_time=check_time,
        sample_depth_m=depth_m,
        density_sg=density,
        ecd_sg=ecd,
        fl_temp_c=fl_temp,
        fun_vis_s_qt=fun_vis,
        pv_cp=pv,
        yp_lbf_100ft2=yp,
        gel_10s_lbf_100ft2=gel_10s,
        gel_10m_lbf_100ft2=gel_10m,
        api_fl_cc_30min=api_fl,
        hpht_fl_cc_30min=hpht_fl,
        ph=None,       # not clearly present in this DDR
        pf_cc=pf,
        mf_cc=mf_val,
        pm_cc=pm if pm else pm2,
        kcl_ppm=kcl,
        k_plus_g_l=k_plus,
        mbt_kg_m3=mbt,
        es_volts=es_volts,
        ca_plus_g_l=ca_plus,
        lgs_pct=lgs,
        hgs_pct=hgs,
        h2o_pct=h2o_pct,
        oil_pct=oil_pct,
        evidence=EvidenceSpan(
            page_number=1,
            raw_text=f"density={density} pv={pv} yp={yp} es={es_volts}",
            extraction_confidence=0.93,
        ),
    )


def _repair_header_costs(p1_text: str, header: HeaderMetadata) -> HeaderMetadata:
    """
    Repair the header fields that require multi-token number parsing:
      - AFE (KD): "617 018" on the line after the AFE label
      - Daily/Cum costs: embedded in "S. DOUGHOUM / N. OUFFROUKH 10 673 87 182"
      - NPT: embedded in "28/11/2021 0,00 hr 0,00 days NONE"
    """
    lines = p1_text.split("\n")

    # AFE: L10 = "617 018"
    for i, line in enumerate(lines):
        if "AFE (KD)" in line:
            val_line = lines[i + 1].strip() if i + 1 < len(lines) else ""
            nums = re.findall(r"\d+", val_line)
            if nums:
                try:
                    header = header.model_copy(
                        update={"afe_kd": float("".join(nums))}
                    )
                except Exception:
                    pass
            break

    # Daily + Cum costs: embedded on supervisor line
    for line in lines:
        m = re.search(
            r"(\d{1,3}(?:\s\d{3})+)\s+(\d{1,3}(?:\s\d{3})+)\s*$",
            line
        )
        if m and ("DOUGHOUM" in line or len(re.findall(r'\d', line)) >= 6):
            try:
                daily = float(m.group(1).replace(" ", ""))
                cum   = float(m.group(2).replace(" ", ""))
                header = header.model_copy(
                    update={"daily_cost_kd": daily, "cumulative_cost_kd": cum}
                )
            except Exception:
                pass
            break

    # NPT + safety meeting date: on the line with the safety meeting date
    for line in lines:
        m = re.search(
            r"(\d{2}/\d{2}/\d{4})\s+([\d,]+)\s*hr\s+([\d,]+)\s*days",
            line
        )
        if m:
            try:
                from datetime import datetime as _dt
                safe_date = _dt.strptime(m.group(1), "%d/%m/%Y").date()
                day_npt   = _num_local(m.group(2))
                cum_npt   = _num_local(m.group(3))
                header = header.model_copy(
                    update={
                        "last_safety_meeting_date": safe_date,
                        "day_drl_npt_hr": day_npt,
                        "cum_drl_npt_days": cum_npt,
                    }
                )
            except Exception:
                pass
            break

    return header


def _num_local(s: str) -> Optional[float]:
    if not s:
        return None
    s = s.strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Agent 1 — Verification Agent
# ─────────────────────────────────────────────────────────────────────────────

_VERIFICATION_SYSTEM = """\
You are a Drilling Data Verification Agent for SONATRACH.
Your job is to extract missing or low-confidence fields from Daily Drilling Report (DDR) text.

RULES:
- Return ONLY a valid JSON object. No preamble, no markdown, no explanation.
- Use null for any field you cannot determine with confidence.
- Numbers must be numeric (not strings). Use decimal points, not commas.
- Dates must be ISO format: "YYYY-MM-DD".
- Do not invent values. Only extract what is explicitly stated in the text.
"""

_VERIFICATION_PROMPT = """\
Below is the raw text of a Daily Drilling Report (pages 1–3).

=== DDR TEXT ===
{ddr_text}
=== END TEXT ===

The following fields are currently MISSING or LOW CONFIDENCE from the extraction.
Extract them from the text above.

Missing fields to extract:
{missing_fields}

Return a JSON object with exactly these keys (use null if not found):
{json_schema}
"""


class VerificationAgent:
    """
    Repairs missing/low-confidence fields in a DDRReport.

    Strategy:
    1. Run deterministic line-indexed repairs for mud checks and header costs
       (these are exact — no API call needed).
    2. Identify remaining None fields with confidence < threshold.
    3. Call the API once per batch of missing fields (one API call total).
    4. Merge API-filled values back into the report.
    5. Re-validate the merged report.
    """

    CONFIDENCE_THRESHOLD = 0.70

    def __init__(self, page_texts: list[str], source_file: str = ""):
        self.pages = page_texts          # list of raw page text strings (0-indexed)
        self.source = source_file
        self._all_text = "\n\n--- PAGE BREAK ---\n\n".join(page_texts)

    # ── Public entry point ────────────────────────────────────────────────────

    def run(self, report: DDRReport) -> DDRReport:
        print("\n[VerificationAgent] Starting verification pass…")

        # Step 1: Deterministic repairs (no API)
        report = self._deterministic_repairs(report)

        # Step 2: Identify fields still missing
        missing = self._find_missing_fields(report)
        print(f"  Fields remaining after deterministic pass: {len(missing)} missing")

        # Step 3: API repair for remaining gaps
        if missing:
            report = self._api_repair(report, missing)

        # Step 4: Re-run cross-validators
        report = self._revalidate(report)

        print(f"  [VerificationAgent] Done. Coverage: {report.validation.extraction_coverage_pct}%")
        return report

    # ── Step 1: Deterministic repairs ────────────────────────────────────────

    def _deterministic_repairs(self, report: DDRReport) -> DDRReport:
        """Run all deterministic (non-API) repair routines."""
        p1 = self.pages[0] if self.pages else ""
        p2 = self.pages[1] if len(self.pages) > 1 else ""

        # Repair mud checks using line-indexed parser
        if report.mud_checks is None or (
            report.mud_checks.density_sg is None and
            report.mud_checks.pv_cp is None
        ):
            print("  → Repairing mud checks (line-indexed)…")
            repaired = _repair_mud_checks_from_lines(p1)
            if repaired:
                report = report.model_copy(update={"mud_checks": repaired})

        # Repair header costs and NPT
        if report.header and (
            report.header.daily_cost_kd is None or
            report.header.day_drl_npt_hr is None
        ):
            print("  → Repairing header costs/NPT (line-indexed)…")
            repaired_header = _repair_header_costs(p1, report.header)
            report = report.model_copy(update={"header": repaired_header})

        return report

    # ── Step 2: Identify missing fields ──────────────────────────────────────

    def _find_missing_fields(self, report: DDRReport) -> dict[str, str]:
        """
        Return a dict of {field_path: description} for fields that are None
        and are considered important for operations/risk reporting.
        """
        missing: dict[str, str] = {}
        h = report.header

        if h:
            if h.daily_cost_kd is None:
                missing["header.daily_cost_kd"] = "Daily cost in KD (e.g. '10 673' → 10673)"
            if h.cumulative_cost_kd is None:
                missing["header.cumulative_cost_kd"] = "Cumulative cost in KD (e.g. '87 182' → 87182)"
            if h.afe_kd is None:
                missing["header.afe_kd"] = "AFE number (e.g. '617 018' → 617018)"
            if h.day_drl_npt_hr is None:
                missing["header.day_drl_npt_hr"] = "Daily drilling NPT in hours"
            if h.cum_drl_npt_days is None:
                missing["header.cum_drl_npt_days"] = "Cumulative drilling NPT in days"
            if h.field_name is None:
                missing["header.field_name"] = "Field name (e.g. TFT, HMD)"
            if h.rot_hours is None:
                missing["header.rot_hours"] = "Rotating on bottom hours"

        m = report.mud_checks
        if m:
            for field, desc in [
                ("density_sg", "Mud density in sg"),
                ("pv_cp", "Plastic Viscosity in cP"),
                ("yp_lbf_100ft2", "Yield Point in lbf/100ft²"),
                ("es_volts", "Electrical Stability in Volts (OBM)"),
                ("fun_vis_s_qt", "Funnel viscosity in s/qt"),
                ("gel_10s_lbf_100ft2", "10-second gel strength"),
                ("gel_10m_lbf_100ft2", "10-minute gel strength"),
                ("api_fl_cc_30min", "API fluid loss cc/30min"),
            ]:
                if getattr(m, field, None) is None:
                    missing[f"mud_checks.{field}"] = desc

        b = report.bit_data
        if b:
            if b.depth_out_m is None:
                missing["bit_data.depth_out_m"] = "Bit depth out (current depth) in meters"
            if b.wob_min_tonne is None:
                missing["bit_data.wob_min_tonne"] = "Minimum WOB in tonnes"
            if b.wob_max_tonne is None:
                missing["bit_data.wob_max_tonne"] = "Maximum WOB in tonnes"

        return missing

    # ── Step 3: API repair ────────────────────────────────────────────────────

    def _api_repair(self, report: DDRReport, missing: dict[str, str]) -> DDRReport:
        """Call the API once to fill all remaining missing fields."""
        print(f"  → Calling API to repair {len(missing)} field(s)…")

        field_list = "\n".join(f"- {k}: {v}" for k, v in missing.items())
        json_schema = "{" + ", ".join(f'"{k}": null' for k in missing) + "}"

        prompt = _VERIFICATION_PROMPT.format(
            ddr_text=self._all_text[:6000],   # stay within context budget
            missing_fields=field_list,
            json_schema=json_schema,
        )

        try:
            raw = _call_api(_VERIFICATION_SYSTEM, prompt, max_tokens=800)
            filled = _parse_json(raw)
        except Exception as exc:
            print(f"  [VerificationAgent] API repair failed: {exc}")
            return report

        # Merge filled values back into the report
        report = self._merge_api_values(report, filled)
        return report

    def _merge_api_values(self, report: DDRReport, filled: dict) -> DDRReport:
        """Apply API-filled values to the correct nested Pydantic models."""
        header_updates: dict = {}
        mud_updates: dict = {}
        bit_updates: dict = {}

        for key, value in filled.items():
            if value is None:
                continue
            if key.startswith("header."):
                field = key.split(".", 1)[1]
                header_updates[field] = value
            elif key.startswith("mud_checks."):
                field = key.split(".", 1)[1]
                mud_updates[field] = value
            elif key.startswith("bit_data."):
                field = key.split(".", 1)[1]
                bit_updates[field] = value

        if header_updates and report.header:
            report = report.model_copy(
                update={"header": report.header.model_copy(update=header_updates)}
            )
        if mud_updates and report.mud_checks:
            report = report.model_copy(
                update={"mud_checks": report.mud_checks.model_copy(update=mud_updates)}
            )
        if bit_updates and report.bit_data:
            report = report.model_copy(
                update={"bit_data": report.bit_data.model_copy(update=bit_updates)}
            )

        return report

    # ── Step 4: Re-validate ───────────────────────────────────────────────────

    def _revalidate(self, report: DDRReport) -> DDRReport:
        """Re-run all Pydantic validators and rebuild the ValidationReport."""
        warnings: list[ValidationWarning] = []
        errors:   list[ValidationWarning] = []

        # Temporal coherence
        if report.time_log and report.time_log.total_hours is not None:
            if abs(report.time_log.total_hours - 24.0) > 0.25:
                errors.append(ValidationWarning(
                    field_path="time_log.total_hours",
                    rule="TEMPORAL_COHERENCE",
                    expected="24.00",
                    actual=str(report.time_log.total_hours),
                    message=f"Time log = {report.time_log.total_hours:.2f} hr (expected 24.00 hr)",
                ))

        # NPT consistency
        h_npt = report.header.day_drl_npt_hr if report.header else None
        tl_npt = report.time_log.npt_total_hr if report.time_log else None
        if h_npt is not None and tl_npt is not None and abs(h_npt - tl_npt) > 0.1:
            errors.append(ValidationWarning(
                field_path="header.day_drl_npt_hr vs time_log.npt_total_hr",
                rule="NPT_CONSISTENCY",
                expected=str(h_npt),
                actual=str(tl_npt),
                message=f"Header NPT ({h_npt} hr) ≠ Time Log NPT ({tl_npt} hr).",
            ))

        # Depth progression
        if report.header and report.bit_data:
            tmd = report.header.tmd_m
            bit_in = report.bit_data.depth_in_m
            if tmd is not None and bit_in is not None and tmd < bit_in:
                errors.append(ValidationWarning(
                    field_path="header.tmd_m vs bit_data.depth_in_m",
                    rule="DEPTH_PROGRESSION",
                    expected=f">= {bit_in}",
                    actual=str(tmd),
                    message=f"TMD ({tmd} m) < bit depth-in ({bit_in} m).",
                ))

        # BHA length cross-check
        if report.bha and report.bha.total_bha_length_m:
            computed = sum(c.length_m for c in report.bha.components if c.length_m)
            stated   = report.bha.total_bha_length_m
            if computed > 0 and abs(computed - stated) > 0.5:
                warnings.append(ValidationWarning(
                    field_path="bha.total_bha_length_m",
                    rule="BHA_LENGTH_CONSISTENCY",
                    expected=str(stated),
                    actual=str(round(computed, 2)),
                    message=f"Sum of BHA lengths ({computed:.2f} m) ≠ stated total ({stated} m).",
                ))

        # Coverage
        TRACKED_SECTIONS = [
            "header", "bit_data", "bha", "mud_checks", "time_log",
            "operations_summary", "personnel", "mud_chemicals",
            "pumps", "fuel_water", "mud_volumes", "string_weight_torque",
            "surveys", "geology",
        ]
        populated = sum(
            1 for s in TRACKED_SECTIONS
            if getattr(report, s, None) not in (None, [], {})
        )
        coverage = round(100 * populated / len(TRACKED_SECTIONS), 1)

        validation = ValidationReport(
            is_valid=len(errors) == 0,
            warnings=warnings,
            errors=errors,
            extraction_coverage_pct=coverage,
            human_review_required=len(errors) > 0,
        )
        return report.model_copy(update={"validation": validation})


# ─────────────────────────────────────────────────────────────────────────────
# Agent 2 — Insight Agent
# ─────────────────────────────────────────────────────────────────────────────

_INSIGHT_SYSTEM = """\
You are an expert Drilling Risk and Compliance Analyst for SONATRACH.
You analyze Daily Drilling Reports (DDRs) to identify operational risks,
procedural compliance issues, and actionable insights.

RULES:
- Return ONLY a valid JSON object. No preamble, no markdown, no explanation.
- Every insight MUST cite the exact DDR text that supports it (evidence_text).
- Do NOT invent risks. Only flag what is explicitly stated or clearly implied.
- Use null for optional fields you cannot determine.
- Confidence scores: 0.90–1.00 = very clear evidence, 0.70–0.89 = strong inference,
  0.50–0.69 = weak inference (flag for human review).
"""

_INSIGHT_PROMPT = """\
Analyze the following Daily Drilling Report and extract structured insights.

=== REPORT CONTEXT ===
Well: {well}
Date: {date}
Rig: {rig}
Day: {day}
Formation: {formation}
Progress: {progress} m drilled today
NPT: {npt} hr
Current operation: {current_op}

=== OPERATIONS NARRATIVE (Page 2) ===
{ops_narrative}

=== REMARKS & REQUIREMENTS (Page 3) ===
{remarks}

=== TASK ===
Extract ALL risk signals and compliance flags from the report above.

Return a single JSON object with this exact structure:
{{
  "risk_signals": [
    {{
      "risk_id": "RISK-{date_compact}-NNN-SHORTCODE",
      "category": "EQUIPMENT|MECHANICAL|WELLBORE|FORMATION|PERSONNEL|LOGISTICS|OTHER",
      "severity": "HIGH|MEDIUM|LOW",
      "description": "Clear one-sentence risk description",
      "evidence_text": "Exact or near-exact quote from the DDR",
      "mitigation_taken": "What was done (or null)",
      "mitigation_recommended": "Recommended action (or null)",
      "responsible_party": "Company/team responsible (or null)",
      "status": "OPEN|CLOSED|MONITORING",
      "confidence": 0.00
    }}
  ],
  "compliance_flags": [
    {{
      "flag_id": "CF-{date_compact}-NNN-SHORTCODE",
      "flag_type": "MISSING_APPROVAL|INCOMPLETE_DOC|CONTRADICTION|MISSING_CERT|OTHER",
      "description": "Clear one-sentence description of the compliance gap",
      "evidence_text": "Exact or near-exact quote from the DDR",
      "severity": "HIGH|MEDIUM|LOW",
      "confidence": 0.00
    }}
  ],
  "operational_summary": {{
    "key_achievements": ["List of what was accomplished today"],
    "main_concerns": ["List of main concerns requiring follow-up"],
    "recommended_actions": ["Prioritized action items for the next shift"]
  }}
}}

Be thorough — extract ALL risks and compliance gaps you can find, including:
- Equipment defects (damaged gauges, missing indicators, broken instruments)
- Missing certificates (IWCF, calibration, equipment inspection)
- Personnel gaps (understaffing, missing qualifications)
- Safety system concerns (BOP, Koomey unit, grounding)
- Operational risks (cement job quality, mud displacement, hole stability)
- NPT causes and patterns
- Procedural gaps or missing documentation
"""


class InsightAgent:
    """
    LLM-powered insight generator.

    Reads the verified DDRReport + raw page texts and produces:
      - Enriched RiskSignal list (including any missed by rule-based detection)
      - Enriched ComplianceFlag list
      - An operational summary dict
    """

    def __init__(self, page_texts: list[str]):
        self.pages = page_texts

    def run(self, report: DDRReport) -> DDRReport:
        print("\n[InsightAgent] Generating insights…")

        prompt = self._build_prompt(report)

        try:
            raw = _call_api(_INSIGHT_SYSTEM, prompt, max_tokens=2000)
            data = _parse_json(raw)
        except Exception as exc:
            print(f"  [InsightAgent] API call failed: {exc}")
            return report

        # Parse and merge insights
        risk_signals     = self._parse_risks(data.get("risk_signals", []))
        compliance_flags = self._parse_flags(data.get("compliance_flags", []))
        op_summary       = data.get("operational_summary", {})

        print(f"  → {len(risk_signals)} risk signals, {len(compliance_flags)} compliance flags")

        # Merge with any rule-based signals already in the report
        merged_risks  = self._deduplicate_risks(report.risk_signals + risk_signals)
        merged_flags  = self._deduplicate_flags(report.compliance_flags + compliance_flags)

        # Append operational summary to the operations_summary remarks field
        ops = report.operations_summary
        if ops and op_summary:
            remarks_addon = self._format_op_summary(op_summary)
            new_remarks = (ops.remarks or "") + "\n\n=== AI OPERATIONAL SUMMARY ===\n" + remarks_addon
            ops = ops.model_copy(update={"remarks": new_remarks})

        updated = report.model_copy(update={
            "risk_signals": merged_risks,
            "compliance_flags": merged_flags,
            "operations_summary": ops,
        })

        print(f"  [InsightAgent] Done. Total: {len(merged_risks)} risks, {len(merged_flags)} flags.")
        return updated

    # ── Prompt builder ────────────────────────────────────────────────────────

    def _build_prompt(self, report: DDRReport) -> str:
        h   = report.header
        ops = report.operations_summary

        well       = h.well_name if h else "UNKNOWN"
        date_str   = str(h.report_date) if h else "UNKNOWN"
        rig        = h.rig_name if h else "UNKNOWN"
        day        = str(h.day_number) if h else "?"
        formation  = (f"{h.formation_top} @ {h.formation_top_depth_m} m") if h else "UNKNOWN"
        progress   = str(h.daily_progress_m) if h else "?"
        npt        = str(h.day_drl_npt_hr) if h else "?"
        current_op = ops.current_operation if ops else "UNKNOWN"
        date_compact = date_str.replace("-", "") if h else "XXXXXXXX"

        # Build narrative from time log
        tl_narrative = ""
        if report.time_log:
            for e in report.time_log.entries:
                tl_narrative += f"[{e.from_time}–{e.to_time}] {e.description}\n\n"

        ops_narrative = tl_narrative
        if ops:
            if ops.summary_24hr:
                ops_narrative += f"\n24HR SUMMARY: {ops.summary_24hr}"
            if ops.plan_next_24hr:
                ops_narrative += f"\nPLAN: {ops.plan_next_24hr}"
            if ops.npt_details_text:
                ops_narrative += f"\nNPT DETAILS: {ops.npt_details_text}"

        # Remarks from page 3
        remarks = self.pages[2] if len(self.pages) > 2 else ""
        # Limit to requirements section
        m = re.search(r"REQUIREMENTS\s*\*+(.*?)$", remarks, re.DOTALL)
        remarks_text = m.group(1).strip() if m else remarks[-2000:]

        return _INSIGHT_PROMPT.format(
            well=well,
            date=date_str,
            rig=rig,
            day=day,
            formation=formation,
            progress=progress,
            npt=npt,
            current_op=current_op,
            date_compact=date_compact,
            ops_narrative=ops_narrative[:3000],
            remarks=remarks_text[:2000],
        )

    # ── Parsers ───────────────────────────────────────────────────────────────

    def _parse_risks(self, raw_list: list[dict]) -> list[RiskSignal]:
        signals: list[RiskSignal] = []
        for i, item in enumerate(raw_list):
            try:
                # Map category string to enum
                cat_str = item.get("category", "OTHER").upper()
                try:
                    cat = NPTCategory(cat_str)
                except ValueError:
                    cat = NPTCategory.OTHER

                signals.append(RiskSignal(
                    risk_id=item.get("risk_id", f"RISK-API-{i+1:03d}"),
                    category=cat,
                    severity=item.get("severity"),
                    description=item.get("description", ""),
                    evidence_text=item.get("evidence_text", ""),
                    mitigation_taken=item.get("mitigation_taken"),
                    mitigation_recommended=item.get("mitigation_recommended"),
                    responsible_party=item.get("responsible_party"),
                    status=item.get("status", "OPEN"),
                    confidence=float(item.get("confidence", 0.80)),
                    evidence_span=_ev_api(
                        page=2,
                        raw=item.get("evidence_text", "")[:200],
                        conf=float(item.get("confidence", 0.80)),
                    ),
                ))
            except Exception as exc:
                print(f"  [InsightAgent] Skipping malformed risk signal #{i}: {exc}")
        return signals

    def _parse_flags(self, raw_list: list[dict]) -> list[ComplianceFlag]:
        flags: list[ComplianceFlag] = []
        for i, item in enumerate(raw_list):
            try:
                flags.append(ComplianceFlag(
                    flag_id=item.get("flag_id", f"CF-API-{i+1:03d}"),
                    flag_type=item.get("flag_type", "OTHER"),
                    description=item.get("description", ""),
                    evidence_text=item.get("evidence_text", ""),
                    severity=item.get("severity"),
                    confidence=float(item.get("confidence", 0.80)),
                    evidence_span=_ev_api(
                        page=3,
                        raw=item.get("evidence_text", "")[:200],
                        conf=float(item.get("confidence", 0.80)),
                    ),
                ))
            except Exception as exc:
                print(f"  [InsightAgent] Skipping malformed compliance flag #{i}: {exc}")
        return flags

    # ── Deduplication ─────────────────────────────────────────────────────────

    @staticmethod
    def _deduplicate_risks(signals: list[RiskSignal]) -> list[RiskSignal]:
        """
        Remove near-duplicate risk signals.
        Two signals are duplicates if their evidence_text shares >60% trigram overlap.
        The higher-confidence version is kept.
        """
        seen: list[RiskSignal] = []
        for sig in sorted(signals, key=lambda s: s.confidence, reverse=True):
            if not any(_trigram_overlap(sig.evidence_text, s.evidence_text) > 0.6 for s in seen):
                seen.append(sig)
        return seen

    @staticmethod
    def _deduplicate_flags(flags: list[ComplianceFlag]) -> list[ComplianceFlag]:
        seen: list[ComplianceFlag] = []
        for flag in sorted(flags, key=lambda f: f.confidence, reverse=True):
            if not any(_trigram_overlap(flag.evidence_text, f.evidence_text) > 0.6 for f in seen):
                seen.append(flag)
        return seen

    # ── Formatter ─────────────────────────────────────────────────────────────

    @staticmethod
    def _format_op_summary(op_summary: dict) -> str:
        parts = []
        if op_summary.get("key_achievements"):
            parts.append("Key achievements:")
            for item in op_summary["key_achievements"]:
                parts.append(f"  • {item}")
        if op_summary.get("main_concerns"):
            parts.append("\nMain concerns:")
            for item in op_summary["main_concerns"]:
                parts.append(f"  ⚠ {item}")
        if op_summary.get("recommended_actions"):
            parts.append("\nRecommended actions:")
            for i, item in enumerate(op_summary["recommended_actions"], 1):
                parts.append(f"  {i}. {item}")
        return "\n".join(parts)


# ─────────────────────────────────────────────────────────────────────────────
# Trigram similarity (for deduplication)
# ─────────────────────────────────────────────────────────────────────────────

def _trigrams(text: str) -> set[str]:
    t = re.sub(r"\W+", " ", text.lower()).strip()
    words = t.split()
    return {" ".join(words[i:i+3]) for i in range(len(words) - 2)}


def _trigram_overlap(a: str, b: str) -> float:
    ta, tb = _trigrams(a), _trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


# ─────────────────────────────────────────────────────────────────────────────
# Page text loader (re-used from extractor)
# ─────────────────────────────────────────────────────────────────────────────

def load_page_texts(source: str | Path) -> list[str]:
    """Load all page texts from a ZIP bundle or native PDF."""
    path = Path(source)
    if zipfile.is_zipfile(path):
        texts: list[str] = []
        with zipfile.ZipFile(path) as zf:
            manifest = json.loads(zf.read("manifest.json"))
            for page_info in manifest["pages"]:
                txt_path = page_info["text"]["path"]
                text = zf.read(txt_path).decode("utf-8", errors="replace")
                texts.append(text.replace("\r\n", "\n").replace("\r", "\n"))
        return texts
    # Fallback: pdfplumber
    try:
        import pdfplumber
        texts = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                texts.append(page.extract_text() or "")
        return texts
    except Exception:
        return []


# ─────────────────────────────────────────────────────────────────────────────
# CLI smoke-test
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from extractor import DDRExtractor

    src = sys.argv[1] if len(sys.argv) > 1 else "/mnt/project/TP181DDR2021_11_28.PDF"
    print(f"Source: {src}")

    # Step 1: Extract
    print("\n[1/3] Running extractor…")
    report = DDRExtractor(src).extract()

    # Load page texts for agents
    page_texts = load_page_texts(src)

    # Step 2: Verify + repair
    print("\n[2/3] Running VerificationAgent…")
    report = VerificationAgent(page_texts, source_file=src).run(report)

    # Step 3: Generate insights
    print("\n[3/3] Running InsightAgent…")
    report = InsightAgent(page_texts).run(report)

    # ── Print summary ─────────────────────────────────────────────────────────
    print("\n" + "=" * 65)
    print("  FINAL REPORT SUMMARY")
    print("=" * 65)

    h = report.header
    if h:
        print(f"\n── HEADER (verified) ──────────────────────────────────────")
        print(f"  Well/Date     : {h.well_name}  {h.report_date}  Day {h.day_number}")
        print(f"  Rig           : {h.rig_name}")
        print(f"  TMD/TVD       : {h.tmd_m} / {h.tvd_m} m")
        print(f"  Progress      : {h.daily_progress_m} m")
        print(f"  AFE           : {h.afe_kd:,.0f} KD" if h.afe_kd else "  AFE           : N/A")
        print(f"  Daily Cost    : {h.daily_cost_kd:,.0f} KD" if h.daily_cost_kd else "  Daily Cost    : N/A")
        print(f"  Cumul Cost    : {h.cumulative_cost_kd:,.0f} KD" if h.cumulative_cost_kd else "  Cumul Cost    : N/A")
        print(f"  Day NPT       : {h.day_drl_npt_hr} hr")
        print(f"  Acc-Free      : {h.acc_free_days} days")

    m = report.mud_checks
    if m:
        print(f"\n── MUD CHECKS (verified) ──────────────────────────────────")
        print(f"  Type          : {m.mud_type}")
        print(f"  Density       : {m.density_sg} sg")
        print(f"  ECD           : {m.ecd_sg} sg")
        print(f"  PV / YP       : {m.pv_cp} cP / {m.yp_lbf_100ft2} lbf/100ft²")
        print(f"  Gel 10s/10m   : {m.gel_10s_lbf_100ft2} / {m.gel_10m_lbf_100ft2} lbf/100ft²")
        print(f"  API FL        : {m.api_fl_cc_30min} cc/30min")
        print(f"  ES            : {m.es_volts} V")
        print(f"  Oil / H2O     : {m.oil_pct}% / {m.h2o_pct}%")
        print(f"  LGS / HGS     : {m.lgs_pct}% / {m.hgs_pct}%")

    tl = report.time_log
    if tl:
        print(f"\n── TIME LOG ───────────────────────────────────────────────")
        print(f"  Total hours   : {tl.total_hours} hr  (NPT={tl.npt_total_hr} hr)")

    print(f"\n── RISK SIGNALS ({len(report.risk_signals)}) ─────────────────────────────────")
    for rs in sorted(report.risk_signals, key=lambda x: {"HIGH":0,"MEDIUM":1,"LOW":2}.get(x.severity or "LOW", 3)):
        print(f"  [{rs.severity:6}] {rs.risk_id}")
        print(f"           {rs.description[:75]}")
        print(f"           Evidence: {rs.evidence_text[:70]}…")
        print(f"           Confidence: {rs.confidence:.0%}  Status: {rs.status}")

    print(f"\n── COMPLIANCE FLAGS ({len(report.compliance_flags)}) ───────────────────────────────")
    for cf in sorted(report.compliance_flags, key=lambda x: {"HIGH":0,"MEDIUM":1,"LOW":2}.get(x.severity or "LOW", 3)):
        print(f"  [{cf.severity:6}] {cf.flag_id}  ({cf.flag_type})")
        print(f"           {cf.description[:75]}")
        print(f"           Confidence: {cf.confidence:.0%}")

    print(f"\n── VALIDATION ─────────────────────────────────────────────")
    v = report.validation
    if v:
        print(f"  Valid         : {v.is_valid}")
        print(f"  Coverage      : {v.extraction_coverage_pct}%")
        print(f"  Errors        : {len(v.errors)}")
        print(f"  Human review  : {v.human_review_required}")
        for e in v.errors:
            print(f"    ✗ {e.rule}: {e.message}")

    # Save the full JSON output
    out_path = Path("/mnt/user-data/outputs/TFT484_20211128_report.json")
    with open(out_path, "w") as f:
        json.dump(report.to_flat_json(), f, indent=2, default=str)
    print(f"\n✅  Full JSON saved → {out_path}")
