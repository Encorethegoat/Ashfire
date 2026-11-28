import base64
import json
import math
import os
import re
import secrets
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin

import requests
from requests.adapters import HTTPAdapter
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

app = FastAPI(title="AshFire Section I Portal")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =====================================================================
# 1. CONFIGURATION, STORAGE & ROLE CONSTANTS
# =====================================================================
ROOT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = ROOT_DIR / "config.json"

if not CONFIG_FILE.exists():
    raise RuntimeError(
        "Missing config.json — copy config.example.json to config.json and fill in your values."
    )

CFG: Dict[str, Any] = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
BASE_URL = CFG["base_url"].rstrip("/")
EP: Dict[str, Any] = CFG["endpoints"]

EXCEL_FILE = ROOT_DIR / "Section Wise B Tech CSE 2026-27 Roll call List.xlsx"
WHITELIST_FILE = ROOT_DIR / "section_i_whitelist.json"
ANNOUNCEMENTS_FILE = ROOT_DIR / "cr_announcements.json"
CR_ASSIGNMENTS_FILE = ROOT_DIR / "cr_assignments.json"
LEADERBOARD_FILE = ROOT_DIR / "leaderboard_cache.json"

ADMIN_EMAILS = {e.strip().lower() for e in CFG.get("admin_emails", []) if e}
ADMIN_PRNS = {str(p).strip() for p in CFG.get("admin_prns", []) if p}

CR_EMAILS = {e.strip().lower() for e in CFG.get("cr_emails", []) if e}
CR_PRNS = {str(p).strip() for p in CFG.get("cr_prns", []) if p}

IST = timezone(timedelta(hours=5, minutes=30))
TOKEN_TTL = 7 * 24 * 3600
ERP_SESSION_TTL = 2 * 3600

NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}

AJAX_HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Referer": f"{BASE_URL}{EP['ajax_referer']}",
}

_DATA_LOCK = threading.Lock()
_PORTAL_SESSIONS: Dict[str, Dict[str, Any]] = {}
_UPSTREAM_SESSIONS: Dict[str, Dict[str, Any]] = {}


# =====================================================================
# 2. JSON STORAGE & SECTION I WHITELIST ENGINE
# =====================================================================
def _read_json(path: Path, default: Any) -> Any:
    with _DATA_LOCK:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return default


def _write_json(path: Path, data: Any):
    with _DATA_LOCK:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _extract_sec_i_from_excel() -> List[Dict[str, str]]:
    students: List[Dict[str, str]] = []
    if not EXCEL_FILE.exists():
        return students
    try:
        import openpyxl
        wb = openpyxl.load_workbook(EXCEL_FILE, data_only=True)
        target_sheet = None
        for name in wb.sheetnames:
            low = name.strip().lower()
            if low.startswith("sec_i") or low == "section i" or low == "i":
                target_sheet = wb[name]
                break
        if target_sheet is None:
            return students

        rows = list(target_sheet.iter_rows(values_only=True))
        header_idx = 0
        for idx, row in enumerate(rows):
            vals = [str(c).strip().lower() for c in row if c is not None]
            if any("prn" in v for v in vals):
                header_idx = idx
                break

        seen = set()
        for row in rows[header_idx + 1:]:
            if not row or len(row) < 4:
                continue
            prn = str(row[1]).strip() if row[1] is not None else ""
            name = str(row[2]).strip() if row[2] is not None else ""
            email = str(row[3]).strip().lower() if row[3] is not None else ""
            if prn.endswith(".0"):
                prn = prn[:-2]
            if not prn and not email:
                continue
            key = (prn, email)
            if key in seen:
                continue
            seen.add(key)
            students.append({"prn": prn, "name": name or prn or email, "email": email})
    except Exception as e:
        print(f"[Whitelist] Excel parse warning: {e}")
    return students


def load_whitelist() -> Dict[str, Any]:
    data = _read_json(WHITELIST_FILE, None)
    if isinstance(data, dict) and isinstance(data.get("students"), list) and len(data["students"]) > 0:
        return data

    students = _extract_sec_i_from_excel()
    must_have = CFG.get("default_whitelist", [])
    for m in must_have:
        if not any(
            (s.get("email", "").lower() == m["email"]) or (m["prn"] and s.get("prn") == m["prn"])
            for s in students
        ):
            students.append(m)

    payload = {"section": "I", "students": students}
    _write_json(WHITELIST_FILE, payload)
    return payload


def is_whitelisted(identifier: str, resolved_prn: str = "") -> bool:
    ident = (identifier or "").strip().lower()
    prn = (resolved_prn or "").strip()
    if ident in ADMIN_EMAILS or prn in ADMIN_PRNS or ident in CR_EMAILS or prn in CR_PRNS:
        return True
    wl = load_whitelist().get("students", [])
    for s in wl:
        s_prn = str(s.get("prn") or "").strip()
        s_email = str(s.get("email") or "").strip().lower()
        if (prn and s_prn and prn == s_prn) or (ident and (ident == s_email or ident == s_prn)):
            return True
    return False


def resolve_role(identifier: str, resolved_prn: str = "") -> str:
    ident = (identifier or "").strip().lower()
    prn = (resolved_prn or "").strip()
    if ident in ADMIN_EMAILS or prn in ADMIN_PRNS:
        return "admin"
    if ident in CR_EMAILS or prn in CR_PRNS:
        return "cr"
    return "student"


# =====================================================================
# 3. AVATAR & HIGH-QUALITY PFP EXTRACTION
# =====================================================================
def is_numeric_prn_like(val: Optional[str]) -> bool:
    if not val:
        return True
    s = str(val).strip()
    return not s or s in ("-", "Student") or s.isdigit() or bool(re.match(r"^(?:Student\s+)?\d{6,}$", s, re.I))


def generate_initials_svg(name: str, prn: str = "") -> str:
    clean = (name or "").strip()
    if clean and not is_numeric_prn_like(clean) and "@" not in clean:
        parts = [p for p in clean.split() if p]
        initials = (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()
    else:
        initials = (str(prn)[-2:] if prn and len(str(prn)) >= 2 else "AF").upper()

    palette = ["#7dcfff", "#f7768e", "#9ece6a", "#bb9af7", "#e0af68"]
    accent = palette[sum(ord(c) for c in (prn or clean or "A")) % len(palette)]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 160 160" width="160" height="160">'
        f'<rect width="160" height="160" rx="40" fill="#1f2430"/>'
        f'<rect x="6" y="6" width="148" height="148" rx="34" fill="none" stroke="{accent}" stroke-width="4" stroke-opacity="0.7"/>'
        f'<text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle" '
        f'fill="#e6edf3" font-family="system-ui, sans-serif" font-size="56" font-weight="800">'
        f'{initials}</text></svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def _try_decode_image_response(resp: requests.Response) -> Optional[str]:
    if not resp or resp.status_code != 200 or not resp.content:
        return None
    content = resp.content
    ctype = (resp.headers.get("Content-Type") or "").lower()
    is_jpeg = content[:3] == b"\xff\xd8\xff"
    is_png = content[:4] == b"\x89PNG"
    is_gif = content[:4] in (b"GIF8", b"GIF9")
    is_webp = content[:4] == b"RIFF" and content[8:12] == b"WEBP"

    if (is_jpeg or is_png or is_gif or is_webp or ("image/" in ctype and "html" not in ctype)) and len(content) > 100:
        mime = "image/png" if is_png else ("image/gif" if is_gif else ("image/webp" if is_webp else "image/jpeg"))
        return f"data:{mime};base64,{base64.b64encode(content).decode('utf-8')}"

    try:
        txt = resp.text.strip().strip('"').strip("'")
        if txt.startswith("data:image/"):
            return txt
        if len(txt) > 250 and re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", txt):
            raw_bytes = base64.b64decode(txt)
            if raw_bytes[:3] == b"\xff\xd8\xff" or raw_bytes[:4] == b"\x89PNG":
                mime = "image/png" if raw_bytes[:4] == b"\x89PNG" else "image/jpeg"
                return f"data:{mime};base64,{txt.replace(chr(10), '').replace(chr(13), '')}"
    except Exception:
        pass
    return None


def fetch_student_pfp_base64(session: requests.Session, academic_info: dict) -> Tuple[Optional[str], str]:
    full_name = (
        academic_info.get("studentName")
        or academic_info.get("studName")
        or academic_info.get("fullName")
        or ""
    ).strip()

    prn_str = str(academic_info.get("studUniqueNo") or academic_info.get("prn") or "").strip()
    stud_id = str(academic_info.get("studentId") or academic_info.get("studId") or "").strip()
    candidate_urls: List[str] = []

    for k, v in (academic_info or {}).items():
        if isinstance(v, str) and v.strip():
            if any(tag in k.lower() for tag in ("img", "image", "photo", "pic", "avatar", "path")):
                if v.strip().startswith("data:image"):
                    return v.strip(), full_name
                if not v.strip().lower().endswith("null"):
                    candidate_urls.append(urljoin(f"{BASE_URL}/", v.strip().lstrip("/")))

    try:
        pers_resp = session.get(f"{BASE_URL}{EP['personal_info']}", headers=AJAX_HEADERS, timeout=8)
        if pers_resp.status_code == 200 and pers_resp.text.strip():
            pers_data = pers_resp.json()
            info_obj = (
                pers_data[0] if isinstance(pers_data, list) and pers_data
                else (pers_data.get("PersonalInfo") or pers_data if isinstance(pers_data, dict) else {})
            )
            if isinstance(info_obj, list) and info_obj:
                info_obj = info_obj[0]
            if isinstance(info_obj, dict):
                parts = [
                    (info_obj.get("firstName") or info_obj.get("studFirstName") or "").strip(),
                    (info_obj.get("middleName") or info_obj.get("studMiddleName") or "").strip(),
                    (info_obj.get("lastName") or info_obj.get("studLastName") or "").strip(),
                ]
                constructed = " ".join(p for p in parts if p).strip()
                if constructed:
                    full_name = constructed
                elif info_obj.get("studentName") or info_obj.get("studName"):
                    full_name = str(info_obj.get("studentName") or info_obj.get("studName")).strip()

                for k, v in info_obj.items():
                    if isinstance(v, str) and v.strip():
                        if any(tag in k.lower() for tag in ("img", "image", "photo", "pic", "avatar", "file")):
                            val = v.strip()
                            if val.startswith("data:image"):
                                return val, full_name
                            if len(val) > 250 and re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", val):
                                return f"data:image/jpeg;base64,{val}", full_name
                            if not val.lower().endswith("null"):
                                candidate_urls.append(urljoin(f"{BASE_URL}/", val.lstrip("/")))
    except Exception:
        pass

    try:
        chk = session.get(f"{BASE_URL}{EP['check_pfp']}", headers=AJAX_HEADERS, timeout=6)
        if chk.status_code == 200 and chk.text.strip():
            direct_uri = _try_decode_image_response(chk)
            if direct_uri:
                return direct_uri, full_name
            try:
                cj = chk.json()
                if isinstance(cj, dict):
                    for v in cj.values():
                        if isinstance(v, str) and v.strip() and not v.strip().lower().endswith("null"):
                            if v.strip().startswith("data:image"):
                                return v.strip(), full_name
                            candidate_urls.append(urljoin(f"{BASE_URL}/", v.strip().lstrip("/")))
                elif isinstance(cj, str) and cj.strip():
                    candidate_urls.append(urljoin(f"{BASE_URL}/", cj.strip().lstrip("/")))
            except Exception:
                ct = chk.text.strip().strip('"').strip("'")
                if ct and not ct.lower().endswith(("null", "false", "none")) and len(ct) < 240:
                    candidate_urls.append(urljoin(f"{BASE_URL}/", ct.lstrip("/")))
    except Exception:
        pass

    try:
        prof_resp = session.get(f"{BASE_URL}{EP['profile_page']}", timeout=8)
        if prof_resp.status_code == 200 and prof_resp.text:
            html = prof_resp.text
            if not full_name:
                nm = re.search(
                    r'(?:Student\s*Name|Full\s*Name)\s*</[^>]+>\s*<[^>]+>\s*([A-Za-z][A-Za-z\s\.]{2,60})\s*<',
                    html, re.IGNORECASE
                )
                if nm:
                    full_name = " ".join(nm.group(1).split())
            imgs = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', html, re.IGNORECASE)
            extras = re.findall(
                r'["\']([^"\']*(?:ProfileImage|StudentImage|studentPhoto|getImage|showImage|downloadImage)[^"\']*)["\']',
                html, re.IGNORECASE
            )
            for m in imgs + extras:
                mc = m.strip()
                if not mc or (EP.get("check_pfp_ignore") and EP["check_pfp_ignore"] in mc):
                    continue
                if any(s in mc.lower() for s in ("logo", "banner", "icon", "loader", "spinner", "blank", "default")):
                    continue
                if mc.startswith("data:image"):
                    return mc, full_name
                candidate_urls.append(urljoin(f"{BASE_URL}/", mc.lstrip("/")))
    except Exception:
        pass

    standard_endpoints = [f"{BASE_URL}{p}" for p in EP.get("pfp_fallbacks", [])]
    if stud_id:
        standard_endpoints.append(f"{BASE_URL}{EP['pfp_primary']}?studentId={stud_id}")
    if prn_str:
        standard_endpoints.append(f"{BASE_URL}{EP['pfp_primary']}?studUniqueNo={prn_str}")

    for u in standard_endpoints:
        if u not in candidate_urls:
            candidate_urls.append(u)

    img_headers = {
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": f"{BASE_URL}{EP['profile_page']}",
    }
    seen_u = set()
    for u in candidate_urls:
        if not u or u in seen_u:
            continue
        seen_u.add(u)
        try:
            r = session.get(u, headers=img_headers, timeout=7)
            dec = _try_decode_image_response(r)
            if dec:
                return dec, full_name
        except Exception:
            continue

    return None, full_name


# =====================================================================
# 4. UPSTREAM ACADEMIC SYNC ENGINE (ATTENDANCE, MARKS, ASSIGNMENTS)
# =====================================================================
def _new_upstream_session(session: requests.Session) -> str:
    now = time.time()
    for k in [k for k, v in list(_UPSTREAM_SESSIONS.items()) if v["expires"] < now]:
        _UPSTREAM_SESSIONS.pop(k, None)
    tok = secrets.token_urlsafe(32)
    _UPSTREAM_SESSIONS[tok] = {"session": session, "expires": now + ERP_SESSION_TTL}
    return tok


def _get_upstream_session(tok: Optional[str]) -> requests.Session:
    entry = _UPSTREAM_SESSIONS.get(tok or "")
    if not entry or entry["expires"] < time.time():
        _UPSTREAM_SESSIONS.pop(tok or "", None)
        raise HTTPException(status_code=401, detail="Sync session expired. Please re-sync.")
    entry["expires"] = time.time() + ERP_SESSION_TTL
    return entry["session"]


def find_items(data: Any) -> List[Dict[str, Any]]:
    best, stack = [], [data]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            if x and all(isinstance(i, dict) for i in x) and len(x) > len(best):
                best = x
            stack.extend(x)
        elif isinstance(x, dict):
            stack.extend(x.values())
    if not best and isinstance(data, dict) and data:
        best = [data]
    return best


def _pick(item: Dict[str, Any], *needles: str) -> Optional[str]:
    for k, v in item.items():
        if isinstance(v, (str, int, float)) and str(v).strip() and all(n in k.lower() for n in needles):
            return str(v).strip()
    return None


_TIME_RE = r"(?:,? \d{1,2}:\d{2}(?::\d{2})?(?: ?[AaPp][Mm])?)?"
_DATE_RE = re.compile("|".join(f"(?:{p})" for p in (
    r"[A-Za-z]{3,9}\.? \d{1,2},? \d{4}" + _TIME_RE,
    r"\d{1,2}[ /-][A-Za-z]{3,9}\.?[ /,-]+\d{4}" + _TIME_RE,
    r"\d{1,2}[/-]\d{1,2}[/-]\d{4}" + _TIME_RE,
    r"\d{4}[-/]\d{2}[-/]\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)?",
)))
_DATE_FMTS = [
    "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y", "%d-%b-%Y",
    "%d/%b/%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y/%m/%d",
]
_TIME_FMTS = ["", " %I:%M:%S %p", " %I:%M %p", " %H:%M:%S", " %H:%M"]
_END_WORDS = {"end", "due", "deadline", "close", "closing", "expiry", "expire", "till", "until", "to", "last", "extended", "final"}
_START_WORDS = {"start", "begin", "issue", "issued", "from", "open", "opening", "assign", "assigned", "created", "publish", "published", "posted"}
_SKIP_WORDS = {"modified", "updated", "update", "audit", "log", "logged", "inserted", "birth", "dob", "admission", "joining"}
_DATEY_WORDS = {"date", "dt", "time", "timestamp", "ts", "due", "deadline", "end", "start", "from", "to", "till", "until", "created", "issue", "open", "close"}


def _key_tokens(key: str) -> set:
    return {t.lower() for t in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", str(key))}


def _role_date(key: str) -> str:
    toks, flat = _key_tokens(key), re.sub(r"[^a-z]", "", str(key).lower())
    if toks & _SKIP_WORDS or any(w in flat for w in ("modified", "updated", "inserted")):
        return "skip"
    if toks & _END_WORDS or any(w in flat for w in ("enddate", "duedate", "todate", "lastdate", "deadline", "enddt", "duedt", "endtime")):
        return "due"
    if toks & _START_WORDS or any(w in flat for w in ("startdate", "fromdate", "issuedate", "startdt", "starttime", "opendate")):
        return "issue"
    return "unknown"


def _parse_date_text(text: str) -> Optional[datetime]:
    t = re.sub(r"(\d{2}:\d{2}:\d{2})\.\d+", r"\1", text)
    t = re.sub(r"(\d)T(\d)", r"\1 \2", t).replace(",", " ").replace(".", " ")
    t = " ".join(re.sub(r"(\d)([AaPp][Mm])", r"\1 \2", t).split())
    for d in _DATE_FMTS:
        for tf in _TIME_FMTS:
            try:
                return datetime.strptime(t, d + tf).replace(tzinfo=IST)
            except ValueError:
                continue
    return None


def _epoch_to_dt(n) -> Optional[datetime]:
    try:
        n = float(n)
        if n > 1e11:
            n /= 1000.0
        dt = datetime.fromtimestamp(n, IST)
        return dt if 2000 <= dt.year <= 2100 else None
    except Exception:
        return None


def _iter_leaves(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_leaves(v, path + (str(k),))
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:20]):
            yield from _iter_leaves(v, path + (str(i),))
    else:
        yield " ".join(path), obj


def extract_deadlines(raw: Dict[str, Any]):
    found = []
    for key, val in _iter_leaves(raw):
        if val is None or isinstance(val, bool):
            continue
        role = _role_date(key)
        if role == "skip":
            continue
        dts = []
        if isinstance(val, (int, float)) or (isinstance(val, str) and re.fullmatch(r"\d{9,13}", val.strip())):
            if _key_tokens(key) & _DATEY_WORDS:
                d = _epoch_to_dt(val)
                dts = [d] if d else []
        elif isinstance(val, str):
            dts = [d for d in (_parse_date_text(m.group(0)) for m in _DATE_RE.finditer(val)) if d]
        for pos, d in enumerate(dts):
            r = role
            if r == "unknown" and len(dts) >= 2:
                r = "issue" if pos == 0 else "due"
            found.append((r, d))

    due = [d for r, d in found if r == "due"]
    issue = [d for r, d in found if r == "issue"]
    unknown = [d for r, d in found if r == "unknown"]
    issue_dt = due_dt = None
    if due:
        due_dt = max(due)
        issue_dt = min(issue) if issue else (min(unknown) if unknown else None)
    else:
        issue_dt = min(issue) if issue else None
        if len(unknown) >= 2 and not issue:
            issue_dt, due_dt = min(unknown), max(unknown)
        elif unknown:
            due_dt = max(unknown)

    fmt = lambda d: d.strftime("%d %b %Y, %I:%M %p")
    return (
        fmt(issue_dt) if issue_dt else "",
        fmt(due_dt) if due_dt else "",
        int(due_dt.timestamp() * 1000) if due_dt else None,
    )


def find_hex_id(raw: Dict[str, Any], *needles: str) -> Optional[str]:
    hexes = [
        (k.lower(), v.strip()) for k, v in _iter_leaves(raw)
        if isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{32}", v.strip())
    ]
    for k, v in hexes:
        if all(n in k for n in needles):
            return v
    return None


def find_schema_id(raw: Dict[str, Any]) -> Optional[str]:
    found = find_hex_id(raw, "schem")
    if found:
        return found
    hexes = [
        v.strip() for _, v in _iter_leaves(raw)
        if isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{32}", v.strip())
    ]
    return hexes[0] if len(hexes) == 1 else None


def normalize_assignment(
    raw: Dict[str, Any],
    course_by_batch: Dict[Any, Dict[str, Any]],
    course_by_enco_batch: Dict[str, Dict[str, Any]],
    course_by_enco_stud: Dict[str, Dict[str, Any]],
    att_name_by_batch: Dict[Any, Dict[str, str]],
) -> Dict[str, Any]:
    matched_course = {}
    for _, v in raw.items():
        if not v:
            continue
        sv = str(v).strip()
        if sv in course_by_enco_batch:
            matched_course = course_by_enco_batch[sv]
            break
        if sv in course_by_enco_stud:
            matched_course = course_by_enco_stud[sv]
            break
        if v in course_by_batch:
            matched_course = course_by_batch[v]
            break

    batch_id = matched_course.get("subjectBatchId") or raw.get("subjectwiseBatchId") or raw.get("subjectBatchId")
    att_info = att_name_by_batch.get(batch_id, {})

    subject_code = (
        raw.get("subjectCode") or att_info.get("subjectCode") or matched_course.get("subjectCode")
        or _pick(raw, "subject", "code") or "COURSE"
    )
    subject_name = (
        raw.get("subjectName") or att_info.get("subjectName") or matched_course.get("subjectName")
        or _pick(raw, "subject", "name") or _pick(raw, "course", "name") or "General Course"
    )
    title = (
        _pick(raw, "assessment", "name") or _pick(raw, "assignment", "name") or _pick(raw, "evaluation", "name")
        or _pick(raw, "topic") or _pick(raw, "title") or _pick(raw, "name") or "Assignment"
    )
    description = _pick(raw, "description") or _pick(raw, "instruction") or _pick(raw, "detail") or ""
    issue_date, due_date, due_ts = extract_deadlines(raw)

    raw_status = (
        _pick(raw, "submission", "status") or _pick(raw, "submit", "status")
        or _pick(raw, "student", "status") or _pick(raw, "status") or ""
    )
    sub_flag = str(
        raw.get("isSubmitted") or raw.get("submitted") or raw.get("submissionStatus") or raw_status
    ).strip().lower()

    is_submitted = any(
        w in sub_flag for w in ("submit", "completed", "evaluated", "graded", "done", "yes", "true")
    ) and not any(
        w in sub_flag for w in ("not", "unsubmit", "pending", "no", "false", "incomplete")
    )
    if _pick(raw, "student", "file") or _pick(raw, "submitted", "file") or _pick(raw, "upload", "file"):
        is_submitted = True

    status_label = raw_status if raw_status else ("Submitted" if is_submitted else "Pending")
    if status_label.lower() in ("yes", "no", "true", "false"):
        status_label = "Submitted" if is_submitted else "Pending"

    now_ms = int(time.time() * 1000)
    return {
        "id": _pick(raw, "assessment", "id") or _pick(raw, "assignment", "id") or f"{subject_code}-{title}",
        "subjectCode": subject_code,
        "subjectName": subject_name,
        "title": title,
        "description": description,
        "issueDate": issue_date,
        "dueDate": due_date,
        "dueTs": due_ts,
        "status": status_label,
        "isPending": not is_submitted,
        "isOverdue": bool((not is_submitted) and due_ts is not None and due_ts < now_ms),
        "schemaId": find_schema_id(raw),
        "studentCoursedataId": find_hex_id(raw, "coursedata") or find_hex_id(raw, "course", "data"),
        "subjectwiseStudentId": (
            find_hex_id(raw, "subjectwise", "student")
            or str(matched_course.get("encoSubjectwiseStudentId") or "")
            or None
        ),
    }


def fetch_assignments_from_upstream(
    session: requests.Session,
    active_term: Dict[str, Any],
    course_list: List[Dict[str, Any]],
    att_list: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    batch_ids = str(active_term.get("subejctwiseBatchIds", ""))
    stud_ids = str(active_term.get("subjectwiseStudentIds", ""))

    course_by_batch, course_by_enco_batch, course_by_enco_stud = {}, {}, {}
    enco_stud_list, enco_batch_list = [], []
    for c in course_list:
        if c.get("subjectBatchId") is not None:
            course_by_batch[c["subjectBatchId"]] = c
        if c.get("encoSubBatchId"):
            course_by_enco_batch[str(c["encoSubBatchId"])] = c
            enco_batch_list.append(str(c["encoSubBatchId"]))
        if c.get("encoSubjectwiseStudentId"):
            course_by_enco_stud[str(c["encoSubjectwiseStudentId"])] = c
            enco_stud_list.append(str(c["encoSubjectwiseStudentId"]))

    att_name_by_batch = {
        a.get("subjectwiseBatchId"): {
            "subjectCode": a.get("subjectCode", ""),
            "subjectName": a.get("subjectName", ""),
        }
        for a in att_list if a.get("subjectwiseBatchId") is not None
    }

    candidates = []
    if enco_stud_list and enco_batch_list:
        sj, bj = ",".join(enco_stud_list), ",".join(enco_batch_list)
        candidates.extend([(sj, bj), (sj.replace(",", "%2C"), bj.replace(",", "%2C"))])
    if stud_ids and batch_ids:
        candidates.extend([(stud_ids, batch_ids), (stud_ids.replace(",", "%2C"), batch_ids.replace(",", "%2C"))])

    raw_items: List[Dict[str, Any]] = []
    seen_sigs = set()
    for active_flag in ("Yes", "No"):
        for s_str, b_str in candidates:
            try:
                resp = session.post(
                    f"{BASE_URL}{EP['assessments']}",
                    data={
                        "subjectwiseStudentIdsString": s_str,
                        "subjectwiseBatchIdsString": b_str,
                        "isActiveStatus": active_flag,
                    },
                    headers=AJAX_HEADERS,
                    timeout=10,
                )
                if resp.status_code == 200 and resp.text.strip():
                    items = [i for i in find_items(resp.json()) if isinstance(i, dict) and len(i) > 1]
                    if items:
                        for vi in items:
                            sig = json.dumps(vi, sort_keys=True, ensure_ascii=False)
                            if sig not in seen_sigs:
                                seen_sigs.add(sig)
                                raw_items.append(vi)
                        break
            except Exception:
                continue

    normalized = [
        normalize_assignment(i, course_by_batch, course_by_enco_batch, course_by_enco_stud, att_name_by_batch)
        for i in raw_items
    ]
    normalized.sort(key=lambda x: (not x["isPending"], x["dueTs"] is None, x["dueTs"] or 0, x["subjectCode"]))
    return normalized


def calculate_attendance_metrics(present: int, absent: int, total_planned: int, target_pct: float = 75.0) -> Dict[str, Any]:
    target = target_pct / 100.0
    conducted = present + absent
    current_pct = round((present / conducted) * 100, 2) if conducted > 0 else 100.0
    if conducted == 0:
        safe_skips, need_attend, status = 0, 0, "safe"
    elif current_pct >= target_pct:
        safe_skips = math.floor((present - target * conducted) / target)
        need_attend = 0
        status = "safe" if safe_skips > 0 else "borderline"
    else:
        safe_skips = 0
        need_attend = math.ceil((target * conducted - present) / (1.0 - target))
        status = "danger"
    return {
        "conducted": conducted,
        "current_pct": current_pct,
        "status": status,
        "safe_skips": safe_skips,
        "need_to_attend": need_attend,
    }


def _parse_mark(val) -> Optional[float]:
    if val is None or str(val).strip() in ("", "-"):
        return None
    try:
        return float(val)
    except Exception:
        return None


def sync_student_account(username: str, password: str, target_pct: float = 75.0) -> Dict[str, Any]:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=20, pool_maxsize=40)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
        "Referer": f"{BASE_URL}{EP['login_page']}",
        "Origin": BASE_URL,
    })

    try:
        session.get(f"{BASE_URL}{EP['login_page']}", timeout=10)
        login_resp = session.post(
            f"{BASE_URL}{EP['login_post']}",
            data={"j_username": username.strip(), "j_password": password},
            allow_redirects=True,
            timeout=12,
        )
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Academic sync server unreachable: {e}")

    if EP["login_page"].lstrip("/") in login_resp.url and "error" in login_resp.url.lower():
        raise HTTPException(status_code=401, detail="Invalid credentials. Please check your ID and password.")

    info_resp = session.get(f"{BASE_URL}{EP['academic_info']}", headers=AJAX_HEADERS, timeout=10)
    if info_resp.status_code != 200 or "AcademicInfo" not in info_resp.text:
        raise HTTPException(status_code=401, detail="Authentication failed. Check your credentials.")
    academic_info = info_resp.json().get("AcademicInfo", {})

    pfp_uri, full_name = fetch_student_pfp_base64(session, academic_info)
    student_prn = str(academic_info.get("studUniqueNo", "-")).strip()
    display_name = full_name or student_prn
    if not pfp_uri:
        pfp_uri = generate_initials_svg(display_name, student_prn)

    terms_resp = session.get(f"{BASE_URL}{EP['terms']}", headers=AJAX_HEADERS, timeout=10)
    terms_data = terms_resp.json() if terms_resp.status_code == 200 else []
    if not terms_data:
        raise HTTPException(status_code=404, detail="No active semester data found.")

    active_term = terms_data[-1]
    cap = active_term["batchsemesterCapacity"]
    batch_ids = active_term["subejctwiseBatchIds"]
    stud_ids = active_term["subjectwiseStudentIds"]
    term_id = active_term.get("semesterId", 1)

    att_resp = session.get(
        f"{BASE_URL}{EP['attendance']}",
        params={"batchsemestercapacity": cap, "subejctwiseBatchIds": batch_ids, "subjectwisestudentids": stud_ids},
        headers=AJAX_HEADERS,
        timeout=10,
    )
    next_lec_resp = session.get(
        f"{BASE_URL}{EP['next_lecture']}",
        params={"subejctwiseBatchIds": batch_ids},
        headers=AJAX_HEADERS,
        timeout=10,
    )
    course_list_resp = session.get(
        f"{BASE_URL}{EP['course_list']}",
        params={"termId": term_id, "subjectwisestudentids": stud_ids, "subejctwiseBatchIds": batch_ids, "batchsemestercapacity": cap},
        headers=AJAX_HEADERS,
        timeout=10,
    )

    att_list = att_resp.json() if att_resp.status_code == 200 else []
    next_lec_map = {
        it.get("subejctwiseBatchId"): it.get("nextLecture", "")
        for it in (next_lec_resp.json() if next_lec_resp.status_code == 200 else [])
    }
    course_list_raw = course_list_resp.json() if course_list_resp.status_code == 200 else []
    course_meta_map = {c.get("subjectBatchId"): c for c in course_list_raw}

    def _fetch_marks(batch_id, meta):
        if not meta:
            return batch_id, [], []
        eb, es, esub = meta.get("encoSubBatchId"), meta.get("encoSubjectwiseStudentId"), meta.get("encoSubjectId")
        ov, comp = [], []
        try:
            r1 = session.get(
                f"{BASE_URL}{EP['eval_marks']}",
                params={"subjectwisebatchId": eb, "encoSubStudentId": es, "encoSubjectId": esub},
                headers=AJAX_HEADERS, timeout=10,
            )
            if r1.status_code == 200:
                ov = r1.json()
        except Exception:
            pass
        try:
            r2 = session.get(
                f"{BASE_URL}{EP['subj_eval_marks']}",
                params={"encosubjectwisebatchId": eb, "encoSubStudentId": es},
                headers=AJAX_HEADERS, timeout=10,
            )
            if r2.status_code == 200:
                comp = r2.json()
        except Exception:
            pass
        return batch_id, ov, comp

    ov_by_batch, comp_by_batch = {}, {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        m_futs = [ex.submit(_fetch_marks, bid, course_meta_map.get(bid)) for bid in course_meta_map]
        a_fut = ex.submit(fetch_assignments_from_upstream, session, active_term, course_list_raw, att_list)
        for fut in m_futs:
            bid, ov_l, comp_l = fut.result()
            ov_by_batch[bid] = ov_l
            comp_by_batch[bid] = comp_l
        assignments_list = a_fut.result()

    courses = []
    tot_p = tot_a = tot_plan = 0
    tot_obt = tot_eval_max = tot_plan_max = 0.0

    for item in att_list:
        p = int(item.get("stdAttPresentCount", 0))
        a = int(item.get("stdAttAbsentCount", 0))
        tot = int(item.get("totalNoOFSession", 0))
        bid = item.get("subjectwiseBatchId")
        tot_p += p
        tot_a += a
        tot_plan += tot

        comp_by_param = {}
        for cm in comp_by_batch.get(bid, []):
            pname = (cm.get("parameterName") or "Assessment").strip()
            comp_by_param.setdefault(pname, []).append({
                "subParameter": cm.get("subParameter", pname),
                "maxMarks": float(cm.get("Maxmarks", 0) or 0),
                "yourMarks": _parse_mark(cm.get("Yourmarks")),
            })

        sub_obt = sub_eval = sub_plan = 0.0
        evaluations = []
        for ev in ov_by_batch.get(bid, []):
            pname = (ev.get("parameterName") or "Assessment").strip()
            max_m = float(ev.get("parameterMarks", 0) or 0)
            obt_num = _parse_mark(ev.get("Obtainedmarks"))
            matched = comp_by_param.pop(pname, [])
            has_comp = any(c["yourMarks"] is not None for c in matched)
            sub_plan += max_m
            if has_comp:
                eff_obt = sum(c["yourMarks"] for c in matched if c["yourMarks"] is not None)
                eff_max = sum(c["maxMarks"] for c in matched if c["yourMarks"] is not None) or max_m
                sub_obt += eff_obt
                sub_eval += eff_max
            elif obt_num is not None:
                eff_obt = obt_num
                sub_obt += eff_obt
                sub_eval += max_m
            else:
                eff_obt = None
            evaluations.append({
                "parameterName": pname,
                "maxMarks": max_m,
                "obtained": eff_obt,
            })

        for leftover, clist in comp_by_param.items():
            c_obt = sum(c["yourMarks"] for c in clist if c["yourMarks"] is not None)
            c_max = sum(c["maxMarks"] for c in clist)
            has_c = any(c["yourMarks"] is not None for c in clist)
            sub_plan += c_max
            if has_c:
                sub_obt += c_obt
                sub_eval += c_max
            evaluations.append({"parameterName": leftover, "maxMarks": c_max, "obtained": c_obt if has_c else None})

        tot_obt += sub_obt
        tot_eval_max += sub_eval
        tot_plan_max += sub_plan

        metrics = calculate_attendance_metrics(p, a, tot, target_pct)
        courses.append({
            "subjectCode": item.get("subjectCode") or "SUBJ",
            "subjectName": item.get("subjectName") or "Course",
            "facultyName": " ".join(str(item.get("facultyName") or "").split()),
            "present": p,
            "absent": a,
            "totalPlanned": tot,
            "nextLecture": next_lec_map.get(bid, "Not Scheduled"),
            "metrics": metrics,
            "marks": {
                "obtained": round(sub_obt, 2),
                "evaluatedMax": round(sub_eval, 2),
                "maxTotal": round(sub_plan, 2),
                "evaluations": evaluations,
            },
        })

    overall_m = calculate_attendance_metrics(tot_p, tot_a, tot_plan, target_pct)
    pending_total = sum(1 for x in assignments_list if x.get("isPending"))

    return {
        "profile": {
            "name": display_name,
            "prn": student_prn,
            "course": academic_info.get("courseName", "-"),
            "division": academic_info.get("divisionName", "I"),
            "semester": academic_info.get("semesterName", "-"),
            "avatarUrl": pfp_uri,
        },
        "overall": {
            "present": tot_p,
            "absent": tot_a,
            "totalPlanned": tot_plan,
            "marksObtained": round(tot_obt, 2),
            "marksEvaluatedMax": round(tot_eval_max, 2),
            "marksMax": round(tot_plan_max, 2),
            "assignmentsTotal": len(assignments_list),
            "assignmentsPending": pending_total,
            **overall_m,
        },
        "courses": courses,
        "assignments": assignments_list,
        "syncSessionToken": _new_upstream_session(session),
        "syncedAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
    }


def _update_leaderboard_cache(sync_data: Dict[str, Any]):
    prof = sync_data.get("profile", {})
    ov = sync_data.get("overall", {})
    courses = sync_data.get("courses", [])
    prn = str(prof.get("prn") or "").strip()
    if not prn or prn == "-":
        return

    obt = float(ov.get("marksObtained", 0) or 0)
    ev_max = float(ov.get("marksEvaluatedMax", 0) or 0)
    pl_max = float(ov.get("marksMax", 0) or 0)
    denom = ev_max if ev_max > 0 else pl_max
    marks_pct = round((obt / denom) * 100.0, 2) if denom > 0 else 0.0

    subjects = []
    for c in courses:
        mk = c.get("marks", {})
        c_obt = float(mk.get("obtained", 0) or 0)
        c_ev = float(mk.get("evaluatedMax", 0) or 0)
        c_tot = float(mk.get("maxTotal", 0) or 0)
        c_denom = c_ev if c_ev > 0 else c_tot
        c_pct = round((c_obt / c_denom) * 100.0, 2) if c_denom > 0 else 0.0
        subjects.append({
            "subjectCode": c.get("subjectCode") or "SUBJ",
            "subjectName": c.get("subjectName") or "Subject",
            "marksObtained": round(c_obt, 2),
            "marksMax": round(c_denom, 2),
            "marksPct": c_pct,
            "attendancePct": float((c.get("metrics") or {}).get("current_pct", 0) or 0),
            "present": int(c.get("present", 0) or 0),
            "conducted": int((c.get("metrics") or {}).get("conducted", 0) or 0),
        })

    cache = _read_json(LEADERBOARD_FILE, {})
    cache[prn] = {
        "prn": prn,
        "name": prof.get("name") or prn,
        "avatarUrl": prof.get("avatarUrl") or generate_initials_svg(prof.get("name") or prn, prn),
        "marksObtained": round(obt, 2),
        "marksMax": round(denom, 2),
        "marksPct": marks_pct,
        "attendancePct": float(ov.get("current_pct", 0) or 0),
        "present": int(ov.get("present", 0) or 0),
        "conducted": int(ov.get("conducted", 0) or 0),
        "subjects": subjects,
        "updatedAt": int(time.time() * 1000),
        "updatedLabel": datetime.now(IST).strftime("%d %b, %I:%M %p"),
    }
    _write_json(LEADERBOARD_FILE, cache)


# =====================================================================
# 5. PORTAL AUTH DEPENDENCIES & REQUEST MODELS
# =====================================================================
def require_user(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sign in required.")
    tok = authorization.split(" ", 1)[1].strip()
    sess = _PORTAL_SESSIONS.get(tok)
    if not sess or sess["expires"] < time.time():
        _PORTAL_SESSIONS.pop(tok, None)
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
    sess["expires"] = time.time() + TOKEN_TTL
    return sess


def require_cr_or_admin(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    if user["role"] not in ("cr", "admin"):
        raise HTTPException(status_code=403, detail="CR or Admin access required.")
    return user


def require_admin(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access required.")
    return user


class LoginReq(BaseModel):
    username: str
    password: str
    portalMode: str = "student"  # "student" | "cr" | "admin"


class AnnouncementReq(BaseModel):
    title: str
    message: str
    priority: str = "normal"


class CrAssignmentReq(BaseModel):
    title: str
    subject: str
    dueDate: str
    downloadUrl: str
    notes: str = ""


class WhitelistAddReq(BaseModel):
    prn: str = ""
    email: str = ""
    name: str = ""


class FilesReq(BaseModel):
    schemaId: str
    studentCoursedataId: Optional[str] = None
    subjectwiseStudentId: Optional[str] = None


# =====================================================================
# 6. PORTAL API ROUTES
# =====================================================================
@app.post("/api/portal/login")
def portal_login(req: LoginReq):
    u_in = req.username.strip()
    pwd = req.password

    sync_data = sync_student_account(u_in, pwd, 75.0)
    prn = str(sync_data["profile"].get("prn") or "").strip()
    name = sync_data["profile"].get("name") or prn
    avatar = sync_data["profile"].get("avatarUrl") or ""

    if not is_whitelisted(u_in, prn):
        raise HTTPException(
            status_code=403,
            detail="Access is restricted to Section I students only. Ask your CR or Admin to add you.",
        )

    role = resolve_role(u_in, prn)
    if req.portalMode == "cr" and role not in ("cr", "admin"):
        raise HTTPException(status_code=403, detail="Only the authorized CR can sign into the CR Portal.")
    if req.portalMode == "admin" and role != "admin":
        raise HTTPException(status_code=403, detail="Only the authorized Admin can sign into the Admin Portal.")

    _update_leaderboard_cache(sync_data)

    tok = secrets.token_urlsafe(36)
    _PORTAL_SESSIONS[tok] = {
        "prn": prn,
        "loginId": u_in,
        "password": pwd,
        "name": name,
        "role": role,
        "avatarUrl": avatar,
        "expires": time.time() + TOKEN_TTL,
    }

    redirect_map = {"admin": "/admin", "cr": "/cr", "student": "/dashboard"}
    return {
        "token": tok,
        "role": role,
        "redirect": redirect_map.get(req.portalMode, "/dashboard"),
        "syncData": sync_data,
        "announcements": _read_json(ANNOUNCEMENTS_FILE, []),
        "crAssignments": _read_json(CR_ASSIGNMENTS_FILE, []),
    }


@app.post("/api/portal/sync")
def portal_resync(user: Dict[str, Any] = Depends(require_user)):
    sync_data = sync_student_account(user["loginId"], user["password"], 75.0)
    _update_leaderboard_cache(sync_data)
    return {
        "ok": True,
        "syncData": sync_data,
        "announcements": _read_json(ANNOUNCEMENTS_FILE, []),
        "crAssignments": _read_json(CR_ASSIGNMENTS_FILE, []),
    }


@app.get("/api/portal/feed")
def portal_feed(user: Dict[str, Any] = Depends(require_user)):
    return {
        "user": {k: user[k] for k in ("prn", "name", "role", "avatarUrl")},
        "announcements": _read_json(ANNOUNCEMENTS_FILE, []),
        "crAssignments": _read_json(CR_ASSIGNMENTS_FILE, []),
    }


@app.get("/api/portal/leaderboard")
def portal_leaderboard(user: Dict[str, Any] = Depends(require_user)):
    cache = _read_json(LEADERBOARD_FILE, {})
    entries = list(cache.values())
    subjects_map: Dict[str, str] = {}
    for e in entries:
        for s in e.get("subjects", []):
            subjects_map[s["subjectCode"]] = s["subjectName"]
    entries.sort(key=lambda x: (x["marksPct"], x["marksObtained"], x["attendancePct"]), reverse=True)
    return {
        "entries": entries,
        "subjects": [{"code": k, "name": v} for k, v in subjects_map.items()],
        "totalSynced": len(entries),
    }


@app.post("/api/assignment/files")
def assignment_files(req: FilesReq, x_session: Optional[str] = Header(default=None)):
    session = _get_upstream_session(x_session)
    schema_id = req.schemaId.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{8,64}", schema_id):
        raise HTTPException(status_code=400, detail="Invalid assignment ID.")

    # 1. Faculty shared files
    r = session.post(
        f"{BASE_URL}{EP['attachments']}",
        data={"evaluationSchemaId": schema_id},
        headers=AJAX_HEADERS,
        timeout=15,
    )
    rows = r.json() if r.status_code == 200 else []
    files = [
        {
            "documentId": f.get("documentId"),
            "fileName": f.get("fileName") or "file",
            "fileType": f.get("fileType") or "TEXT",
        }
        for f in find_items(rows)
        if isinstance(f, dict) and f.get("documentId") is not None
    ]

    # 2. Student submitted files
    submissions = []
    if req.studentCoursedataId and req.subjectwiseStudentId and EP.get("student_submissions"):
        try:
            rs = session.post(
                f"{BASE_URL}{EP['student_submissions']}",
                data={
                    "studentCoursedataId": req.studentCoursedataId.strip(),
                    "subjectwiseStudentId": req.subjectwiseStudentId.strip(),
                    "evaluationSchemaId": schema_id,
                },
                headers=AJAX_HEADERS,
                timeout=15,
            )
            s_rows = rs.json() if rs.status_code == 200 else []
            submissions = [
                {
                    "documentId": s.get("documentId"),
                    "eDocId": s.get("eDocId") or "",
                    "fileName": s.get("name") or "submission",
                    "fileType": s.get("documentType") or "UPLOADED",
                    "ext": s.get("type") or "",
                }
                for s in find_items(s_rows)
                if isinstance(s, dict) and s.get("documentId") is not None
            ]
        except Exception:
            submissions = []

    return {"files": files, "submissions": submissions}


@app.get("/api/assignment/download")
def assignment_download(
    doc_id: str = Query(..., alias="id"),
    file_type: str = Query("", alias="type"),
    name: str = Query("file"),
    x_session: Optional[str] = Header(default=None),
):
    session = _get_upstream_session(x_session)
    for path in EP.get("download_paths", []):
        try:
            r = session.get(
                f"{BASE_URL}/{path.lstrip('/')}",
                params={"id": doc_id, "type": file_type, "name": name},
                headers={"Referer": AJAX_HEADERS["Referer"], "Accept": "*/*"},
                timeout=60,
            )
            ctype = r.headers.get("Content-Type", "")
            disp = r.headers.get("Content-Disposition", "")
            if r.status_code == 200 and len(r.content) > 0 and ("attachment" in disp.lower() or "text/html" not in ctype.lower()):
                safe = re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", name).strip() or "file"
                return Response(
                    content=r.content,
                    media_type=ctype or "application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe)}"},
                )
        except requests.RequestException:
            continue
    raise HTTPException(status_code=502, detail="Could not download attachment.")


# --- CR & ADMIN ROUTES ---
@app.post("/api/cr/announcements")
def create_announcement(req: AnnouncementReq, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    items = _read_json(ANNOUNCEMENTS_FILE, [])
    item = {
        "id": uuid.uuid4().hex[:8],
        "title": req.title.strip(),
        "message": req.message.strip(),
        "priority": req.priority,
        "author": user["name"],
        "role": user["role"].upper(),
        "createdAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
    }
    items.insert(0, item)
    _write_json(ANNOUNCEMENTS_FILE, items[:60])
    return {"ok": True, "item": item, "announcements": items}


@app.delete("/api/cr/announcements/{item_id}")
def delete_announcement(item_id: str, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    items = [i for i in _read_json(ANNOUNCEMENTS_FILE, []) if i.get("id") != item_id]
    _write_json(ANNOUNCEMENTS_FILE, items)
    return {"ok": True, "announcements": items}


@app.post("/api/cr/assignments")
def create_cr_assignment(req: CrAssignmentReq, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    items = _read_json(CR_ASSIGNMENTS_FILE, [])
    item = {
        "id": uuid.uuid4().hex[:8],
        "title": req.title.strip(),
        "subject": req.subject.strip(),
        "dueDate": req.dueDate.strip(),
        "downloadUrl": req.downloadUrl.strip(),
        "notes": req.notes.strip(),
        "postedBy": user["name"],
        "createdAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
    }
    items.insert(0, item)
    _write_json(CR_ASSIGNMENTS_FILE, items[:100])
    return {"ok": True, "item": item, "crAssignments": items}


@app.delete("/api/cr/assignments/{item_id}")
def delete_cr_assignment(item_id: str, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    items = [i for i in _read_json(CR_ASSIGNMENTS_FILE, []) if i.get("id") != item_id]
    _write_json(CR_ASSIGNMENTS_FILE, items)
    return {"ok": True, "crAssignments": items}


@app.get("/api/cr/whitelist")
def get_whitelist(user: Dict[str, Any] = Depends(require_cr_or_admin)):
    return load_whitelist()


@app.post("/api/cr/whitelist")
def add_to_whitelist(req: WhitelistAddReq, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    prn = req.prn.strip()
    email = req.email.strip().lower()
    name = req.name.strip() or prn or email
    if not prn and not email:
        raise HTTPException(status_code=400, detail="Provide at least a Student ID or Email.")
    wl = load_whitelist()
    exists = any(
        (prn and s.get("prn") == prn) or (email and s.get("email", "").lower() == email)
        for s in wl["students"]
    )
    if not exists:
        wl["students"].append({"prn": prn, "email": email, "name": name})
        _write_json(WHITELIST_FILE, wl)
    return {"ok": True, "students": wl["students"]}


@app.delete("/api/cr/whitelist/{key}")
def remove_from_whitelist(key: str, user: Dict[str, Any] = Depends(require_admin)):
    k = key.strip().lower()
    wl = load_whitelist()
    wl["students"] = [
        s for s in wl["students"]
        if str(s.get("prn", "")).strip().lower() != k and str(s.get("email", "")).strip().lower() != k
    ]
    _write_json(WHITELIST_FILE, wl)
    return {"ok": True, "students": wl["students"]}


@app.get("/api/admin/overview")
def admin_overview(user: Dict[str, Any] = Depends(require_admin)):
    wl = load_whitelist().get("students", [])
    lb = _read_json(LEADERBOARD_FILE, {})
    anns = _read_json(ANNOUNCEMENTS_FILE, [])
    asgns = _read_json(CR_ASSIGNMENTS_FILE, [])
    return {
        "whitelistCount": len(wl),
        "syncedStudentsCount": len(lb),
        "announcementsCount": len(anns),
        "crAssignmentsCount": len(asgns),
        "students": wl,
        "syncedStudents": list(lb.values()),
        "announcements": anns,
        "crAssignments": asgns,
    }


# =====================================================================
# 7. MULTI-PAGE HTML & PWA STATIC ROUTES
# =====================================================================
def _serve(filename: str, media_type: str = "text/html") -> Response:
    p = ROOT_DIR / filename
    if not p.exists():
        return HTMLResponse(f"<h2>Missing {filename}</h2>", status_code=404, headers=NO_CACHE_HEADERS)
    return Response(content=p.read_text(encoding="utf-8"), media_type=media_type, headers=NO_CACHE_HEADERS)


@app.get("/", response_class=HTMLResponse)
@app.get("/login", response_class=HTMLResponse)
def page_login(): return _serve("login.html")

@app.get("/dashboard", response_class=HTMLResponse)
def page_dashboard(): return _serve("dashboard.html")

@app.get("/attendance", response_class=HTMLResponse)
def page_attendance(): return _serve("attendance.html")

@app.get("/leaderboard", response_class=HTMLResponse)
def page_leaderboard(): return _serve("leaderboard.html")

@app.get("/cr", response_class=HTMLResponse)
def page_cr(): return _serve("cr.html")

@app.get("/admin", response_class=HTMLResponse)
def page_admin(): return _serve("admin.html")

@app.get("/styles.css")
def asset_css(): return _serve("styles.css", "text/css")

@app.get("/app_core.js")
def asset_js(): return _serve("app_core.js", "application/javascript")

@app.get("/manifest.json")
def asset_manifest(): return _serve("manifest.json", "application/manifest+json")

@app.get("/sw.js")
def asset_sw(): return _serve("sw.js", "application/javascript")


# =====================================================================
# 8. SERVER STARTUP & NGROK TUNNEL
# =====================================================================
if __name__ == "__main__":
    load_whitelist()
    port = int(os.getenv("PORT", "8000"))
    NGROK_TOKEN = CFG.get("ngrok_token", "")
    STATIC_DOMAIN = CFG.get("static_domain", "")
    try:
        from pyngrok import conf
        ngrok_bin = conf.get_default().ngrok_path
        cfg_dir = Path.home() / ".config" / "ngrok"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = cfg_dir / "ngrok.yml"
        cfg_file.write_text(
            "\n".join([
                "version: '2'",
                f"authtoken: {NGROK_TOKEN}",
                "crl_noverify: true",
                "dns_resolver_ips:",
                "  - 8.8.8.8",
                "  - 1.1.1.1",
            ]) + "\n",
            encoding="utf-8",
        )
        subprocess.run(["pkill", "-f", "ngrok"], stderr=subprocess.DEVNULL)
        subprocess.Popen(
            [ngrok_bin, "http", f"--config={cfg_file}", f"--hostname={STATIC_DOMAIN}", str(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print("============================================================")
        print(f"  LIVE URL : https://{STATIC_DOMAIN}")
        print(f"  LOGIN    : https://{STATIC_DOMAIN}/login")
        print(f"  CR PANEL : https://{STATIC_DOMAIN}/cr")
        print(f"  ADMIN    : https://{STATIC_DOMAIN}/admin")
        print("============================================================", flush=True)
    except Exception as e:
        print("[!] Ngrok launch note:", e)
    uvicorn.run(app, host="0.0.0.0", port=port)
