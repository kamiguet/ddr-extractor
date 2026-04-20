"""
config.py — Ground Truth Schema Definitions for the DDR Extraction & Insight System
====================================================================================
Defines Pydantic v2 models for every data section of a SONATRACH Daily Drilling Report.
Each model mirrors the physical layout of the DDR PDF and includes:
  - Field-level validation and aliases matching raw DDR nomenclature
  - Optional fields for partial/missing data (real DDRs are often incomplete)
  - Evidence span references to link extracted values back to the source PDF

Usage:
    from config import DDRReport
    report = DDRReport(**extracted_data)
    print(report.model_dump_json(indent=2))
"""

from __future__ import annotations

from datetime import date, time
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class MudType(str, Enum):
    OBM = "OBM"   # Oil-Based Mud
    WBM = "WBM"   # Water-Based Mud
    SBM = "SBM"   # Synthetic-Based Mud
    UNKNOWN = "UNKNOWN"


class NPTCategory(str, Enum):
    MECHANICAL = "MECHANICAL"
    WELLBORE = "WELLBORE"
    WEATHER = "WEATHER"
    LOGISTICS = "LOGISTICS"
    FORMATION = "FORMATION"
    EQUIPMENT = "EQUIPMENT"
    PERSONNEL = "PERSONNEL"
    OTHER = "OTHER"


class PhaseCode(str, Enum):
    """Standard drilling phase codes as used in DDR time logs."""
    DRILLING = "02"
    CASING = "12"
    CEMENTING = "08"
    TESTING = "14"
    TRIPPING = "06"
    LOGGING = "10"
    WELLHEAD = "04"
    OTHER = "99"


class SubCode(str, Enum):
    PRODUCTIVE = "P"
    NON_PRODUCTIVE = "N"
    INVISIBLE_LOST_TIME = "I"
    FLAT_TIME = "F"


class BillableParty(str, Enum):
    ENTP_T1 = "ENTP T1"
    ENTP_T2 = "ENTP T2"
    SH_FOR = "SH/FOR"
    ENSP = "ENSP"
    OTHER = "OTHER"


# ---------------------------------------------------------------------------
# Evidence Span — links any extracted value to its source in the PDF
# ---------------------------------------------------------------------------

class EvidenceSpan(BaseModel):
    """
    Traceability anchor: every high-value field should carry one of these
    so that downstream insight generation can cite its source.
    """
    page_number: int = Field(..., ge=1, description="1-based PDF page number")
    bbox: Optional[tuple[float, float, float, float]] = Field(
        None,
        description="Bounding box (x0, y0, x1, y1) in PDF points, if available"
    )
    raw_text: Optional[str] = Field(
        None, max_length=500,
        description="The verbatim text extracted from this region"
    )
    extraction_confidence: float = Field(
        default=1.0, ge=0.0, le=1.0,
        description="Confidence score assigned by the extraction agent (0–1)"
    )


# ---------------------------------------------------------------------------
# 1. Header / Metadata
# ---------------------------------------------------------------------------

class HeaderMetadata(BaseModel):
    """
    Top-of-report identifiers.  All fields from the DDR header block.
    Example: Well TFT-484, Date 28/11/2021, Rig TP 181.
    """
    well_name: str = Field(..., description="Well & sidetrack identifier, e.g. TFT-484")
    sidetrack: Optional[str] = Field(None, description="Sidetrack number if applicable")
    report_date: date = Field(..., description="Report date (DD/MM/YYYY parsed to date)")
    day_number: Optional[int] = Field(None, ge=1, description="Day-of-operation count")
    rig_name: str = Field(..., description="Rig name and number, e.g. TP 181")
    field_name: Optional[str] = Field(None, description="Field name, e.g. TFT")

    supervisor: Optional[str] = Field(None, description="Drilling supervisor name")
    superintendent: Optional[str] = Field(None, description="Superintendent name")

    # Depths
    tmd_m: Optional[float] = Field(None, ge=0, description="Total Measured Depth (m)")
    tvd_m: Optional[float] = Field(None, ge=0, description="True Vertical Depth (m)")

    # Formation info
    formation_top: Optional[str] = Field(None, description="Current formation name")
    formation_top_depth_m: Optional[float] = Field(None, description="Formation top depth (m)")
    daily_progress_m: Optional[float] = Field(None, ge=0, description="Meters drilled this day")

    # Costs
    afe_kd: Optional[float] = Field(None, description="AFE cost (KD)")
    daily_cost_kd: Optional[float] = Field(None, description="Daily cost (KD)")
    cumulative_cost_kd: Optional[float] = Field(None, description="Cumulative cost (KD)")
    acc_free_days: Optional[int] = Field(None, description="Accident-free days")

    # Casing
    last_casing_size_in: Optional[float] = Field(None, description="Last casing OD (inches)")
    last_casing_shoe_m: Optional[float] = Field(None, description="Last casing shoe depth (m)")
    last_casing_top_m: Optional[float] = Field(None, description="Last casing top depth (m)")

    # Tests & meetings
    last_fm_test_emw: Optional[float] = Field(None, description="Last formation test / EMW value")
    last_bop_test_date: Optional[date] = Field(None, description="Last BOP test date")
    last_safety_meeting_date: Optional[date] = Field(None, description="Last safety meeting date")

    # NPT
    day_drl_npt_hr: Optional[float] = Field(None, ge=0, description="Daily drilling NPT (hours)")
    cum_drl_npt_days: Optional[float] = Field(None, ge=0, description="Cumulative drilling NPT (days)")

    # Misc
    well_objective: Optional[str] = Field(None, description="Well objective description")
    incident_topics: Optional[str] = Field(None, description="Accident/incident topics or NILL")

    # Rotation data
    rot_hours: Optional[float] = Field(None, ge=0, description="Rotating on bottom hours")

    evidence: Optional[EvidenceSpan] = None

    @field_validator("report_date", mode="before")
    @classmethod
    def parse_report_date(cls, v: Any) -> Any:
        if isinstance(v, str):
            for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
                try:
                    from datetime import datetime
                    return datetime.strptime(v, fmt).date()
                except ValueError:
                    continue
        return v


# ---------------------------------------------------------------------------
# 2. Bit Data
# ---------------------------------------------------------------------------

class BitData(BaseModel):
    """
    Bit run details from the BIT DATA section of the DDR.
    One record per bit run (a single DDR may reference the current run only).
    """
    bit_number: Optional[str] = Field(None, description="Bit number / re-run indicator")
    bit_run_number: Optional[int] = Field(None, ge=1)
    bit_size_in: Optional[float] = Field(None, gt=0, description="Bit diameter (inches)")
    manufacturer: Optional[str] = Field(None, description="Bit manufacturer, e.g. VAREL")
    bit_type: Optional[str] = Field(None, description="Bit type, e.g. PDC, Roller Cone")
    iadc_code: Optional[str] = Field(None, description="IADC classification code")
    serial_number: Optional[str] = Field(None, description="Bit serial number")
    jets: Optional[str] = Field(None, description="Jet configuration, e.g. 8X13")
    tfa_in2: Optional[float] = Field(None, gt=0, description="Total Flow Area (in²)")

    depth_in_m: Optional[float] = Field(None, ge=0, description="Depth in (m)")
    depth_out_m: Optional[float] = Field(None, ge=0, description="Depth out / current depth (m)")
    cum_progress_m: Optional[float] = Field(None, ge=0, description="Cumulative footage drilled (m)")
    cum_hours: Optional[float] = Field(None, ge=0, description="Cumulative rotating hours")
    cum_rop_woc_m_hr: Optional[float] = Field(None, ge=0, description="Cumulative ROP WOC (m/hr)")

    wob_min_tonne: Optional[float] = Field(None, ge=0, description="Min WOB (tonnes)")
    wob_max_tonne: Optional[float] = Field(None, ge=0, description="Max WOB (tonnes)")
    rpm_min: Optional[int] = Field(None, ge=0)
    rpm_max: Optional[int] = Field(None, ge=0)

    bit_condition_iodl: Optional[str] = Field(None, description="Bit condition IODL grading")
    bit_condition_bgor: Optional[str] = Field(None, description="Bit condition BGOR grading")
    hsi_hp_in2: Optional[float] = Field(None, ge=0, description="Hydraulic horsepower per in² (HSI)")

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 3. BHA (Bottom Hole Assembly) Component
# ---------------------------------------------------------------------------

class BHAComponent(BaseModel):
    """
    A single component in the Bottom Hole Assembly string,
    listed bottom-up (bit first) in the DDR.
    """
    position: int = Field(..., ge=1, description="1 = bottom (bit end), ascending toward surface")
    tool_type: str = Field(..., description="Component type, e.g. PDC, NBS, PC, IBS, SDC, XO, DC")
    od_in: Optional[float] = Field(None, gt=0, description="Outer diameter (inches)")
    length_m: Optional[float] = Field(None, ge=0, description="Component length (m)")
    quantity: Optional[int] = Field(default=1, ge=1)
    serial_number: Optional[str] = None
    remarks: Optional[str] = None

    evidence: Optional[EvidenceSpan] = None


class BHATable(BaseModel):
    """Full BHA string for this report day."""
    components: list[BHAComponent] = Field(default_factory=list)
    total_bha_length_m: Optional[float] = Field(None, ge=0, description="Total BHA length (m)")

    shock_sub_present: bool = Field(default=False)
    jar_present: bool = Field(default=False)
    motor_present: bool = Field(default=False)
    turbine_present: bool = Field(default=False)

    @model_validator(mode="after")
    def verify_total_length(self) -> "BHATable":
        """Cross-check: computed sum of component lengths vs. stated total."""
        computed = sum(c.length_m for c in self.components if c.length_m is not None)
        if self.total_bha_length_m is not None and computed > 0:
            delta = abs(computed - self.total_bha_length_m)
            if delta > 0.5:  # tolerance 0.5 m
                # Store discrepancy as a warning attribute rather than raising
                object.__setattr__(self, "_length_discrepancy_m", delta)
        return self

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 4. Mud Checks
# ---------------------------------------------------------------------------

class MudChecks(BaseModel):
    """
    Mud properties recorded at surface (and sometimes downhole).
    Covers both OBM and WBM parameters; irrelevant fields will be None.
    """
    mud_type: MudType = Field(default=MudType.UNKNOWN)
    check_time: Optional[str] = Field(None, description="Time of mud check, e.g. 00:01/OUT")
    sample_depth_m: Optional[float] = Field(None, ge=0, description="Sample depth (m)")

    # Rheology
    density_sg: Optional[float] = Field(None, gt=0, le=3.0, description="Mud weight (sg)")
    ecd_sg: Optional[float] = Field(None, gt=0, le=3.0, description="Equivalent Circulating Density (sg)")
    fl_temp_c: Optional[float] = Field(None, description="Fluid temperature (°C)")
    fun_vis_s_qt: Optional[float] = Field(None, ge=0, description="Funnel viscosity (s/qt)")
    pv_cp: Optional[float] = Field(None, ge=0, description="Plastic Viscosity (cP)")
    yp_lbf_100ft2: Optional[float] = Field(None, ge=0, description="Yield Point (lbf/100ft²)")
    gel_10s_lbf_100ft2: Optional[float] = Field(None, ge=0, description="10-second gel strength")
    gel_10m_lbf_100ft2: Optional[float] = Field(None, ge=0, description="10-minute gel strength")

    # Fluid loss
    api_fl_cc_30min: Optional[float] = Field(None, ge=0, description="API fluid loss (cc/30min)")
    hpht_fl_cc_30min: Optional[float] = Field(None, ge=0, description="HPHT fluid loss (cc/30min)")

    # Chemistry
    ph: Optional[float] = Field(None, ge=0, le=14)
    pf_cc: Optional[float] = Field(None, ge=0, description="Phenolphthalein filtrate alkalinity")
    mf_cc: Optional[float] = Field(None, ge=0, description="Mud alkalinity")
    pm_cc: Optional[float] = Field(None, ge=0, description="Mud total alkalinity")
    kcl_ppm: Optional[float] = Field(None, ge=0, description="Potassium chloride (ppm)")
    k_plus_g_l: Optional[float] = Field(None, ge=0, description="K+ concentration (g/L)")
    mbt_kg_m3: Optional[float] = Field(None, ge=0, description="Methylene Blue Test (kg/m³)")
    cacl2_mg_l_mg_l: Optional[float] = Field(None, ge=0, description="CaCl₂ (mg/L / mg/L)")
    es_volts: Optional[float] = Field(None, ge=0, description="Electrical Stability (Volts) — OBM")
    nacl_brine_mg_l: Optional[float] = Field(None, ge=0)
    cl_brine_mg_l: Optional[float] = Field(None, ge=0, description="Chloride in brine (mg/L)")
    cl_mud_g_l: Optional[float] = Field(None, ge=0, description="Chloride in mud (g/L)")
    ca_plus_g_l: Optional[float] = Field(None, ge=0, description="Calcium ion (g/L)")
    e_lime_g_l: Optional[float] = Field(None, ge=0, description="Excess lime (g/L)")

    # Solids analysis
    sand_pct: Optional[float] = Field(None, ge=0, le=100)
    lgs_pct: Optional[float] = Field(None, ge=0, le=100, description="Low Gravity Solids (%)")
    hgs_pct: Optional[float] = Field(None, ge=0, le=100, description="High Gravity Solids (%)")
    h2o_pct: Optional[float] = Field(None, ge=0, le=100, description="Water content (%)")
    oil_pct: Optional[float] = Field(None, ge=0, le=100, description="Oil content (%)")

    # Volumes
    annular_velocity_ft_min: Optional[float] = Field(None, ge=0)

    evidence: Optional[EvidenceSpan] = None

    @model_validator(mode="after")
    def check_solids_balance(self) -> "MudChecks":
        """Warn if oil+water+solids fractions don't approximately sum to 100%."""
        parts = [self.oil_pct, self.h2o_pct, self.sand_pct]
        if all(p is not None for p in parts):
            total = sum(parts)  # type: ignore[arg-type]
            if not (95 <= total <= 105):
                object.__setattr__(self, "_solids_balance_warning", f"Oil+H2O+Sand = {total:.1f}% (expected ~100%)")
        return self


# ---------------------------------------------------------------------------
# 5. Time Log Entry (Operations Summary Row)
# ---------------------------------------------------------------------------

class TimeLogEntry(BaseModel):
    """
    A single row in the 24-hour time log table.
    Preserves the full Description narrative for downstream NLP.
    """
    from_time: str = Field(..., description="Start time HH:MM")
    to_time: str = Field(..., description="End time HH:MM (use 00:00 for midnight end)")
    duration_hr: Optional[float] = Field(None, ge=0, le=24)
    phase: str = Field(..., description="Hole section / phase, e.g. 12.25\"")
    code: str = Field(..., description="Activity code, e.g. 02, 06, 14")
    sub_code: Optional[str] = Field(None, description="P=Productive, N=NPT, I=ILT, F=Flat")
    activity: Optional[str] = Field(None, description="Short activity label")
    description: str = Field(..., description="Full narrative description of the activity")
    depth_from_m: Optional[float] = Field(None, ge=0)
    depth_to_m: Optional[float] = Field(None, ge=0)
    npt_hours: Optional[float] = Field(None, ge=0, description="NPT hours attributed to this entry")
    npt_detail: Optional[str] = None
    npt_category: Optional[NPTCategory] = None
    op_co: Optional[str] = Field(None, description="Operating company code")
    billable_to: Optional[str] = Field(None, description="Billing party, e.g. ENTP T1")

    evidence: Optional[EvidenceSpan] = None

    @model_validator(mode="after")
    def compute_duration(self) -> "TimeLogEntry":
        """Auto-compute duration if from_time and to_time are parseable."""
        if self.duration_hr is None:
            try:
                from datetime import datetime
                fmt = "%H:%M"
                t1 = datetime.strptime(self.from_time, fmt)
                t2 = datetime.strptime(self.to_time, fmt)
                delta = (t2 - t1).total_seconds() / 3600
                if delta < 0:
                    delta += 24  # overnight span
                object.__setattr__(self, "duration_hr", round(delta, 4))
            except ValueError:
                pass
        return self


class TimeLog(BaseModel):
    """Full 24-hour time log for one DDR day."""
    entries: list[TimeLogEntry] = Field(default_factory=list)
    total_hours: Optional[float] = Field(None, description="Computed total (should equal 24)")
    npt_total_hr: Optional[float] = Field(None, ge=0)
    productive_total_hr: Optional[float] = Field(None, ge=0)

    @model_validator(mode="after")
    def validate_temporal_coherence(self) -> "TimeLog":
        """Verification Agent check: entries must sum to 24 hours (±0.25 hr tolerance)."""
        computed = sum(
            e.duration_hr for e in self.entries if e.duration_hr is not None
        )
        object.__setattr__(self, "total_hours", round(computed, 4))
        if abs(computed - 24.0) > 0.25:
            object.__setattr__(
                self,
                "_temporal_coherence_warning",
                f"Time log sums to {computed:.2f} hr (expected 24.00 hr)"
            )
        return self


# ---------------------------------------------------------------------------
# 6. Operations Summary (narrative blocks)
# ---------------------------------------------------------------------------

class OperationsSummary(BaseModel):
    """
    Narrative summary sections at the bottom of the DDR operations page.
    """
    summary_24hr: Optional[str] = Field(
        None, description="24-hour operations summary narrative"
    )
    after_midnight_operations: Optional[str] = Field(
        None, description="Operations continuing after midnight"
    )
    current_operation: Optional[str] = Field(
        None, description="Current operation at time of report"
    )
    plan_next_24hr: Optional[str] = Field(
        None, description="Planned operations for the next 24 hours"
    )
    requirements_rental_equipment: Optional[str] = Field(
        None, description="Requirements / rental equipment remarks"
    )
    remarks: Optional[str] = Field(
        None, description="General remarks, fish-in-hole, NPT explanations, etc."
    )
    npt_details_text: Optional[str] = Field(
        None, description="NPT breakdown narrative"
    )

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 7. Personnel Data
# ---------------------------------------------------------------------------

class PersonnelEntry(BaseModel):
    company: str
    role: Optional[str] = None
    count: Optional[int] = Field(None, ge=0)
    hours: Optional[float] = Field(None, ge=0)
    names: Optional[str] = None

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 8. Mud Chemical Usage
# ---------------------------------------------------------------------------

class MudChemicalEntry(BaseModel):
    """One row in the mud chemical usage table."""
    chemical_name: str = Field(..., description="Chemical product name, e.g. DC MUL 250 P")
    units: Optional[str] = Field(None, description="Unit of measure, e.g. TONNE")
    received: Optional[float] = Field(None, ge=0, description="Quantity received on location")
    used: Optional[float] = Field(None, ge=0, description="Quantity used today")
    on_location: Optional[float] = Field(None, description="Remaining on location (can be negative = deficit)")

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 9. Pump Data
# ---------------------------------------------------------------------------

class PumpData(BaseModel):
    """Data for a single mud pump."""
    pump_id: int = Field(..., ge=1, description="Pump number (1, 2, …)")
    make: Optional[str] = None
    model: Optional[str] = None
    liner_size_in: Optional[float] = Field(None, gt=0)
    stroke_in: Optional[float] = Field(None, gt=0)
    efficiency_pct: Optional[float] = Field(None, ge=0, le=100)
    pressure_psi: Optional[float] = Field(None, ge=0)
    spm: Optional[int] = Field(None, ge=0, description="Strokes per minute")
    output_lpm: Optional[float] = Field(None, ge=0, description="Output (L/min)")

    # Slow pump data (for kill-sheet use)
    slow_pump_spm_1: Optional[int] = None
    slow_pump_press_1_psi: Optional[int] = None
    slow_pump_depth_1_m: Optional[float] = None
    slow_pump_spm_2: Optional[int] = None
    slow_pump_press_2_psi: Optional[int] = None
    slow_pump_depth_2_m: Optional[float] = None

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 10. Fuel & Water
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 10a. Well Location
# ---------------------------------------------------------------------------

class WellLocation(BaseModel):
    """Geographic and datum info from the WELL & LOCATION block."""
    area: Optional[str] = Field(None, description="Area name, e.g. GUELMA")
    block_no: Optional[str] = Field(None, description="Block number, e.g. 127a")
    direction: Optional[str] = Field(None, description="Cardinal direction, e.g. NORD")
    basin: Optional[str] = Field(None, description="Basin name, e.g. ATLAS/SUD EST CONSTANTINOIS")
    fm_target: Optional[str] = Field(None, description="Formation target, e.g. TURONIAN")
    deviated: Optional[bool] = Field(None, description="True if well is deviated")
    perm_datum: Optional[str] = Field(None, description="Permanent datum, e.g. KELLY BUSHING")
    elevation_m: Optional[float] = Field(None, description="Elevation (m)")
    kb_to_gl_m: Optional[float] = Field(None, description="KB to ground level (m)")

    evidence: Optional[EvidenceSpan] = None


class FuelWaterData(BaseModel):
    fuel_daily_L: Optional[float] = Field(None, ge=0, description="Daily fuel consumption (L)")
    water_daily_m3: Optional[float] = Field(None, ge=0, description="Daily water consumption (m³)")
    fuel_on_loc_L: Optional[float] = Field(None, ge=0)
    water_on_loc_m3: Optional[float] = Field(None, ge=0)
    water_trucks_count: Optional[int] = Field(None, ge=0)
    water_truck_types: Optional[str] = None

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 11. Mud Volumes & Losses
# ---------------------------------------------------------------------------

class MudVolumes(BaseModel):
    string_m3: Optional[float] = Field(None, ge=0, description="Mud volume in drill string (m³)")
    annulus_m3: Optional[float] = Field(None, ge=0)
    pits_m3: Optional[float] = Field(None, ge=0)
    total_m3: Optional[float] = Field(None, ge=0)
    surface_losses_m3: Optional[float] = Field(None, ge=0)
    hole_losses_m3: Optional[float] = Field(None, ge=0)

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 12. String Weight & Torque
# ---------------------------------------------------------------------------

class StringWeightTorque(BaseModel):
    hook_load_act_ton: Optional[float] = Field(None, description="Actual hook load (tonnes)")
    hook_load_slack_off_ton: Optional[float] = None
    hook_load_pick_up_ton: Optional[float] = None
    hook_load_rotating_ton: Optional[float] = None
    torque_on_bottom_ft_lbf: Optional[float] = None
    torque_off_bottom_ft_lbf: Optional[float] = None
    torque_above_jar_ft_lbf: Optional[float] = None
    torque_below_jar_ft_lbf: Optional[float] = None
    weight_dp_csg_ton: Optional[float] = None

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 13. Survey Data
# ---------------------------------------------------------------------------

class SurveyStation(BaseModel):
    md_m: float = Field(..., ge=0)
    inc_deg: float = Field(..., ge=0, le=180)
    azi_deg: float = Field(..., ge=0, lt=360)
    tvd_m: Optional[float] = Field(None, ge=0)
    ns_m: Optional[float] = None  # North/South displacement
    ew_m: Optional[float] = None  # East/West displacement
    vs_m: Optional[float] = None  # Vertical section
    dls_deg_30m: Optional[float] = Field(None, ge=0, description="Dog-leg severity (°/30m)")

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 14. Daily Geology Data
# ---------------------------------------------------------------------------

class GeologyInterval(BaseModel):
    depth_from_m: float = Field(..., ge=0)
    depth_to_m: float = Field(..., ge=0)
    wc_percent: Optional[float] = Field(None, ge=0, le=100, description="Weight on cuttings (%)")
    woc_percent: Optional[float] = Field(None, ge=0, le=100, description="Weight of cuttings (%)")
    formation: Optional[str] = None
    lithology_description: Optional[str] = None

    evidence: Optional[EvidenceSpan] = None


# ---------------------------------------------------------------------------
# 15. Extracted Risk & Compliance Signals
# ---------------------------------------------------------------------------

class RiskSignal(BaseModel):
    """
    An identified risk indicator derived from any narrative section.
    Generated by the Insight Agent, not extracted verbatim.
    """
    risk_id: str = Field(..., description="Unique ID, e.g. RISK-2021-1128-001")
    category: NPTCategory
    severity: Optional[str] = Field(None, description="HIGH / MEDIUM / LOW")
    description: str = Field(..., description="Human-readable risk description")
    evidence_text: str = Field(..., description="Verbatim DDR text supporting this signal")
    evidence_span: Optional[EvidenceSpan] = None
    mitigation_taken: Optional[str] = None
    mitigation_recommended: Optional[str] = None
    responsible_party: Optional[str] = None
    status: Optional[str] = Field(None, description="OPEN / CLOSED / MONITORING")
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class ComplianceFlag(BaseModel):
    """
    A procedural compliance signal (missing approval, incomplete checklist, etc.).
    """
    flag_id: str
    flag_type: str = Field(..., description="MISSING_APPROVAL / INCOMPLETE_DOC / CONTRADICTION / OTHER")
    description: str
    evidence_text: str
    evidence_span: Optional[EvidenceSpan] = None
    severity: Optional[str] = None
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


# ---------------------------------------------------------------------------
# 16. Validation Report (Verification Agent output)
# ---------------------------------------------------------------------------

class ValidationWarning(BaseModel):
    field_path: str = Field(..., description="Dot-path to the field, e.g. 'time_log.total_hours'")
    rule: str = Field(..., description="Rule name, e.g. TEMPORAL_COHERENCE")
    expected: Optional[str] = None
    actual: Optional[str] = None
    message: str


class ValidationReport(BaseModel):
    """Summary of all automated checks run by the Verification Agent."""
    is_valid: bool = Field(..., description="True only if zero ERROR-level warnings")
    warnings: list[ValidationWarning] = Field(default_factory=list)
    errors: list[ValidationWarning] = Field(default_factory=list)
    extraction_coverage_pct: Optional[float] = Field(
        None, ge=0, le=100,
        description="% of required fields successfully populated"
    )
    human_review_required: bool = Field(
        default=False,
        description="True if agent confidence is low or hard validation rules failed"
    )


# ---------------------------------------------------------------------------
# 17. Root DDR Report Model
# ---------------------------------------------------------------------------

class DDRReport(BaseModel):
    """
    Root model for one Daily Drilling Report.
    All sections are Optional to handle partial PDFs gracefully;
    the Verification Agent flags missing required sections separately.
    """
    # === Identification ===
    report_id: Optional[str] = Field(
        None,
        description="Unique report ID generated at ingestion: <well>_<date>_<day>"
    )
    source_file: Optional[str] = Field(None, description="Original PDF filename or path")
    extraction_timestamp: Optional[str] = Field(None, description="ISO-8601 extraction timestamp")
    extractor_version: Optional[str] = Field(None, description="Extraction pipeline version")

    # === DDR Sections ===
    header: Optional[HeaderMetadata] = None
    bit_data: Optional[BitData] = None
    bha: Optional[BHATable] = None
    mud_checks: Optional[MudChecks] = None
    time_log: Optional[TimeLog] = None
    operations_summary: Optional[OperationsSummary] = None
    personnel: list[PersonnelEntry] = Field(default_factory=list)
    mud_chemicals: list[MudChemicalEntry] = Field(default_factory=list)
    pumps: list[PumpData] = Field(default_factory=list)
    fuel_water: Optional[FuelWaterData] = None
    well_location: Optional["WellLocation"] = None
    mud_volumes: Optional[MudVolumes] = None
    string_weight_torque: Optional[StringWeightTorque] = None
    surveys: list[SurveyStation] = Field(default_factory=list)
    geology: list[GeologyInterval] = Field(default_factory=list)

    # === Insight Layer (populated by Insight Agent, not extraction) ===
    risk_signals: list[RiskSignal] = Field(default_factory=list)
    compliance_flags: list[ComplianceFlag] = Field(default_factory=list)

    # === Verification Agent Output ===
    validation: Optional[ValidationReport] = None

    # -----------------------------------------------------------------------
    # Cross-section validators (Verification Agent hooks)
    # -----------------------------------------------------------------------

    @model_validator(mode="after")
    def check_npt_consistency(self) -> "DDRReport":
        """
        VERIFICATION AGENT — NPT Consistency Check.
        Rule: header.day_drl_npt_hr should match time_log.npt_total_hr (±0.5 hr).
        A mismatch is a WARNING (not an error) because the header NPT is often
        filled manually and may differ from the computed time-log NPT.
        """
        h_npt = self.header.day_drl_npt_hr if self.header else None
        tl_npt = self.time_log.npt_total_hr if self.time_log else None
        if h_npt is not None and tl_npt is not None:
            if abs(h_npt - tl_npt) > 0.5:
                warning = ValidationWarning(
                    field_path="header.day_drl_npt_hr vs time_log.npt_total_hr",
                    rule="NPT_CONSISTENCY",
                    expected=str(h_npt),
                    actual=str(tl_npt),
                    message=(
                        f"Header NPT ({h_npt} hr) ≠ Time Log computed NPT ({tl_npt} hr). "
                        "Header may reflect drilling-only NPT; time log includes all non-P codes."
                    ),
                )
                if self.validation is None:
                    object.__setattr__(
                        self,
                        "validation",
                        ValidationReport(is_valid=True, warnings=[warning], human_review_required=False),
                    )
                else:
                    self.validation.warnings.append(warning)
        return self

    @model_validator(mode="after")
    def check_depth_progression(self) -> "DDRReport":
        """
        VERIFICATION AGENT — Depth Progression Check.
        Rule: header.tmd_m must be >= bit_data.depth_in_m.
        """
        if self.header and self.bit_data:
            tmd = self.header.tmd_m
            bit_in = self.bit_data.depth_in_m
            if tmd is not None and bit_in is not None and tmd < bit_in:
                warning = ValidationWarning(
                    field_path="header.tmd_m vs bit_data.depth_in_m",
                    rule="DEPTH_PROGRESSION",
                    expected=f">= {bit_in}",
                    actual=str(tmd),
                    message=f"TMD ({tmd} m) is less than bit depth-in ({bit_in} m). Possible data entry error.",
                )
                if self.validation is None:
                    object.__setattr__(
                        self,
                        "validation",
                        ValidationReport(is_valid=False, warnings=[warning]),
                    )
                else:
                    self.validation.warnings.append(warning)
        return self

    def to_flat_json(self) -> dict:
        """
        Export a flattened dict suitable for loading into a SQL/NoSQL database.
        Preserves evidence spans so downstream analytics can cite source text.
        """
        return self.model_dump(mode="json", exclude_none=True)

    model_config = {"populate_by_name": True, "str_strip_whitespace": True}


# ---------------------------------------------------------------------------
# Quick smoke-test (run: python config.py)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import json

    # Minimal example constructed from the TFT-484 DDR (28/11/2021)
    sample = DDRReport(
        report_id="TFT-484_20211128_03",
        source_file="TP181DDR2021_11_28.PDF",
        header=HeaderMetadata(
            well_name="TFT-484",
            report_date="28/11/2021",
            day_number=3,
            rig_name="TP 181",
            field_name="TFT",
            supervisor="S. DOUGHOUM",
            superintendent="N. OUFFROUKH",
            tmd_m=168.0,
            tvd_m=167.97,
            daily_progress_m=113.0,
            formation_top="CENOMANIAN",
            formation_top_depth_m=84.0,
            afe_kd=617018,
            daily_cost_kd=10673,
            cumulative_cost_kd=87182,
            acc_free_days=54,
            last_casing_size_in=13.375,
            last_casing_shoe_m=54.0,
            day_drl_npt_hr=0.0,
            cum_drl_npt_days=0.0,
            well_objective="TFT DEVELOPMENT",
            incident_topics="NILL",
            rot_hours=13.75,
            evidence=EvidenceSpan(page_number=1, raw_text="TFT-484 168,00 m 167,97 m", extraction_confidence=0.97),
        ),
        bit_data=BitData(
            bit_number="2/U",
            bit_run_number=1,
            bit_size_in=12.25,
            manufacturer="VAREL",
            bit_type="PDC",
            iadc_code="M432",
            serial_number="6022602",
            jets="8X13",
            tfa_in2=1.037,
            depth_in_m=55.0,
            depth_out_m=168.0,
            cum_progress_m=113.0,
            cum_hours=5.26,
            cum_rop_woc_m_hr=21.48,
            wob_min_tonne=2.0,
            wob_max_tonne=12.0,
            rpm_min=60,
            rpm_max=130,
            evidence=EvidenceSpan(page_number=1, raw_text="12,250 VAREL R813DGX M432 6022602", extraction_confidence=0.95),
        ),
        bha=BHATable(
            components=[
                BHAComponent(position=1, tool_type="PDC", od_in=12.25, length_m=0.36),
                BHAComponent(position=2, tool_type="NBS", od_in=12.188, length_m=1.77),
                BHAComponent(position=3, tool_type="PC",  od_in=9.5,   length_m=6.13),
                BHAComponent(position=4, tool_type="IBS", od_in=12.188, length_m=1.74),
                BHAComponent(position=5, tool_type="SDC", od_in=9.5,   length_m=8.92),
                BHAComponent(position=6, tool_type="IBS", od_in=12.188, length_m=1.99),
                BHAComponent(position=7, tool_type="SDC", od_in=9.5,   length_m=9.13),
                BHAComponent(position=8, tool_type="XO",  od_in=9.5,   length_m=1.0),
                BHAComponent(position=9, tool_type="DC",  od_in=8.0,   length_m=137.0),
            ],
            total_bha_length_m=168.04,
            shock_sub_present=True,
        ),
        mud_checks=MudChecks(
            mud_type=MudType.OBM,
            check_time="00:01/OUT",
            sample_depth_m=168.0,
            density_sg=1.05,
            ecd_sg=1.07,
            fl_temp_c=15.0,
            fun_vis_s_qt=40.0,
            pv_cp=36.0,
            yp_lbf_100ft2=58.0,
            gel_10s_lbf_100ft2=14.0,
            gel_10m_lbf_100ft2=13.0,
            api_fl_cc_30min=9.0,
            hpht_fl_cc_30min=None,
            ph=None,
            es_volts=21300,
            h2o_pct=None,
            oil_pct=79.0,
        ),
        time_log=TimeLog(
            entries=[
                TimeLogEntry(
                    from_time="00:00", to_time="03:00",
                    phase='12.25"', code="15", sub_code="P",
                    activity="BOPs PRESSURE TEST",
                    description=(
                        "BOPs PRESSURE TEST\n"
                        "* Annular 300/1500 psi-Ok-\n"
                        "* Pipe rams, Kill line, choke Line, & 03 Master valves 300/1500 psi-ok-\n"
                        "* Blind Rams Functional Test -ok"
                    ),
                    billable_to="ENTP T2",
                    evidence=EvidenceSpan(page_number=2, raw_text="00:00-03:00 3,00 12.25\" 15 P A BOPs PRESSURE TEST", extraction_confidence=0.99),
                ),
                TimeLogEntry(
                    from_time="03:00", to_time="05:00",
                    phase='12.25"', code="14", sub_code="P",
                    activity="NIPPLE UP BELL NIPPLE & FLOW LINE",
                    description="NIPPLE UP BELL NIPPLE & FLOW LINE",
                    billable_to="ENTP T2",
                ),
                TimeLogEntry(
                    from_time="05:00", to_time="09:30",
                    phase='12.25"', code="06", sub_code="P",
                    activity="PICK UP, MAKE UP & RUN 12\"1/4 DRILLING STRING",
                    description=(
                        "PICK UP, MAKE UP & RUN 12\"1/4 DRILLING STRING\n"
                        "* Bit service : 12\"1/4 PDC Bit R813DGX -RR- SN : 6022602\n"
                        "* Run last sample w/ circulation\n"
                        "* Tag cement @ 52,64 m\n"
                        "* Displace WBM d=1.05 sg by OBM d= 1.05 sg\n"
                        "* Perform cement top job with 07 m3"
                    ),
                    depth_from_m=0.0,
                    depth_to_m=52.0,
                    billable_to="ENTP T1",
                ),
                TimeLogEntry(
                    from_time="09:30", to_time="10:15",
                    phase='12.25"', code="02", sub_code="P",
                    activity="DRILL OUT CEMENT & 13\"3/8 CASING SHOE",
                    description="DRILL OUT CEMENT & 13\"3/8 CASING SHOE\n* Medium Cement",
                    depth_from_m=52.0,
                    depth_to_m=55.0,
                    billable_to="ENTP T1",
                ),
                TimeLogEntry(
                    from_time="10:15", to_time="00:00",
                    phase='12.25"', code="02", sub_code="P",
                    activity="DRILLING 12\"1/4 NEW HOLE SECTION",
                    description=(
                        "DRILLING 12\"1/4 NEW HOLE SECTION\n"
                        "* Start drilling with reduced parameters until all stabilizers out of csg shoe\n"
                        "* Q= 2200-2600 lpm , SPP = 350-600 Psi , WOB = 2-12 t , RPM = 60-130 tr/min\n"
                        "* ROP(Daily//cumul) WC WOC: 8.22 / 21.48\n"
                        "* Ream twice each drilled single\n"
                        "* Formation : CENOMANIAN @ 84m\n"
                        "* Last Sample @ 160m: 60% Shale + 40% Gypsum"
                    ),
                    depth_from_m=55.0,
                    depth_to_m=168.0,
                    billable_to="ENTP T1",
                ),
            ],
            npt_total_hr=0.0,
        ),
        operations_summary=OperationsSummary(
            summary_24hr=(
                "BOPs PRESSURE TEST OK + NIPPLE UP BELL NIPPLE & FLOW LINE + "
                "PICK UP, MAKE UP & RUN 12\"1/4 DRILLING STRING TO 52m + "
                "DRILL OUT CEMENT & 13\"3/8 CASING SHOE F/52m TO 55m + "
                "DRILLING 12\"1/4 NEW HOLE SECTION F/55m TO 168m"
            ),
            after_midnight_operations="DRILLING 12\"1/4 NEW HOLE SECTION",
            current_operation="DRILLING 12\"1/4 NEW HOLE SECTION @ 222m",
            plan_next_24hr="DRILLING 12\"1/4 HOLE SECTION TO 9\"5/8 CSG SHOE @ +/- 560 m",
            requirements_rental_equipment="DRILLING WITH KELLY",
            npt_details_text=(
                "ENTP T3 Daily: 00.00 hrs Cumul/Monthly: 00.00 hrs\n"
                "SH/FOR NPT Daily: 00.00 hrs Cumul: 06.16 Days"
            ),
        ),
        mud_chemicals=[
            MudChemicalEntry(chemical_name="DC MUL 250 P", units="TONNE", received=None, used=2.340, on_location=3.580),
            MudChemicalEntry(chemical_name="DC MUL 250 S", units="TONNE", received=None, used=0.720, on_location=3.720),
            MudChemicalEntry(chemical_name="DC FL 650",    units="TONNE", received=None, used=0.760, on_location=3.040),
            MudChemicalEntry(chemical_name="DC POLY",      units="TONNE", received=None, used=0.720, on_location=1.440),
            MudChemicalEntry(chemical_name="DC BEN 38",    units="TONNE", received=None, used=4.250, on_location=5.750),
            MudChemicalEntry(chemical_name="LIME",         units="TONNE", received=None, used=3.000, on_location=12.000),
            MudChemicalEntry(chemical_name="SODIUM CHLORIDE", units="TONNE", received=None, used=8.000, on_location=5.000),
            MudChemicalEntry(chemical_name="CaCO3",        units="TONNE", received=None, used=18.750, on_location=15.000),
            MudChemicalEntry(chemical_name="DIESEL",       units="TONNE", received=None, used=108.000, on_location=108.000),
        ],
        pumps=[
            PumpData(
                pump_id=1, make="LEWCO", model="12-P-160",
                liner_size_in=6.5, stroke_in=12.0, efficiency_pct=96.0,
                pressure_psi=560, spm=58, output_lpm=1089.98,
                slow_pump_spm_1=30, slow_pump_press_1_psi=180, slow_pump_depth_1_m=150.0,
                slow_pump_spm_2=60, slow_pump_press_2_psi=300, slow_pump_depth_2_m=150.0,
            ),
            PumpData(
                pump_id=2, make="LEWCO", model="12-P-160",
                liner_size_in=6.5, stroke_in=12.0, efficiency_pct=96.0,
                pressure_psi=560, spm=60, output_lpm=1127.57,
                slow_pump_spm_1=30, slow_pump_press_1_psi=180, slow_pump_depth_1_m=150.0,
                slow_pump_spm_2=60, slow_pump_press_2_psi=300, slow_pump_depth_2_m=150.0,
            ),
        ],
        fuel_water=FuelWaterData(
            water_daily_m3=20.0,
            fuel_daily_L=100.0,
            water_trucks_count=4,
        ),
        mud_volumes=MudVolumes(
            string_m3=1.0,
            pits_m3=156.0,
            annulus_m3=7.0,
            total_m3=164.0,
        ),
        geology=[
            GeologyInterval(depth_from_m=55.0,  depth_to_m=84.0,  wc_percent=7.25,  woc_percent=25.89, formation="TURONIAN"),
            GeologyInterval(depth_from_m=84.0,  depth_to_m=168.0, wc_percent=8.62,  woc_percent=20.29, formation="CENOMANIAN"),
        ],
        surveys=[
            SurveyStation(md_m=0.0, inc_deg=1.0, azi_deg=0.0, tvd_m=0.0, ns_m=0.0, ew_m=0.0, vs_m=0.0, dls_deg_30m=0.0),
        ],
        compliance_flags=[
            ComplianceFlag(
                flag_id="CF-2021-1128-001",
                flag_type="MISSING_APPROVAL",
                description="IWCF certificates missing for most ENTP personnel — only 01 Tool Pusher has certificate.",
                evidence_text="NEED TO COMPLETE IWCF CERTIFICATES FOR ENTP PERSONNEL - ONLY 01 TOOL PUSHER HAVE CERTIFICATE-",
                severity="HIGH",
                confidence=0.98,
            ),
            ComplianceFlag(
                flag_id="CF-2021-1128-002",
                flag_type="INCOMPLETE_DOC",
                description="Multiple calibration certificates missing (Koomey, Choke Manifold, Crown Block, Traveling Block, REA, Drawworks, Crane & Forklift).",
                evidence_text="NEED TO COMPLETE CERTICATES OF : KOOMEY, CHOKE MANIFOLD, CROWN BLOCK, TRAVELING BLOCK, REA, DRAWWORKS, CRANE & FORKLIFT.",
                severity="HIGH",
                confidence=0.97,
            ),
            ComplianceFlag(
                flag_id="CF-2021-1128-003",
                flag_type="INCOMPLETE_DOC",
                description="Missing calibration certificates for pressure gauges.",
                evidence_text="MISSING CALIBRATION CERTIFICATES FOR PRESSURE GUAGES",
                severity="MEDIUM",
                confidence=0.96,
            ),
        ],
        risk_signals=[
            RiskSignal(
                risk_id="RISK-2021-1128-001",
                category=NPTCategory.EQUIPMENT,
                severity="MEDIUM",
                description="Two Koomey unit gauges damaged — BOP control system integrity at risk.",
                evidence_text="NEED TO FIX OR CHANGE DAMAGED 02 GAUGES OF KOOMEY UNIT",
                mitigation_recommended="Repair or replace gauges before next BOP test.",
                status="OPEN",
                confidence=0.95,
            ),
        ],
    )

    print("✅  DDR schema smoke-test PASSED")
    print(f"   Report ID   : {sample.report_id}")
    print(f"   Well        : {sample.header.well_name}")
    print(f"   Date        : {sample.header.report_date}")
    print(f"   TMD         : {sample.header.tmd_m} m")
    print(f"   BHA items   : {len(sample.bha.components)}")
    print(f"   Time entries: {len(sample.time_log.entries)}")
    print(f"   Time total  : {sample.time_log.total_hours} hr")
    print(f"   Compliance  : {len(sample.compliance_flags)} flags")
    print(f"   Risk signals: {len(sample.risk_signals)}")
    print()
    print("📄  Flat JSON (first 80 chars of each top-level key):")
    flat = sample.to_flat_json()
    for k, v in flat.items():
        snippet = str(v)[:80].replace("\n", " ")
        print(f"   {k:30s}: {snippet}")
