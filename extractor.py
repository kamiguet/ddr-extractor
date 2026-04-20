"""
extractor.py — DDR Extraction Pipeline
========================================
Converts a SONATRACH Daily Drilling Report (PDF or pre-processed ZIP bundle)
into a fully-populated DDRReport Pydantic model.

Supported input formats
-----------------------
1. ZIP bundle  (.pdf that is really a zip)  — contains N.txt + N.jpeg per page
2. Native PDF  (.pdf with embedded text)    — parsed via pdfplumber
3. Scanned PDF (.pdf, image-only pages)     — falls back to PaddleOCR

Extraction strategy per section
--------------------------------
Section         | Method
----------------|-------------------------------------------------------
Header          | Regex patterns on page-1 text (label→value proximity)
Bit Data        | Regex on page-1 text (side-by-side label/value column)
BHA Table       | Regex on page-1 text (tabular rows: OD TOOL TYPE JTS LENGTH)
Mud Checks      | Regex on page-1 text (label/value pairs, two-column)
Time Log        | Regex on page-2 text (FROM-TO rows with description blocks)
Operations Narr.| Section-header anchors on page-2 text
Personnel       | Regex on page-2 text (paired-column table)
Mud Chemicals   | Regex on page-1 text (label TONNE used on-loc)
Pump Data       | Regex on page-1 text
Geology         | Regex on page-1 text (FROM TO W.C W.O.C FORMATION)
Survey          | Regex on page-1 text (MD INC AZI TVD rows)
Remarks/Req.    | Section-header anchors on page-3 text

Each extracted value carries an EvidenceSpan with:
  - page_number  (1-based)
  - raw_text     (the matched string)
  - extraction_confidence (0.0–1.0)

Usage
-----
    from extractor import DDRExtractor
    report = DDRExtractor("TP181DDR2021_11_28.PDF").extract()
    print(report.model_dump_json(indent=2))
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

# ── optional pdfplumber for native/text PDFs ─────────────────────────────────
try:
    import pdfplumber
    _HAS_PDFPLUMBER = True
except ImportError:
    _HAS_PDFPLUMBER = False

# ── optional pymupdf + pytesseract for scanned/image-only PDFs ───────────────
try:
    import fitz as _fitz          # PyMuPDF  (pip install pymupdf)
    _HAS_FITZ = True
except ImportError:
    _HAS_FITZ = False

try:
    import pytesseract as _tess
    from PIL import Image as _PILImage
    _HAS_TESSERACT = True
except ImportError:
    _HAS_TESSERACT = False


def _ocr_page(page_obj) -> str:
    """
    Render a PyMuPDF page at 2x zoom (~144 dpi) and OCR with Tesseract.
    Returns extracted text, or empty string on any failure.

    Tesseract install:
      Windows : https://github.com/UB-Mannheim/tesseract/wiki  (add to PATH)
      Linux   : sudo apt install tesseract-ocr
      macOS   : brew install tesseract
    """
    if not _HAS_FITZ or not _HAS_TESSERACT:
        return ""
    try:
        mat = _fitz.Matrix(2.0, 2.0)
        pix = page_obj.get_pixmap(matrix=mat, colorspace=_fitz.csGRAY)
        img = _PILImage.frombytes("L", [pix.width, pix.height], pix.samples)
        # --psm 6 = uniform text block, best for DDR form layout
        return _tess.image_to_string(img, config="--psm 6 --oem 3")
    except Exception:
        return ""

from config import (
    BHAComponent,
    BHATable,
    BitData,
    ComplianceFlag,
    DDRReport,
    EvidenceSpan,
    FuelWaterData,
    GeologyInterval,
    HeaderMetadata,
    MudChemicalEntry,
    MudChecks,
    MudType,
    MudVolumes,
    NPTCategory,
    OperationsSummary,
    PersonnelEntry,
    PumpData,
    RiskSignal,
    StringWeightTorque,
    SurveyStation,
    TimeLog,
    TimeLogEntry,
    ValidationReport,
    ValidationWarning,
    WellLocation,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _num(s: str) -> Optional[float]:
    """Parse a European-formatted number string → float.
    Handles:
      '168,00'    → 168.0   (European decimal comma)
      '1 246,98'  → 1246.98 (French space-thousands separator)
      '1 100'     → 1100.0  (space-thousands, integer)
      '-21,250'   → -21.25  (negative European)
      '168.00'    → 168.0   (standard decimal)
    """
    if not s:
        return None
    s = s.strip().replace("\xa0", "")
    # Preserve leading minus sign
    negative = s.startswith("-")
    s_work = s.lstrip("-").replace(" ", "").replace(",", ".")
    try:
        val = float(s_work)
        return -val if negative else val
    except ValueError:
        pass
    s2 = s.replace(",", ".")
    try:
        return float(s2)
    except ValueError:
        return None


def _ev(page: int, raw: str, conf: float = 0.85) -> EvidenceSpan:
    return EvidenceSpan(page_number=page, raw_text=raw[:300], extraction_confidence=conf)


def _header_from_filename(path: Path) -> dict:
    """
    Parse well name, rig name, and report date from the PDF filename.
    Handles patterns like:
      DDR-TP180-TRA1-2014-12-29.pdf   → well=TRA1, rig=TP180, date=2014-12-29
      DDR-TP180-TRA1-2014-11.15.pdf   → well=TRA1, rig=TP180, date=2014-11-15
      DDR_TFT-484_2021_11_28.pdf      → well=TFT-484, rig=UNKNOWN, date=2021-11-28
    Returns a dict with keys: well, rig, date_str (YYYY-MM-DD), day_num (None if unknown)
    """
    stem = path.stem
    result = {"well": None, "rig": None, "date_str": None, "day_num": None}

    # Date: YYYY-MM-DD or YYYY-MM.DD
    m_date = re.search(r'(\d{4})[-.](\d{2})[-.](\d{2})', stem)
    if m_date:
        result["date_str"] = f"{m_date.group(1)}-{m_date.group(2)}-{m_date.group(3)}"

    # Rig: TP180, TP181, etc. — e.g. DDR-TP180-TRA1 or TP181DDR
    m_rig = re.search(r'(?:^|[-_])((TP|RIG)\s*\d+)(?:[-_]|$)', stem, re.IGNORECASE)
    if m_rig:
        result['rig'] = re.sub(r'\s+', ' ', m_rig.group(1).upper())

    # Well: the token after the rig token in the filename
    # e.g. DDR-TP180-TRA1-2014 → TRA1; DDR-TP180-HMD1-2015 → HMD1
    if result['rig']:
        rig_pat = re.escape(result['rig'])
        m_well = re.search(rig_pat + r'[-_\s]+([A-Z][\w]{0,8})(?=[-_\s]\d{4}|$)', stem, re.IGNORECASE)
        if m_well:
            candidate = m_well.group(1).upper()
            if not re.match(r'^TP', candidate) and not re.match(r'^\d{4}$', candidate):
                result['well'] = candidate
    # Fallback: first LETTERNUMBER token that looks like a well name
    if not result['well']:
        for token in re.split(r'[-_]', stem):
            if re.match(r'^[A-Z]{2,}\d+$', token, re.IGNORECASE) and not re.match(r'^TP\d', token, re.IGNORECASE):
                result['well'] = token.upper()
                break


    return result


def _first(pattern: str, text: str, flags: int = re.IGNORECASE) -> Optional[re.Match]:
    return re.search(pattern, text, flags)


def _findall(pattern: str, text: str, flags: int = re.IGNORECASE) -> list[re.Match]:
    return list(re.finditer(pattern, text, flags))


# ─────────────────────────────────────────────────────────────────────────────
# Document loader — abstracts ZIP bundle vs. real PDF
# ─────────────────────────────────────────────────────────────────────────────

class _PageData:
    """Holds per-page text and image path for one DDR page."""
    def __init__(self, number: int, text: str, image_path: Optional[Path] = None):
        self.number = number          # 1-based
        self.text = text.replace("\r\n", "\n").replace("\r", "\n")
        self.image_path = image_path  # JPEG path if available (for OCR fallback)


def _load_pages(source: str | Path) -> list[_PageData]:
    """
    Load page text from the source file.

    Dispatch order:
      1. ZIP bundle (the pre-processed format used by this project)
      2. Native PDF with embedded text (pdfplumber)
      3. Image-only PDF — raises NotImplementedError (PaddleOCR hook goes here)
    """
    path = Path(source)

    # ── 1. ZIP bundle ─────────────────────────────────────────────────────────
    if zipfile.is_zipfile(path):
        pages: list[_PageData] = []
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            # Discover page count from manifest if present
            if "manifest.json" in names:
                manifest = json.loads(zf.read("manifest.json"))
                num_pages = manifest.get("num_pages", 0)
            else:
                # Infer from *.txt files named 1.txt, 2.txt …
                txt_names = sorted(n for n in names if re.match(r"^\d+\.txt$", n))
                num_pages = len(txt_names)

            for i in range(1, num_pages + 1):
                txt_name = f"{i}.txt"
                img_name = f"{i}.jpeg"
                text = zf.read(txt_name).decode("utf-8", errors="replace") if txt_name in names else ""
                # Optionally extract image to /tmp for OCR fallback
                img_path: Optional[Path] = None
                if img_name in names:
                    img_path = Path(f"/tmp/ddr_page_{i}.jpeg")
                    img_path.write_bytes(zf.read(img_name))
                pages.append(_PageData(i, text, img_path))
        return pages

    # ── 2. Native PDF ─────────────────────────────────────────────────────────
    if _HAS_PDFPLUMBER:
        pages = []
        with pdfplumber.open(path) as pdf:
            for i, page in enumerate(pdf.pages, start=1):
                text = page.extract_text() or ""
                pages.append(_PageData(i, text))
        if any(p.text.strip() for p in pages):
            return pages

    # ── 3. Native PDF opened with PyMuPDF — extract embedded text first ─────────
    if _HAS_FITZ:
        pages_fitz: list[_PageData] = []
        try:
            doc = _fitz.open(str(path))
            for i, pg in enumerate(doc, start=1):
                text = pg.get_text() or ""
                pages_fitz.append(_PageData(i, text))
            doc.close()
            if any(p.text.strip() for p in pages_fitz):
                return pages_fitz   # embedded text found — done
            # No embedded text → fall through to OCR
        except Exception:
            pass   # corrupt / password-protected → try OCR anyway

    # ── 4. OCR fallback (scanned / image-only PDF) ───────────────────────────
    # Requires: pip install pymupdf pytesseract pillow
    # Also requires Tesseract binary on PATH:
    #   Windows: https://github.com/UB-Mannheim/tesseract/wiki
    #   Linux  : sudo apt install tesseract-ocr
    #   macOS  : brew install tesseract
    if _HAS_FITZ and _HAS_TESSERACT:
        pages_ocr: list[_PageData] = []
        try:
            doc = _fitz.open(str(path))
            for i, pg in enumerate(doc, start=1):
                text = _ocr_page(pg)
                pages_ocr.append(_PageData(i, text))
            doc.close()
            if any(p.text.strip() for p in pages_ocr):
                return pages_ocr
        except Exception as ocr_err:
            raise RuntimeError(
                f"OCR failed on {path.name}: {ocr_err}\n"
                "Check that Tesseract is installed and on PATH."
            ) from ocr_err

    # ── Nothing worked ───────────────────────────────────────────────────────
    missing = []
    if not _HAS_PDFPLUMBER: missing.append("pdfplumber")
    if not _HAS_FITZ:       missing.append("pymupdf")
    if not _HAS_TESSERACT:  missing.append("pytesseract + pillow")
    raise RuntimeError(
        f"Cannot read '{path.name}'.\n"
        f"Missing packages: {', '.join(missing) if missing else 'unknown'}\n"
        "Install with:  pip install pdfplumber pymupdf pytesseract pillow\n"
        "And Tesseract: https://github.com/UB-Mannheim/tesseract/wiki"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Section extractors — one function per DDR section
# ─────────────────────────────────────────────────────────────────────────────

class _SectionExtractor:
    """
    Stateless collection of per-section extraction methods.
    Each method receives the full page text (string) and the 1-based page number,
    and returns the appropriate Pydantic model (or None on failure).
    """

    # ── Header ────────────────────────────────────────────────────────────────

    @staticmethod
    def header(p1: str, page: int = 1, source_path: Optional[Path] = None) -> Optional[HeaderMetadata]:
        """Extract the top-of-report header block from page-1 text.
        Falls back to filename parsing when OCR/regex cannot find well or date.
        """

        # ── Detect document type — Move Report has different structure ──────────
        _is_move_report = bool(re.search(r"Daily\s+Move\s+Report", p1, re.IGNORECASE))
        if _is_move_report:
            # Move report: extract what we can from the simpler header
            well = report_date = day_num = rig = supervisor = superintendent = None
            field = afe_kd = daily_kd = cum_kd = acc_free = objective = None
            tmd = tvd = formation = form_depth = progress = rot = None
            m_mv = re.search(
                r"(TRA\d[\w\s]*?)\s+(\d{2}/\d{2}/\d{4})\s+(\d+M?)\s+(TP\s*\d+)",
                p1, re.IGNORECASE
            )
            if m_mv:
                well = m_mv.group(1).strip()
                report_date = m_mv.group(2)
                day_num_raw = m_mv.group(3).replace("M","")
                day_num = int(day_num_raw) if day_num_raw.isdigit() else None
                rig = m_mv.group(4).strip()
            m_mv2 = re.search(
                r"^([\w,\.\s/]+?)\s+(KHM\d|\w{3,6}\d?)\s+(\d+)\s+days\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)",
                p1, re.MULTILINE
            )
            if m_mv2:
                parts = m_mv2.group(1).strip().split("/")
                supervisor = parts[0].strip() if parts else None
                superintendent = parts[1].strip() if len(parts) > 1 else None
                acc_free = int(m_mv2.group(3))
                afe_kd = int(m_mv2.group(4)) * 1000 + int(m_mv2.group(5))
                daily_kd = int(m_mv2.group(6)) * 1000 + int(m_mv2.group(7))
            m_field_mv = re.search(r"FIELD\s+NAME\s*:.*?(\w[\w\s]+?)(?:\s+DIST|\s*/)", p1, re.IGNORECASE)
            field = m_field_mv.group(1).strip() if m_field_mv else None
            m_inc = _first(r"ACCIDENT\s*/\s*INCIDENT\s+TOPICS\s*:\s*\n(.+?)\n", p1)
            incident = m_inc.group(1).strip() if m_inc else None
            if not well and source_path:
                fb = _header_from_filename(source_path)
                well = fb.get("well") or source_path.stem
                report_date = report_date or fb.get("date_str")
                rig = rig or fb.get("rig") or "UNKNOWN"
            return HeaderMetadata(
                well_name=well or source_path.stem,
                report_date=report_date or "1900-01-01",
                day_number=day_num,
                rig_name=rig or "UNKNOWN",
                field_name=field,
                supervisor=supervisor,
                superintendent=superintendent,
                afe_kd=afe_kd,
                daily_cost_kd=daily_kd,
                cumulative_cost_kd=cum_kd,
                acc_free_days=acc_free,
                incident_topics=incident,
                evidence=_ev(page, f"MoveReport Well={well} Date={report_date}", 0.80),
            )

        # ── Detect template: flat-line (2014/2015 style) vs multi-line (2021 style) ──
        # Flat-line: all header fields on ONE data line after the label row.
        # TMD/TVD may contain space-thousands: "2 257,00 m" or "1 694,00 m"
        # DFS and TMD may be fused when no space: "290,002 257,00 m" → handle with flexible sep
        _flat = _first(
            r"WELL\s*&\s*SIDETRACK\s*:.*?ROT:\s*\n"
            r"([\w][\w\-]+(?:\s+ST\d+)?)\s+"        # well name (+ optional ST1/ST2)
            r"(\d{2}/\d{2}/\d{4})\s+"               # date
            r"(\d+)\s+"                              # day number
            r"[\d,]+\s+"                             # DOP (skip)
            r"[\d,]+\s+"                             # DFS (skip)  ← was fusing with TMD
            r"([\d][\d\s,]*?)\s*m\s+"               # TMD (space-thousands safe)
            r"([\d][\d\s,]*?)\s*m"                  # TVD
            r"(?:\s+([\w/][\w\s\-/]+?)\s*@\s*([\d][\d\s,]*?)\s*m)?"  # formation @ depth
            r"(?:\s+([\d][\d\s,]*?)\s*m)?"          # progress
            r"(?:\s+([\d][\d\s,]*?)\s*hr)?",        # ROT
            p1, re.DOTALL
        )
        _is_flat = _flat is not None

        # ── Well, date, day, depths via split-on-m strategy ──────────────────────
        if _is_flat:
            well        = _flat.group(1).strip()
            report_date = _flat.group(2)
            day_num     = int(_flat.group(3))

            # Extract depths by splitting the values line on ' m ' boundaries.
            # This handles DFS/TMD fusion like '290,002 257,00 m' correctly.
            _vline_raw = p1.split("\n")[4] if len(p1.split("\n")) > 4 else ""
            _parts = re.split(r"\s+m(?=\s|$)", _vline_raw)

            def _last_num_in(s: str) -> Optional[float]:
                m = re.search(r"(\d{1,2}\s\d{3}[,\.]\d+|\d+[,\.]\d+|\d{3,4})\s*$", s.strip())
                return _num(m.group(1)) if m else None

            def _first_num_in(s: str) -> Optional[float]:
                m = re.search(r"^\s*(\d{1,2}\s\d{3}[,\.]\d+|\d+[,\.]\d+|\d+)", s.strip())
                return _num(m.group(1)) if m else None

            tmd = _last_num_in(_parts[0]) if _parts else None
            tvd = _first_num_in(_parts[1]) if len(_parts) > 1 else None

            # Formation depth: after '@' in parts[2]
            form_depth = None
            formation  = None
            if len(_parts) > 2:
                m_at = re.search(r"@\s*([\d][\d\s,]*)", _parts[2])
                if m_at:
                    form_depth = _num(m_at.group(1))
                m_form = re.search(r"([A-Z]{4,}[\w\s\-/]+?)\s*@", _parts[2])
                if m_form:
                    formation = m_form.group(1).strip()

            progress = _first_num_in(_parts[3]) if len(_parts) > 3 else None
            m_rot = re.search(r"([\d,]+)\s+hr", _vline_raw)
            rot = _num(m_rot.group(1)) if m_rot else None
        else:
            # Multi-line layout (2021+)
            m_id = _first(
                r"WELL\s*&\s*SIDETRACK\s*:.*?\n([\w][\w\-]+)\s+([\d,]+)\s*m\s+([\d,]+)\s*m",
                p1, re.DOTALL
            )
            well = m_id.group(1).strip() if m_id else None
            m_date = _first(r"(\d{2}/\d{2}/\d{4})\s+(\d+)", p1)
            report_date = m_date.group(1) if m_date else None
            day_num = int(m_date.group(2)) if m_date else None
            m_depths = _first(
                r"([\d,]+)\s*m\s+([\d,]+)\s*m\s+\w+\s*@\s*([\d,]+)\s*m\s+([\d,]+)\s*m", p1
            )
            tmd        = _num(m_depths.group(1)) if m_depths else None
            tvd        = _num(m_depths.group(2)) if m_depths else None
            form_depth = _num(m_depths.group(3)) if m_depths else None
            progress   = _num(m_depths.group(4)) if m_depths else None
            formation  = None
            m_rot = _first(r"([\d,]+)\s+hr\s*\n", p1)
            rot = _num(m_rot.group(1)) if m_rot else None

        # ── Formation (fallback for both templates) ─────────────────────────────
        if not formation:
            m_form = _first(
                r"(CENOMANO[\-\w]*|CENOMANIAN|TURONIAN|ORDOVICIAN|TRIASSIC|DEVONIAN|TRIAS|ALBIAN)",
                p1, re.IGNORECASE
            )
            formation = m_form.group(1).upper() if m_form else None

        # ── Rig name ────────────────────────────────────────────────────────────
        # Flat template: rig appears on the flat values line, e.g. "... TP 180 NORD ..."
        rig = None
        if _is_flat:
            # Flat values line: "MS,BOUHABILA / R. AISSI TP 180 NORD CONSTANTINOIS 223 days ..."
            m_rig_flat = _first(r"\b(TP\s*\d+)\b", p1)
            rig = re.sub(r"\s+", " ", m_rig_flat.group(1).upper()) if m_rig_flat else None
        else:
            m_rig = _first(r"RIG\s+NAME\s*&\s*No\s*:.*?\n(TP\s*\d+)", p1)
            rig = m_rig.group(1).strip() if m_rig else None
            if not rig:
                m_rig2 = _first(r"\n(TP\s+\d+)\s*\n", p1)
                rig = m_rig2.group(1).strip() if m_rig2 else None

        # ── Supervisor, field, AFE, DAILY, CUM costs ────────────────────────────
        supervisor = superintendent = None
        field = afe_kd = daily_kd = cum_kd = None
        acc_free = None

        if _is_flat:
            # Flat template: all on one line after label row
            # "MS,BOUHABILA / R. AISSI TP 180 NORD CONSTANTINOIS 223 days 958 159 2 946 186 128 EXPLORATORY"
            m_vline = _first(
                r"SUPERVISOR/SUPERINTENDENT.*?WELL OBJECTIVE:\s*\n([^\n]+)", p1
            )
            if m_vline:
                vraw = m_vline.group(1).strip()
                # Extract: supervisor/super | rig | field | acc_free | AFE(2 nums) | DAILY(2 nums) | CUM(2 nums) | objective
                m_v = re.match(
                    r"^(.*?)\s+(TP\s*\d+)\s+([\w\s]+?)\s+(\d+)\s+days\s+"
                    r"(\d+)\s+(\d+)\s+"          # AFE = n1*1000+n2
                    r"(\d+)\s+(\d+)\s+"          # DAILY = n3*1000+n4
                    r"(\d+)\s+(\d+)\s+"          # CUM = n5*1000+n6
                    r"([\w\s]+?)\s*$",            # objective
                    vraw
                )
                if not m_v:
                    # Try variant where DFS and DAILY are fused (no extra space)
                    m_v = re.match(
                        r"^(.*?)\s+(TP\s*\d+)\s+([\w\s]+?)\s+(\d+)\s+days\s+"
                        r"(\d+)\s+(\d+)\s+"
                        r"(\d+)\s+(\d+)\s+"
                        r"(\d+)\s+(\d+)\s*"
                        r"(EXPLORATORY|DEVELOPMENT|APPRAISAL)?\s*$",
                        vraw, re.IGNORECASE
                    )
                if m_v:
                    name_raw = m_v.group(1).strip()
                    # Split on ' / ' (with spaces) to avoid splitting on slashes in names
                    if " / " in name_raw:
                        parts = [x.strip() for x in name_raw.split(" / ", 1)]
                        supervisor = parts[0].strip()
                        superintendent = parts[1].strip() if len(parts) > 1 else None
                    elif "/" in name_raw:
                        parts = [x.strip() for x in name_raw.split("/", 1)]
                        supervisor = parts[0].strip()
                        superintendent = parts[1].strip() if len(parts) > 1 else None
                    else:
                        supervisor = name_raw
                    field_raw = m_v.group(3).strip()
                    # Field is the geographic area — only filter single generic direction words
                    _single_dirs = {"NORD", "SUD", "EST", "OUEST"}
                    field = field_raw if field_raw not in _single_dirs else None
                    acc_free   = int(m_v.group(4))
                    afe_kd     = int(m_v.group(5)) * 1000 + int(m_v.group(6))
                    daily_kd   = int(m_v.group(7)) * 1000 + int(m_v.group(8))
                    cum_kd     = int(m_v.group(9)) * 1000 + int(m_v.group(10))
                    objective  = m_v.group(11).strip()
                else:
                    # Simpler fallback: use only first line of vraw
                    first_line = vraw.split("\n")[0].strip()
                    m_sup = re.search(r"^([\w,\.\s]+/[\w\.\s]+?)\s+TP", first_line)
                    if m_sup:
                        parts = [x.strip() for x in m_sup.group(1).split("/")]
                        supervisor, superintendent = parts[0], parts[1] if len(parts) > 1 else None
                    m_acc2 = re.search(r"(\d+)\s+days", first_line)
                    acc_free = int(m_acc2.group(1)) if m_acc2 else None
                    # Extract cost nums after "days": pairs of ints form AFE, DAILY, CUM
                    # e.g. "958 159 2 946 298 005 EXPLORATORY"
                    after_days = first_line[m_acc2.end():] if m_acc2 else first_line
                    cost_nums = re.findall(r"\d+", after_days)
                    if len(cost_nums) >= 6:
                        # Each cost is 3-digit prefix + 3-digit suffix (space-separated)
                        # e.g. 958 159 → 958159, 2 946 → 2946, 298 005 → 298005
                        def _pair(a, b):
                            # if first part is < 4 digits, it's a true thousands prefix
                            return int(a) * 1000 + int(b) if len(a) <= 3 else int(a + b)
                        afe_kd   = _pair(cost_nums[0], cost_nums[1])
                        daily_kd = _pair(cost_nums[2], cost_nums[3])
                        cum_kd   = _pair(cost_nums[4], cost_nums[5])
                    objective_m = re.search(r"\b(EXPLORATORY|DEVELOPMENT|APPRAISAL)\b", first_line, re.IGNORECASE)
                    objective = objective_m.group(1).capitalize() if objective_m else None
                    # Field: token between rig and acc_free days
                    m_field_flat = re.search(r"TP\s*\d+\s+([\w\s]+?)\s+\d+\s+days", first_line, re.IGNORECASE)
                    if m_field_flat:
                        field = m_field_flat.group(1).strip()
        else:
            # Multi-line template (2021)
            m_costs_line = _first(r"DAILY\s*\(KD\)\s*:\s*CUM\s*\(KD\)\s*:\s*\n(.*)\n", p1)
            if m_costs_line:
                raw = m_costs_line.group(1).strip()
                m_cl = re.match(r"^(.*?)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s*$", raw)
                if m_cl:
                    name_part = m_cl.group(1).strip()
                    daily_kd  = int(m_cl.group(2)) * 1000 + int(m_cl.group(3))
                    cum_kd    = int(m_cl.group(4)) * 1000 + int(m_cl.group(5))
                    if "/" in name_part:
                        parts = [x.strip() for x in name_part.split("/")]
                        supervisor, superintendent = parts[0], parts[1] if len(parts) > 1 else None
                    else:
                        supervisor = name_part
            m_afe = _first(r"(?:SUPERVISOR/SUPERINTENDENT|AFE\s*\(KD\))\s*:.*?\n([\d\s]+)\n", p1)
            afe_kd = float(m_afe.group(1).replace(" ", "")) if m_afe else None
            m_acc = _first(r"ACC\.\s*FREE\s*:\s*(\d+)\s*days", p1)
            acc_free = int(m_acc.group(1)) if m_acc else None
            m_obj = _first(r"WELL\s+OBJECTIVE\s*:\s*\n(.+?)\n", p1)
            objective = m_obj.group(1).strip() if m_obj else None

        # ── Field name fallback ─────────────────────────────────────────────────
        if not field:
            if well and "-" in well:
                field = well.split("-")[0].strip()
            else:
                m_field = _first(r"FIELD\s*:\s*((?!AFE|KD|No|ACC)[\w]{2,})", p1)
                field = m_field.group(1).strip() if m_field else None

        # ── Incident / accident topics ──────────────────────────────────────────
        m_inc = _first(r"ACCIDENT\s*/\s*INCIDENT\s+TOPICS\s*:\s*\n(.+?)\n", p1)
        incident = m_inc.group(1).strip() if m_inc else None

        # ── Casing shoe ─────────────────────────────────────────────────────────
        m_csg = _first(r"([\d,.]+)\s*in\s*@\s*([\d,]+)\s*m", p1)
        csg_size = _num(m_csg.group(1)) if m_csg else None
        csg_shoe = _num(m_csg.group(2)) if m_csg else None

        # ── BOP test date ───────────────────────────────────────────────────────
        bop_date = None
        safe_date = None
        # Labels are on one line, values on the next — find both together
        for idx_l, _line in enumerate(p1.split("\n")):
            if re.search(r"L\.BOP\s+TEST", _line, re.IGNORECASE) or \
               re.search(r"L\.SAFETY\s+MEETG", _line, re.IGNORECASE):
                # Labels line found — values are on this line or next
                lines_local = p1.split("\n")
                # Check if date is on same line
                dates_same = re.findall(r"\d{2}/\d{2}/\d{4}", _line)
                # Check next line too
                next_line = lines_local[idx_l + 1] if idx_l + 1 < len(lines_local) else ""
                dates_next = re.findall(r"\d{2}/\d{2}/\d{4}", next_line)
                all_dates = dates_same + dates_next

                # BOP TEST comes before SAFETY MEETG on the label line
                bop_pos  = _line.find("BOP TEST") if "BOP TEST" in _line else _line.find("BOP")
                safe_pos = _line.find("SAFETY")

                if all_dates:
                    # Assign first date to BOP, second (or same) to safety meeting
                    try:
                        bop_date = datetime.strptime(all_dates[0], "%d/%m/%Y").date()
                    except ValueError:
                        pass
                    try:
                        safe_date = datetime.strptime(
                            all_dates[1] if len(all_dates) > 1 else all_dates[0],
                            "%d/%m/%Y"
                        ).date()
                    except ValueError:
                        pass
                break

        # Fallback: search whole page with DOTALL for BOP date only
        if not bop_date:
            m_bop = _first(r"L\.\s*BOP\s*TEST\s*:.*?(\d{2}/\d{2}/\d{4})", p1, re.DOTALL)
            if m_bop:
                try:
                    bop_date = datetime.strptime(m_bop.group(1).strip(), "%d/%m/%Y").date()
                except ValueError:
                    pass

        # ── NPT — handles both "DAY DRL NPT:" (2021) and "DAILY NPT:" (2014) ───
        m_npt = _first(r"(?:DAY(?:\s+DRL)?\s+NPT|DAILY\s+NPT)\s*:.*?([\d,]+)\s*hr", p1, re.DOTALL)
        day_npt = _num(m_npt.group(1)) if m_npt else None

        m_cnpt = _first(r"(?:CUM(?:\s+DRL)?\s+NPT|CUM\s+NPT)\s*:.*?([\d,]+)\s*days", p1, re.DOTALL)
        cum_npt = _num(m_cnpt.group(1)) if m_cnpt else None
        # ── Filename fallback when OCR/regex missed key fields ──────────────────
        if (not well or not report_date) and source_path is not None:
            fb = _header_from_filename(source_path)
            if not well:
                well = fb.get("well") or source_path.stem
            if not report_date:
                report_date = fb.get("date_str")
            if not rig:
                rig = fb.get("rig") or "UNKNOWN"
        # Absolute last resort — derive everything from filename
        if not well or not report_date:
            if source_path is not None:
                fb = _header_from_filename(source_path)
                well = well or fb.get("well") or source_path.stem
                report_date = report_date or fb.get("date_str") or "1900-01-01"
                rig = rig or fb.get("rig") or "UNKNOWN"
            else:
                return None


        return HeaderMetadata(
            well_name=well,
            report_date=report_date,
            day_number=day_num,
            rig_name=rig or "UNKNOWN",
            field_name=field,
            supervisor=supervisor,
            superintendent=superintendent,
            tmd_m=tmd,
            tvd_m=tvd,
            daily_progress_m=progress,
            formation_top=formation,
            formation_top_depth_m=form_depth,
            afe_kd=afe_kd,
            daily_cost_kd=daily_kd,
            cumulative_cost_kd=cum_kd,
            acc_free_days=acc_free,
            well_objective=objective,
            incident_topics=incident,
            last_casing_size_in=csg_size,
            last_casing_shoe_m=csg_shoe,
            last_bop_test_date=bop_date,
            last_safety_meeting_date=safe_date,
            day_drl_npt_hr=day_npt,
            cum_drl_npt_days=cum_npt,
            rot_hours=rot,
            evidence=_ev(page, f"Well={well} Date={report_date} TMD={tmd}", 0.92),
        )

    # ── Bit Data ──────────────────────────────────────────────────────────────

    @staticmethod
    def bit_data(p1: str, page: int = 1) -> Optional[BitData]:
        """
        Extract bit data. Handles two layouts:
        - 2021 style: one value per line, anchored by serial number
        - 2014 style: label + two values on same line (two bit runs side by side)
        """
        lines = p1.split("\n")

        def label_val(label: str, text: str, idx: int = 0) -> Optional[str]:
            """Find label in text, return first value token(s) after it on the same line.
            Uses a tight match: captures up to two space-separated tokens that look like
            data values (alphanumeric, commas, slashes, X for jet sizes)."""
            m = re.search(
                label + r"[^:\n]*?(?:\([^)]+\))?\s+"
                        r"([\dA-Z][\w,./X\*-]*)(?:\s+([\dA-Z][\w,./X\*-]*))?",
                text, re.IGNORECASE
            )
            if not m:
                return None
            grps = [g for g in m.groups() if g]
            return grps[idx] if idx < len(grps) else grps[-1] if grps else None

        def jets_val(text: str) -> Optional[str]:
            """Extract jet specification like 1X16,3X18 from BIT JETS line.
            Takes only the first match to avoid duplicating two-run columns."""
            m = re.search(r"BIT\s+JETS[^:\n]*?\s+(\d+X\d+(?:[,\s]+\d+X\d+)*)", text, re.IGNORECASE)
            if not m:
                return None
            raw = m.group(1)
            # Collapse spaces within jet spec, then deduplicate if two runs printed side by side
            raw = re.sub(r"\s+", "", raw)
            # If the pattern repeats (e.g. "1X16,3X181X16,3X18"), take only first occurrence
            half = len(raw) // 2
            if half > 3 and raw[:half] == raw[half:]:
                raw = raw[:half]
            return raw

        # ── 2014 inline style ─────────────────────────────────────────────────
        # Check if BIT DATA and BHA are on the same lines (three-column page layout)
        if re.search(r"BIT\s+DATA\s+LAST\s+BHA", p1, re.IGNORECASE):
            bit_no_raw   = label_val(r"BIT\s+No\./Re-Run", p1, 0)
            run_raw      = label_val(r"BIT\s+RUN\s+No\.",  p1, 0)
            size_raw     = label_val(r"BIT\s+SIZE",        p1, 0)
            mfg          = label_val(r"BIT\s+MANUFACTURE", p1, 0)
            btype        = label_val(r"BIT\s+TYPE",        p1, 0)
            iadc         = label_val(r"BIT\s+IADC\s+CODE", p1, 0)
            serial       = label_val(r"BIT\s+SERIAL\s+No\.", p1, 0)
            jets_raw     = jets_val(p1)
            tfa_raw      = label_val(r"BIT\s+TFA",         p1, 0)
            # depth_in: find line and extract full space-thousands number
            din_raw = None
            for _ln in p1.split("\n"):
                if re.search(r"BIT\s+DEPTH\s+IN", _ln, re.IGNORECASE):
                    # Extract the first plausible depth: handles '2 010,0' or '688,0'
                    m_di = re.search(r"BIT\s+DEPTH\s+IN[^:\n]*?\s+(\d{1,2}\s\d{3}[,\.]\d+|\d+[,\.]\d+|\d{3,4})", _ln, re.IGNORECASE)
                    if m_di:
                        din_raw = m_di.group(1)
                    break
            # depth_out: specifically find "BIT DEPTH OUT (m)" line and take first number >10
            dout_raw = None
            for line in p1.split("\n"):
                if re.search(r"BIT\s+DEPTH\s+OUT", line, re.IGNORECASE):
                    nums = re.findall(r"[\d,]+", line)
                    for n in nums:
                        v = _num(n)
                        if v is not None and v > 10:   # depth in m, not OD in inches
                            dout_raw = n
                            break
                    break
            cprog        = label_val(r"CUM\s+PROGRESS",    p1, 0)
            chrs         = label_val(r"CUM\s+HOURS",       p1, 0)
            crop         = label_val(r"CUM\s+ROP",         p1, 0)
            wob_raw      = label_val(r"WOB\s*\(",          p1, 0)
            rpm_raw      = label_val(r"RPM\s*\(",          p1, 0)
            hsi_raw      = label_val(r"BIT\s+HSI",         p1, 0)
            iodl         = label_val(r"BIT\s+COND\s*\(IODL\)", p1, 0)

            wob_min = wob_max = rpm_min = rpm_max = None
            if wob_raw and "/" in wob_raw:
                parts = wob_raw.split("/")
                wob_min = _num(parts[0])
                wob_max = _num(parts[1]) if len(parts) > 1 else None
            if rpm_raw and "/" in rpm_raw:
                parts = rpm_raw.split("/")
                rpm_min = int(_num(parts[0])) if _num(parts[0]) else None
                rpm_max = int(_num(parts[1])) if len(parts) > 1 and _num(parts[1]) else None

            if size_raw or serial:
                return BitData(
                    bit_number=bit_no_raw,
                    bit_run_number=int(run_raw) if run_raw and run_raw.isdigit() else None,
                    bit_size_in=_num(size_raw),
                    manufacturer=mfg,
                    bit_type=btype,
                    iadc_code=iadc,
                    serial_number=serial,
                    jets=jets_raw,
                    tfa_in2=_num(tfa_raw),
                    depth_in_m=_num(din_raw),
                    depth_out_m=_num(dout_raw),
                    cum_progress_m=_num(cprog),
                    cum_hours=_num(chrs),
                    cum_rop_woc_m_hr=_num(crop),
                    wob_min_tonne=wob_min,
                    wob_max_tonne=wob_max,
                    rpm_min=rpm_min,
                    rpm_max=rpm_max,
                    hsi_hp_in2=_num(hsi_raw),
                    evidence=_ev(page, f"SIZE={size_raw} MFG={mfg} SN={serial}", 0.91),
                )

        # ── 2021 single-value-per-line style ──────────────────────────────────
        serial_line_idx = None
        for i, line in enumerate(lines):
            stripped = line.strip()
            if re.match(r"^\d{6,7}$", stripped):
                serial_line_idx = i
                break

        if serial_line_idx is None:
            return None

        def rel(offset: int) -> Optional[str]:
            idx = serial_line_idx + offset
            return lines[idx].strip() if 0 <= idx < len(lines) else None

        bit_no   = rel(-6)
        run_raw  = rel(-5)
        size_raw = rel(-4)
        mfg      = rel(-3)
        btype    = rel(-2)
        iadc     = rel(-1)
        jets_raw = rel(+2)
        tfa_raw  = rel(+3)
        din_raw  = rel(+4)
        cprog    = rel(+7)
        chrs     = rel(+8)
        crop     = rel(+9)
        wob_raw  = rel(+10)
        rpm_raw  = rel(+11)
        hsi_raw  = rel(+12)

        depth_out_raw = None
        for i, line in enumerate(lines):
            if re.search(r"BIT\s+DEPTH\s+OUT", line, re.IGNORECASE):
                idx = i + 1
                if idx < len(lines):
                    depth_out_raw = lines[idx].strip()
                break

        wob_min = wob_max = rpm_min = rpm_max = None
        if wob_raw and "/" in wob_raw:
            parts = wob_raw.split("/")
            wob_min, wob_max = _num(parts[0]), _num(parts[1]) if len(parts) > 1 else (None, None)
        if rpm_raw and "/" in rpm_raw:
            parts = rpm_raw.split("/")
            rpm_min = int(_num(parts[0])) if _num(parts[0]) else None
            rpm_max = int(_num(parts[1])) if len(parts) > 1 and _num(parts[1]) else None

        return BitData(
            bit_number=bit_no,
            bit_run_number=int(run_raw) if run_raw and run_raw.isdigit() else None,
            bit_size_in=_num(size_raw),
            manufacturer=mfg,
            bit_type=btype,
            iadc_code=iadc,
            serial_number=rel(0),
            jets=jets_raw,
            tfa_in2=_num(tfa_raw),
            depth_in_m=_num(din_raw),
            depth_out_m=_num(depth_out_raw),
            cum_progress_m=_num(cprog),
            cum_hours=_num(chrs),
            cum_rop_woc_m_hr=_num(crop),
            wob_min_tonne=wob_min,
            wob_max_tonne=wob_max,
            rpm_min=rpm_min,
            rpm_max=rpm_max,
            hsi_hp_in2=_num(hsi_raw),
            evidence=_ev(page, f"SIZE={size_raw} MFG={mfg} SN={rel(0)}", 0.91),
        )

    # ── BHA Table ─────────────────────────────────────────────────────────────

    @staticmethod
    def bha(p1: str, page: int = 1) -> Optional[BHATable]:
        """
        BHA values appear in two layouts:
        - 2014 style: OD TOOL JTS LENGTH inline on bit-data lines (3-column page)
        - 2021 style: four separate parallel columns after "DRILLING BHA" header
        """
        TOOL_NAMES = {"DC","XO","SDC","IBS","PC","NBS","PDC","SS","MWD",
                      "LWD","JAR","MOTOR","TURBINE","FLEX","HO","NMDC","BIT","BS"}

        # ── 2014 inline style ─────────────────────────────────────────────────
        # Layout: "8,500  DC  4  36,00" all on same line as bit data
        if re.search(r"BIT\s+DATA\s+LAST\s+BHA", p1, re.IGNORECASE):
            # Total BHA length is on the line with "TOTAL BHA LENGTH"
            m_tot = re.search(r"TOTAL\s+BHA\s+LENGTH.*?([\d,]+)", p1, re.IGNORECASE)
            total_raw = _num(m_tot.group(1)) if m_tot else None

            # BHA name
            m_name = re.search(r"NAME:\s*(BHA\s*[\d\"]+)", p1, re.IGNORECASE)

            # Parse inline rows: each line that has OD  TOOL  JTS  LENGTH pattern
            BHA_INLINE = re.compile(
                r"([\d,]+)\s+"          # OD in inches
                r"(DC|XO|SDC|IBS|PC|NBS|PDC|SS|MWD|LWD|JAR|MOTOR|TURBINE|BS|BIT|NMDC|HO)\s+"
                r"(\d+)\s+"             # JTS quantity
                r"([\d,]+)",            # length in m
                re.IGNORECASE
            )
            components: list[BHAComponent] = []
            seen_positions: set = set()
            for m in BHA_INLINE.finditer(p1):
                od  = _num(m.group(1))
                tool = m.group(2).upper()
                qty  = int(m.group(3))
                leng = _num(m.group(4))
                key  = (od, tool, qty, leng)
                if key in seen_positions:
                    continue
                seen_positions.add(key)
                components.append(BHAComponent(
                    position=len(components) + 1,
                    tool_type=tool,
                    od_in=od,
                    quantity=qty,
                    length_m=leng,
                ))

            if components:
                has_shock = bool(re.search(r"SHOCK\s+SUB", p1, re.IGNORECASE))
                has_jar   = bool(re.search(r"\bJAR\b", p1, re.IGNORECASE))
                has_motor = bool(re.search(r"\bMOTOR\b", p1, re.IGNORECASE))
                has_turb  = bool(re.search(r"\bTURBINE\b", p1, re.IGNORECASE))
                return BHATable(
                    components=components,
                    total_bha_length_m=total_raw,
                    shock_sub_present=has_shock,
                    jar_present=has_jar,
                    motor_present=has_motor,
                    turbine_present=has_turb,
                    evidence=_ev(page, f"{len(components)} BHA components total={total_raw}m", 0.87),
                )

        # ── 2021 parallel-column style ────────────────────────────────────────
        lines = p1.split("\n")
        bha_start = None
        for i, line in enumerate(lines):
            if re.search(r"DRILLING\s+BHA", line, re.IGNORECASE):
                bha_start = i
                break
        if bha_start is None:
            return None

        total_raw = None
        for line in lines[bha_start + 1: bha_start + 3]:
            n = _num(line.strip())
            if n and n > 50:
                total_raw = n
                break

        od_vals: list[float]  = []
        tool_vals: list[str]  = []
        jts_vals: list[int]   = []
        len_vals: list[float] = []

        window = lines[bha_start + 1: bha_start + 65]
        for raw_line in window:
            s = raw_line.strip()
            if s in TOOL_NAMES:
                tool_vals.append(s)
            elif re.match(r"^[\d,]+$", s):
                n = _num(s)
                if n is None:
                    continue
                if 5.0 < n < 30.0:
                    od_vals.append(n)
                elif 0.1 < n < 250.0:
                    if n == int(n) and n <= 30 and len(jts_vals) < len(tool_vals):
                        jts_vals.append(int(n))
                    else:
                        len_vals.append(n)

        n_comp = len(tool_vals)
        components = []
        for pos in range(n_comp):
            components.append(BHAComponent(
                position=pos + 1,
                tool_type=tool_vals[pos],
                od_in=od_vals[pos] if pos < len(od_vals) else None,
                quantity=jts_vals[pos] if pos < len(jts_vals) else 1,
                length_m=len_vals[pos] if pos < len(len_vals) else None,
            ))

        has_shock = bool(_first(r"SHOCK\s+SUB", p1))
        has_jar   = bool(_first(r"\bJAR\b", p1))
        has_motor = bool(_first(r"\bMOTOR\b", p1))
        has_turb  = bool(_first(r"\bTURBINE\b", p1))

        return BHATable(
            components=components,
            total_bha_length_m=total_raw,
            shock_sub_present=has_shock,
            jar_present=has_jar,
            motor_present=has_motor,
            turbine_present=has_turb,
            evidence=_ev(page, f"{n_comp} BHA components total={total_raw}m", 0.87),
        )

    # ── Mud Checks ────────────────────────────────────────────────────────────

    @staticmethod
    def mud_checks(p1: str, page: int = 1) -> Optional[MudChecks]:
        """
        MUD CHECKS block is in the right-hand column of page 1.
        Values are on the same line as labels separated by whitespace.
        """
        # Determine mud type from TYPE 1/TYPE 2 lines
        mud_type = MudType.UNKNOWN
        if _first(r"\bOBM\b", p1):
            mud_type = MudType.OBM
        elif _first(r"\bWBM\b", p1):
            mud_type = MudType.WBM
        elif _first(r"\bSBM\b", p1):
            mud_type = MudType.SBM
        elif _first(r"\bWATER\b", p1):
            mud_type = MudType.WBM   # "WATER" variant = WBM

        # Check time
        m_time = _first(r"OBM\s+([\d:]+/(?:OUT|IN))", p1)
        if not m_time:
            m_time = _first(r"WBM\s+([\d:]+/(?:OUT|IN))", p1)
        check_time = m_time.group(1) if m_time else None

        def numval(label: str) -> Optional[float]:
            """Extract the numeric value following a mud-check label, handling space-thousands."""
            m = _first(
                label + r"\s*(?:\([^)]+\))?\s+(\d{1,2}\s\d{3}[,\.]\d+|[\d,./]+)",
                p1, re.IGNORECASE
            )
            if not m:
                return None
            return _num(m.group(1))

        density   = numval(r"DENSITY")
        depth_m   = numval(r"DEPTH\s*\(m\)")
        fl_temp   = numval(r"FL\s*TEMP")
        fun_vis   = numval(r"FUN\s*VIS")
        pv        = numval(r"\bPV\b")
        yp        = numval(r"\bYP\b")
        gel_10s   = numval(r"GEL\s*\(10sec\)")
        gel_10m   = numval(r"GEL\s*\(10m\)")
        api_fl    = numval(r"API\s*FL")
        hpht_fl   = numval(r"HPHT\s*FL")
        ph        = numval(r"\bpH\b")
        pf        = numval(r"\bPf\b")
        mf_val    = numval(r"\bMf\b")
        pm        = numval(r"\bPm\b")
        kcl       = numval(r"\bKCL\b")
        k_plus    = numval(r"\bK\+")
        mbt       = numval(r"\bMBT\b")
        cacl2     = numval(r"\bCaCL2\b")
        es        = numval(r"\bES\b")
        nacl      = numval(r"NaCL\s*Brine")
        cl_brine  = numval(r"CL\s*Brine")
        cl_mud    = numval(r"CL-MUD")
        ca_plus   = numval(r"\bCa\+\b")
        e_lime    = numval(r"\bE\s*LIME\b")
        hgs       = numval(r"\bHGS\b")
        lgs       = numval(r"\bLGS\b")
        h2o       = numval(r"\bH2O\b")
        oil       = numval(r"\bOIL\b")
        sand      = numval(r"\bSAND\b")
        ecd       = numval(r"\bECD\b")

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
            ph=ph,
            pf_cc=pf,
            mf_cc=mf_val,
            pm_cc=pm,
            kcl_ppm=kcl,
            k_plus_g_l=k_plus,
            mbt_kg_m3=mbt,
            cacl2_mg_l_mg_l=cacl2,
            es_volts=es,
            nacl_brine_mg_l=nacl,
            cl_brine_mg_l=cl_brine,
            cl_mud_g_l=cl_mud,
            ca_plus_g_l=ca_plus,
            e_lime_g_l=e_lime,
            hgs_pct=hgs,
            lgs_pct=lgs,
            h2o_pct=h2o,
            oil_pct=oil,
            sand_pct=sand,
            evidence=_ev(page, f"mud_type={mud_type} density={density} ES={es}", 0.87),
        )

    # ── Time Log ──────────────────────────────────────────────────────────────

    @staticmethod
    def time_log(p2: str, page: int = 2) -> Optional[TimeLog]:
        """
        Parse the OPERATIONS SUMMARY table from page 2.
        Each entry starts with a FROM-TO time pattern (HH:MM-HH:MM).
        Multi-line descriptions are gathered until the next time-stamp or
        a sentinel (AFTER MIDNIGHT, 24 Hrs SUMMARY, etc.).
        """
        # Anchor to the OPERATIONS SUMMARY block
        m_block = _first(
            r"OPERATIONS\s+SUMMARY\s*\n"
            r"FROM-TO\s+HRS.*?\n"           # header row
            r"(.*?)"                         # content
            r"(?=AFTER\s+MIDNIGHT|24\s+Hrs\s+SUMMARY|$)",
            p2, re.DOTALL
        )
        if not m_block:
            return None

        block = m_block.group(1)

        # Split on time-stamp rows.
        # DDR layout has TWO variants:
        #   2021: FROM-TO  HRS  PHASE  CODE  SUB  ACTIVITY_LETTER  DESCRIPTION
        #   2014: FROM-TO  HRS  PHASE  CODE  SUB_LETTER  DESCRIPTION
        # We handle both by making the trailing activity letter optional.
        ROW_HDR = re.compile(
            r"^(\d{2}:\d{2})-(\d{2}:\d{2})\s+"    # from - to
            r"([\d,]+)\s+"                           # hrs
            r'([\d"./]+\"?)\s+'                      # phase e.g. 26" or 12.25"
            r"(\d+)\s+"                              # numeric code
            r"([A-Z])\s+"                            # sub-code / productivity flag
            r"(?:([A-Z])\s+)?"                       # optional activity letter
            r"(.+?)$",                               # description start
            re.MULTILINE
        )

        # Pattern for the right-side columns that trail at end of entry block:
        # Minimal forms seen in real DDRs:
        #   "0,0-0,0 ENTP T2"           → depth range + billing only (no NPT)
        #   "154,0-89,0 ENTP T1"        → depth range + billing
        TRAIL_PAT = re.compile(
            r"([\d,]+)-([\d,]+)"                    # depth from – to
            r"(?:\s+([\d,]+))?"                     # optional NPT hours
            r"(?:\s+([\w/\s]+?))?"                  # optional NPT detail / NPT co
            r"\s+(ENTP\s+T\d|SH/FOR|ENSP|OTHER)\s*$",
            re.IGNORECASE | re.MULTILINE
        )

        entries: list[TimeLogEntry] = []
        matches = list(ROW_HDR.finditer(block))

        for idx, m in enumerate(matches):
            from_t  = m.group(1)
            to_t    = m.group(2)
            hrs     = _num(m.group(3))
            phase   = m.group(4).strip()
            code     = m.group(5).strip()
            sub      = m.group(6).strip()
            # group(7) is optional activity letter; group(8) is description start
            activity = m.group(7).strip() if m.group(7) else ""
            desc_start = m.group(8).strip()

            # Collect continuation lines until next entry or sentinel
            end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(block)
            continuation_block = block[m.end():end_pos]

            # Combine inline desc + continuation to search for trailing columns
            full_search_area = desc_start + "\n" + continuation_block

            # Try to find the trailing depth/billing line (may be inline or continuation)
            m_trail = TRAIL_PAT.search(full_search_area)
            depth_from = _num(m_trail.group(1)) if m_trail else None
            depth_to   = _num(m_trail.group(2)) if m_trail else None
            npt_hrs    = _num(m_trail.group(3)) if m_trail and m_trail.group(3) else None
            billing    = m_trail.group(5).strip() if m_trail else None

            # Strip trailing depth/billing line from description body
            if m_trail:
                # Find where in the combined area the trail match starts
                trail_start_in_full = m_trail.start()
                desc_start_len = len(desc_start) + 1  # +1 for "\n"
                if trail_start_in_full < desc_start_len:
                    # Trail is inline on the first line — trim desc_start
                    desc_start = desc_start[:trail_start_in_full].strip()
                    desc_body  = continuation_block
                else:
                    # Trail is in continuation — trim there
                    trail_in_cont = trail_start_in_full - desc_start_len
                    desc_body = continuation_block[:trail_in_cont]
            else:
                desc_body = continuation_block

            full_desc = (desc_start + "\n" + desc_body).strip()
            full_desc = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", full_desc)

            # op_co: extract from NPT co field or billing party company portion
            op_co = None
            if billing:
                # e.g. "ENTP T1" → op_co = "ENTP", billable_to = "ENTP T1"
                op_co = billing.split()[0] if billing else None

            entries.append(TimeLogEntry(
                from_time=from_t,
                to_time=to_t,
                duration_hr=hrs,
                phase=phase,
                code=code,
                sub_code=sub,
                activity=activity,
                description=full_desc,
                depth_from_m=depth_from,
                depth_to_m=depth_to,
                npt_hours=npt_hrs,
                op_co=op_co,
                billable_to=billing,
                evidence=_ev(page, f"{from_t}-{to_t} code={code} sub={sub} act={activity}", 0.90),
            ))

        if not entries:
            return None

        # Determine productive/NPT based on sub_code OR activity letter
        # P = productive, N/I = NPT, F = flat time (non-chargeable)
        npt_total = sum(
            e.duration_hr for e in entries
            if e.sub_code in ("N", "I") and e.duration_hr
        )
        prod_total = sum(
            e.duration_hr for e in entries
            if e.sub_code == "P" and e.duration_hr
        )
        # For entries without explicit P/N sub_code (2014 style), all are productive
        total_assigned = npt_total + prod_total
        total_all = sum(e.duration_hr for e in entries if e.duration_hr)
        if total_assigned < total_all * 0.5:
            # Most entries lack P/N tagging — treat all as productive
            prod_total = total_all
            npt_total = 0.0

        return TimeLog(
            entries=entries,
            npt_total_hr=round(npt_total, 4),
            productive_total_hr=round(prod_total, 4),
        )

    # ── Operations Summary narratives ─────────────────────────────────────────

    @staticmethod
    def operations_summary(p2: str, p3: str, page: int = 2) -> OperationsSummary:
        """Extract the narrative blocks below the time-log table."""

        def section(label: str, text: str) -> Optional[str]:
            m = _first(
                label + r"\s*:\s*\n(.*?)(?=\n[A-Z0-9*]{3,}|\Z)",
                text, re.DOTALL
            )
            if m:
                return m.group(1).strip()
            return None

        after_midnight = section(r"AFTER\s+MIDNIGHT\s+OPERATIONS", p2)
        current_op     = section(r"CURRENT\s+OPERATION", p2)
        summary_24hr   = section(r"24\s+Hrs\s+SUMMARY\s+OPERATIONS", p2)
        plan           = section(r"PLAN\s+OPERATIONS", p2)
        requirements   = section(r"REQUIREMENTS\s*/\s*RENTAL\s+EQUIPMENT", p2)

        # NPT details block
        m_npt = _first(r"NPT\s+DETAILS\s*\*+\s*\n(.*?)(?=\*{5,}|\Z)", p2, re.DOTALL)
        npt_det = m_npt.group(1).strip() if m_npt else None

        # Remarks: combine page-2 remarks + page-3 requirements
        remarks_parts = []
        m_rem = _first(r"REMARKS\s*:\s*\n(.*?)$", p2, re.DOTALL)
        if m_rem:
            remarks_parts.append(m_rem.group(1).strip())
        m_req = _first(r"REQUIREMENTS\s*\*+\s*\n(.*?)$", p3, re.DOTALL)
        if m_req:
            remarks_parts.append(m_req.group(1).strip())
        remarks = "\n\n".join(remarks_parts) if remarks_parts else None

        return OperationsSummary(
            summary_24hr=summary_24hr,
            after_midnight_operations=after_midnight,
            current_operation=current_op,
            plan_next_24hr=plan,
            requirements_rental_equipment=requirements,
            npt_details_text=npt_det,
            remarks=remarks,
            evidence=_ev(page, "narrative blocks", 0.88),
        )

    # ── Personnel ─────────────────────────────────────────────────────────────

    @staticmethod
    def personnel(p2: str, page: int = 2) -> list[PersonnelEntry]:
        """
        Personnel table is two-column with headers:
        COMPANY  NO  HOURS  NAMES | COMPANY  NO  HOURS  NAMES
        """
        entries: list[PersonnelEntry] = []
        m_block = _first(
            r"PERSONNEL\s+DATA.*?COMPANY\s+NO\s+HOURS\s+NAMES.*?\n(.*?)(?=OPERATIONS\s+SUMMARY)",
            p2, re.DOTALL
        )
        if not m_block:
            return entries

        block = m_block.group(1)
        ROW = re.compile(
            r"^([\w/\s()]+?)\s{2,}(\d+)\s+([\d,]+)\s+([\w\s.,]+?)(?:\s{3,}(.*))?$",
            re.MULTILINE
        )
        for m in ROW.finditer(block):
            company = m.group(1).strip()
            count   = int(m.group(2)) if m.group(2) else None
            hours   = _num(m.group(3))
            names   = m.group(4).strip() if m.group(4) else None

            entries.append(PersonnelEntry(
                company=company,
                count=count,
                hours=hours,
                names=names,
                evidence=_ev(page, f"{company} x{count}", 0.82),
            ))

            # Right-hand column of the same row
            if m.group(5):
                right = m.group(5).strip()
                # Split right column: COMPANY  NO  HOURS  NAMES
                m_r = re.match(r"([\w/\s()]+?)\s{2,}(\d+)\s+([\d,]+)\s+(.*)", right)
                if m_r:
                    entries.append(PersonnelEntry(
                        company=m_r.group(1).strip(),
                        count=int(m_r.group(2)),
                        hours=_num(m_r.group(3)),
                        names=m_r.group(4).strip(),
                        evidence=_ev(page, m_r.group(1).strip(), 0.80),
                    ))

        return entries

    # ── Mud Chemical Usage ────────────────────────────────────────────────────

    @staticmethod
    def mud_chemicals(p1: str, page: int = 1) -> list[MudChemicalEntry]:
        """
        MUD CHEMICAL USAGE table: ITEM  UNITS  REC'D  USED  ON LOC
        Two-column layout in page 1.
        """
        entries: list[MudChemicalEntry] = []
        m_block = _first(r"MUD\s+CHEMICAL\s+USAGE\s*\n(.*?)(?=SURVEY\s+DATA|\Z)", p1, re.DOTALL)
        if not m_block:
            return entries

        block = m_block.group(1)
        # Match: NAME (optional parens) UNITS NUM NUM
        # e.g. "BENTONITE (LOCAL 251T 1,250 -22,500 CAUSTIC SODA (IM..."
        # Strategy: anchor on UNITS token, extract name as text before it on same line
        UNITS_PAT = re.compile(
            r"(\d+,\d+T|\d+T|25\s*KG|25KG|55\s*GAL|50\s*Lb|50\s*LB|"
            r"\d+\s*GAL|\d+\s*Lb|\d+\s*LB|TONNE|KG|BAG)\s+"
            r"([\d,]+)\s+"
            r"(-?[\d,]+)",
            re.IGNORECASE
        )
        for line in block.split("\n"):
            line = line.strip()
            if not line or re.match(r"^ITEM\b", line, re.IGNORECASE):
                continue
            prev_end = 0
            for m in UNITS_PAT.finditer(line):
                # Name = all text from prev_end up to this unit match start
                name_raw = line[prev_end:m.start()].strip()
                prev_end = m.end()
                # Strip trailing rec'd-style number and punctuation that leaked in
                name_raw = re.sub(r"\s*[\d,]+\s*$", "", name_raw).strip()
                name_raw = re.sub(r"^[\d,\s]+", "", name_raw).strip()
                name_raw = re.sub(r"\s*\d+[A-Z]?\s*$", "", name_raw).strip()
                name_raw = name_raw.rstrip(",").strip()
                if not name_raw or len(name_raw) < 2:
                    continue
                if re.match(r"^(ITEM|UNITS|REC)", name_raw, re.IGNORECASE):
                    continue
                if name_raw.count("(") > name_raw.count(")"):
                    name_raw = name_raw.rstrip("(").strip()
                entries.append(MudChemicalEntry(
                    chemical_name=name_raw.upper(),
                    units=m.group(1).upper().replace(" ",""),
                    received=None,
                    used=_num(m.group(2)),
                    on_location=_num(m.group(3)),
                    evidence=_ev(page, f"{name_raw} {m.group(1)} {m.group(2)} {m.group(3)}", 0.84),
                ))

        return entries

    # ── Pump Data ─────────────────────────────────────────────────────────────

    @staticmethod
    def pumps(p1: str, page: int = 1) -> list[PumpData]:
        """
        PUMP DATA block: two pumps with MAKE, MODEL, LINER, STROKE, EFF, PRESS, SPM, LPM.
        """
        pumps: list[PumpData] = []

        # ── Strategy 1: Vertical label-value layout (2014 DDR style) ─────────────
        # Lines look like:
        #   PUMP  1  2
        #   MAKE  OILWELL  OILWELL
        #   MODEL A1700-PT  A1700-PT
        #   LINER (in) 6,500
        #   STROKE (in) 12,000  12,000
        #   EFF (%) 98,0
        #   PRESS (psi) 100
        #   SPM  46
        #   LPM  882,48
        def _extract_label_vals(label: str, text: str) -> list[str]:
            """Return value tokens from the pump label line. Uses ^ anchor to avoid BHA/mud false matches."""
            m = re.search(
                r"^" + label + r"[^:\n]*?(?:\([^)]+\))?\s+([\w,./-]+)(?:\s+([\w,./-]+))?",
                text, re.IGNORECASE | re.MULTILINE
            )
            if not m:
                return []
            return [g for g in m.groups() if g]

        makes   = _extract_label_vals(r"MAKE",   p1)
        models  = _extract_label_vals(r"MODEL",  p1)
        liners  = _extract_label_vals(r"LINER",  p1)
        strokes = _extract_label_vals(r"STROKE", p1)
        effs    = _extract_label_vals(r"EFF",    p1)
        presses = _extract_label_vals(r"PRESS",  p1)
        # SPM line: "SPM 65 65" or "SPM 1 200 1 200" — grab all numbers then assign by pump
        # LPM line: "LPM 1 246,98 1 246,98" or "LPM 23 021,18 23 021,18"
        # Strategy: grab the entire numeric portion of the line, then split into pump1/pump2 values
        def _parse_pump_line(label: str, text: str, is_int: bool = False):
            """Parse a pump data line with possible space-thousands values for 2 pumps.
            e.g. 'SPM 65 65', 'SPM 1 200 1 200', 'LPM 1 246,98 1 246,98', 'LPM 23 021,18 23 021,18'
            """
            m = re.search(r"^" + label + r"\s+(.+?)(?:\s+ELEVATION|\s+STRING|\s+KB\s|\n|$)",
                          text, re.MULTILINE | re.IGNORECASE)
            if not m:
                return None, None
            raw = m.group(1).strip()
            # Tokenize: split on whitespace, then reassemble space-thousands groups
            # A space-thousands group: first token has ≤3 digits (no comma), next has comma or 3 digits
            tokens = raw.split()
            vals = []
            i = 0
            while i < len(tokens):
                t = tokens[i]
                # Check if next token makes a space-thousands number
                if (i + 1 < len(tokens) and
                    re.match(r"^\d{1,3}$", t) and          # short integer prefix
                    re.match(r"^\d{3}([,\.]\d+)?$", tokens[i+1])):  # 3-digit suffix
                    combined = t + tokens[i+1].replace(",",".")
                    try:
                        vals.append(float(combined))
                        i += 2
                        continue
                    except ValueError:
                        pass
                # Normal token
                v = _num(t)
                if v is not None:
                    vals.append(v)
                i += 1

            if not vals:
                return None, None
            v1 = vals[0]
            v2 = vals[1] if len(vals) > 1 else vals[0]
            if is_int:
                v1 = int(v1) if v1 is not None else None
                v2 = int(v2) if v2 is not None else None
            return v1, v2

        spm1, spm2 = _parse_pump_line(r"SPM", p1, is_int=True)
        lpm1, lpm2 = _parse_pump_line(r"LPM", p1, is_int=False)
        spms = [str(spm1) if spm1 else ""]
        lpms = [str(lpm1) if lpm1 else ""]
        if spm2 and spm2 != spm1:
            spms.append(str(spm2))
        if lpm2 and lpm2 != lpm1:
            lpms.append(str(lpm2))

        # Determine number of pumps from PUMP header line
        m_pump_hdr = re.search(r"^PUMP\s+([\d\s]+)", p1, re.MULTILINE)
        pump_ids = [int(x) for x in re.findall(r"\d+", m_pump_hdr.group(1))] if m_pump_hdr else [1]

        for i, pid in enumerate(pump_ids):
            make   = makes[i]   if i < len(makes)   else None
            model  = models[i]  if i < len(models)  else None
            liner  = _num(liners[i])  if i < len(liners)  else None
            stroke = _num(strokes[i]) if i < len(strokes) else (_num(strokes[0]) if strokes else None)
            eff    = _num(effs[i])    if i < len(effs)    else (_num(effs[0]) if effs else None)
            press  = _num(presses[i]) if i < len(presses) else (_num(presses[0]) if presses else None)
            # SPM/LPM: use per-pump value if available, otherwise use pump 1 value
            spm_v  = _num(spms[i]) if i < len(spms) and spms[i] else (_num(spms[0]) if spms and spms[0] else None)
            lpm_v  = _num(lpms[i]) if i < len(lpms) and lpms[i] else (_num(lpms[0]) if lpms and lpms[0] else None)

            if make or model:
                pumps.append(PumpData(
                    pump_id=pid,
                    make=make,
                    model=model,
                    liner_size_in=liner,
                    stroke_in=stroke,
                    efficiency_pct=eff,
                    pressure_psi=press,
                    spm=int(spm_v) if spm_v is not None else None,
                    output_lpm=lpm_v,
                    evidence=_ev(page, f"Pump {pid} make={make} model={model}", 0.83),
                ))

        # ── Strategy 2: Horizontal row layout (2021 DDR style) ───────────────────
        if not pumps:
            m_block = _first(
                r"PUMP\s+DATA.*?PUMP\s*\n(.*?)(?=WELL\s*&\s*LOCATION|STRING\s+WEIGHT|\Z)",
                p1, re.DOTALL
            )
            if m_block:
                block = m_block.group(1)
                PUMP_ROW = re.compile(
                    r"(\d+)\s+(\w+)\s+(\S+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+(\d+)\s+(\d+)\s+([\d,]+\.?\d*)",
                    re.MULTILINE
                )
                for m in PUMP_ROW.finditer(block):
                    pumps.append(PumpData(
                        pump_id=int(m.group(1)),
                        make=m.group(2),
                        model=m.group(3),
                        liner_size_in=_num(m.group(4)),
                        stroke_in=_num(m.group(5)),
                        efficiency_pct=_num(m.group(6)),
                        pressure_psi=_num(m.group(7)),
                        spm=int(m.group(8)),
                        output_lpm=_num(m.group(9)),
                        evidence=_ev(page, m.group(0)[:60], 0.83),
                    ))

        return pumps

    # ── Geology ───────────────────────────────────────────────────────────────

    @staticmethod
    def geology(p1: str, page: int = 1) -> list[GeologyInterval]:
        """
        DAILY GEOLOGY DATA table:  FROM  TO  W.C  W.O.C  FORMATION
        """
        intervals: list[GeologyInterval] = []
        m_block = _first(
            r"DAILY\s+GEOLOGY\s+DATA\s*\n"
            r"FROM\s+TO\s+W\.C\s+W\.O\.C\s+FORMATION\s*\n"
            r"(.*?)(?=PUMP\s+DATA|SURVEY\s+DATA|\Z)",
            p1, re.DOTALL
        )
        if not m_block:
            return intervals

        block = m_block.group(1)
        ROW = re.compile(
            r"([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+(\w+)",
            re.MULTILINE
        )
        for m in ROW.finditer(block):
            intervals.append(GeologyInterval(
                depth_from_m=_num(m.group(1)),
                depth_to_m=_num(m.group(2)),
                wc_percent=_num(m.group(3)),
                woc_percent=_num(m.group(4)),
                formation=m.group(5).strip(),
                evidence=_ev(page, m.group(0), 0.86),
            ))

        return intervals

    # ── Survey ────────────────────────────────────────────────────────────────

    @staticmethod
    def surveys(p1: str, page: int = 1) -> list[SurveyStation]:
        """
        SURVEY DATA table:  MD  INC  AZI  TVD  N/S  E/W  VS  DLS
        """
        stations: list[SurveyStation] = []
        m_block = _first(
            r"SURVEY\s+DATA\s*\n"
            r"\(m\)\s+\(°\).*?\n"
            r"(.*?)(?=OpenWells|\Z)",
            p1, re.DOTALL
        )
        if not m_block:
            return stations

        block = m_block.group(1)
        ROW = re.compile(
            r"([\d,]+)\s+"   # MD
            r"([\d,]+)\s+"   # INC
            r"([\d,]+)\s+"   # AZI
            r"([\d,]+)\s+"   # TVD
            r"(-?[\d,]+)\s+" # N/S
            r"(-?[\d,]+)\s+" # E/W
            r"(-?[\d,]+)\s+" # VS
            r"([\d,]+)",      # DLS
        )
        for m in ROW.finditer(block):
            stations.append(SurveyStation(
                md_m=_num(m.group(1)),
                inc_deg=_num(m.group(2)),
                azi_deg=_num(m.group(3)),
                tvd_m=_num(m.group(4)),
                ns_m=_num(m.group(5)),
                ew_m=_num(m.group(6)),
                vs_m=_num(m.group(7)),
                dls_deg_30m=_num(m.group(8)),
                evidence=_ev(page, m.group(0)[:60], 0.88),
            ))

        return stations

    # ── Mud Volumes ───────────────────────────────────────────────────────────

    @staticmethod
    def mud_volumes(p1: str, page: int = 1) -> Optional[MudVolumes]:
        m_total = _first(r"TOTAL\s*\n?([\d,]+)", p1)
        m_pits  = _first(r"PITS\s*:\s*([\d,]+)", p1)
        m_str   = _first(r"STRING\s*:\s*([\d,]+)", p1)
        m_ann   = _first(r"ANNULUS\s*:\s*([\d,]+)", p1)

        if not any([m_total, m_pits]):
            return None

        return MudVolumes(
            string_m3=_num(m_str.group(1)) if m_str else None,
            annulus_m3=_num(m_ann.group(1)) if m_ann else None,
            pits_m3=_num(m_pits.group(1)) if m_pits else None,
            total_m3=_num(m_total.group(1)) if m_total else None,
            evidence=_ev(page, "mud volumes", 0.80),
        )

    # ── String Weight & Torque ────────────────────────────────────────────────

    @staticmethod
    def string_weight_torque(p1: str, page: int = 1) -> Optional[StringWeightTorque]:
        m_hl  = _first(r"ACT\.HKLD\s*:\s*([\d,]+)\s+([\d,]+)", p1)
        m_so  = _first(r"SLACK\s+OFF\s*:\s*([\d,]+)\s+([\d,]+)", p1)
        m_pu  = _first(r"PICK\s+UP\s*:\s*([\d,]+)\s+([\d,]+)", p1)
        m_rot = _first(r"ROTATING\s*:\s*([\d,]+)\s+([\d,]+)", p1)
        m_tob = _first(r"TQ\.on\s+BTM\s*:\s*([\d,]+)\s+([\d,]+)", p1)

        return StringWeightTorque(
            hook_load_act_ton=_num(m_hl.group(1)) if m_hl else None,
            hook_load_slack_off_ton=_num(m_so.group(1)) if m_so else None,
            hook_load_pick_up_ton=_num(m_pu.group(1)) if m_pu else None,
            hook_load_rotating_ton=_num(m_rot.group(1)) if m_rot else None,
            torque_on_bottom_ft_lbf=_num(m_tob.group(1)) if m_tob else None,
            evidence=_ev(page, "string weight torque", 0.78),
        )

    # ── Fuel & Water ──────────────────────────────────────────────────────────

    @staticmethod
    def fuel_water(p1: str, p2: str, page: int = 1) -> Optional[FuelWaterData]:
        m_water = _first(r"WATER\s*:\s*([\d,]+)", p1)
        m_fuel  = _first(r"FUEL\s*:\s*([\d,]+)", p1)
        # Water trucks from remarks
        m_trucks = _first(r"(\d+)\s+WATER\s+TRUCK", p2)
        n_trucks = int(m_trucks.group(1)) if m_trucks else None

        return FuelWaterData(
            water_daily_m3=_num(m_water.group(1)) if m_water else None,
            fuel_daily_L=_num(m_fuel.group(1)) if m_fuel else None,
            water_trucks_count=n_trucks,
            evidence=_ev(page, "fuel and water", 0.78),
        )

    # ── Well Location ─────────────────────────────────────────────────────────

    @staticmethod
    def well_location(p1: str, page: int = 1) -> Optional[WellLocation]:
        """
        WELL & LOCATION block — in 2014 DDRs this is inline with pump data.
        Each field appears mid-line: "MAKE OILWELL OILWELL BLOCK No. 127a DEPTH 1"
        We extract by finding the label and taking only the token(s) immediately
        after it, stopping before the next all-caps label or digit-only token.
        """
        lines = p1.split("\n")

        # Known trailing column noise patterns for each location line in 2014 DDRs
        _TRAILING_NOISE = re.compile(
            r"\s+(PUMP|DEPTH|SPM|PRESS|ITEM|UNIT|REC|USED|ON\s+LOC|STRING|WEIGHT|"
            r"SLOW|MATERIAL|TRANSPORT|ACT\.|\d+)\s*.*$",
            re.IGNORECASE
        )

        def field_after(label_pat: str) -> Optional[str]:
            """Find label on any line, return clean value after it."""
            for line in lines:
                m = re.search(label_pat + r"\s+([^\n]+)", line, re.IGNORECASE)
                if m:
                    val = m.group(1)
                    # Cut at trailing noise (adjacent columns)
                    val = _TRAILING_NOISE.sub("", val).strip()
                    # Also cut at 3+ spaces
                    val = re.split(r"\s{3,}", val)[0].strip()
                    return val if val else None
            return None

        area      = field_after(r"AREA")
        block_no  = field_after(r"BLOCK\s+No\.")
        direction = field_after(r"DIRECTION")
        fm_target = field_after(r"FM\s+TARGET")
        deviated_raw = field_after(r"DEVIATED")
        perm_datum   = field_after(r"PERM\.DATUM")

        # Basin may be corrupted by pdfplumber column merging — extract raw then clean
        basin = None
        for line in lines:
            m = re.search(r"BASSIN\s+(.+?)(?:\s{3,}|\d+\s*$|$)", line, re.IGNORECASE)
            if m:
                raw = m.group(1).strip()
                raw = re.sub(r"\s+\d+\s*$", "", raw).strip()
                # Fix known OCR corruption: CONSTANTPINROEISSS → CONSTANTINOIS
                raw = re.sub(r"CONST[\w]+", "CONSTANTINOIS", raw, flags=re.IGNORECASE)
                basin = raw
                break

        m_elev = _first(r"ELEVATION\s+([\d,]+)", p1)
        m_kb   = _first(r"KB\s+to\s+GL\s+([\d,]+)", p1)
        elevation = _num(m_elev.group(1)) if m_elev else None
        kb_to_gl  = _num(m_kb.group(1)) if m_kb else None

        deviated = None
        if deviated_raw:
            deviated = deviated_raw.strip().upper() not in ("NO", "NON", "N")

        if not any([area, block_no, basin, elevation]):
            return None

        return WellLocation(
            area=area,
            block_no=block_no,
            direction=direction,
            basin=basin,
            fm_target=fm_target,
            deviated=deviated,
            perm_datum=perm_datum,
            elevation_m=elevation,
            kb_to_gl_m=kb_to_gl,
            evidence=_ev(page, f"area={area} block={block_no} basin={basin}", 0.85),
        )


# ─────────────────────────────────────────────────────────────────────────────
# Compliance & Risk signal detectors (rule-based pre-pass)
# (The full LLM-powered Insight Agent lives in agents.py)
# ─────────────────────────────────────────────────────────────────────────────

_COMPLIANCE_RULES: list[dict] = [
    {
        "id_suffix": "IWCF",
        "pattern": r"IWCF\s+CERTIF",
        "flag_type": "MISSING_APPROVAL",
        "desc_tmpl": "IWCF certificate gap detected in remarks.",
        "severity": "HIGH",
    },
    {
        "id_suffix": "CALIB",
        "pattern": r"MISSING\s+CALIBRATION",
        "flag_type": "INCOMPLETE_DOC",
        "desc_tmpl": "Missing calibration certificates flagged in remarks.",
        "severity": "MEDIUM",
    },
    {
        "id_suffix": "KOOMEY",
        "pattern": r"KOOMEY",
        "flag_type": "INCOMPLETE_DOC",
        "desc_tmpl": "Koomey unit issue referenced in remarks.",
        "severity": "HIGH",
    },
    {
        "id_suffix": "BOP",
        "pattern": r"BOP.*?PRESSURE\s+TEST",
        "flag_type": "MISSING_APPROVAL",
        "desc_tmpl": "BOP pressure test mentioned; verify pass/fail status.",
        "severity": "LOW",
    },
]

_RISK_RULES: list[dict] = [
    {
        "id_suffix": "GAUGE",
        "pattern": r"DAMAGED.*?GAUGE|GAUGE.*?DAMAGED",
        "category": NPTCategory.EQUIPMENT,
        "severity": "MEDIUM",
        "desc_tmpl": "Damaged pressure gauge detected — BOP control reliability at risk.",
    },
    {
        "id_suffix": "GROUNDING",
        "pattern": r"GROUNDING\s+VALUES",
        "category": NPTCategory.EQUIPMENT,
        "severity": "MEDIUM",
        "desc_tmpl": "Electrical grounding non-conformance flagged.",
    },
    {
        "id_suffix": "TORQUE_IND",
        "pattern": r"MAKE\s+UP\s+TORQUE\s+INDICATOR",
        "category": NPTCategory.EQUIPMENT,
        "severity": "LOW",
        "desc_tmpl": "Make-up torque indicator needs replacement.",
    },
]


def _detect_compliance_flags(all_text: str, date_str: str) -> list[ComplianceFlag]:
    flags: list[ComplianceFlag] = []
    for i, rule in enumerate(_COMPLIANCE_RULES, start=1):
        m = _first(rule["pattern"], all_text)
        if m:
            # Grab surrounding context (±120 chars)
            start = max(0, m.start() - 60)
            end   = min(len(all_text), m.end() + 120)
            snippet = all_text[start:end].replace("\n", " ").strip()
            flags.append(ComplianceFlag(
                flag_id=f"CF-{date_str}-{i:03d}-{rule['id_suffix']}",
                flag_type=rule["flag_type"],
                description=rule["desc_tmpl"],
                evidence_text=snippet[:300],
                severity=rule["severity"],
                confidence=0.80,
            ))
    return flags


def _detect_risk_signals(all_text: str, date_str: str) -> list[RiskSignal]:
    signals: list[RiskSignal] = []
    for i, rule in enumerate(_RISK_RULES, start=1):
        m = _first(rule["pattern"], all_text)
        if m:
            start = max(0, m.start() - 60)
            end   = min(len(all_text), m.end() + 120)
            snippet = all_text[start:end].replace("\n", " ").strip()
            signals.append(RiskSignal(
                risk_id=f"RISK-{date_str}-{i:03d}-{rule['id_suffix']}",
                category=rule["category"],
                severity=rule["severity"],
                description=rule["desc_tmpl"],
                evidence_text=snippet[:300],
                status="OPEN",
                confidence=0.75,
            ))
    return signals


# ─────────────────────────────────────────────────────────────────────────────
# Main extractor class
# ─────────────────────────────────────────────────────────────────────────────

class DDRExtractor:
    """
    High-level extractor.  Call .extract() to get a DDRReport.

    Parameters
    ----------
    source : str | Path
        Path to the DDR file (ZIP bundle or PDF).
    strict : bool
        If True, raise ValueError when a required section cannot be parsed.
        If False (default), populate what is available and flag the rest.
    """

    def __init__(self, source: str | Path, strict: bool = False):
        self.source = Path(source)
        self.strict = strict
        self._pages: list[_PageData] = []

    def _load(self) -> None:
        self._pages = _load_pages(self.source)

    def _page_text(self, n: int) -> str:
        """Return text of 1-based page n, or empty string if not available."""
        if 1 <= n <= len(self._pages):
            return self._pages[n - 1].text
        return ""

    def extract(self) -> DDRReport:
        """Run the full extraction pipeline and return a DDRReport."""
        self._load()

        p1 = self._page_text(1)
        p2 = self._page_text(2)
        p3 = self._page_text(3)
        all_text = "\n".join(p.text for p in self._pages)

        ex = _SectionExtractor

        # ── Extract each section ──────────────────────────────────────────────
        header     = ex.header(p1, page=1, source_path=self.source)
        bit        = ex.bit_data(p1, page=1)
        bha        = ex.bha(p1, page=1)
        mud        = ex.mud_checks(p1, page=1)
        tlog       = ex.time_log(p2, page=2)
        ops        = ex.operations_summary(p2, p3, page=2)
        personnel  = ex.personnel(p2, page=2)
        chemicals  = ex.mud_chemicals(p1, page=1)
        pumps      = ex.pumps(p1, page=1)
        geo        = ex.geology(p1, page=1)
        surveys    = ex.surveys(p1, page=1)
        volumes    = ex.mud_volumes(p1, page=1)
        swt        = ex.string_weight_torque(p1, page=1)
        fw         = ex.fuel_water(p1, p2, page=1)
        well_loc   = ex.well_location(p1, page=1)

        # ── Build report ID ───────────────────────────────────────────────────
        # report_id: always prefer actual header fields; fall back to filename stem
        _stem = self.source.stem
        date_str = (
            header.report_date.strftime("%Y%m%d") if header and header.report_date
            else re.sub(r"[^\d]", "", (_stem[_stem.rfind("-")-7:] if "-" in _stem else ""))[:8] or "UNKNOWN"
        )
        well_id = (
            header.well_name.replace("-", "").replace(" ", "") if header and header.well_name and header.well_name != _stem
            else re.search(r"(TP\d+[-_]?[A-Z]+\d+)", _stem, re.IGNORECASE).group(1).replace("-","") if re.search(r"(TP\d+[-_]?[A-Z]+\d+)", _stem, re.IGNORECASE) else _stem[:20]
        )
        report_id = (
            f"{well_id}_{date_str}_{header.day_number:02d}" if header and header.day_number
            else f"{well_id}_{date_str}"
        )

        # ── Rule-based compliance + risk signals ──────────────────────────────
        compliance_flags = _detect_compliance_flags(all_text, date_str)
        risk_signals     = _detect_risk_signals(all_text, date_str)

        # ── Build validation report ───────────────────────────────────────────
        warnings: list[ValidationWarning] = []
        errors:   list[ValidationWarning] = []
        missing_sections = []

        for name, val in [
            ("header", header), ("bit_data", bit), ("bha", bha),
            ("mud_checks", mud), ("time_log", tlog), ("operations_summary", ops),
        ]:
            if val is None:
                missing_sections.append(name)
                errors.append(ValidationWarning(
                    field_path=name,
                    rule="SECTION_MISSING",
                    message=f"Section '{name}' could not be extracted from the DDR.",
                ))

        # Check temporal coherence
        if tlog and tlog.total_hours is not None and abs(tlog.total_hours - 24.0) > 0.25:
            errors.append(ValidationWarning(
                field_path="time_log.total_hours",
                rule="TEMPORAL_COHERENCE",
                expected="24.00",
                actual=str(tlog.total_hours),
                message=f"Time log sums to {tlog.total_hours:.2f} hr (expected 24.00 hr).",
            ))

        # Coverage metric: populated optional sections / total sections
        total_sections = 14
        populated = total_sections - len(missing_sections)
        coverage  = round(100 * populated / total_sections, 1)

        validation = ValidationReport(
            is_valid=len(errors) == 0,
            warnings=warnings,
            errors=errors,
            extraction_coverage_pct=coverage,
            human_review_required=len(errors) > 0,
        )

        # ── Assemble root model ───────────────────────────────────────────────
        return DDRReport(
            report_id=report_id,
            source_file=str(self.source.name),
            extraction_timestamp=datetime.utcnow().isoformat() + "Z",
            extractor_version="1.0.0",
            header=header,
            bit_data=bit,
            bha=bha,
            mud_checks=mud,
            time_log=tlog,
            operations_summary=ops,
            personnel=personnel,
            mud_chemicals=chemicals,
            pumps=pumps,
            fuel_water=fw,
            well_location=well_loc,
            mud_volumes=volumes,
            string_weight_torque=swt,
            surveys=surveys,
            geology=geo,
            risk_signals=risk_signals,
            compliance_flags=compliance_flags,
            validation=validation,
        )


# ─────────────────────────────────────────────────────────────────────────────
# CLI smoke-test
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    src = sys.argv[1] if len(sys.argv) > 1 else "/mnt/project/TP181DDR2021_11_28.PDF"
    print(f"Extracting: {src}")

    report = DDRExtractor(src).extract()

    print(f"\n{'='*60}")
    print(f"  REPORT ID   : {report.report_id}")
    print(f"  SOURCE      : {report.source_file}")
    print(f"  EXTRACTED   : {report.extraction_timestamp}")
    print(f"{'='*60}")

    if report.header:
        h = report.header
        print(f"\n── HEADER ──────────────────────────────────")
        print(f"  Well         : {h.well_name}")
        print(f"  Date         : {h.report_date}")
        print(f"  Day          : {h.day_number}")
        print(f"  Rig          : {h.rig_name}")
        print(f"  TMD/TVD      : {h.tmd_m} m / {h.tvd_m} m")
        print(f"  Formation    : {h.formation_top} @ {h.formation_top_depth_m} m")
        print(f"  Progress     : {h.daily_progress_m} m")
        print(f"  Daily Cost   : {h.daily_cost_kd} KD")
        print(f"  Cumul Cost   : {h.cumulative_cost_kd} KD")
        print(f"  NPT (day)    : {h.day_drl_npt_hr} hr")
        print(f"  Acc-Free     : {h.acc_free_days} days")

    if report.bit_data:
        b = report.bit_data
        print(f"\n── BIT DATA ─────────────────────────────────")
        print(f"  Size/Type    : {b.bit_size_in}\" {b.bit_type}")
        print(f"  Manufacturer : {b.manufacturer}")
        print(f"  IADC / SN    : {b.iadc_code} / {b.serial_number}")
        print(f"  Depth In/Out : {b.depth_in_m} m → {b.depth_out_m} m")
        print(f"  ROP (WOC)    : {b.cum_rop_woc_m_hr} m/hr")

    if report.bha:
        print(f"\n── BHA ──────────────────────────────────────")
        for c in report.bha.components:
            print(f"  [{c.position:2d}] {c.tool_type:6s}  OD={c.od_in}\"  L={c.length_m} m")
        print(f"  Total length : {report.bha.total_bha_length_m} m")

    if report.mud_checks:
        m = report.mud_checks
        print(f"\n── MUD CHECKS ───────────────────────────────")
        print(f"  Type         : {m.mud_type}")
        print(f"  Density      : {m.density_sg} sg")
        print(f"  PV / YP      : {m.pv_cp} cP / {m.yp_lbf_100ft2} lbf/100ft²")
        print(f"  ES           : {m.es_volts} V")
        print(f"  API FL       : {m.api_fl_cc_30min} cc/30min")

    if report.time_log:
        tl = report.time_log
        print(f"\n── TIME LOG ({len(tl.entries)} entries) ───────────────────")
        for e in tl.entries:
            print(f"  {e.from_time}–{e.to_time}  [{e.duration_hr:5.2f}hr]  {e.code}/{e.sub_code}  {e.description[:60].replace(chr(10),' ')}")
        print(f"  Total        : {tl.total_hours} hr  (NPT={tl.npt_total_hr} hr)")

    if report.geology:
        print(f"\n── GEOLOGY ({len(report.geology)} intervals) ──────────────────")
        for g in report.geology:
            print(f"  {g.depth_from_m}–{g.depth_to_m} m  {g.formation}  WC={g.wc_percent}% WOC={g.woc_percent}%")

    print(f"\n── COMPLIANCE FLAGS ({len(report.compliance_flags)}) ─────────────")
    for cf in report.compliance_flags:
        print(f"  [{cf.severity:6s}] {cf.flag_id}  {cf.description[:60]}")

    print(f"\n── RISK SIGNALS ({len(report.risk_signals)}) ──────────────────────")
    for rs in report.risk_signals:
        print(f"  [{rs.severity:6s}] {rs.risk_id}  {rs.description[:60]}")

    print(f"\n── VALIDATION ───────────────────────────────")
    v = report.validation
    if v:
        print(f"  Valid        : {v.is_valid}")
        print(f"  Coverage     : {v.extraction_coverage_pct}%")
        print(f"  Errors       : {len(v.errors)}")
        print(f"  Human review : {v.human_review_required}")
        for err in v.errors:
            print(f"    ✗ {err.rule}: {err.message}")
    print()
