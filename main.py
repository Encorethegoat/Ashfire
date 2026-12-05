import asyncio
import base64
import hashlib
import hmac
import ipaddress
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
from urllib.parse import quote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

app = FastAPI(title="AshFire Student Portal")

def _build_allowed_origins() -> List[str]:
    origins = ["https://ashfire.onrender.com"]
    for env_key in ("APP_ORIGIN", "RENDER_EXTERNAL_URL"):
        val = (os.getenv(env_key) or "").strip().rstrip("/")
        if val and val not in origins:
            origins.append(val)
    for extra in os.getenv("ALLOWED_ORIGINS", "").split(","):
        val = extra.strip().rstrip("/")
        if val and val not in origins:
            origins.append(val)
    return origins


app.add_middleware(
    CORSMiddleware,
    allow_origins=_build_allowed_origins(),
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Session"],
)


@app.middleware("http")
async def _security_headers_middleware(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "img-src 'self' data: blob:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self' https://fonts.googleapis.com https://fonts.gstatic.com https://www.googleapis.com; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'",
    )
    if os.getenv("RENDER") or request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp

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
WHITELIST_FILE = ROOT_DIR / "sections_whitelist.json"
LEGACY_WHITELIST_FILE = ROOT_DIR / "section_i_whitelist.json"
SECTION_CRS_FILE = ROOT_DIR / "section_crs.json"
USER_PROFILES_FILE = ROOT_DIR / "user_profiles.json"
ANNOUNCEMENTS_FILE = ROOT_DIR / "cr_announcements.json"
CR_ASSIGNMENTS_FILE = ROOT_DIR / "cr_assignments.json"
LEADERBOARD_FILE = ROOT_DIR / "leaderboard_cache.json"
SHARED_NOTES_FILE = ROOT_DIR / "shared_notes.json"
HELPER_CREDITS_FILE = ROOT_DIR / "helper_credits.json"
UPLOADS_DIR = ROOT_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
PUSH_SUBS_FILE = ROOT_DIR / "push_subscriptions.json"
VAPID_FILE = ROOT_DIR / "vapid_keys.json"
FRIENDS_FILE = ROOT_DIR / "friends.json"
LECTURE_RSVP_FILE = ROOT_DIR / "lecture_rsvp.json"
PORTAL_SESSIONS_FILE = ROOT_DIR / "portal_sessions.json"
PORTAL_AUTH_FILE = ROOT_DIR / "portal_auth.json"
SYNC_CACHE_FILE = ROOT_DIR / "sync_cache.json"
AVATARS_FILE = ROOT_DIR / "avatars.json"
WHITELIST_OVERRIDES_FILE = ROOT_DIR / "whitelist_overrides.json"
AVATARS_DIR = ROOT_DIR / "avatars_cache"
AVATARS_DIR.mkdir(parents=True, exist_ok=True)
SYNC_CACHE_DIR = ROOT_DIR / "sync_cache_items"
SYNC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
PORTAL_SESSIONS_INDEX_FILE = ROOT_DIR / "portal_sessions_index.json"
SESSIONS_DIR = ROOT_DIR / "sessions_cache"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
SESSION_COOKIE_NAME = "af_session"
ALLOWED_NOTE_CATEGORIES: List[str] = [
    "Notes",
    "Assignment",
    "Lab Manual",
    "PYQ / Exam",
    "Textbook",
    "Reference",
]

_CANONICAL_SUBJECT_META: Dict[str, Tuple[str, str]] = {
    "CSE1001": ("ACM", "Applied Computational Mathematics"),
    "CSE1002": ("BEEE", "Basic Electrical and Electronics Engineering"),
    "CSE1002P": ("BEEE LAB", "Basic Electrical and Electronics Engineering (Lab)"),
    "CSE1003": ("COA", "Computer Organization & Architecture"),
    "CSE1004": ("FWT", "Fundamentals Web Technologies"),
    "CSE1004P": ("FWT LAB", "Fundamentals Web Technologies (Lab)"),
    "CSE1005": ("PYTHON", "Python Programming"),
    "CSE1005P": ("PYTHON LAB", "Python Programming (Lab)"),
}


def _canonical_subject_code(raw_code: Optional[str]) -> str:
    """Normalize section-suffixed ERP subject codes (e.g. CSE1005-I -> CSE1005, CSE1005-IP -> CSE1005P)."""
    s = re.sub(r"\s+", "", str(raw_code or "").strip().upper())
    if not s:
        return ""
    if s in ("ALL", "ALL_SUBJECTS", "ALLSUBJECTS"):
        return "ALL"
    m_lab = re.fullmatch(r"([A-Z]{2,6}\d{3,5})-[A-Z0-9]{1,3}P", s)
    if m_lab:
        return f"{m_lab.group(1)}P"
    m_lab2 = re.fullmatch(r"([A-Z]{2,6}\d{3,5}P)-[A-Z0-9]{1,3}", s)
    if m_lab2:
        return m_lab2.group(1)
    m_th = re.fullmatch(r"([A-Z]{2,6}\d{3,5})-[A-Z0-9]{1,3}", s)
    if m_th:
        return m_th.group(1)
    return s


def _subject_short_name(code: str, full_name: str = "") -> str:
    canon = _canonical_subject_code(code)
    if canon == "ALL":
        return "ALL SUBJECTS"
    if canon in _CANONICAL_SUBJECT_META:
        return _CANONICAL_SUBJECT_META[canon][0]
    fn = str(full_name or "").strip()
    if fn:
        is_lab = canon.endswith("P") or "(lab)" in fn.lower() or " lab" in fn.lower()
        clean = re.sub(r"\([^)]*\)", " ", fn)
        words = [w for w in re.findall(r"[A-Za-z]+", clean) if w.lower() not in ("and", "of", "the", "for", "in", "to", "lab")]
        if len(words) >= 2:
            acr = "".join(w[0].upper() for w in words[:4])
            return f"{acr} LAB" if is_lab else acr
        if words:
            base = words[0].upper()[:8]
            return f"{base} LAB" if is_lab else base
    return canon or "SUBJ"


def _build_default_subjects() -> List[Dict[str, str]]:
    raw = CFG.get("default_subjects") or [
        {"code": k, "name": v[1]} for k, v in _CANONICAL_SUBJECT_META.items()
    ]
    seen: Dict[str, Dict[str, str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        canon = _canonical_subject_code(item.get("code"))
        if not canon or canon == "ALL":
            continue
        if canon in _CANONICAL_SUBJECT_META:
            short_n, full_n = _CANONICAL_SUBJECT_META[canon]
        else:
            full_n = str(item.get("name") or canon).strip()
            short_n = _subject_short_name(canon, full_n)
        if canon not in seen:
            seen[canon] = {"code": canon, "short": short_n, "name": full_n}
    # Ensure core catalog subjects are always present even if config.json had older entries
    for canon, (short_n, full_n) in _CANONICAL_SUBJECT_META.items():
        if canon not in seen:
            seen[canon] = {"code": canon, "short": short_n, "name": full_n}
    return list(seen.values())


DEFAULT_SUBJECTS: List[Dict[str, str]] = _build_default_subjects()
_SUBJECT_BY_CODE: Dict[str, Dict[str, str]] = {s["code"]: s for s in DEFAULT_SUBJECTS}


def _validate_note_categories(categories: Optional[List[str]], fallback_category: str = "") -> List[str]:
    allowed_map = {c.lower(): c for c in ALLOWED_NOTE_CATEGORIES}
    raw_list = list(categories) if isinstance(categories, list) and len(categories) > 0 else ([fallback_category] if fallback_category else [])
    out: List[str] = []
    for c in raw_list:
        key = str(c or "").strip().lower()
        if not key:
            continue
        if key not in allowed_map:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid category '{c}'. Pick one or more from: {', '.join(ALLOWED_NOTE_CATEGORIES)}.",
            )
        canon = allowed_map[key]
        if canon not in out:
            out.append(canon)
    if not out:
        raise HTTPException(status_code=400, detail="Select at least one category.")
    return out


def _validate_note_subjects(subjects: Optional[List[str]], fallback_subject: str = "") -> List[str]:
    """Strict option-only subject validator: accepts 'ALL' or canonical subject codes (no invented subjects)."""
    raw_list = list(subjects) if isinstance(subjects, list) and len(subjects) > 0 else ([fallback_subject] if fallback_subject else [])
    short_to_code = {s["short"].upper(): s["code"] for s in DEFAULT_SUBJECTS}
    name_to_code = {s["name"].lower(): s["code"] for s in DEFAULT_SUBJECTS}
    out: List[str] = []
    for raw in raw_list:
        txt = str(raw or "").strip()
        if not txt:
            continue
        low = txt.lower()
        up = txt.upper()
        if up in ("ALL", "ALL SUBJECTS", "ALL_SUBJECTS"):
            return ["ALL"]
        # Try direct code or prefix before dash/em-dash (e.g. "CSE1005-I — Python Programming")
        prefix_code = _canonical_subject_code(re.split(r"[\s—–]", txt, maxsplit=1)[0])
        matched = ""
        if prefix_code in _SUBJECT_BY_CODE:
            matched = prefix_code
        elif up in short_to_code:
            matched = short_to_code[up]
        elif low in name_to_code:
            matched = name_to_code[low]
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown subject '{txt}'. Please select only from the official subject options.",
            )
        if matched and matched not in out:
            out.append(matched)
    if not out:
        raise HTTPException(status_code=400, detail="Select at least one subject (or All Subjects).")
    # If all individual subjects were picked, collapse cleanly or keep explicit list
    return out


def _normalize_note_categories(note: Dict[str, Any]) -> List[str]:
    raw = note.get("categories")
    if isinstance(raw, list) and len(raw) > 0:
        cleaned = [str(c).strip() for c in raw if str(c).strip()]
        if cleaned:
            return cleaned
    single = str(note.get("category") or "Notes").strip()
    return [single or "Notes"]


def _subject_tag_obj(code_or_text: str) -> Dict[str, str]:
    txt = str(code_or_text or "").strip()
    up = txt.upper()
    if up in ("ALL", "ALL SUBJECTS", "ALL_SUBJECTS"):
        return {"code": "ALL", "short": "ALL SUBJECTS", "name": "All Subjects"}
    prefix_code = _canonical_subject_code(re.split(r"[\s—–]", txt, maxsplit=1)[0])
    if prefix_code in _SUBJECT_BY_CODE:
        return dict(_SUBJECT_BY_CODE[prefix_code])
    for s in DEFAULT_SUBJECTS:
        if up == s["short"].upper() or s["name"].lower() in txt.lower():
            return dict(s)
    # Legacy free-text fallback for any very old note without losing it
    return {"code": txt[:20] or "GEN", "short": _subject_short_name(txt, txt)[:14], "name": txt or "General"}


def _normalize_note_subjects(note: Dict[str, Any]) -> List[Dict[str, str]]:
    raw = note.get("subjects")
    if isinstance(raw, list) and len(raw) > 0:
        tags: List[Dict[str, str]] = []
        seen_codes = set()
        for item in raw:
            obj = _subject_tag_obj(item)
            if obj["code"] == "ALL":
                return [obj]
            if obj["code"] not in seen_codes:
                seen_codes.add(obj["code"])
                tags.append(obj)
        if tags:
            return tags
    single = str(note.get("subject") or "").strip()
    if single:
        return [_subject_tag_obj(single)]
    return [{"code": "ALL", "short": "ALL SUBJECTS", "name": "All Subjects"}]

ADMIN_EMAILS = {e.strip().lower() for e in CFG.get("admin_emails", []) if e}
ADMIN_PRNS = {str(p).strip() for p in CFG.get("admin_prns", []) if p}

CR_EMAILS = {e.strip().lower() for e in CFG.get("cr_emails", []) if e}
CR_PRNS = {str(p).strip() for p in CFG.get("cr_prns", []) if p}

IST = timezone(timedelta(hours=5, minutes=30))
TOKEN_TTL = 30 * 24 * 3600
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

_DATA_LOCK = threading.RLock()
_LOGIN_ATTEMPTS: Dict[str, List[float]] = {}
_LOGIN_USER_ATTEMPTS: Dict[str, List[float]] = {}
_UPLOAD_ATTEMPTS: Dict[str, List[float]] = {}
_SYNC_LAST_TS: Dict[str, float] = {}
_LOGIN_RATE_LOCK = threading.Lock()
_PORTAL_SESSIONS: Dict[str, Dict[str, Any]] = {}
_PORTAL_SESSIONS_LOADED = False
_UPSTREAM_SESSIONS: Dict[str, Dict[str, Any]] = {}
_UPSTREAM_SESSIONS_BY_PRN: Dict[str, Dict[str, Any]] = {}
_SSE_SUBSCRIBERS: List[Dict[str, Any]] = []
_SSE_LOCK = threading.Lock()
_SSE_TICKETS: Dict[str, Dict[str, Any]] = {}
_PENDING_NOTE_UPLOADS: Dict[str, Dict[str, Any]] = {}
MAX_FILES_PER_NOTE = 10
MAX_DIRECT_FILE_BYTES = 100 * 1024 * 1024   # 100 MB per file via Direct-to-Drive
MAX_PROXY_FILE_BYTES = 15 * 1024 * 1024     # 15 MB per file fallback via Render proxy
_AVATAR_MEM_CACHE: Dict[str, str] = {}
_SYNC_MEM_CACHE: Dict[str, Dict[str, Any]] = {}


# =====================================================================
# 2. JSON STORAGE, MULTI-SECTION WHITELIST, PER-SECTION CR & PROFILES
# =====================================================================
# --- SUPABASE PERSISTENT CLOUD STORAGE (OPTIONAL, AUTO-ENABLED VIA ENV VARS) ---
SUPABASE_URL = (os.getenv("SUPABASE_URL") or CFG.get("supabase_url") or "").strip().rstrip("/")
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_KEY")
    or os.getenv("SUPABASE_SECRET_KEY")
    or os.getenv("SUPABASE_KEY")
    or CFG.get("supabase_service_key")
    or ""
).strip()
SUPABASE_BUCKET = (os.getenv("SUPABASE_BUCKET") or CFG.get("supabase_bucket") or "ashfire-notes").strip()
_SB_HYDRATED: set = set()
_SB_MEM_CACHE: Dict[str, Any] = {}
# Only runtime user-data JSON files should sync to Supabase KV (not static whitelists/config)
_SB_SYNC_FILES = {
    "cr_announcements.json",
    "cr_assignments.json",
    "shared_notes.json",
    "helper_credits.json",
    "user_profiles.json",
    "section_crs.json",
    "leaderboard_cache.json",
    "push_subscriptions.json",
    "vapid_keys.json",
    "friends.json",
    "lecture_rsvp.json",
    "portal_sessions.json",
    "portal_auth.json",
    "sync_cache.json",
    "avatars.json",
    "whitelist_overrides.json",
    "portal_sessions_index.json",
}


def _sb_enabled() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY)


def _sb_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    # New Supabase secret keys (sb_secret_...) MUST be sent ONLY in `apikey` header
    # (sending them in Authorization: Bearer triggers an Invalid JWT 401 error).
    # Legacy service_role JWT keys (eyJ...) use both `apikey` and `Authorization: Bearer`.
    h: Dict[str, str] = {"apikey": SUPABASE_KEY}
    if not SUPABASE_KEY.startswith("sb_"):
        h["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if extra:
        h.update(extra)
    return h


def _sb_kv_get(key: str) -> Tuple[bool, bool, Any]:
    """Returns (request_ok, found, value)."""
    if not _sb_enabled():
        return False, False, None
    try:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/ashfire_kv",
            params={"key": f"eq.{key}", "select": "value"},
            headers=_sb_headers({"Accept": "application/json"}),
            timeout=10,
        )
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and len(rows) > 0:
                return True, True, rows[0].get("value")
            return True, False, None
        print(f"[Supabase] KV GET '{key}' failed ({r.status_code}): {r.text[:200]}", flush=True)
    except Exception as ex:
        print(f"[Supabase] KV GET '{key}' error: {ex}", flush=True)
    return False, False, None


def _sb_kv_set(key: str, value: Any) -> bool:
    if not _sb_enabled():
        return False
    payload = {
        "key": key,
        "value": value,
        "updated_at": datetime.now(IST).isoformat(),
    }
    headers = _sb_headers({
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    })
    for attempt in range(3):
        try:
            r = requests.post(
                f"{SUPABASE_URL}/rest/v1/ashfire_kv",
                params={"on_conflict": "key"},
                headers=headers,
                json=payload,
                timeout=12,
            )
            if r.status_code in (200, 201, 204):
                return True
            print(f"[Supabase] KV SET '{key}' failed ({r.status_code}, try {attempt + 1}/3): {r.text[:200]}", flush=True)
            if r.status_code < 500 and r.status_code != 429:
                return False
        except Exception as ex:
            print(f"[Supabase] KV SET '{key}' error (try {attempt + 1}/3): {ex}", flush=True)
        if attempt < 2:
            time.sleep(0.4 * (attempt + 1))
    return False

def _sb_kv_delete(key: str) -> bool:
    if not _sb_enabled():
        return False
    try:
        r = requests.delete(
            f"{SUPABASE_URL}/rest/v1/ashfire_kv",
            params={"key": f"eq.{key}"},
            headers=_sb_headers(),
            timeout=10,
        )
        return r.status_code in (200, 204)
    except Exception as ex:
        print(f"[Supabase] KV DELETE '{key}' error: {ex}", flush=True)
        return False



def _sb_storage_upload(stored_name: str, file_bytes: bytes, mime_type: str = "application/octet-stream"):
    if not _sb_enabled():
        return
    try:
        r = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{quote(stored_name)}",
            headers=_sb_headers({
                "Content-Type": mime_type or "application/octet-stream",
                "x-upsert": "true",
            }),
            data=file_bytes,
            timeout=30,
        )
        if r.status_code not in (200, 201):
            print(f"[Supabase] Storage upload '{stored_name}' failed ({r.status_code}): {r.text[:200]}", flush=True)
    except Exception as ex:
        print(f"[Supabase] Storage upload '{stored_name}' error: {ex}", flush=True)


def _sb_storage_download(stored_name: str) -> Optional[bytes]:
    if not _sb_enabled():
        return None
    try:
        r = requests.get(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{quote(stored_name)}",
            headers=_sb_headers(),
            timeout=30,
        )
        if r.status_code == 200 and r.content:
            return r.content
    except Exception as ex:
        print(f"[Supabase] Storage download '{stored_name}' error: {ex}", flush=True)
    return None


def _sb_storage_delete(stored_name: str):
    if not _sb_enabled():
        return
    try:
        requests.delete(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{quote(stored_name)}",
            headers=_sb_headers(),
            timeout=10,
        )
    except Exception:
        pass

# --- GOOGLE DRIVE APPS SCRIPT BRIDGE (FOR STUDENT-UPLOADED NOTES ONLY) ---
GDRIVE_BRIDGE_URL = (os.getenv("GDRIVE_BRIDGE_URL") or CFG.get("gdrive_bridge_url") or "").strip()
GDRIVE_BRIDGE_SECRET = (os.getenv("GDRIVE_BRIDGE_SECRET") or CFG.get("gdrive_bridge_secret") or "").strip()


def _gdrive_enabled() -> bool:
    return bool(GDRIVE_BRIDGE_URL and GDRIVE_BRIDGE_SECRET)


def _gdrive_upload(file_name: str, mime_type: str, data_b64: str) -> Dict[str, str]:
    try:
        r = requests.post(
            GDRIVE_BRIDGE_URL,
            json={
                "secret": GDRIVE_BRIDGE_SECRET,
                "action": "upload",
                "fileName": file_name,
                "mimeType": mime_type or "application/octet-stream",
                "dataBase64": data_b64,
            },
            timeout=45,
            allow_redirects=True,
        )
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Google Drive bridge error ({r.status_code}).")
        data = r.json()
        if not data.get("ok") or not data.get("fileId"):
            raise HTTPException(status_code=502, detail=f"Google Drive upload rejected: {data.get('error', 'unknown error')}")
        fid = str(data["fileId"]).strip()
        return {
            "driveFileId": fid,
            "driveDownloadUrl": str(data.get("downloadUrl") or f"https://drive.google.com/uc?export=download&id={fid}"),
            "driveViewUrl": str(data.get("viewUrl") or f"https://drive.google.com/file/d/{fid}/view"),
        }
    except HTTPException:
        raise
    except Exception as ex:
        print(f"[Google Drive] Upload error: {ex}", flush=True)
        raise HTTPException(status_code=502, detail="Google Drive storage is temporarily unreachable. Please try again.")


def _gdrive_delete(file_id: str):
    if not _gdrive_enabled() or not file_id:
        return
    try:
        requests.post(
            GDRIVE_BRIDGE_URL,
            json={
                "secret": GDRIVE_BRIDGE_SECRET,
                "action": "delete",
                "fileId": file_id,
            },
            timeout=15,
            allow_redirects=True,
        )
    except Exception:
        pass

def _gdrive_init_resumable(file_name: str, mime_type: str, file_size: int, origin: str) -> Optional[str]:
    """Ask Google Apps Script v2 for a CORS-enabled Google Drive resumable upload session URI.
    Returns None if Apps Script has not been upgraded to v2 yet (triggers clean proxy fallback)."""
    if not _gdrive_enabled():
        return None
    try:
        r = requests.post(
            GDRIVE_BRIDGE_URL,
            json={
                "secret": GDRIVE_BRIDGE_SECRET,
                "action": "initResumable",
                "fileName": file_name,
                "mimeType": mime_type or "application/octet-stream",
                "fileSize": int(file_size),
                "origin": origin,
            },
            timeout=20,
            allow_redirects=True,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("ok") and data.get("uploadUrl"):
            return str(data["uploadUrl"]).strip()
        err_msg = str(data.get("error") or "")
        if "unknown action" in err_msg.lower():
            return None
        print(f"[Google Drive] initResumable rejected: {err_msg}", flush=True)
        return None
    except Exception as ex:
        print(f"[Google Drive] initResumable error: {ex}", flush=True)
        return None


def _gdrive_share_files(file_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Mark browser-uploaded Drive file IDs as Anyone-With-Link View and return their URLs."""
    clean_ids = [str(f or "").strip() for f in file_ids if str(f or "").strip()]
    if not _gdrive_enabled() or not clean_ids:
        return {}
    try:
        r = requests.post(
            GDRIVE_BRIDGE_URL,
            json={
                "secret": GDRIVE_BRIDGE_SECRET,
                "action": "shareFiles",
                "fileIds": clean_ids,
            },
            timeout=30,
            allow_redirects=True,
        )
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail="Could not finalize sharing permissions on Google Drive.")
        data = r.json()
        if not data.get("ok"):
            raise HTTPException(status_code=502, detail=f"Google Drive share failed: {data.get('error', 'unknown')}")
        out: Dict[str, Dict[str, Any]] = {}
        for item in (data.get("files") or []):
            fid = str(item.get("fileId") or "").strip()
            if fid:
                out[fid] = item
        return out
    except HTTPException:
        raise
    except Exception as ex:
        print(f"[Google Drive] shareFiles error: {ex}", flush=True)
        raise HTTPException(status_code=502, detail="Google Drive sharing service is temporarily unreachable.")


def _normalize_note_files(note: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Backward-compatible helper: turns old single-file notes AND new multi-file bundles into a clean files list."""
    raw_files = note.get("files")
    if isinstance(raw_files, list) and len(raw_files) > 0:
        out = []
        for idx, f in enumerate(raw_files):
            if not isinstance(f, dict):
                continue
            fid = str(f.get("driveFileId") or "").strip()
            durl = str(f.get("driveDownloadUrl") or "").strip()
            if not durl and fid:
                durl = f"https://drive.google.com/uc?export=download&id={fid}"
            out.append({
                "index": idx,
                "id": str(f.get("id") or f"{note.get('id', 'n')}_{idx}"),
                "fileName": str(f.get("fileName") or "file"),
                "storedName": str(f.get("storedName") or ""),
                "driveFileId": fid,
                "driveDownloadUrl": durl,
                "driveViewUrl": str(f.get("driveViewUrl") or (f"https://drive.google.com/file/d/{fid}/view" if fid else "")),
                "mimeType": str(f.get("mimeType") or "application/octet-stream"),
                "fileSize": int(f.get("fileSize") or 0),
            })
        if out:
            return out

    fid = str(note.get("driveFileId") or "").strip()
    durl = str(note.get("driveDownloadUrl") or "").strip()
    if not durl and fid:
        durl = f"https://drive.google.com/uc?export=download&id={fid}"
    return [{
        "index": 0,
        "id": f"{note.get('id', 'n')}_0",
        "fileName": str(note.get("fileName") or "file"),
        "storedName": str(note.get("storedName") or ""),
        "driveFileId": fid,
        "driveDownloadUrl": durl,
        "driveViewUrl": str(note.get("driveViewUrl") or (f"https://drive.google.com/file/d/{fid}/view" if fid else "")),
        "mimeType": str(note.get("mimeType") or "application/octet-stream"),
        "fileSize": int(note.get("fileSize") or 0),
    }]


def _read_json(path: Path, default: Any) -> Any:
    key = path.name
    use_sb = _sb_enabled() and key in _SB_SYNC_FILES
    with _DATA_LOCK:
        if use_sb and key not in _SB_HYDRATED:
            req_ok, found, val = _sb_kv_get(key)
            if req_ok:
                _SB_HYDRATED.add(key)
                if found and val is not None:
                    _SB_MEM_CACHE[key] = val
                    try:
                        path.write_text(json.dumps(val, indent=2, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
                    return val
        if key in _SB_MEM_CACHE:
            return _SB_MEM_CACHE[key]
        if path.exists():
            try:
                val = json.loads(path.read_text(encoding="utf-8"))
                _SB_MEM_CACHE[key] = val
                return val
            except Exception:
                pass
        return default


def _write_json(path: Path, data: Any):
    key = path.name
    with _DATA_LOCK:
        _SB_MEM_CACHE[key] = data
        _SB_HYDRATED.add(key)
        try:
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    if _sb_enabled() and key in _SB_SYNC_FILES:
        # Write synchronously for critical small files so data is guaranteed persisted before response returns
        if key in ("cr_announcements.json", "cr_assignments.json", "section_crs.json", "user_profiles.json", "helper_credits.json", "shared_notes.json", "portal_sessions.json", "portal_sessions_index.json", "portal_auth.json", "whitelist_overrides.json", "friends.json", "lecture_rsvp.json"):
            _sb_kv_set(key, data)
        else:
            threading.Thread(target=_sb_kv_set, args=(key, data), daemon=True).start()


@app.on_event("startup")
def _verify_supabase_on_startup():
    if _gdrive_enabled():
        print("[Google Drive] Student notes bridge configured OK.", flush=True)
    if not _sb_enabled():
        print("[Supabase] Not configured (using local disk only).", flush=True)
        return
    req_ok, found, val = _sb_kv_get("cr_announcements.json")
    if req_ok:
        cnt = len(val) if isinstance(val, list) else 0
        print(f"[Supabase] Connected OK ({SUPABASE_URL}) — {cnt} saved announcements found.", flush=True)
    else:
        print(f"[Supabase] WARNING: Could not reach ashfire_kv table. Check SUPABASE_URL / SUPABASE_SERVICE_KEY.", flush=True)
    _ensure_portal_sessions_loaded()

# --- PERSISTENT MULTI-DEVICE AUTH & STEADY SESSION HELPERS ---
def _legacy_secret_key() -> bytes:
    seed = f"{SUPABASE_KEY}|{BASE_URL}|ashfire-v22-steady-key".encode("utf-8")
    return hashlib.sha256(seed).digest()


def _server_secret_key() -> bytes:
    custom = (os.getenv("SESSION_ENC_KEY") or CFG.get("session_enc_key") or "").strip()
    if custom:
        return hashlib.sha256(f"{custom}|ashfire-v23-aesgcm".encode("utf-8")).digest()
    return _legacy_secret_key()


def _seal_secret(plain: str) -> str:
    if not plain:
        return ""
    key = _server_secret_key()
    raw = plain.encode("utf-8")
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = secrets.token_bytes(12)
        ct = AESGCM(key).encrypt(nonce, raw, None)
        return "gcm:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    except Exception:
        nonce = secrets.token_bytes(16)
        stream = bytearray()
        counter = 0
        while len(stream) < len(raw):
            stream.extend(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
            counter += 1
        ct = bytes(a ^ b for a, b in zip(raw, stream[:len(raw)]))
        tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
        return base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")


def _unseal_legacy(sealed: str, key: bytes) -> str:
    try:
        blob = base64.urlsafe_b64decode(sealed.encode("ascii"))
        if len(blob) < 32:
            return ""
        nonce, tag, ct = blob[:16], blob[16:32], blob[32:]
        expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return ""
        stream = bytearray()
        counter = 0
        while len(stream) < len(ct):
            stream.extend(hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest())
            counter += 1
        return bytes(a ^ b for a, b in zip(ct, stream[:len(ct)])).decode("utf-8")
    except Exception:
        return ""


def _unseal_secret(sealed: str) -> str:
    if not sealed:
        return ""
    keys_to_try = [_server_secret_key()]
    leg = _legacy_secret_key()
    if leg != keys_to_try[0]:
        keys_to_try.append(leg)

    if sealed.startswith("gcm:"):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            blob = base64.urlsafe_b64decode(sealed[4:].encode("ascii"))
            if len(blob) < 28:
                return ""
            nonce, ct = blob[:12], blob[12:]
            for k in keys_to_try:
                try:
                    return AESGCM(k).decrypt(nonce, ct, None).decode("utf-8")
                except Exception:
                    continue
        except Exception:
            return ""
        return ""

    # Backward-compatible decode for existing v22 sessions in Supabase
    for k in keys_to_try:
        res = _unseal_legacy(sealed, k)
        if res:
            return res
    return ""


def _extract_client_ip(request: Request) -> str:
    """Extract the rightmost non-private IP from X-Forwarded-For to prevent client IP header spoofing."""
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        # Walk right-to-left: rightmost hops are appended by trusted proxies (Cloudflare / Render)
        for hop in reversed(hops):
            try:
                ip_obj = ipaddress.ip_address(hop)
                if not (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved):
                    return hop
            except ValueError:
                continue
        if hops:
            return hops[-1]
    return (request.client.host if request.client else "") or "unknown"


def _check_login_rate_limit(client_ip: str, username: str = "", ip_limit: int = 25, user_limit: int = 8, window_sec: int = 300):
    now = time.time()
    ip = (client_ip or "unknown").strip()
    uname = (username or "").strip().lower()
    with _LOGIN_RATE_LOCK:
        # 1. Per-IP throttle (generous enough for shared campus/hostel Wi-Fi NAT)
        ip_stamps = [t for t in _LOGIN_ATTEMPTS.get(ip, []) if now - t < window_sec]
        if len(ip_stamps) >= ip_limit:
            _LOGIN_ATTEMPTS[ip] = ip_stamps
            raise HTTPException(
                status_code=429,
                detail="Too many login attempts from this network. Please wait 5 minutes and try again.",
            )
        # 2. Per-account throttle (defeats spoofed headers & credential stuffing)
        if uname:
            u_stamps = [t for t in _LOGIN_USER_ATTEMPTS.get(uname, []) if now - t < window_sec]
            if len(u_stamps) >= user_limit:
                _LOGIN_USER_ATTEMPTS[uname] = u_stamps
                raise HTTPException(
                    status_code=429,
                    detail="Too many login attempts for this account. Please wait 5 minutes and try again.",
                )
            u_stamps.append(now)
            _LOGIN_USER_ATTEMPTS[uname] = u_stamps
        ip_stamps.append(now)
        _LOGIN_ATTEMPTS[ip] = ip_stamps
        if len(_LOGIN_ATTEMPTS) > 500:
            for k in [k for k, v in list(_LOGIN_ATTEMPTS.items()) if not any(now - t < window_sec for t in v)]:
                _LOGIN_ATTEMPTS.pop(k, None)
        if len(_LOGIN_USER_ATTEMPTS) > 500:
            for k in [k for k, v in list(_LOGIN_USER_ATTEMPTS.items()) if not any(now - t < window_sec for t in v)]:
                _LOGIN_USER_ATTEMPTS.pop(k, None)


def _check_upload_rate_limit(prn: str, is_admin: bool = False):
    now = time.time()
    key = str(prn or "").strip() or "unknown"
    limit = 60 if is_admin else 12
    window_sec = 3600
    with _LOGIN_RATE_LOCK:
        stamps = [t for t in _UPLOAD_ATTEMPTS.get(key, []) if now - t < window_sec]
        if len(stamps) >= limit:
            _UPLOAD_ATTEMPTS[key] = stamps
            raise HTTPException(
                status_code=429,
                detail="Upload limit reached (max 12 files per hour). Please try again later.",
            )
        stamps.append(now)
        _UPLOAD_ATTEMPTS[key] = stamps


def _check_sync_rate_limit(prn: str, cooldown_sec: int = 20):
    now = time.time()
    key = str(prn or "").strip() or "unknown"
    with _LOGIN_RATE_LOCK:
        last_ts = float(_SYNC_LAST_TS.get(key, 0) or 0)
        rem = int(cooldown_sec - (now - last_ts))
        if rem > 0:
            raise HTTPException(
                status_code=429,
                detail=f"Please wait {rem}s before syncing with ERP again.",
            )
        _SYNC_LAST_TS[key] = now
        if len(_SYNC_LAST_TS) > 500:
            for k in [k for k, t in list(_SYNC_LAST_TS.items()) if now - float(t or 0) > 600]:
                _SYNC_LAST_TS.pop(k, None)


_ALLOWED_PUSH_EXACT_HOSTS = {
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "web.push.apple.com",
    "push.services.mozilla.com",
}
_ALLOWED_PUSH_SUFFIXES = (
    ".notify.windows.com",
    ".push.apple.com",
    ".push.services.mozilla.com",
    ".push.samsungosp.com",
)


def _validate_push_endpoint(endpoint: str) -> str:
    ep = (endpoint or "").strip()
    if not ep or len(ep) > 2048:
        raise HTTPException(status_code=400, detail="Invalid push subscription endpoint.")
    parsed = urlparse(ep)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Push endpoint must be a valid HTTPS URL.")
    host = parsed.hostname.lower().rstrip(".")
    # Reject raw IP addresses (IPv4/IPv6) and localhost/internal hosts
    try:
        ipaddress.ip_address(host)
        raise HTTPException(status_code=400, detail="Push endpoint IP addresses are not allowed.")
    except ValueError:
        pass
    if host not in _ALLOWED_PUSH_EXACT_HOSTS and not any(host.endswith(suf) for suf in _ALLOWED_PUSH_SUFFIXES):
        raise HTTPException(status_code=400, detail="Unsupported push notification service host.")
    return ep


_ALLOWED_NOTE_EXTS = {
    ".pdf", ".png", ".jpg", ".jpeg", ".webp",
    ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".csv",
    ".txt", ".md", ".zip",
    ".py", ".c", ".cpp", ".h", ".java", ".js", ".css", ".sql",
}
_BLOCKED_NOTE_EXTS = {
    ".html", ".htm", ".svg", ".xhtml", ".xml",
    ".exe", ".msi", ".apk", ".bat", ".cmd", ".sh", ".ps1", ".vbs", ".dll", ".scr", ".com", ".jar", ".php", ".jsp",
}


def _validate_note_upload(file_name: str, file_bytes: bytes) -> str:
    safe_name = re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", (file_name or "").strip() or "note.pdf")
    ext = Path(safe_name).suffix.lower()
    if ext in _BLOCKED_NOTE_EXTS or ext not in _ALLOWED_NOTE_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"File type '{ext or 'unknown'}' is not allowed. Upload PDF, Office docs, images, ZIP, or source code files.",
        )
    # Magic-byte verification for common binary formats to block spoofed uploads
    if ext == ".pdf" and not file_bytes.lstrip().startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="Invalid PDF file header.")
    if ext == ".png" and not file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=400, detail="Invalid PNG image header.")
    if ext in (".jpg", ".jpeg") and not file_bytes.startswith(b"\xff\xd8\xff"):
        raise HTTPException(status_code=400, detail="Invalid JPEG image header.")
    if ext == ".webp" and not (len(file_bytes) >= 12 and file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP"):
        raise HTTPException(status_code=400, detail="Invalid WEBP image header.")
    if ext in (".zip", ".docx", ".pptx", ".xlsx") and not (
        file_bytes.startswith(b"PK\x03\x04") or file_bytes.startswith(b"PK\x05\x06") or file_bytes.startswith(b"PK\x07\x08")
    ):
        raise HTTPException(status_code=400, detail=f"Invalid {ext.upper()} archive header.")
    return safe_name


PBKDF2_ITERS = 600000


def _hash_password(password: str, salt_hex: Optional[str] = None, iters: int = PBKDF2_ITERS) -> Tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iters or PBKDF2_ITERS))
    return salt.hex(), dk.hex()


def _verify_password(password: str, salt_hex: str, hash_hex: str, iters: int = 100000) -> bool:
    if not salt_hex or not hash_hex:
        return False
    try:
        _, calc = _hash_password(password, salt_hex, iters=int(iters or 100000))
        return hmac.compare_digest(calc, hash_hex)
    except Exception:
        return False


def _session_hash(tok: str) -> str:
    return hashlib.sha256(str(tok or "").encode("utf-8")).hexdigest()[:32]


def _ensure_portal_sessions_loaded():
    global _PORTAL_SESSIONS_LOADED
    if _PORTAL_SESSIONS_LOADED:
        return
    with _DATA_LOCK:
        if _PORTAL_SESSIONS_LOADED:
            return
        # Hydrate legacy v27 sessions so zero existing devices are logged out
        raw = _read_json(PORTAL_SESSIONS_FILE, {})
        now = time.time()
        if isinstance(raw, dict):
            for tok, s in raw.items():
                if isinstance(s, dict) and float(s.get("expires", 0) or 0) > now:
                    _PORTAL_SESSIONS[tok] = s
        # Hydrate lightweight per-token index
        _read_json(PORTAL_SESSIONS_INDEX_FILE, {})
        _PORTAL_SESSIONS_LOADED = True


def _save_single_session(tok: str, sess: Dict[str, Any], sync_supabase: bool = True):
    now = time.time()
    th = _session_hash(tok)
    prn = str(sess.get("prn") or "").strip()
    av = _avatar_ref(prn, sess.get("avatarUrl", ""), signed=False)
    sess["avatarUrl"] = av
    sess["lastPersisted"] = now
    payload = {
        "prn": prn,
        "rollNo": sess.get("rollNo", ""),
        "section": sess.get("section", "I"),
        "loginId": sess.get("loginId", ""),
        "credEnc": sess.get("credEnc") or _seal_secret(sess.get("password", "")),
        "name": sess.get("name", ""),
        "role": sess.get("role", "student"),
        "avatarUrl": av,
        "createdAt": sess.get("createdAt", ""),
        "lastPersisted": now,
        "expires": float(sess.get("expires", now + TOKEN_TTL)),
    }
    with _DATA_LOCK:
        _PORTAL_SESSIONS[tok] = sess
        try:
            (SESSIONS_DIR / f"{th}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        idx = _read_json(PORTAL_SESSIONS_INDEX_FILE, {})
        if not isinstance(idx, dict):
            idx = {}
        # Prune expired index entries opportunistically
        idx = {k: v for k, v in idx.items() if isinstance(v, dict) and float(v.get("expires", 0) or 0) > now}
        idx[th] = {"prn": prn, "expires": payload["expires"]}
        _write_json(PORTAL_SESSIONS_INDEX_FILE, idx)

    if _sb_enabled():
        if sync_supabase:
            _sb_kv_set(f"session:{th}", payload)
        else:
            threading.Thread(target=_sb_kv_set, args=(f"session:{th}", payload), daemon=True).start()


def _lookup_session(tok: str) -> Optional[Dict[str, Any]]:
    tok = (tok or "").strip()
    if not tok:
        return None
    _ensure_portal_sessions_loaded()
    now = time.time()
    sess = _PORTAL_SESSIONS.get(tok)
    if sess:
        if float(sess.get("expires", 0) or 0) <= now:
            _delete_single_session(tok)
            return None
        return sess

    # Try per-token local cache or Supabase row session:{tok_hash}
    th = _session_hash(tok)
    local_f = SESSIONS_DIR / f"{th}.json"
    loaded = None
    if local_f.exists():
        try:
            loaded = json.loads(local_f.read_text(encoding="utf-8"))
        except Exception:
            loaded = None
    if not isinstance(loaded, dict) and _sb_enabled():
        ok, found, val = _sb_kv_get(f"session:{th}")
        if ok and found and isinstance(val, dict):
            loaded = val
            try:
                local_f.write_text(json.dumps(val, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
    if isinstance(loaded, dict):
        if float(loaded.get("expires", 0) or 0) <= now:
            _delete_single_session(tok)
            return None
        with _DATA_LOCK:
            _PORTAL_SESSIONS[tok] = loaded
        return loaded
    return None


def _delete_single_session(tok: str):
    tok = (tok or "").strip()
    if not tok:
        return
    th = _session_hash(tok)
    with _DATA_LOCK:
        _PORTAL_SESSIONS.pop(tok, None)
        local_f = SESSIONS_DIR / f"{th}.json"
        if local_f.exists():
            try:
                local_f.unlink()
            except Exception:
                pass
        idx = _read_json(PORTAL_SESSIONS_INDEX_FILE, {})
        if isinstance(idx, dict) and th in idx:
            idx.pop(th, None)
            _write_json(PORTAL_SESSIONS_INDEX_FILE, idx)
        # Also remove from legacy monolithic portal_sessions.json if present
        leg = _read_json(PORTAL_SESSIONS_FILE, {})
        if isinstance(leg, dict) and tok in leg:
            leg.pop(tok, None)
            _write_json(PORTAL_SESSIONS_FILE, leg)
    if _sb_enabled():
        threading.Thread(target=_sb_kv_delete, args=(f"session:{th}",), daemon=True).start()


def _count_active_sessions_by_prn() -> Dict[str, int]:
    _ensure_portal_sessions_loaded()
    now = time.time()
    seen_hashes: Dict[str, str] = {}
    with _DATA_LOCK:
        idx = _read_json(PORTAL_SESSIONS_INDEX_FILE, {})
        if isinstance(idx, dict):
            for th, meta in idx.items():
                if isinstance(meta, dict) and float(meta.get("expires", 0) or 0) > now:
                    p = str(meta.get("prn") or "").strip()
                    if p:
                        seen_hashes[th] = p
        for tok, s in list(_PORTAL_SESSIONS.items()):
            if float(s.get("expires", 0) or 0) > now:
                p = str(s.get("prn") or "").strip()
                if p:
                    seen_hashes[_session_hash(tok)] = p
    counts: Dict[str, int] = {}
    for p in seen_hashes.values():
        counts[p] = counts.get(p, 0) + 1
    return counts


def _revoke_all_sessions_for_prn(prn: str) -> int:
    _ensure_portal_sessions_loaded()
    target_prn = str(prn or "").strip()
    if not target_prn:
        return 0
    hashes_to_delete: set = set()
    removed = 0
    with _DATA_LOCK:
        for tok, s in list(_PORTAL_SESSIONS.items()):
            if str(s.get("prn") or "").strip() == target_prn:
                _PORTAL_SESSIONS.pop(tok, None)
                hashes_to_delete.add(_session_hash(tok))
                removed += 1
        idx = _read_json(PORTAL_SESSIONS_INDEX_FILE, {})
        if isinstance(idx, dict):
            idx_changed = False
            for th, meta in list(idx.items()):
                if isinstance(meta, dict) and str(meta.get("prn") or "").strip() == target_prn:
                    idx.pop(th, None)
                    hashes_to_delete.add(th)
                    idx_changed = True
            if idx_changed:
                _write_json(PORTAL_SESSIONS_INDEX_FILE, idx)
        leg = _read_json(PORTAL_SESSIONS_FILE, {})
        if isinstance(leg, dict):
            leg_changed = False
            for tok, s in list(leg.items()):
                if isinstance(s, dict) and str(s.get("prn") or "").strip() == target_prn:
                    leg.pop(tok, None)
                    hashes_to_delete.add(_session_hash(tok))
                    leg_changed = True
            if leg_changed:
                _write_json(PORTAL_SESSIONS_FILE, leg)
        for th in hashes_to_delete:
            lf = SESSIONS_DIR / f"{th}.json"
            if lf.exists():
                try:
                    lf.unlink()
                except Exception:
                    pass
    if _sb_enabled() and hashes_to_delete:
        def _bg_del(hs):
            for h in hs:
                _sb_kv_delete(f"session:{h}")
        threading.Thread(target=_bg_del, args=(list(hashes_to_delete),), daemon=True).start()
    return max(removed, len(hashes_to_delete))


def _update_password_across_sessions(prn: str, pwd: str):
    target_prn = str(prn or "").strip()
    if not target_prn or not pwd:
        return
    fresh_sealed = _seal_secret(pwd)
    to_resave = []
    with _DATA_LOCK:
        for tok, existing_s in list(_PORTAL_SESSIONS.items()):
            if str(existing_s.get("prn") or "").strip() == target_prn:
                existing_s.pop("password", None)
                existing_s["credEnc"] = fresh_sealed
                to_resave.append((tok, existing_s))
    for tok, s in to_resave:
        _save_single_session(tok, s, sync_supabase=False)


def _is_trusted_origin(request: Request) -> bool:
    """Verify Origin or Referer for cookie-authenticated mutating requests (CSRF defense)."""
    allowed = set(_build_allowed_origins())
    req_host = (request.headers.get("host") or request.url.netloc or "").strip().lower()
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    referer = (request.headers.get("referer") or "").strip()
    candidate = origin
    if not candidate and referer:
        p = urlparse(referer)
        if p.scheme and p.netloc:
            candidate = f"{p.scheme}://{p.netloc}"
    if not candidate:
        return False
    if candidate in allowed:
        return True
    cp = urlparse(candidate)
    if cp.netloc.lower() == req_host:
        return True
    if cp.hostname in ("localhost", "127.0.0.1"):
        return True
    return False


def _extract_bearer_or_cookie(request: Request, authorization: Optional[str], enforce_csrf: bool = False) -> str:
    if authorization and authorization.startswith("Bearer "):
        return authorization.split(" ", 1)[1].strip()
    c = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
    if c and enforce_csrf and request.method.upper() in ("POST", "PUT", "DELETE", "PATCH"):
        if not _is_trusted_origin(request):
            raise HTTPException(status_code=403, detail="Cross-site request blocked (CSRF check failed).")
    return c


def _set_session_cookie(resp: Response, tok: str, request: Request):
    is_https = bool(
        os.getenv("RENDER")
        or request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=tok,
        max_age=TOKEN_TTL,
        httponly=True,
        secure=is_https,
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(resp: Response):
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def _get_session_password(sess: Dict[str, Any]) -> str:
    if sess.get("credEnc"):
        pwd = _unseal_secret(str(sess["credEnc"]))
        if pwd:
            return pwd
    if sess.get("password"):
        return str(sess["password"])
    return ""


def _find_cached_auth(u_in: str) -> Optional[Dict[str, Any]]:
    auth_db = _read_json(PORTAL_AUTH_FILE, {})
    if not isinstance(auth_db, dict):
        return None
    u_low = u_in.strip().lower()
    if u_in.strip() in auth_db:
        return auth_db[u_in.strip()]
    for entry in auth_db.values():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("loginId") or "").strip().lower() == u_low or str(entry.get("email") or "").strip().lower() == u_low or str(entry.get("prn") or "").strip().lower() == u_low:
            return entry
    return None


def _safe_kv_id(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", str(raw or "").strip())[:64] or "unknown"


def _sign_avatar_url(prn: str, ttl_sec: int = 7 * 24 * 3600) -> str:
    clean_prn = str(prn or "").strip()
    if not clean_prn or clean_prn == "-":
        return ""
    # Round expiry up to 12-hour boundary so browser caching remains stable
    bucket = 12 * 3600
    exp = ((int(time.time()) + ttl_sec + bucket - 1) // bucket) * bucket
    msg = f"av:{clean_prn}:{exp}".encode("utf-8")
    sig = hmac.new(_server_secret_key(), msg, hashlib.sha256).hexdigest()[:24]
    return f"/api/avatar/{quote(clean_prn, safe='')}?exp={exp}&sig={sig}"


def _verify_avatar_sig(prn: str, exp: Optional[int], sig: Optional[str]) -> bool:
    if not prn or not exp or not sig:
        return False
    if int(exp) < int(time.time()):
        return False
    msg = f"av:{prn}:{int(exp)}".encode("utf-8")
    keys = [_server_secret_key()]
    leg = _legacy_secret_key()
    if leg != keys[0]:
        keys.append(leg)
    for k in keys:
        expected = hmac.new(k, msg, hashlib.sha256).hexdigest()[:24]
        if hmac.compare_digest(expected, str(sig).strip()):
            return True
    return False


def _store_avatar(prn: str, data_uri: str, signed: bool = True) -> str:
    prn = str(prn or "").strip()
    if not prn or prn == "-":
        return data_uri or ""
    uri = str(data_uri or "").strip()
    if uri.startswith("data:image/") and "svg+xml" not in uri[:32].lower():
        changed = False
        with _DATA_LOCK:
            if _AVATAR_MEM_CACHE.get(prn) != uri:
                if len(_AVATAR_MEM_CACHE) >= 300:
                    _AVATAR_MEM_CACHE.pop(next(iter(_AVATAR_MEM_CACHE)), None)
                _AVATAR_MEM_CACHE[prn] = uri
                changed = True
                try:
                    (AVATARS_DIR / f"{_safe_kv_id(prn)}.txt").write_text(uri, encoding="utf-8")
                except Exception:
                    pass
        if changed and _sb_enabled():
            threading.Thread(target=_sb_kv_set, args=(f"avatar:{prn}", uri), daemon=True).start()
    return _sign_avatar_url(prn) if signed else f"/api/avatar/{quote(prn, safe='')}"


def _load_avatar_uri(prn: str) -> str:
    clean_prn = str(prn or "").strip()
    if not clean_prn:
        return ""
    with _DATA_LOCK:
        cached = _AVATAR_MEM_CACHE.get(clean_prn)
        if cached:
            return cached
    local_f = AVATARS_DIR / f"{_safe_kv_id(clean_prn)}.txt"
    if local_f.exists():
        try:
            uri = local_f.read_text(encoding="utf-8").strip()
            if uri.startswith("data:image/"):
                with _DATA_LOCK:
                    _AVATAR_MEM_CACHE[clean_prn] = uri
                return uri
        except Exception:
            pass
    if _sb_enabled():
        ok, found, val = _sb_kv_get(f"avatar:{clean_prn}")
        if ok and found and isinstance(val, str) and val.startswith("data:image/"):
            with _DATA_LOCK:
                if len(_AVATAR_MEM_CACHE) >= 300:
                    _AVATAR_MEM_CACHE.pop(next(iter(_AVATAR_MEM_CACHE)), None)
                _AVATAR_MEM_CACHE[clean_prn] = val
            try:
                local_f.write_text(val, encoding="utf-8")
            except Exception:
                pass
            return val
    # Backward-compatible lazy migration from legacy monolithic caches (zero old avatars lost)
    for legacy_path in (AVATARS_FILE, LEADERBOARD_FILE, PORTAL_AUTH_FILE, SYNC_CACHE_FILE):
        leg = _read_json(legacy_path, {})
        if not isinstance(leg, dict) or clean_prn not in leg:
            continue
        entry = leg[clean_prn]
        cand = entry if isinstance(entry, str) else (
            (entry.get("avatarUrl") or (entry.get("profile") or {}).get("avatarUrl") or "")
            if isinstance(entry, dict) else ""
        )
        if isinstance(cand, str) and cand.startswith("data:image/") and "svg+xml" not in cand[:32].lower():
            _store_avatar(clean_prn, cand, signed=False)
            return cand
    return ""


def _avatar_ref(prn: str, existing_uri: str = "", signed: bool = True) -> str:
    prn = str(prn or "").strip()
    if not prn or prn == "-":
        return existing_uri or ""
    uri = str(existing_uri or "").strip()
    if uri.startswith("data:image/"):
        return _store_avatar(prn, uri, signed=signed)
    return _sign_avatar_url(prn) if signed else f"/api/avatar/{quote(prn, safe='')}"


def _save_cached_auth(prn: str, login_id: str, password: str, name: str, avatar_url: str, section: str, roll_no: str):
    if not prn or prn == "-":
        return
    with _DATA_LOCK:
        auth_db = _read_json(PORTAL_AUTH_FILE, {})
        if not isinstance(auth_db, dict):
            auth_db = {}
        salt_hex, hash_hex = _hash_password(password, iters=PBKDF2_ITERS)
        rec = find_student_record(login_id, prn) or {}
        av_ref = _avatar_ref(prn, avatar_url, signed=False)
        auth_db[prn] = {
            "prn": prn,
            "loginId": login_id.strip(),
            "email": str(rec.get("email") or "").strip().lower(),
            "salt": salt_hex,
            "hash": hash_hex,
            "iters": PBKDF2_ITERS,
            "name": name,
            "avatarUrl": av_ref,
            "section": section,
            "rollNo": roll_no,
            "updatedAt": datetime.now(IST).strftime("%d %b %Y, %I:%M %p"),
        }
        _write_json(PORTAL_AUTH_FILE, auth_db)


def _save_sync_cache(prn: str, sync_data: Dict[str, Any]):
    prn = str(prn or "").strip()
    if not prn or prn == "-":
        return
    entry = {k: v for k, v in sync_data.items() if k != "syncSessionToken"}
    if isinstance(entry.get("profile"), dict):
        prof_copy = dict(entry["profile"])
        prof_copy["avatarUrl"] = _avatar_ref(prn, prof_copy.get("avatarUrl", ""), signed=False)
        entry["profile"] = prof_copy
    entry["syncedAtMs"] = int(entry.get("syncedAtMs") or time.time() * 1000)
    with _DATA_LOCK:
        if len(_SYNC_MEM_CACHE) >= 120:
            _SYNC_MEM_CACHE.pop(next(iter(_SYNC_MEM_CACHE)), None)
        _SYNC_MEM_CACHE[prn] = entry
        try:
            (SYNC_CACHE_DIR / f"{_safe_kv_id(prn)}.json").write_text(
                json.dumps(entry, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass
    if _sb_enabled():
        threading.Thread(target=_sb_kv_set, args=(f"sync_cache:{prn}", entry), daemon=True).start()


def _get_sync_cache(prn: str) -> Optional[Dict[str, Any]]:
    prn = str(prn or "").strip()
    if not prn or prn == "-":
        return None
    with _DATA_LOCK:
        if prn in _SYNC_MEM_CACHE:
            return _SYNC_MEM_CACHE[prn]
    local_f = SYNC_CACHE_DIR / f"{_safe_kv_id(prn)}.json"
    if local_f.exists():
        try:
            entry = json.loads(local_f.read_text(encoding="utf-8"))
            if isinstance(entry, dict):
                with _DATA_LOCK:
                    _SYNC_MEM_CACHE[prn] = entry
                return entry
        except Exception:
            pass
    if _sb_enabled():
        ok, found, val = _sb_kv_get(f"sync_cache:{prn}")
        if ok and found and isinstance(val, dict):
            with _DATA_LOCK:
                if len(_SYNC_MEM_CACHE) >= 120:
                    _SYNC_MEM_CACHE.pop(next(iter(_SYNC_MEM_CACHE)), None)
                _SYNC_MEM_CACHE[prn] = val
            try:
                local_f.write_text(json.dumps(val, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
            return val
    # Fallback to legacy monolithic sync_cache.json (zero data lost) + lazy migrate
    legacy = _read_json(SYNC_CACHE_FILE, {})
    if isinstance(legacy, dict) and prn in legacy and isinstance(legacy[prn], dict):
        entry = legacy[prn]
        _save_sync_cache(prn, entry)
        return entry
    return None



def normalize_section(sec: Optional[str]) -> str:
    s = (sec or "").strip()
    if not s or s == "-":
        return "I"
    low = s.lower()
    if "csf" in low or "cyber" in low:
        return "IBM CSF"
    if "aiml" in low or "ibm" in low or "ai & ml" in low or "ai&ml" in low:
        return "AIML (IBM)"
    if "lateral" in low or low in ("k", "sec k", "sec_k", "section k"):
        return "K (Lateral)"
    m = re.search(r"(?:sec(?:tion)?[_\s-]*)?([a-j])\b", low)
    if m and len(low) <= 16:
        return m.group(1).upper()
    return s.upper() if len(s) <= 3 else s


def _load_whitelist_overrides() -> Dict[str, Any]:
    ov = _read_json(WHITELIST_OVERRIDES_FILE, {})
    if not isinstance(ov, dict):
        ov = {}
    added = ov.get("added") if isinstance(ov.get("added"), list) else []
    removed = ov.get("removed") if isinstance(ov.get("removed"), list) else []
    return {"added": added, "removed": removed}


def load_whitelist() -> Dict[str, Any]:
    base_students: List[Dict[str, Any]] = []
    base_sections: List[str] = []
    data = _read_json(WHITELIST_FILE, None)
    if isinstance(data, dict) and isinstance(data.get("students"), list) and len(data["students"]) > 0:
        base_students = list(data["students"])
        base_sections = list(data.get("sections") or [])
    else:
        legacy = _read_json(LEGACY_WHITELIST_FILE, None)
        if isinstance(legacy, dict) and isinstance(legacy.get("students"), list):
            base_students = [{**s, "section": normalize_section(s.get("section") or "I")} for s in legacy["students"]]
        else:
            base_students = [{**m, "section": normalize_section(m.get("section") or "I")} for m in CFG.get("default_whitelist", [])]

    ov = _load_whitelist_overrides()
    removed_set = {str(k or "").strip().lower() for k in ov["removed"] if str(k or "").strip()}

    merged: List[Dict[str, Any]] = []
    seen_prns = set()
    seen_emails = set()
    for s in base_students:
        prn = str(s.get("prn") or "").strip()
        email = str(s.get("email") or "").strip().lower()
        if (prn and prn.lower() in removed_set) or (email and email in removed_set):
            continue
        merged.append(s)
        if prn:
            seen_prns.add(prn.lower())
        if email:
            seen_emails.add(email)

    for s in ov["added"]:
        if not isinstance(s, dict):
            continue
        prn = str(s.get("prn") or "").strip()
        email = str(s.get("email") or "").strip().lower()
        if (prn and prn.lower() in removed_set) or (email and email in removed_set):
            continue
        if (prn and prn.lower() in seen_prns) or (email and email in seen_emails):
            continue
        merged.append({**s, "section": normalize_section(s.get("section") or "I")})
        if prn:
            seen_prns.add(prn.lower())
        if email:
            seen_emails.add(email)

    sec_set = list(base_sections)
    for s in merged:
        sn = normalize_section(s.get("section") or "I")
        if sn not in sec_set:
            sec_set.append(sn)
    return {"sections": sec_set or ["I"], "students": merged}


def find_student_record(identifier: str = "", resolved_prn: str = "") -> Optional[Dict[str, Any]]:
    ident = (identifier or "").strip().lower()
    prn = (resolved_prn or "").strip()
    for s in load_whitelist().get("students", []):
        s_prn = str(s.get("prn") or "").strip()
        s_email = str(s.get("email") or "").strip().lower()
        if (prn and s_prn and prn == s_prn) or (ident and (ident == s_email or ident == s_prn)):
            return s
    return None


def resolve_user_section(identifier: str = "", resolved_prn: str = "", erp_division: str = "") -> str:
    rec = find_student_record(identifier, resolved_prn)
    if rec and rec.get("section"):
        return normalize_section(rec["section"])
    if erp_division and erp_division.strip() not in ("", "-"):
        return normalize_section(erp_division)
    return "I"


def is_whitelisted(identifier: str, resolved_prn: str = "") -> bool:
    ident = (identifier or "").strip().lower()
    prn = (resolved_prn or "").strip()
    if ident in ADMIN_EMAILS or prn in ADMIN_PRNS:
        return True
    if find_student_record(ident, prn):
        return True
    # Also allow assigned section CRs
    for crs in load_section_crs().values():
        for c in crs:
            c_prn = str(c.get("prn") or "").strip()
            c_email = str(c.get("email") or "").strip().lower()
            if (prn and c_prn and prn == c_prn) or (ident and (ident == c_email or ident == c_prn)):
                return True
    return False


def load_section_crs() -> Dict[str, List[Dict[str, str]]]:
    data = _read_json(SECTION_CRS_FILE, None)
    if isinstance(data, dict):
        return data
    seeded: Dict[str, List[Dict[str, str]]] = {}
    if CR_PRNS or CR_EMAILS:
        seeded["I"] = []
        for p in CR_PRNS:
            rec = find_student_record("", p) or {}
            seeded["I"].append({"prn": p, "email": rec.get("email", ""), "name": rec.get("name", p)})
        for e in CR_EMAILS:
            if not any(x.get("email", "").lower() == e for x in seeded["I"]):
                rec = find_student_record(e, "") or {}
                seeded["I"].append({"prn": rec.get("prn", ""), "email": e, "name": rec.get("name", e)})
    _write_json(SECTION_CRS_FILE, seeded)
    return seeded


def get_cr_section(identifier: str = "", resolved_prn: str = "") -> Optional[str]:
    ident = (identifier or "").strip().lower()
    prn = (resolved_prn or "").strip()
    for sec, crs in load_section_crs().items():
        for c in crs:
            c_prn = str(c.get("prn") or "").strip()
            c_email = str(c.get("email") or "").strip().lower()
            if (prn and c_prn and prn == c_prn) or (ident and (ident == c_email or ident == c_prn)):
                return normalize_section(sec)
    return None


def resolve_role(identifier: str, resolved_prn: str = "") -> str:
    ident = (identifier or "").strip().lower()
    prn = (resolved_prn or "").strip()
    if ident in ADMIN_EMAILS or prn in ADMIN_PRNS:
        return "admin"
    if get_cr_section(ident, prn):
        return "cr"
    return "student"


def clean_instagram_handle(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    val = re.sub(r"^https?://(?:www\.)?instagram\.com/", "", val, flags=re.IGNORECASE)
    val = val.split("?", 1)[0].split("/", 1)[0].lstrip("@").strip()
    val = re.sub(r"[^A-Za-z0-9._]", "", val)
    return val[:40]


def load_user_profiles() -> Dict[str, Dict[str, Any]]:
    data = _read_json(USER_PROFILES_FILE, {})
    return data if isinstance(data, dict) else {}


def get_custom_profile(prn: str) -> Dict[str, Any]:
    p = load_user_profiles().get(str(prn or "").strip(), {})
    return {
        "bio": str(p.get("bio") or "").strip(),
        "instagram": clean_instagram_handle(str(p.get("instagram") or "")),
        "hideFromOtherSections": bool(p.get("hideFromOtherSections", False)),
    }


def _is_prn_like_name(val: Optional[str]) -> bool:
    s = str(val or "").strip()
    if not s or s in ("-", "Student", "student", "N/A"):
        return True
    if "@" in s:
        return True
    if re.fullmatch(r"\d{6,}", s):
        return True
    if re.fullmatch(r"student\s+\d{6,}", s, re.IGNORECASE):
        return True
    return False


def _resolve_display_name(raw_name: Optional[str], prn: str = "", identifier: str = "") -> str:
    cand = " ".join(str(raw_name or "").split()).strip()
    if cand and not _is_prn_like_name(cand):
        return cand
    rec = find_student_record(identifier, prn) or {}
    rec_name = " ".join(str(rec.get("name") or "").split()).strip()
    if rec_name and not _is_prn_like_name(rec_name):
        return rec_name
    for m in CFG.get("default_whitelist", []):
        if (prn and str(m.get("prn") or "").strip() == str(prn).strip()) or (
            identifier and str(m.get("email") or "").strip().lower() == str(identifier).strip().lower()
        ):
            m_name = " ".join(str(m.get("name") or "").split()).strip()
            if m_name and not _is_prn_like_name(m_name):
                return m_name
    return cand or str(prn or identifier or "Student").strip()


def _get_primary_admin_contact() -> Dict[str, str]:
    admin_prn = next(iter(ADMIN_PRNS), "26013030053")
    rec = find_student_record("", admin_prn) or {}
    lb = _read_json(LEADERBOARD_FILE, {}).get(admin_prn, {})
    custom = get_custom_profile(admin_prn)
    name = _resolve_display_name(lb.get("name") or rec.get("name"), admin_prn)
    avatar = _avatar_ref(admin_prn, lb.get("avatarUrl") or "")
    return {
        "prn": admin_prn,
        "name": name,
        "avatarUrl": avatar,
        "instagram": custom["instagram"],
    }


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

    # 0. Try the exact full-size passport photo endpoint first
    img_headers = {
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        "Referer": f"{BASE_URL}{EP['profile_page']}",
    }
    primary_pfp_uri: Optional[str] = None
    try:
        primary_url = f"{BASE_URL}{EP['pfp_primary']}"
        r_pri = session.get(primary_url, headers=img_headers, timeout=8)
        primary_pfp_uri = _try_decode_image_response(r_pri)
    except Exception:
        primary_pfp_uri = None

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
                    str(info_obj.get("firstName") or info_obj.get("studFirstName") or info_obj.get("studentFirstName") or info_obj.get("fName") or "").strip(),
                    str(info_obj.get("middleName") or info_obj.get("studMiddleName") or info_obj.get("studentMiddleName") or info_obj.get("mName") or "").strip(),
                    str(info_obj.get("lastName") or info_obj.get("studLastName") or info_obj.get("studentLastName") or info_obj.get("lName") or "").strip(),
                ]
                constructed = " ".join(p for p in parts if p and p.lower() != "null").strip()
                if constructed and not _is_prn_like_name(constructed):
                    full_name = constructed
                else:
                    for nk in ("studentFullName", "fullName", "studentName", "studName", "nameOnMarksheet", "name"):
                        nv = str(info_obj.get(nk) or "").strip()
                        if nv and nv.lower() != "null" and not _is_prn_like_name(nv):
                            full_name = nv
                            break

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

    if primary_pfp_uri:
        return primary_pfp_uri, full_name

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
def _new_upstream_session(session: requests.Session, prn: str = "") -> str:
    now = time.time()
    for k in [k for k, v in list(_UPSTREAM_SESSIONS.items()) if v["expires"] < now]:
        _UPSTREAM_SESSIONS.pop(k, None)
    for k in [k for k, v in list(_UPSTREAM_SESSIONS_BY_PRN.items()) if v["expires"] < now]:
        _UPSTREAM_SESSIONS_BY_PRN.pop(k, None)
    tok = secrets.token_urlsafe(32)
    entry = {"session": session, "expires": now + ERP_SESSION_TTL, "token": tok}
    _UPSTREAM_SESSIONS[tok] = entry
    if prn and prn != "-":
        _UPSTREAM_SESSIONS_BY_PRN[str(prn).strip()] = entry
    return tok


def _get_upstream_session(tok: Optional[str], prn: str = "") -> requests.Session:
    entry = _UPSTREAM_SESSIONS.get(tok or "")
    if (not entry or entry["expires"] < time.time()) and prn:
        entry = _UPSTREAM_SESSIONS_BY_PRN.get(str(prn).strip())
    if not entry or entry["expires"] < time.time():
        _UPSTREAM_SESSIONS.pop(tok or "", None)
        raise HTTPException(status_code=401, detail="ERP session not active. Tap Sync first to fetch live files from ERP.")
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


def fetch_course_materials_from_upstream(
    session: requests.Session,
    active_term: Dict[str, Any],
    course_list: List[Dict[str, Any]],
    att_list: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    batch_ids = str(active_term.get("subejctwiseBatchIds", ""))
    stud_ids = str(active_term.get("subjectwiseStudentIds", ""))

    course_by_enco_batch: Dict[str, Dict[str, Any]] = {}
    enco_stud_list, enco_batch_list = [], []
    for c in course_list:
        if c.get("encoSubBatchId"):
            course_by_enco_batch[str(c["encoSubBatchId"])] = c
            enco_batch_list.append(str(c["encoSubBatchId"]))
        if c.get("encoSubjectwiseStudentId"):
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
        candidates.append((sj, bj))
    if stud_ids and batch_ids:
        candidates.append((stud_ids, batch_ids))

    raw_items: List[Dict[str, Any]] = []
    ep_mat = EP.get("course_materials") or "/stu_getStudentCourseMaterialDetail.json"
    for s_str, b_str in candidates:
        try:
            resp = session.post(
                f"{BASE_URL}{ep_mat}",
                data={
                    "subjectwiseStudentIdsString": s_str,
                    "subjectwiseBatchIdsString": b_str,
                },
                headers=AJAX_HEADERS,
                timeout=12,
            )
            if resp.status_code == 200 and resp.text.strip():
                items = [i for i in find_items(resp.json()) if isinstance(i, dict) and i.get("documentId")]
                if items:
                    raw_items = items
                    break
        except Exception:
            continue

    materials: List[Dict[str, Any]] = []
    for raw in raw_items:
        eb_id = str(raw.get("subjectwiseBatchId") or "").strip()
        c_meta = course_by_enco_batch.get(eb_id, {})
        att_info = att_name_by_batch.get(c_meta.get("subjectBatchId"), {})
        subj_code = att_info.get("subjectCode") or c_meta.get("subjectCode") or "COURSE"
        subj_name = att_info.get("subjectName") or c_meta.get("subjectName") or "General Course"
        share_at = str(raw.get("shareAt") or "").strip()
        dt_sh = _parse_date_text(share_at) if share_at else None
        share_label = dt_sh.strftime("%d %b %Y") if dt_sh else share_at[:10]
        share_ts = int(dt_sh.timestamp() * 1000) if dt_sh else 0
        materials.append({
            "documentId": str(raw.get("documentId") or "").strip(),
            "subjectCode": subj_code,
            "subjectName": subj_name,
            "docName": str(raw.get("docName") or "Course Material").strip(),
            "shareByName": str(raw.get("shareByName") or "").strip(),
            "shareAt": share_label,
            "shareTs": share_ts,
        })

    materials.sort(key=lambda x: x["shareTs"], reverse=True)
    return materials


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
        print(f"[ERP] Sync unreachable: {e}", flush=True)
        raise HTTPException(status_code=502, detail="University ERP server is temporarily unreachable. Please try again.")

    if EP["login_page"].lstrip("/") in login_resp.url and "error" in login_resp.url.lower():
        raise HTTPException(status_code=401, detail="Invalid credentials. Please check your ID and password.")

    info_resp = session.get(f"{BASE_URL}{EP['academic_info']}", headers=AJAX_HEADERS, timeout=10)
    if info_resp.status_code != 200 or "AcademicInfo" not in info_resp.text:
        raise HTTPException(status_code=401, detail="Authentication failed. Check your credentials.")
    academic_info = info_resp.json().get("AcademicInfo", {})

    pfp_uri, full_name = fetch_student_pfp_base64(session, academic_info)
    student_prn = str(academic_info.get("studUniqueNo", "-")).strip()
    display_name = _resolve_display_name(full_name, student_prn, username)
    if pfp_uri:
        pfp_uri = _store_avatar(student_prn, pfp_uri)
    else:
        pfp_uri = _avatar_ref(student_prn, "")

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
        mat_fut = ex.submit(fetch_course_materials_from_upstream, session, active_term, course_list_raw, att_list)
        for fut in m_futs:
            bid, ov_l, comp_l = fut.result()
            ov_by_batch[bid] = ov_l
            comp_by_batch[bid] = comp_l
        assignments_list = a_fut.result()
        materials_list = mat_fut.result()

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
        "materials": materials_list,
        "syncSessionToken": _new_upstream_session(session, student_prn),
        "syncedAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
        "syncedAtMs": int(time.time() * 1000),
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
        canon_code = _canonical_subject_code(c.get("subjectCode") or "SUBJ") or "SUBJ"
        canon_name = (_SUBJECT_BY_CODE.get(canon_code) or {}).get("name") or c.get("subjectName") or "Subject"
        subjects.append({
            "subjectCode": canon_code,
            "subjectShort": _subject_short_name(canon_code, canon_name),
            "subjectName": canon_name,
            "marksObtained": round(c_obt, 2),
            "marksMax": round(c_denom, 2),
            "marksPct": c_pct,
            "attendancePct": float((c.get("metrics") or {}).get("current_pct", 0) or 0),
            "present": int(c.get("present", 0) or 0),
            "conducted": int((c.get("metrics") or {}).get("conducted", 0) or 0),
        })

    with _DATA_LOCK:
        cache = _read_json(LEADERBOARD_FILE, {})
        rec = find_student_record("", prn) or {}
        sec = normalize_section(rec.get("section") or prof.get("division") or "I")
        cache[prn] = {
            "prn": prn,
            "rollNo": str(rec.get("rollNo") or ""),
            "section": sec,
            "name": _resolve_display_name(prof.get("name"), prn),
            "avatarUrl": _avatar_ref(prn, prof.get("avatarUrl") or "", signed=False),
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
    # Widgets removed in v32




# =====================================================================
# 4B. HELPER CREDITS, BIO TITLES & SHARED NOTES ENGINE
# =====================================================================
def compute_helper_rankings(section: Optional[str] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    credits_db = _read_json(HELPER_CREDITS_FILE, {})
    notes = _read_json(SHARED_NOTES_FILE, [])
    lb = _read_json(LEADERBOARD_FILE, {})
    wl = load_whitelist().get("students", [])
    profiles = load_user_profiles()

    target_sec = normalize_section(section) if section and section != "ALL" else None
    wl_by_prn = {str(s.get("prn") or "").strip(): s for s in wl if s.get("prn")}
    stats: Dict[str, Dict[str, Any]] = {}

    def _student_sec(prn: str, note_sec: str = "") -> str:
        if prn in wl_by_prn and wl_by_prn[prn].get("section"):
            return normalize_section(wl_by_prn[prn]["section"])
        if prn in lb and lb[prn].get("section"):
            return normalize_section(lb[prn]["section"])
        return normalize_section(note_sec or "I")

    def _ensure(prn: str, fallback_name: str = "", fallback_avatar: str = "", note_sec: str = ""):
        prn = str(prn or "").strip()
        if not prn:
            return None
        s_sec = _student_sec(prn, note_sec)
        if target_sec and s_sec != target_sec:
            return None
        if prn not in stats:
            lb_entry = lb.get(prn, {})
            wl_entry = wl_by_prn.get(prn, {})
            prof_entry = profiles.get(prn, {})
            name = _resolve_display_name(lb_entry.get("name") if not _is_prn_like_name(lb_entry.get("name")) else (fallback_name if not _is_prn_like_name(fallback_name) else wl_entry.get("name")), prn)
            avatar = _avatar_ref(prn, lb_entry.get("avatarUrl") or fallback_avatar or "")
            stats[prn] = {
                "prn": prn,
                "rollNo": str(wl_entry.get("rollNo") or lb_entry.get("rollNo") or ""),
                "section": s_sec,
                "name": name,
                "avatarUrl": avatar,
                "bio": str(prof_entry.get("bio") or "").strip(),
                "instagram": clean_instagram_handle(str(prof_entry.get("instagram") or "")),
                "credits": int(credits_db.get(prn, 0) or 0),
                "uploadsCount": 0,
                "uniqueDownloads": 0,
                "bioTitle": "",
                "rank": None,
            }
        return stats[prn]

    for prn, cr in credits_db.items():
        if int(cr or 0) > 0:
            _ensure(prn)

    for n in notes:
        up_prn = str(n.get("uploaderPrn") or "").strip()
        entry = _ensure(up_prn, n.get("uploaderName") or "", n.get("uploaderAvatar") or "", n.get("section") or "I")
        if entry:
            entry["uploadsCount"] += 1
            entry["uniqueDownloads"] += len(n.get("downloads") or [])

    ranked = sorted(
        stats.values(),
        key=lambda x: (x["credits"], x["uniqueDownloads"], x["uploadsCount"], x["name"].lower()),
        reverse=True,
    )

    by_prn: Dict[str, Dict[str, Any]] = {}
    rank_idx = 0
    for item in ranked:
        if item["credits"] > 0:
            rank_idx += 1
            item["rank"] = rank_idx
            if rank_idx == 1:
                item["bioTitle"] = "Helper #1"
            elif rank_idx <= 3:
                item["bioTitle"] = f"Helper #{rank_idx}"
            else:
                item["bioTitle"] = "Helper"
        elif item["uploadsCount"] > 0:
            item["bioTitle"] = "Contributor"
        by_prn[item["prn"]] = item

    return ranked, by_prn


def get_user_bio_title(prn: str, role: str = "student", section: Optional[str] = None) -> Tuple[str, int, Optional[int]]:
    sec = normalize_section(section) if section else resolve_user_section("", prn)
    _, by_prn = compute_helper_rankings(sec)
    info = by_prn.get(str(prn or "").strip())
    if info and info.get("bioTitle"):
        return info["bioTitle"], int(info.get("credits", 0)), info.get("rank")
    if role == "admin":
        return "Admin", 0, None
    if role == "cr":
        return f"CR · {sec}", 0, None
    return f"Sec {sec}", 0, None




# =====================================================================
# 4C. FRIENDS, LECTURE SCHEDULE & COMING/SKIPPING RSVP ENGINE
# =====================================================================
_WEEKDAY_MAP = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


def _load_friends_db() -> Dict[str, Any]:
    raw = _read_json(FRIENDS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    fships = raw.get("friendships") if isinstance(raw.get("friendships"), dict) else {}
    reqs = raw.get("requests") if isinstance(raw.get("requests"), list) else []
    return {"friendships": fships, "requests": reqs}


def _save_friends_db(db: Dict[str, Any]):
    _write_json(FRIENDS_FILE, db)


def _are_friends(db: Dict[str, Any], prn_a: str, prn_b: str) -> bool:
    a = str(prn_a or "").strip()
    b = str(prn_b or "").strip()
    if not a or not b or a == b:
        return False
    return b in (db.get("friendships", {}).get(a) or [])


def _friend_relation(db: Dict[str, Any], my_prn: str, other_prn: str) -> str:
    a = str(my_prn or "").strip()
    b = str(other_prn or "").strip()
    if not a or not b:
        return "none"
    if a == b:
        return "self"
    if _are_friends(db, a, b):
        return "friends"
    for r in db.get("requests", []):
        if str(r.get("fromPrn") or "").strip() == a and str(r.get("toPrn") or "").strip() == b:
            return "outgoing"
        if str(r.get("fromPrn") or "").strip() == b and str(r.get("toPrn") or "").strip() == a:
            return "incoming"
    return "none"


def _count_incoming_friend_requests(my_prn: str) -> int:
    me = str(my_prn or "").strip()
    if not me:
        return 0
    db = _load_friends_db()
    return sum(1 for r in db.get("requests", []) if str(r.get("toPrn") or "").strip() == me)


def _load_rsvp_db() -> Dict[str, Any]:
    raw = _read_json(LECTURE_RSVP_FILE, {})
    return raw if isinstance(raw, dict) else {}


def _prune_old_rsvps(db: Dict[str, Any], now_ist: datetime) -> Dict[str, Any]:
    keep = {(now_ist - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(3)}
    keep.add((now_ist + timedelta(days=1)).strftime("%Y-%m-%d"))
    return {k: v for k, v in db.items() if k in keep and isinstance(v, dict)}


def _parse_lecture_schedule(raw_sched: str, now_ist: datetime) -> Dict[str, Any]:
    """Parse ERP nextLecture text and determine whether this lecture is scheduled TODAY."""
    nl = " ".join(str(raw_sched or "").split()).strip()
    low = nl.lower()
    if not nl or low in ("not scheduled", "none", "-", "n/a", "no upcoming class", "no lecture", "not available"):
        return {"valid": False, "isToday": False, "isUpcoming": False, "dateIso": "", "timeLabel": ""}

    today_iso = now_ist.strftime("%Y-%m-%d")
    time_m = re.search(r"(\d{1,2}:\d{2}(?:\s*(?:AM|PM|am|pm))?(?:\s*[-to]+\s*\d{1,2}:\d{2}(?:\s*(?:AM|PM|am|pm))?)?)", nl)
    time_label = time_m.group(1).strip() if time_m else ""

    parsed_date = None
    for pat, fmts in (
        (r"\b(\d{4}-\d{2}-\d{2})\b", ("%Y-%m-%d",)),
        (r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b", ("%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y")),
        (r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4})\b", ("%d %b %Y", "%d %B %Y", "%d %b %y", "%d %B %y")),
        (r"\b(\d{1,2}-[A-Za-z]{3,9}-\d{2,4})\b", ("%d-%b-%Y", "%d-%B-%Y", "%d-%b-%y")),
        (r"\b([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b", ("%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y")),
    ):
        m = re.search(pat, nl)
        if m:
            raw_d = m.group(1).strip()
            for fmt in fmts:
                try:
                    parsed_date = datetime.strptime(raw_d, fmt).date()
                    break
                except ValueError:
                    continue
        if parsed_date:
            break

    if parsed_date:
        d_iso = parsed_date.strftime("%Y-%m-%d")
        return {
            "valid": True,
            "isToday": d_iso == today_iso,
            "isUpcoming": d_iso >= today_iso,
            "dateIso": d_iso,
            "timeLabel": time_label or nl,
        }

    if "today" in low:
        return {"valid": True, "isToday": True, "isUpcoming": True, "dateIso": today_iso, "timeLabel": time_label or nl}
    if "tomorrow" in low:
        tmr_iso = (now_ist + timedelta(days=1)).strftime("%Y-%m-%d")
        return {"valid": True, "isToday": False, "isUpcoming": True, "dateIso": tmr_iso, "timeLabel": time_label or nl}

    for word in re.findall(r"[a-z]+", low):
        if word in _WEEKDAY_MAP:
            is_td = (_WEEKDAY_MAP[word] == now_ist.weekday())
            return {
                "valid": True,
                "isToday": is_td,
                "isUpcoming": True,
                "dateIso": today_iso if is_td else "",
                "timeLabel": time_label or nl,
            }

    if time_m:
        return {"valid": True, "isToday": True, "isUpcoming": True, "dateIso": today_iso, "timeLabel": time_label}

    return {"valid": True, "isToday": False, "isUpcoming": True, "dateIso": "", "timeLabel": nl}


def _make_lecture_key(canon_code: str, schedule_text: str) -> str:
    clean_s = re.sub(r"[^a-zA-Z0-9]+", "_", f"{canon_code}_{schedule_text}").strip("_")
    return clean_s[:80] or canon_code


def _extract_student_lectures(prn: str, rsvp_today: Optional[Dict[str, Any]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (today_lectures, upcoming_lectures) for a student from their synced ERP courses."""
    now_ist = datetime.now(IST)
    today_iso = now_ist.strftime("%Y-%m-%d")
    cached = _get_sync_cache(prn)
    courses = (cached.get("courses") if isinstance(cached, dict) else None) or []
    user_rsvps = (rsvp_today or {}).get(prn, {}) if isinstance(rsvp_today, dict) else {}

    today_list: List[Dict[str, Any]] = []
    upcoming_list: List[Dict[str, Any]] = []
    seen_keys = set()

    for c in courses:
        raw_code = str(c.get("subjectCode") or "SUBJ").strip()
        canon_code = _canonical_subject_code(raw_code) or raw_code
        subj_name = (_SUBJECT_BY_CODE.get(canon_code) or {}).get("name") or str(c.get("subjectName") or "Course").strip()
        subj_short = _subject_short_name(canon_code, subj_name)
        faculty = str(c.get("facultyName") or "").strip()
        nl = str(c.get("nextLecture") or "").strip()
        parsed = _parse_lecture_schedule(nl, now_ist)
        if not parsed["valid"] or not parsed["isUpcoming"]:
            continue

        lkey = _make_lecture_key(canon_code, nl)
        if lkey in seen_keys:
            continue
        seen_keys.add(lkey)

        r_entry = user_rsvps.get(lkey) if isinstance(user_rsvps, dict) else None
        status = str((r_entry or {}).get("status") or "")
        updated_at = str((r_entry or {}).get("updatedAt") or "")

        lec_obj = {
            "lectureKey": lkey,
            "subjectCode": canon_code,
            "subjectShort": subj_short,
            "subjectName": subj_name,
            "facultyName": faculty,
            "schedule": nl,
            "timeLabel": parsed["timeLabel"],
            "dateIso": parsed["dateIso"] or today_iso,
            "isToday": parsed["isToday"],
            "status": status if status in ("coming", "skipping") else "",
            "statusUpdatedAt": updated_at,
        }
        if parsed["isToday"]:
            today_list.append(lec_obj)
        else:
            upcoming_list.append(lec_obj)

    return today_list, upcoming_list


def _build_cr_lookup() -> Tuple[set, set]:
    cr_prns: set = set()
    cr_emails: set = set()
    for crs in load_section_crs().values():
        for c in crs:
            cp = str(c.get("prn") or "").strip()
            ce = str(c.get("email") or "").strip().lower()
            if cp:
                cr_prns.add(cp)
            if ce:
                cr_emails.add(ce)
    return cr_prns, cr_emails


def _fast_role(email: str, prn: str, cr_prns: set, cr_emails: set) -> str:
    em = str(email or "").strip().lower()
    p = str(prn or "").strip()
    if em in ADMIN_EMAILS or p in ADMIN_PRNS:
        return "admin"
    if (p and p in cr_prns) or (em and em in cr_emails):
        return "cr"
    return "student"


def _student_brief(
    prn: str,
    lb_all: Dict[str, Any],
    profiles: Dict[str, Any],
    helper_by_prn: Dict[str, Any],
    rec_override: Optional[Dict[str, Any]] = None,
    cr_lookup: Optional[Tuple[set, set]] = None,
) -> Dict[str, Any]:
    clean_prn = str(prn or "").strip()
    rec = rec_override if rec_override is not None else (find_student_record("", clean_prn) or {})
    lb_e = lb_all.get(clean_prn, {}) if isinstance(lb_all, dict) else {}
    sec = normalize_section(rec.get("section") or lb_e.get("section") or "I")
    email = str(rec.get("email") or "").strip().lower()
    if cr_lookup is not None:
        role = _fast_role(email, clean_prn, cr_lookup[0], cr_lookup[1])
    else:
        role = resolve_role(email, clean_prn)
    cand_name = lb_e.get("name") if not _is_prn_like_name(lb_e.get("name")) else rec.get("name")
    name = _resolve_display_name(cand_name, clean_prn, email)
    h = helper_by_prn.get(clean_prn, {})
    prof = profiles.get(clean_prn, {}) if isinstance(profiles, dict) else {}
    return {
        "prn": clean_prn,
        "name": name,
        "rollNo": str(rec.get("rollNo") or lb_e.get("rollNo") or ""),
        "section": sec,
        "role": role,
        "avatarUrl": _avatar_ref(clean_prn, lb_e.get("avatarUrl") or ""),
        "bioTitle": h.get("bioTitle") or ("Admin" if role == "admin" else ("CR" if role == "cr" else f"Sec {sec}")),
        "bio": str(prof.get("bio") or "").strip(),
    }


def _attach_friend_rsvps_to_my_lectures(my_prn: str, my_today: List[Dict[str, Any]], fdb: Dict[str, Any], rsvp_today: Dict[str, Any], lb_all: Dict[str, Any], profiles: Dict[str, Any], helper_by_prn: Dict[str, Any]) -> List[Dict[str, Any]]:
    friend_prns = [str(p).strip() for p in (fdb.get("friendships", {}).get(my_prn) or []) if str(p).strip() and str(p).strip() != my_prn]
    friends_by_subj: Dict[str, List[Dict[str, Any]]] = {}
    for fprn in friend_prns:
        brief = _student_brief(fprn, lb_all, profiles, helper_by_prn)
        f_today, _ = _extract_student_lectures(fprn, rsvp_today)
        for lec in f_today:
            friends_by_subj.setdefault(lec["subjectCode"], []).append({
                "prn": fprn,
                "name": brief["name"],
                "avatarUrl": brief["avatarUrl"],
                "section": brief["section"],
                "status": lec["status"],
                "schedule": lec["schedule"],
            })
    for lec in my_today:
        peers = friends_by_subj.get(lec["subjectCode"], [])
        lec["friendsComing"] = [p for p in peers if p["status"] == "coming"]
        lec["friendsSkipping"] = [p for p in peers if p["status"] == "skipping"]
        lec["friendsUndecided"] = [p for p in peers if not p["status"]]
    return my_today


def _get_vapid_keys() -> Optional[Dict[str, str]]:
    existing = _read_json(VAPID_FILE, None)
    if isinstance(existing, dict) and existing.get("publicKey") and existing.get("privateKey"):
        return existing
    try:
        from py_vapid import Vapid
        v = Vapid()
        v.generate_keys()
        pub_raw = v.public_key.public_bytes(
            encoding=__import__("cryptography.hazmat.primitives.serialization", fromlist=["Encoding"]).Encoding.X962,
            format=__import__("cryptography.hazmat.primitives.serialization", fromlist=["PublicFormat"]).PublicFormat.UncompressedPoint,
        )
        pub_b64 = base64.urlsafe_b64encode(pub_raw).decode("ascii").rstrip("=")
        priv_pem = v.private_pem().decode("utf-8")
        keys = {"publicKey": pub_b64, "privateKey": priv_pem}
        _write_json(VAPID_FILE, keys)
        return keys
    except Exception:
        return None


def _send_web_push_to_section(section: str, title: str, body: str, url: str = "/dashboard"):
    keys = _get_vapid_keys()
    if not keys:
        return
    try:
        from pywebpush import webpush, WebPushException
    except Exception:
        return

    subs = _read_json(PUSH_SUBS_FILE, [])
    if not subs:
        return
    sec_norm = "ALL" if str(section).upper() == "ALL" else normalize_section(section)
    payload = json.dumps({"title": title, "body": body, "url": url, "icon": "/icon-192.png"})
    stale_endpoints = set()

    for s in subs:
        s_sec = normalize_section(s.get("section") or "I")
        if sec_norm != "ALL" and s_sec != sec_norm:
            continue
        sub_info = s.get("subscription")
        if not isinstance(sub_info, dict) or not sub_info.get("endpoint"):
            continue
        try:
            webpush(
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=keys["privateKey"],
                vapid_claims={"sub": "mailto:admin@ashfire.local"},
                ttl=3600,
            )
        except WebPushException as ex:
            status = getattr(getattr(ex, "response", None), "status_code", None)
            if status in (404, 410):
                stale_endpoints.add(sub_info["endpoint"])
        except Exception:
            continue

    if stale_endpoints:
        cleaned = [s for s in subs if (s.get("subscription") or {}).get("endpoint") not in stale_endpoints]
        _write_json(PUSH_SUBS_FILE, cleaned)


def broadcast_announcement_event(item: Dict[str, Any]):
    sec_norm = "ALL" if str(item.get("section") or "").upper() == "ALL" else normalize_section(item.get("section") or "I")
    msg = json.dumps({"type": "announcement", "item": item}, ensure_ascii=False)
    with _SSE_LOCK:
        for sub in list(_SSE_SUBSCRIBERS):
            if sec_norm == "ALL" or sub["role"] == "admin" or sub["section"] == sec_norm:
                try:
                    sub["loop"].call_soon_threadsafe(sub["queue"].put_nowait, msg)
                except Exception:
                    pass
    # Fire background Web Push in a daemon thread so API response stays instant
    title = f"Announcement: {item.get('title', 'Update')}"
    body = f"{item.get('message', '')} — {item.get('author', 'CR')}"
    threading.Thread(
        target=_send_web_push_to_section,
        args=(sec_norm, title, body, "/dashboard"),
        daemon=True,
    ).start()


def broadcast_assignment_event(item: Dict[str, Any]):
    sec_norm = "ALL" if str(item.get("section") or "").upper() == "ALL" else normalize_section(item.get("section") or "I")
    msg = json.dumps({"type": "assignment", "item": item}, ensure_ascii=False)
    with _SSE_LOCK:
        for sub in list(_SSE_SUBSCRIBERS):
            if sec_norm == "ALL" or sub["role"] == "admin" or sub["section"] == sec_norm:
                try:
                    sub["loop"].call_soon_threadsafe(sub["queue"].put_nowait, msg)
                except Exception:
                    pass
    title = f"New Assignment: {item.get('title', 'Task')}"
    body = f"{item.get('subject', '')} · Due {item.get('dueDate', 'Soon')} — {item.get('postedBy', 'CR')}"
    threading.Thread(
        target=_send_web_push_to_section,
        args=(sec_norm, title, body, "/attendance#deadlines"),
        daemon=True,
    ).start()


# =====================================================================
# 5. PORTAL AUTH DEPENDENCIES & REQUEST MODELS
# =====================================================================
def require_user(
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    tok = _extract_bearer_or_cookie(request, authorization, enforce_csrf=True)
    if not tok:
        raise HTTPException(status_code=401, detail="Sign in required.")
    sess = _lookup_session(tok)
    now = time.time()
    if not sess or float(sess.get("expires", 0) or 0) < now:
        _delete_single_session(tok)
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")

    # Live authorization enforcement: revoked CRs and removed students take effect immediately
    login_id = str(sess.get("loginId") or "").strip()
    prn = str(sess.get("prn") or "").strip()
    live_role = resolve_role(login_id, prn)
    if live_role != "admin" and not is_whitelisted(login_id, prn):
        _delete_single_session(tok)
        raise HTTPException(status_code=403, detail="Your portal access has been revoked. Contact Admin.")

    sess["role"] = live_role
    if live_role == "cr":
        cr_sec = get_cr_section(login_id, prn)
        if cr_sec:
            sess["section"] = cr_sec

    sess["expires"] = now + TOKEN_TTL
    sess["_token"] = tok

    # Lazily flush extended 30-day expiry (and lazily migrate legacy sessions to per-token row)
    last_p = float(sess.get("lastPersisted", 0) or 0)
    if now - last_p > 12 * 3600:
        sess["lastPersisted"] = now
        threading.Thread(target=_save_single_session, args=(tok, sess, False), daemon=True).start()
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
    section: Optional[str] = None
    eventDate: Optional[str] = None
    eventTime: Optional[str] = None
    deadline: Optional[str] = None


class CrAssignmentReq(BaseModel):
    title: str
    subject: str
    dueDate: str
    downloadUrl: str = ""
    notes: str = ""
    section: Optional[str] = None


class WhitelistAddReq(BaseModel):
    prn: str = ""
    email: str = ""
    name: str = ""
    rollNo: str = ""
    section: Optional[str] = None


class SectionCrReq(BaseModel):
    section: str
    prn: str = ""
    email: str = ""
    name: str = ""


class ProfileUpdateReq(BaseModel):
    bio: str = ""
    instagram: str = ""
    hideFromOtherSections: bool = False


class PushSubReq(BaseModel):
    subscription: Dict[str, Any]


class FriendTargetReq(BaseModel):
    targetPrn: str


class FriendRespondReq(BaseModel):
    fromPrn: str
    action: str


class LectureRsvpReq(BaseModel):
    lectureKey: str
    status: str


class FilesReq(BaseModel):
    schemaId: str
    studentCoursedataId: Optional[str] = None
    subjectwiseStudentId: Optional[str] = None


class MaterialFilesReq(BaseModel):
    documentId: str


class NoteUploadReq(BaseModel):
    title: str
    subject: str = ""
    subjects: Optional[List[str]] = None
    category: str = ""
    categories: Optional[List[str]] = None
    notes: str = ""
    fileName: str
    mimeType: str = "application/octet-stream"
    dataBase64: str


class NoteFileMetaReq(BaseModel):
    fileName: str
    mimeType: str = "application/octet-stream"
    fileSize: int
    headBase64: str = ""


class NoteUploadInitReq(BaseModel):
    title: str
    subject: str = ""
    subjects: Optional[List[str]] = None
    category: str = ""
    categories: Optional[List[str]] = None
    notes: str = ""
    files: List[NoteFileMetaReq]


class NoteUploadedFileRef(BaseModel):
    index: int
    driveFileId: str


class NoteUploadFinalizeReq(BaseModel):
    uploadToken: str
    uploadedFiles: List[NoteUploadedFileRef]


class NoteProxyFileItem(BaseModel):
    fileName: str
    mimeType: str = "application/octet-stream"
    dataBase64: str


class NoteBundleProxyReq(BaseModel):
    title: str
    subject: str = ""
    subjects: Optional[List[str]] = None
    category: str = ""
    categories: Optional[List[str]] = None
    notes: str = ""
    files: List[NoteProxyFileItem]


# =====================================================================
# 6. PORTAL API ROUTES
# =====================================================================
def _filter_by_section(items: List[Dict[str, Any]], section: str) -> List[Dict[str, Any]]:
    sec = normalize_section(section)
    out = []
    for it in items:
        it_sec = str(it.get("section") or "I").strip()
        if it_sec == "ALL" or normalize_section(it_sec) == sec:
            out.append(it)
    return out


def _effective_section(user: Dict[str, Any], requested: Optional[str] = None) -> str:
    if user["role"] == "admin" and requested:
        req = requested.strip()
        return "ALL" if req.upper() == "ALL" else normalize_section(req)
    return normalize_section(user.get("section") or "I")


@app.get("/api/avatar/{prn}")
def get_student_avatar(
    prn: str,
    request: Request,
    exp: Optional[int] = Query(default=None),
    sig: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
):
    clean_prn = str(prn or "").strip()
    if not clean_prn or len(clean_prn) > 40:
        raise HTTPException(status_code=400, detail="Invalid PRN.")

    authorized = _verify_avatar_sig(clean_prn, exp, sig)
    if not authorized:
        tok = _extract_bearer_or_cookie(request, authorization)
        if tok and _lookup_session(tok):
            authorized = True
    if not authorized:
        raise HTTPException(status_code=403, detail="Signed or authenticated avatar request required.")

    uri = _load_avatar_uri(clean_prn)
    if not uri or not str(uri).startswith("data:image/"):
        rec = find_student_record("", clean_prn) or {}
        lb_e = _read_json(LEADERBOARD_FILE, {}).get(clean_prn, {})
        disp_name = _resolve_display_name(lb_e.get("name") or rec.get("name"), clean_prn)
        uri = generate_initials_svg(disp_name, clean_prn)

    try:
        header, b64_part = uri.split(",", 1)
        mime = header.split(";")[0].replace("data:", "").strip() or "image/jpeg"
        raw_bytes = base64.b64decode(b64_part)
        return Response(
            content=raw_bytes,
            media_type=mime,
            headers={"Cache-Control": "private, max-age=3600"},
        )
    except Exception:
        fallback = generate_initials_svg(clean_prn, clean_prn)
        raw_bytes = base64.b64decode(fallback.split(",", 1)[1])
        return Response(
            content=raw_bytes,
            media_type="image/svg+xml",
            headers={"Cache-Control": "private, max-age=300"},
        )


@app.post("/api/portal/login")
def portal_login(req: LoginReq, request: Request):
    client_ip = _extract_client_ip(request)
    _check_login_rate_limit(client_ip, req.username)

    _ensure_portal_sessions_loaded()
    u_in = req.username.strip()
    pwd = req.password

    # Fast Steady Multi-Device Login:
    # If this account was previously verified, check PBKDF2 hash locally WITHOUT hitting ERP!
    # That way logging in on multiple devices never kicks out any existing device or ERP session.
    cached_auth = _find_cached_auth(u_in)
    needs_sync = False
    if cached_auth and _verify_password(pwd, cached_auth.get("salt", ""), cached_auth.get("hash", ""), int(cached_auth.get("iters") or 100000)):
        prn = str(cached_auth.get("prn") or "").strip()
        if not is_whitelisted(u_in, prn):
            raise HTTPException(
                status_code=403,
                detail="Access is restricted to authorized roll-list students. Ask your CR or Admin to add you.",
            )
        role = resolve_role(u_in, prn)
        if req.portalMode == "cr" and role not in ("cr", "admin"):
            raise HTTPException(status_code=403, detail="Only an Admin-assigned Class Representative can sign into the CR Portal.")
        if req.portalMode == "admin" and role != "admin":
            raise HTTPException(status_code=403, detail="Only the authorized Admin can sign into the Admin Portal.")

        rec = find_student_record(u_in, prn) or {}
        cr_sec = get_cr_section(u_in, prn)
        user_sec = cr_sec or resolve_user_section(u_in, prn, cached_auth.get("section", ""))
        roll_no = str(rec.get("rollNo") or cached_auth.get("rollNo") or "")
        name = _resolve_display_name(cached_auth.get("name"), prn, u_in)
        avatar = _avatar_ref(prn, cached_auth.get("avatarUrl") or "")

        cached_sync = _get_sync_cache(prn)
        if cached_sync:
            sync_data = json.loads(json.dumps(cached_sync))
            sync_data.setdefault("profile", {})
            sync_data["profile"]["name"] = name
            sync_data["profile"]["section"] = user_sec
            sync_data["profile"]["rollNo"] = roll_no
            if avatar:
                sync_data["profile"]["avatarUrl"] = avatar
            active_up = _UPSTREAM_SESSIONS_BY_PRN.get(prn)
            sync_data["syncSessionToken"] = (
                active_up["token"] if active_up and active_up["expires"] > time.time() else ""
            )
        else:
            sync_data = {
                "profile": {
                    "name": name,
                    "prn": prn,
                    "course": "B.Tech CSE",
                    "division": user_sec,
                    "section": user_sec,
                    "rollNo": roll_no,
                    "semester": "-",
                    "avatarUrl": avatar,
                },
                "overall": {
                    "present": 0,
                    "absent": 0,
                    "conducted": 0,
                    "totalPlanned": 0,
                    "current_pct": 0.0,
                    "status": "safe",
                    "safe_skips": 0,
                    "need_to_attend": 0,
                    "marksObtained": 0,
                    "marksEvaluatedMax": 0,
                    "marksMax": 0,
                    "assignmentsTotal": 0,
                    "assignmentsPending": 0,
                },
                "courses": [],
                "assignments": [],
                "materials": [],
                "syncSessionToken": "",
                "syncedAt": "Not synced yet",
            }
        sync_data["needsSync"] = True
        needs_sync = True
    else:
        # First-time login on AshFire (or password changed on ERP): verify once with ERP
        sync_data = sync_student_account(u_in, pwd, 75.0)
        prn = str(sync_data["profile"].get("prn") or "").strip()
        name = _resolve_display_name(sync_data["profile"].get("name"), prn, u_in)
        sync_data["profile"]["name"] = name
        avatar = sync_data["profile"].get("avatarUrl") or ""

        if not is_whitelisted(u_in, prn):
            raise HTTPException(
                status_code=403,
                detail="Access is restricted to authorized roll-list students. Ask your CR or Admin to add you.",
            )

        role = resolve_role(u_in, prn)
        if req.portalMode == "cr" and role not in ("cr", "admin"):
            raise HTTPException(status_code=403, detail="Only an Admin-assigned Class Representative can sign into the CR Portal.")
        if req.portalMode == "admin" and role != "admin":
            raise HTTPException(status_code=403, detail="Only the authorized Admin can sign into the Admin Portal.")

        rec = find_student_record(u_in, prn) or {}
        cr_sec = get_cr_section(u_in, prn)
        user_sec = cr_sec or resolve_user_section(u_in, prn, sync_data["profile"].get("division", ""))
        roll_no = str(rec.get("rollNo") or "")

        sync_data["profile"]["section"] = user_sec
        sync_data["profile"]["rollNo"] = roll_no
        sync_data["needsSync"] = False
        _update_leaderboard_cache(sync_data)
        _save_sync_cache(prn, sync_data)
        _save_cached_auth(prn, u_in, pwd, name, avatar, user_sec, roll_no)
        # Keep any other logged-in devices for this PRN synced with the latest verified ERP password
        _update_password_across_sessions(prn, pwd)

    tok = secrets.token_urlsafe(36)
    sess_obj = {
        "prn": prn,
        "rollNo": roll_no,
        "section": user_sec,
        "loginId": u_in,
        "credEnc": _seal_secret(pwd),
        "name": name,
        "role": role,
        "avatarUrl": avatar,
        "createdAt": datetime.now(IST).strftime("%d %b %Y, %I:%M %p"),
        "expires": time.time() + TOKEN_TTL,
    }
    _save_single_session(tok, sess_obj, sync_supabase=True)

    redirect_map = {"admin": "/admin", "cr": "/cr", "student": "/dashboard"}
    resp = JSONResponse(content={
        "token": tok,
        "role": role,
        "section": user_sec,
        "rollNo": roll_no,
        "needsSync": needs_sync,
        "redirect": redirect_map.get(req.portalMode, "/dashboard"),
        "syncData": sync_data,
        "subjects": DEFAULT_SUBJECTS,
        "announcements": _filter_by_section(_read_json(ANNOUNCEMENTS_FILE, []), user_sec),
        "crAssignments": _filter_by_section(_read_json(CR_ASSIGNMENTS_FILE, []), user_sec),
    })
    _set_session_cookie(resp, tok, request)
    return resp


@app.post("/api/portal/logout")
def portal_logout(request: Request, authorization: Optional[str] = Header(default=None)):
    tok = _extract_bearer_or_cookie(request, authorization, enforce_csrf=True)
    if tok:
        _delete_single_session(tok)
    resp = JSONResponse(content={"ok": True})
    _clear_session_cookie(resp)
    return resp


@app.post("/api/portal/logout-all")
def portal_logout_all(user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user.get("prn") or "").strip()
    removed = _revoke_all_sessions_for_prn(my_prn)
    # Also revoke Web Push subscriptions for this student
    with _DATA_LOCK:
        subs = _read_json(PUSH_SUBS_FILE, [])
        filtered_subs = [s for s in subs if str(s.get("prn") or "").strip() != my_prn]
        if len(filtered_subs) != len(subs):
            _write_json(PUSH_SUBS_FILE, filtered_subs)
    _UPSTREAM_SESSIONS_BY_PRN.pop(my_prn, None)
    resp = JSONResponse(content={"ok": True, "removed": removed})
    _clear_session_cookie(resp)
    return resp


@app.get("/api/portal/cached-sync")
def portal_cached_sync(user: Dict[str, Any] = Depends(require_user)):
    """Lightweight cross-device sync pull from Supabase cache without touching ERP."""
    prn = str(user.get("prn") or "").strip()
    cached = _get_sync_cache(prn)
    if not cached:
        return {"hasCache": False}
    sync_data = json.loads(json.dumps(cached))
    sync_data.setdefault("profile", {})
    sync_data["profile"]["avatarUrl"] = _avatar_ref(prn, sync_data["profile"].get("avatarUrl", ""))
    sync_data["profile"]["section"] = user["section"]
    sync_data["profile"]["rollNo"] = user.get("rollNo", "")
    active_up = _UPSTREAM_SESSIONS_BY_PRN.get(prn)
    sync_data["syncSessionToken"] = (
        active_up["token"] if active_up and active_up["expires"] > time.time() else ""
    )
    sync_data["needsSync"] = False
    return {
        "hasCache": True,
        "syncedAtMs": int(sync_data.get("syncedAtMs") or 0),
        "section": user["section"],
        "rollNo": user.get("rollNo", ""),
        "syncData": sync_data,
        "subjects": DEFAULT_SUBJECTS,
        "announcements": _filter_by_section(_read_json(ANNOUNCEMENTS_FILE, []), user["section"]),
        "crAssignments": _filter_by_section(_read_json(CR_ASSIGNMENTS_FILE, []), user["section"]),
    }


@app.post("/api/portal/sync")
def portal_resync(user: Dict[str, Any] = Depends(require_user)):
    _check_sync_rate_limit(user["prn"])
    pwd = _get_session_password(user)
    if not pwd:
        raise HTTPException(status_code=409, detail="Sync credentials need a refresh. Sign in once on the Login page to reconnect ERP.")
    try:
        sync_data = sync_student_account(user["loginId"], pwd, 75.0)
    except HTTPException as ex:
        if ex.status_code == 401:
            raise HTTPException(
                status_code=409,
                detail="DYPIU ERP rejected your saved password (it may have been changed). Your AshFire notifications remain active — sign out & sign in once to refresh ERP Sync.",
            )
        raise
    sync_data["profile"]["section"] = user["section"]
    sync_data["profile"]["rollNo"] = user.get("rollNo", "")
    sync_data["needsSync"] = False
    _update_leaderboard_cache(sync_data)
    _save_sync_cache(user["prn"], sync_data)
    _save_cached_auth(
        user["prn"],
        user["loginId"],
        pwd,
        sync_data["profile"].get("name") or user["name"],
        sync_data["profile"].get("avatarUrl") or user.get("avatarUrl", ""),
        user["section"],
        user.get("rollNo", ""),
    )
    return {
        "ok": True,
        "needsSync": False,
        "section": user["section"],
        "rollNo": user.get("rollNo", ""),
        "syncData": sync_data,
        "subjects": DEFAULT_SUBJECTS,
        "announcements": _filter_by_section(_read_json(ANNOUNCEMENTS_FILE, []), user["section"]),
        "crAssignments": _filter_by_section(_read_json(CR_ASSIGNMENTS_FILE, []), user["section"]),
    }


@app.get("/api/portal/feed")
def portal_feed(
    section: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    eff_sec = _effective_section(user, section)
    bio_title, helper_credits, helper_rank = get_user_bio_title(user["prn"], user["role"], user["section"])
    custom = get_custom_profile(user["prn"])
    anns = _read_json(ANNOUNCEMENTS_FILE, [])
    cr_asgns = _read_json(CR_ASSIGNMENTS_FILE, [])
    if eff_sec != "ALL":
        anns = _filter_by_section(anns, eff_sec)
        cr_asgns = _filter_by_section(cr_asgns, eff_sec)
    return {
        "user": {
            **{k: user[k] for k in ("prn", "rollNo", "section", "name", "role")},
            "avatarUrl": _avatar_ref(user["prn"], user.get("avatarUrl") or ""),
            "bioTitle": bio_title,
            "helperCredits": helper_credits,
            "helperRank": helper_rank,
            "bio": custom["bio"],
            "instagram": custom["instagram"],
        },
        "section": eff_sec,
        "sections": load_whitelist().get("sections", []) if user["role"] == "admin" else [user["section"]],
        "subjects": DEFAULT_SUBJECTS,
        "announcements": anns,
        "crAssignments": cr_asgns,
        "pendingFriendRequests": _count_incoming_friend_requests(user["prn"]),
        "todayLectures": _attach_friend_rsvps_to_my_lectures(
            str(user["prn"]).strip(),
            _extract_student_lectures(
                str(user["prn"]).strip(),
                _load_rsvp_db().get(datetime.now(IST).strftime("%Y-%m-%d"), {}),
            )[0],
            _load_friends_db(),
            _load_rsvp_db().get(datetime.now(IST).strftime("%Y-%m-%d"), {}),
            _read_json(LEADERBOARD_FILE, {}),
            load_user_profiles(),
            compute_helper_rankings(None)[1],
        ),
    }


@app.get("/api/portal/leaderboard")
def portal_leaderboard(
    section: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    eff_sec = _effective_section(user, section)
    cache = _read_json(LEADERBOARD_FILE, {})
    helpers, helper_by_prn = compute_helper_rankings(None if eff_sec == "ALL" else eff_sec)
    profiles = load_user_profiles()

    entries = []
    subjects_map: Dict[str, Dict[str, str]] = {s["code"]: dict(s) for s in DEFAULT_SUBJECTS}
    for e in cache.values():
        prn = str(e.get("prn") or "").strip()
        e_sec = normalize_section(e.get("section") or resolve_user_section("", prn))
        if eff_sec != "ALL" and e_sec != eff_sec:
            continue
        h = helper_by_prn.get(prn, {})
        prof = profiles.get(prn, {})
        rec = find_student_record("", prn) or {}

        norm_subjs: List[Dict[str, Any]] = []
        seen_sc = set()
        for s in e.get("subjects", []):
            cc = _canonical_subject_code(s.get("subjectCode"))
            if not cc or cc in seen_sc:
                continue
            seen_sc.add(cc)
            cname = (_SUBJECT_BY_CODE.get(cc) or {}).get("name") or s.get("subjectName") or cc
            cshort = _subject_short_name(cc, cname)
            norm_subjs.append({
                **s,
                "subjectCode": cc,
                "subjectShort": cshort,
                "subjectName": cname,
            })
            if cc not in subjects_map:
                subjects_map[cc] = {"code": cc, "short": cshort, "name": cname}

        enriched = {
            **e,
            "subjects": norm_subjs,
            "avatarUrl": _avatar_ref(prn, e.get("avatarUrl") or ""),
            "name": _resolve_display_name(e.get("name"), prn),
            "section": e_sec,
            "rollNo": str(rec.get("rollNo") or e.get("rollNo") or ""),
            "helperCredits": int(h.get("credits", 0)),
            "bioTitle": h.get("bioTitle") or "",
            "bio": str(prof.get("bio") or "").strip(),
            "instagram": clean_instagram_handle(str(prof.get("instagram") or "")),
        }
        entries.append(enriched)
    entries.sort(key=lambda x: (x["marksPct"], x["marksObtained"], x["attendancePct"]), reverse=True)
    return {
        "section": eff_sec,
        "sections": load_whitelist().get("sections", []) if user["role"] == "admin" else [user["section"]],
        "entries": entries,
        "helpers": helpers,
        "subjects": list(subjects_map.values()),
        "totalSynced": len(entries),
    }


@app.get("/api/portal/people")
def portal_people(
    section: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    req_sec = (section or "").strip()
    if req_sec.upper() == "ALL":
        eff_sec = "ALL"
    elif req_sec:
        eff_sec = normalize_section(req_sec)
    else:
        eff_sec = normalize_section(user.get("section") or "I")
    wl_data = load_whitelist()
    wl = wl_data.get("students", [])
    lb = _read_json(LEADERBOARD_FILE, {})
    profiles = load_user_profiles()
    _, helper_by_prn = compute_helper_rankings(None if eff_sec == "ALL" else eff_sec)

    section_counts: Dict[str, int] = {}
    for s_all in wl:
        sn = normalize_section(s_all.get("section") or "I")
        section_counts[sn] = section_counts.get(sn, 0) + 1

    fdb_ppl = _load_friends_db()
    people_map: Dict[str, Dict[str, Any]] = {}
    for s in wl:
        s_sec = normalize_section(s.get("section") or "I")
        if eff_sec != "ALL" and s_sec != eff_sec:
            continue
        prn = str(s.get("prn") or "").strip()
        email = str(s.get("email") or "").strip().lower()
        key = prn or email
        if not key:
            continue
        lb_e = lb.get(prn, {})
        h_e = helper_by_prn.get(prn, {})
        prof = profiles.get(prn, {})
        role = resolve_role(email, prn)
        name = _resolve_display_name(lb_e.get("name") if not _is_prn_like_name(lb_e.get("name")) else s.get("name"), prn, email)
        bio_title = h_e.get("bioTitle") or ("Admin" if role == "admin" else (f"CR · {s_sec}" if role == "cr" else f"Sec {s_sec}"))
        hide_other = bool(prof.get("hideFromOtherSections", False))
        same_sec_or_admin = (user["role"] == "admin") or (s_sec == normalize_section(user.get("section") or "I")) or (prn == str(user.get("prn") or "").strip())
        show_social = same_sec_or_admin or not hide_other
        people_map[key] = {
            "rollNo": str(s.get("rollNo") or ""),
            "prn": prn or "-",
            "friendStatus": _friend_relation(fdb_ppl, user["prn"], prn) if prn else "none",
            "section": s_sec,
            "name": name,
            "role": role,
            "bioTitle": bio_title,
            "bio": str(prof.get("bio") or "").strip() if show_social else "",
            "instagram": clean_instagram_handle(str(prof.get("instagram") or "")) if show_social else "",
            "helperCredits": int(h_e.get("credits", 0)),
            "helperRank": h_e.get("rank"),
            "uploadsCount": int(h_e.get("uploadsCount", 0)),
            "synced": bool(lb_e),
            "avatarUrl": _avatar_ref(prn, lb_e.get("avatarUrl") or "") if prn else generate_initials_svg(name, ""),
        }

    def _roll_sort(item: Dict[str, Any]):
        r = item.get("rollNo") or ""
        rnum = int(r) if r.isdigit() else 999999
        return (-item["helperCredits"], rnum, item["name"].lower())

    people = sorted(people_map.values(), key=_roll_sort)
    return {
        "section": eff_sec,
        "userSection": normalize_section(user.get("section") or "I"),
        "sections": wl_data.get("sections", []),
        "sectionCounts": section_counts,
        "totalAll": len(wl),
        "people": people,
        "total": len(people),
    }


def _build_profile_payload(target_prn: str, viewer: Dict[str, Any]) -> Dict[str, Any]:
    prn = str(target_prn or "").strip()
    rec = find_student_record("", prn) or {}
    lb = _read_json(LEADERBOARD_FILE, {}).get(prn, {})
    sec = normalize_section(rec.get("section") or lb.get("section") or "I")

    role = resolve_role(rec.get("email", ""), prn)

    bio_title, helper_credits, helper_rank = get_user_bio_title(prn, role, sec)
    custom = get_custom_profile(prn)
    cand_name = lb.get("name") if not _is_prn_like_name(lb.get("name")) else (rec.get("name") or (viewer["name"] if prn == viewer["prn"] else ""))
    name = _resolve_display_name(cand_name, prn, rec.get("email", ""))
    avatar = lb.get("avatarUrl") or (viewer.get("avatarUrl") if prn == viewer["prn"] else "") or generate_initials_svg(name, prn)

    all_notes = _read_json(SHARED_NOTES_FILE, [])
    user_notes = []
    for n in all_notes:
        if str(n.get("uploaderPrn") or "").strip() != prn:
            continue
        n_files = _normalize_note_files(n)
        s_tags = _normalize_note_subjects(n)
        cats = _normalize_note_categories(n)
        user_notes.append({
            "id": n["id"],
            "section": normalize_section(n.get("section") or "I"),
            "title": n.get("title") or "Shared Note",
            "subject": ", ".join(t["short"] for t in s_tags),
            "subjects": [t["code"] for t in s_tags],
            "subjectTags": s_tags,
            "category": cats[0],
            "categories": cats,
            "fileName": n_files[0]["fileName"],
            "fileSize": sum(int(f.get("fileSize") or 0) for f in n_files),
            "filesCount": len(n_files),
            "files": [
                {"index": f["index"], "fileName": f["fileName"], "fileSize": f["fileSize"]}
                for f in n_files
            ],
            "downloadCount": len(n.get("downloads") or []),
            "createdAt": n.get("createdAt") or "",
        })

    is_self = prn == str(viewer["prn"]).strip()
    same_sec_or_admin = is_self or (viewer["role"] == "admin") or (sec == normalize_section(viewer.get("section") or "I"))
    hide_other = bool(custom.get("hideFromOtherSections", False))
    show_social = same_sec_or_admin or not hide_other
    active_sessions_count = 0
    if is_self:
        active_sessions_count = _count_active_sessions_by_prn().get(prn, 1)
    fdb = _load_friends_db()
    f_status = _friend_relation(fdb, viewer["prn"], prn)
    f_count = len(fdb.get("friendships", {}).get(prn) or [])
    can_see_lectures = is_self or f_status == "friends"
    today_lecs: List[Dict[str, Any]] = []
    upcoming_lecs: List[Dict[str, Any]] = []
    if can_see_lectures:
        today_iso = datetime.now(IST).strftime("%Y-%m-%d")
        rsvp_today = _load_rsvp_db().get(today_iso, {})
        today_lecs, upcoming_lecs = _extract_student_lectures(prn, rsvp_today)

    return {
        "prn": prn,
        "rollNo": str(rec.get("rollNo") or ""),
        "section": sec,
        "name": name,
        "role": role,
        "avatarUrl": _avatar_ref(prn, avatar),
        "bioTitle": bio_title,
        "helperCredits": helper_credits,
        "helperRank": helper_rank,
        "bio": custom["bio"] if show_social else "",
        "instagram": custom["instagram"] if show_social else "",
        "hideFromOtherSections": hide_other if is_self else False,
        "activeSessionsCount": active_sessions_count,
        "isSelf": is_self,
        "friendStatus": f_status,
        "friendsCount": f_count,
        "todayLectures": today_lecs,
        "upcomingLectures": upcoming_lecs,
        "uploads": user_notes,
        "uploadsCount": len(user_notes),
        "adminContact": _get_primary_admin_contact(),
    }


@app.get("/api/profile")
def get_my_profile(user: Dict[str, Any] = Depends(require_user)):
    return _build_profile_payload(user["prn"], user)


@app.get("/api/profile/{prn}")
def get_other_profile(prn: str, user: Dict[str, Any] = Depends(require_user)):
    return _build_profile_payload(prn, user)


@app.post("/api/profile")
def update_my_profile(req: ProfileUpdateReq, user: Dict[str, Any] = Depends(require_user)):
    prn = str(user["prn"]).strip()
    bio = " ".join(req.bio.strip().split())[:180]
    insta = clean_instagram_handle(req.instagram)
    with _DATA_LOCK:
        profiles = load_user_profiles()
        profiles[prn] = {
            "bio": bio,
            "instagram": insta,
            "hideFromOtherSections": bool(req.hideFromOtherSections),
            "updatedAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
        }
        _write_json(USER_PROFILES_FILE, profiles)
    return {"ok": True, "profile": _build_profile_payload(prn, user)}


def _looks_like_binary_doc(content: bytes) -> bool:
    if not content:
        return False
    return (
        content.startswith(b"%PDF")
        or content.startswith(b"PK\x03\x04")
        or content.startswith(b"\xd0\xcf\x11\xe0")
        or content.startswith(b"\xff\xd8\xff")
        or content.startswith(b"\x89PNG")
        or content.startswith(b"GIF8")
    )


@app.post("/api/assignment/files")
def assignment_files(
    req: FilesReq,
    x_session: Optional[str] = Header(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    session = _get_upstream_session(x_session, str(user.get("prn") or ""))

    schema_id = req.schemaId.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{8,64}", schema_id):
        raise HTTPException(status_code=400, detail="Invalid assignment ID.")

    # 1. Faculty shared files (ERP documentDownload.json uses type=TEXT)
    r = session.post(
        f"{BASE_URL}{EP['attachments']}",
        data={"evaluationSchemaId": schema_id},
        headers=AJAX_HEADERS,
        timeout=15,
    )
    rows = r.json() if r.status_code == 200 else []
    files = []
    for f in find_items(rows):
        if not isinstance(f, dict):
            continue
        doc_id = f.get("documentId") or f.get("id") or f.get("docId")
        if doc_id is None:
            continue
        alt_id = f.get("eDocId") or f.get("id") or ""
        files.append({
            "documentId": doc_id,
            "altId": str(alt_id) if alt_id and str(alt_id) != str(doc_id) else "",
            "fileName": f.get("fileName") or f.get("name") or "file",
            "fileType": "TEXT",
            "rawType": f.get("documentType") or f.get("fileType") or "",
        })

    # 2. Student submitted files (ERP documentDownload.json uses type=UPLOADED)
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
            for s in find_items(s_rows):
                if isinstance(s, dict) and s.get("documentId") is not None:
                    submissions.append({
                        "documentId": s.get("documentId"),
                        "altId": s.get("eDocId") or "",
                        "fileName": s.get("name") or "submission",
                        "fileType": s.get("documentType") or "UPLOADED",
                        "rawType": s.get("type") or "",
                    })
        except Exception:
            submissions = []

    return {"files": files, "submissions": submissions}


@app.post("/api/material/files")
def material_files(
    req: MaterialFilesReq,
    x_session: Optional[str] = Header(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    session = _get_upstream_session(x_session, str(user.get("prn") or ""))

    doc_id = req.documentId.strip()
    if not re.fullmatch(r"[0-9A-Za-z]{8,64}", doc_id):
        raise HTTPException(status_code=400, detail="Invalid document ID.")

    ep_att = EP.get("material_attachments") or "/stu_getDocAttachment.json"
    r = session.post(
        f"{BASE_URL}{ep_att}",
        data={"documentId": doc_id},
        headers=AJAX_HEADERS,
        timeout=15,
    )
    rows = r.json() if r.status_code == 200 and r.text.strip() else []
    item = rows[0] if isinstance(rows, list) and rows else (rows if isinstance(rows, dict) else {})
    files = []
    for att in (item.get("attachmentList") or []):
        if not isinstance(att, dict):
            continue
        fname = str(att.get("fileName") or att.get("name") or "file").strip()
        files.append({
            "documentId": doc_id,
            "altId": "",
            "fileName": fname,
            "fileType": "TEXT",
            "rawType": str(att.get("fileType") or ""),
        })
    return {
        "documentId": doc_id,
        "docName": str(item.get("docName") or ""),
        "description": str(item.get("description") or ""),
        "content": str(item.get("content") or ""),
        "files": files,
    }


@app.get("/api/assignment/download")
def assignment_download(
    doc_id: str = Query(..., alias="id"),
    file_type: str = Query("", alias="type"),
    name: str = Query("file"),
    alt_id: str = Query("", alias="altId"),
    x_session: Optional[str] = Header(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    session = _get_upstream_session(x_session, str(user.get("prn") or ""))

    clean_doc_id = doc_id.strip()
    clean_alt_id = alt_id.strip()
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,96}", clean_doc_id):
        raise HTTPException(status_code=400, detail="Invalid document ID.")
    if clean_alt_id and not re.fullmatch(r"[0-9A-Za-z_-]{4,96}", clean_alt_id):
        clean_alt_id = ""
    candidate_ids = [i for i in dict.fromkeys([clean_doc_id, clean_alt_id]) if i]
    candidate_types = list(dict.fromkeys([t for t in (file_type, "TEXT", "UPLOADED", "") if t is not None]))
    dl_headers = {
        "Referer": AJAX_HEADERS["Referer"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    }

    last_diag = ""
    for path in EP.get("download_paths", []):
        base_ep = f"{BASE_URL}/{path.lstrip('/')}"
        for cid in candidate_ids:
            for ftype in candidate_types:
                # Try %20-encoded URL first (matches browser link behavior for spaces in filenames),
                # then fall back to standard requests params (+ encoding).
                url_pct20 = (
                    f"{base_ep}?id={quote(cid, safe='')}"
                    f"&type={quote(ftype, safe='')}"
                    f"&name={quote(name, safe='')}"
                )
                attempts = [
                    (url_pct20, None),
                    (base_ep, {"id": cid, "type": ftype, "name": name}),
                ]
                for target_url, qparams in attempts:
                    try:
                        r = session.get(
                            target_url,
                            params=qparams,
                            headers=dl_headers,
                            allow_redirects=True,
                            timeout=60,
                        )
                        ctype = (r.headers.get("Content-Type") or "").lower()
                        disp = (r.headers.get("Content-Disposition") or "").lower()
                        content = r.content or b""
                        is_bin = _looks_like_binary_doc(content)
                        is_error_page = (
                            not is_bin
                            and (
                                "text/html" in ctype
                                or "application/json" in ctype
                                or content.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))
                            )
                        )
                        if r.status_code == 200 and len(content) > 0 and (is_bin or "attachment" in disp or not is_error_page):
                            safe = re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", name).strip() or "file"
                            out_mime = "application/pdf" if content.startswith(b"%PDF") else (r.headers.get("Content-Type") or "application/octet-stream")
                            return Response(
                                content=content,
                                media_type=out_mime,
                                headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe)}"},
                            )
                        last_diag = f"{path} id={cid} type={ftype} status={r.status_code} ctype={ctype} len={len(content)}"
                    except requests.RequestException as ex:
                        last_diag = str(ex)
                        continue
    print(f"[Download failed] {last_diag}", flush=True)
    raise HTTPException(status_code=502, detail=f"Could not download attachment ({last_diag or 'upstream error'}).")


# --- SHARED NOTES & HELPER CREDITS ROUTES ---
@app.get("/api/notes")
def list_shared_notes(
    section: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(require_user),
):
    req_sec = (section or "").strip()
    if not req_sec or req_sec.upper() == "ALL":
        eff_sec = "ALL"
    else:
        eff_sec = normalize_section(req_sec)

    user_sec = normalize_section(user.get("section") or "I")
    notes = _read_json(SHARED_NOTES_FILE, [])
    _, helper_by_prn = compute_helper_rankings(None)
    my_prn = str(user["prn"]).strip()

    section_counts: Dict[str, int] = {}
    for n_all in notes:
        sn = normalize_section(n_all.get("section") or "I")
        section_counts[sn] = section_counts.get(sn, 0) + 1

    result = []
    for n in notes:
        n_sec = normalize_section(n.get("section") or "I")
        if eff_sec != "ALL" and n_sec != eff_sec:
            continue
        up_prn = str(n.get("uploaderPrn") or "").strip()
        h = helper_by_prn.get(up_prn, {})
        dls = n.get("downloads") or []
        is_owner = (up_prn == my_prn)
        is_sec_mod = (user["role"] == "admin") or (user["role"] == "cr" and n_sec == user_sec)
        already_dl = any(str(d.get("prn") or "").strip() == my_prn for d in dls)
        n_files = _normalize_note_files(n)
        s_tags = _normalize_note_subjects(n)
        cats = _normalize_note_categories(n)
        total_size = sum(int(f.get("fileSize") or 0) for f in n_files)
        result.append({
            "id": n["id"],
            "section": n_sec,
            "title": n.get("title") or "Shared Note",
            "subject": ", ".join(t["short"] for t in s_tags),
            "subjects": [t["code"] for t in s_tags],
            "subjectTags": s_tags,
            "category": cats[0],
            "categories": cats,
            "notes": n.get("notes") or "",
            "fileName": n_files[0]["fileName"],
            "fileSize": total_size,
            "filesCount": len(n_files),
            "files": [
                {
                    "index": f["index"],
                    "fileName": f["fileName"],
                    "fileSize": f["fileSize"],
                    "mimeType": f["mimeType"],
                }
                for f in n_files
            ],
            "uploaderPrn": up_prn,
            "uploaderName": n.get("uploaderName") or up_prn,
            "uploaderAvatar": _avatar_ref(up_prn, n.get("uploaderAvatar") or ""),
            "uploaderBioTitle": h.get("bioTitle") or "Contributor",
            "uploaderCredits": int(h.get("credits", 0)),
            "createdAt": n.get("createdAt") or "",
            "downloadCount": len(dls),
            "isOwner": is_owner,
            "canDelete": is_owner or is_sec_mod,
            "alreadyDownloaded": already_dl,
            "downloaders": dls if (is_owner or is_sec_mod) else [],
        })
    return {
        "section": eff_sec,
        "userSection": user_sec,
        "sections": load_whitelist().get("sections", []),
        "sectionCounts": section_counts,
        "totalAll": len(notes),
        "maxFilesPerNote": MAX_FILES_PER_NOTE,
        "maxFileMb": MAX_DIRECT_FILE_BYTES // (1024 * 1024) if _gdrive_enabled() else MAX_PROXY_FILE_BYTES // (1024 * 1024),
        "subjects": DEFAULT_SUBJECTS,
        "categories": ALLOWED_NOTE_CATEGORIES,
        "notes": result,
    }


def _save_note_record(
    user: Dict[str, Any],
    title: str,
    subjects_codes: List[str],
    categories_list: List[str],
    notes_desc: str,
    attached_files: List[Dict[str, Any]],
) -> str:
    note_id = uuid.uuid4().hex[:10]
    first = attached_files[0]
    up_prn = str(user["prn"]).strip()
    total_size = sum(int(f.get("fileSize") or 0) for f in attached_files)
    s_tags = [_subject_tag_obj(c) for c in subjects_codes]
    subj_summary = ", ".join(t["short"] for t in s_tags)[:120] or "ALL SUBJECTS"
    item = {
        "id": note_id,
        "section": normalize_section(user["section"]),
        "title": (title.strip() or first["fileName"])[:140],
        "subject": subj_summary,
        "subjects": [t["code"] for t in s_tags],
        "category": categories_list[0][:40],
        "categories": categories_list,
        "notes": notes_desc.strip()[:600],
        # Top-level legacy fields mirror file #1 for 100% backward compatibility
        "fileName": first["fileName"],
        "storedName": first.get("storedName", ""),
        "driveFileId": first.get("driveFileId", ""),
        "driveDownloadUrl": first.get("driveDownloadUrl", ""),
        "driveViewUrl": first.get("driveViewUrl", ""),
        "mimeType": first.get("mimeType") or "application/octet-stream",
        "fileSize": total_size,
        "files": attached_files,
        "uploaderPrn": up_prn,
        "uploaderName": user["name"],
        "uploaderAvatar": _avatar_ref(up_prn, user.get("avatarUrl") or "", signed=False),
        "createdAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
        "downloads": [],
    }
    with _DATA_LOCK:
        notes_list = _read_json(SHARED_NOTES_FILE, [])
        notes_list.insert(0, item)
        _write_json(SHARED_NOTES_FILE, notes_list)
    return note_id


@app.post("/api/notes/upload-init")
def init_direct_note_upload(
    req: NoteUploadInitReq,
    request: Request,
    user: Dict[str, Any] = Depends(require_user),
):
    """Step 1 of Direct Browser -> Google Drive Resumable Multi-File Upload (up to 100 MB per file, 10 files per post)."""
    _check_upload_rate_limit(user["prn"], is_admin=(user["role"] == "admin"))
    if not req.files:
        raise HTTPException(status_code=400, detail="Select at least one file to upload.")
    if len(req.files) > MAX_FILES_PER_NOTE:
        raise HTTPException(status_code=400, detail=f"You can attach up to {MAX_FILES_PER_NOTE} files in one post.")

    valid_subjects = _validate_note_subjects(req.subjects, req.subject)
    valid_categories = _validate_note_categories(req.categories, req.category)

    # Validate every file's extension, size, and magic header bytes BEFORE touching Google Drive
    validated: List[Dict[str, Any]] = []
    for idx, f in enumerate(req.files):
        f_size = int(f.fileSize or 0)
        if f_size <= 0:
            raise HTTPException(status_code=400, detail=f"File '{f.fileName}' is empty.")
        if f_size > MAX_DIRECT_FILE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"'{f.fileName}' exceeds the {MAX_DIRECT_FILE_BYTES // (1024 * 1024)} MB per-file limit.",
            )
        head_raw = (f.headBase64 or "").strip()
        try:
            head_bytes = base64.b64decode(head_raw) if head_raw else b""
        except Exception:
            raise HTTPException(status_code=400, detail=f"Invalid header data for '{f.fileName}'.")
        safe_name = _validate_note_upload(f.fileName, head_bytes)
        validated.append({
            "index": idx,
            "fileName": safe_name,
            "mimeType": (f.mimeType or "application/octet-stream").strip()[:120],
            "fileSize": f_size,
        })

    if not _gdrive_enabled():
        return {"mode": "proxy", "maxProxyBytes": MAX_PROXY_FILE_BYTES}

    # Resolve trusted browser Origin so Google Drive returns proper CORS headers on PUT
    req_origin = (request.headers.get("origin") or "").strip().rstrip("/")
    allowed_origins = set(_build_allowed_origins())
    if req_origin not in allowed_origins:
        p = urlparse(req_origin)
        if p.hostname not in ("localhost", "127.0.0.1"):
            req_origin = "https://ashfire.onrender.com"

    batch_prefix = uuid.uuid4().hex[:8]
    uploads_out: List[Dict[str, Any]] = []
    for f in validated:
        stored_name = f"{batch_prefix}_{f['index']}_{f['fileName']}"
        upload_url = _gdrive_init_resumable(stored_name, f["mimeType"], f["fileSize"], req_origin)
        if not upload_url:
            # Apps Script has not been upgraded to gdrive_bridge_v2.gs yet — cleanly signal proxy mode
            return {
                "mode": "proxy",
                "maxProxyBytes": MAX_PROXY_FILE_BYTES,
                "reason": "Direct-to-Drive bridge v2 is not active yet.",
            }
        f["storedName"] = stored_name
        uploads_out.append({
            "index": f["index"],
            "fileName": f["fileName"],
            "mimeType": f["mimeType"],
            "fileSize": f["fileSize"],
            "uploadUrl": upload_url,
        })

    upload_token = secrets.token_urlsafe(24)
    now = time.time()
    with _DATA_LOCK:
        for k in [k for k, v in list(_PENDING_NOTE_UPLOADS.items()) if float(v.get("expires", 0) or 0) < now]:
            _PENDING_NOTE_UPLOADS.pop(k, None)
        _PENDING_NOTE_UPLOADS[upload_token] = {
            "prn": str(user["prn"]).strip(),
            "title": req.title,
            "subjects": valid_subjects,
            "categories": valid_categories,
            "notes": req.notes,
            "files": validated,
            "expires": now + 1800.0,
        }

    return {
        "mode": "direct",
        "uploadToken": upload_token,
        "uploads": uploads_out,
    }


@app.post("/api/notes/upload-finalize")
def finalize_direct_note_upload(
    req: NoteUploadFinalizeReq,
    user: Dict[str, Any] = Depends(require_user),
):
    """Step 2 of Direct Browser -> Google Drive Upload: verify ticket, set Drive sharing, save bundled post."""
    now = time.time()
    with _DATA_LOCK:
        pending = _PENDING_NOTE_UPLOADS.pop(req.uploadToken.strip(), None)
    if not pending or float(pending.get("expires", 0) or 0) < now:
        raise HTTPException(status_code=400, detail="Upload session expired. Please try uploading again.")
    if str(pending.get("prn") or "") != str(user["prn"]).strip():
        raise HTTPException(status_code=403, detail="Upload session belongs to another user.")

    expected_files = pending.get("files") or []
    by_idx = {int(f["index"]): f for f in expected_files}
    if len(req.uploadedFiles) != len(expected_files):
        raise HTTPException(status_code=400, detail="Not all files finished uploading.")

    drive_ids: List[str] = []
    ordered_refs = sorted(req.uploadedFiles, key=lambda x: int(x.index))
    for ref in ordered_refs:
        if int(ref.index) not in by_idx:
            raise HTTPException(status_code=400, detail="Invalid file index in upload finalize.")
        fid = ref.driveFileId.strip()
        if not re.fullmatch(r"[0-9A-Za-z_-]{10,120}", fid):
            raise HTTPException(status_code=400, detail="Invalid Google Drive file ID.")
        drive_ids.append(fid)

    shared_map = _gdrive_share_files(drive_ids)
    attached_files: List[Dict[str, Any]] = []
    for ref in ordered_refs:
        meta = by_idx[int(ref.index)]
        fid = ref.driveFileId.strip()
        sh = shared_map.get(fid, {})
        attached_files.append({
            "id": uuid.uuid4().hex[:10],
            "fileName": meta["fileName"],
            "storedName": meta.get("storedName", meta["fileName"]),
            "driveFileId": fid,
            "driveDownloadUrl": str(sh.get("downloadUrl") or f"https://drive.google.com/uc?export=download&id={fid}"),
            "driveViewUrl": str(sh.get("viewUrl") or f"https://drive.google.com/file/d/{fid}/view"),
            "mimeType": meta["mimeType"],
            "fileSize": int(sh.get("fileSize") or meta["fileSize"] or 0),
        })

    note_id = _save_note_record(
        user,
        pending["title"],
        pending["subjects"],
        pending["categories"],
        pending["notes"],
        attached_files,
    )
    return {"ok": True, "id": note_id, "filesCount": len(attached_files)}


@app.post("/api/notes/upload-bundle")
def upload_shared_note_bundle_proxy(
    req: NoteBundleProxyReq,
    user: Dict[str, Any] = Depends(require_user),
):
    """Multi-file proxy fallback (up to 15 MB/file) used automatically if Apps Script v2 isn't deployed yet."""
    _check_upload_rate_limit(user["prn"], is_admin=(user["role"] == "admin"))
    if not req.files:
        raise HTTPException(status_code=400, detail="Select at least one file to upload.")
    if len(req.files) > MAX_FILES_PER_NOTE:
        raise HTTPException(status_code=400, detail=f"You can attach up to {MAX_FILES_PER_NOTE} files in one post.")

    valid_subjects = _validate_note_subjects(req.subjects, req.subject)
    valid_categories = _validate_note_categories(req.categories, req.category)

    attached_files: List[Dict[str, Any]] = []
    batch_id = uuid.uuid4().hex[:8]
    for idx, f in enumerate(req.files):
        raw_b64 = f.dataBase64.strip()
        if "," in raw_b64 and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        if len(raw_b64) > 21_500_000:
            raise HTTPException(
                status_code=413,
                detail=f"'{f.fileName}' exceeds the 15 MB proxy limit. Deploy gdrive_bridge_v2.gs in Apps Script to unlock 100 MB direct uploads.",
            )
        try:
            file_bytes = base64.b64decode(raw_b64)
        except Exception:
            raise HTTPException(status_code=400, detail=f"Invalid file data for '{f.fileName}'.")

        file_size = len(file_bytes)
        if file_size == 0:
            raise HTTPException(status_code=400, detail=f"File '{f.fileName}' is empty.")
        if file_size > MAX_PROXY_FILE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"'{f.fileName}' exceeds the 15 MB proxy limit. Deploy gdrive_bridge_v2.gs in Apps Script to unlock 100 MB direct uploads.",
            )

        safe_name = _validate_note_upload(f.fileName, file_bytes)
        stored_name = f"{batch_id}_{idx}_{safe_name}"
        drive_meta: Dict[str, str] = {}
        if _gdrive_enabled():
            del file_bytes
            drive_meta = _gdrive_upload(stored_name, f.mimeType or "application/octet-stream", raw_b64)
        else:
            (UPLOADS_DIR / stored_name).write_bytes(file_bytes)
            _sb_storage_upload(stored_name, file_bytes, f.mimeType or "application/octet-stream")
            del file_bytes

        attached_files.append({
            "id": uuid.uuid4().hex[:10],
            "fileName": safe_name,
            "storedName": stored_name,
            "driveFileId": drive_meta.get("driveFileId", ""),
            "driveDownloadUrl": drive_meta.get("driveDownloadUrl", ""),
            "driveViewUrl": drive_meta.get("driveViewUrl", ""),
            "mimeType": f.mimeType or "application/octet-stream",
            "fileSize": file_size,
        })

    note_id = _save_note_record(user, req.title, valid_subjects, valid_categories, req.notes, attached_files)
    return {"ok": True, "id": note_id, "filesCount": len(attached_files)}


@app.post("/api/notes/upload")
def upload_shared_note(req: NoteUploadReq, user: Dict[str, Any] = Depends(require_user)):
    """Legacy single-file endpoint kept for backward compatibility."""
    bundle_req = NoteBundleProxyReq(
        title=req.title,
        subject=req.subject,
        subjects=req.subjects,
        category=req.category,
        categories=req.categories,
        notes=req.notes,
        files=[NoteProxyFileItem(fileName=req.fileName, mimeType=req.mimeType, dataBase64=req.dataBase64)],
    )
    return upload_shared_note_bundle_proxy(bundle_req, user)


@app.get("/api/notes/download/{note_id}")
def download_shared_note(
    note_id: str,
    mode: str = Query(default=""),
    fileIndex: int = Query(default=0),
    user: Dict[str, Any] = Depends(require_user),
):
    notes = _read_json(SHARED_NOTES_FILE, [])
    target = next((n for n in notes if n.get("id") == note_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Shared file not found.")

    n_files = _normalize_note_files(target)
    if fileIndex < 0 or fileIndex >= len(n_files):
        raise HTTPException(status_code=404, detail="Requested attachment index not found.")
    file_entry = n_files[fileIndex]

    drive_url = str(file_entry.get("driveDownloadUrl") or "").strip()
    if not drive_url and file_entry.get("driveFileId"):
        drive_url = f"https://drive.google.com/uc?export=download&id={file_entry['driveFileId']}"

    my_prn = str(user["prn"]).strip()
    up_prn = str(target.get("uploaderPrn") or "").strip()
    awarded = False

    def _award_credit():
        nonlocal awarded
        if my_prn and up_prn and my_prn != up_prn:
            with _DATA_LOCK:
                fresh_notes = _read_json(SHARED_NOTES_FILE, [])
                fresh_target = next((n for n in fresh_notes if n.get("id") == note_id), None)
                if not fresh_target:
                    return
                dls = fresh_target.setdefault("downloads", [])
                if not any(str(d.get("prn") or "").strip() == my_prn for d in dls):
                    dls.append({
                        "prn": my_prn,
                        "name": user["name"],
                        "downloadedAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
                    })
                    _write_json(SHARED_NOTES_FILE, fresh_notes)

                    credits_db = _read_json(HELPER_CREDITS_FILE, {})
                    credits_db[up_prn] = int(credits_db.get(up_prn, 0) or 0) + 5
                    _write_json(HELPER_CREDITS_FILE, credits_db)
                    awarded = True

    if drive_url:
        _award_credit()
        if mode == "link":
            return {"driveUrl": drive_url, "awarded": awarded}
        return Response(
            status_code=302,
            headers={
                "Location": drive_url,
                "X-Helper-Credit-Awarded": "5" if awarded else "0",
            },
        )

    stored_name = file_entry.get("storedName", "")
    fpath = UPLOADS_DIR / stored_name
    if not fpath.exists() and stored_name:
        remote_bytes = _sb_storage_download(stored_name)
        if remote_bytes:
            try:
                fpath.write_bytes(remote_bytes)
            except Exception:
                pass
    if not fpath.exists():
        raise HTTPException(status_code=404, detail="File missing on server.")

    _award_credit()
    safe = re.sub(r'[\x00-\x1f\\/:*?"<>|]', "_", file_entry.get("fileName") or "file").strip() or "file"
    return Response(
        content=fpath.read_bytes(),
        media_type=file_entry.get("mimeType") or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe)}",
            "X-Helper-Credit-Awarded": "5" if awarded else "0",
        },
    )


@app.delete("/api/notes/{note_id}")
def delete_shared_note(note_id: str, user: Dict[str, Any] = Depends(require_user)):
    with _DATA_LOCK:
        notes = _read_json(SHARED_NOTES_FILE, [])
        target = next((n for n in notes if n.get("id") == note_id), None)
        if not target:
            raise HTTPException(status_code=404, detail="Not found.")
        n_sec = normalize_section(target.get("section") or "I")
        is_owner = str(target.get("uploaderPrn") or "").strip() == str(user["prn"]).strip()
        is_sec_cr = user["role"] == "cr" and n_sec == normalize_section(user["section"])
        if not is_owner and not is_sec_cr and user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Only the uploader, section CR, or Admin can delete this.")
        n_files = _normalize_note_files(target)
        notes = [n for n in notes if n.get("id") != note_id]
        _write_json(SHARED_NOTES_FILE, notes)

    for f in n_files:
        stored_name = f.get("storedName", "")
        fpath = UPLOADS_DIR / stored_name
        if stored_name and fpath.exists():
            try:
                fpath.unlink()
            except Exception:
                pass
        drive_fid = str(f.get("driveFileId") or "").strip()
        if drive_fid:
            threading.Thread(target=_gdrive_delete, args=(drive_fid,), daemon=True).start()
        elif stored_name:
            threading.Thread(target=_sb_storage_delete, args=(stored_name,), daemon=True).start()
    return {"ok": True}


# --- CR & ADMIN ROUTES ---
@app.post("/api/cr/announcements")
def create_announcement(req: AnnouncementReq, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    target_sec = (
        ("ALL" if (req.section or "").strip().upper() == "ALL" else normalize_section(req.section))
        if user["role"] == "admin" and req.section
        else normalize_section(user["section"])
    )
    items = _read_json(ANNOUNCEMENTS_FILE, [])
    now_ist = datetime.now(IST)
    raw_ev = (req.eventDate or "").strip()
    raw_ev_time = (req.eventTime or "").strip()
    ev_iso = ""
    ev_label = ""
    ev_time_iso = ""
    ev_time_label = ""
    ev_ts = None

    dt_ev_base = None
    if raw_ev:
        try:
            dt_ev_base = datetime.strptime(raw_ev[:10], "%Y-%m-%d")
            ev_iso = dt_ev_base.strftime("%Y-%m-%d")
            ev_label = dt_ev_base.strftime("%d %b %Y")
        except Exception:
            ev_label = raw_ev
    else:
        dt_ev_base = now_ist.replace(tzinfo=None)
        ev_iso = now_ist.strftime("%Y-%m-%d")
        ev_label = now_ist.strftime("%d %b %Y")

    if raw_ev_time and dt_ev_base:
        for tfmt in ("%H:%M", "%H:%M:%S"):
            try:
                t_parsed = datetime.strptime(raw_ev_time[:8], tfmt)
                dt_full = dt_ev_base.replace(hour=t_parsed.hour, minute=t_parsed.minute, second=0, tzinfo=IST)
                ev_time_iso = dt_full.strftime("%H:%M")
                ev_time_label = dt_full.strftime("%I:%M %p")
                ev_ts = int(dt_full.timestamp() * 1000)
                break
            except ValueError:
                continue
    elif dt_ev_base:
        dt_full = dt_ev_base.replace(hour=12, minute=0, second=0, tzinfo=IST)
        ev_ts = int(dt_full.timestamp() * 1000)

    raw_dl = (req.deadline or "").strip()
    dl_label = ""
    dl_ts = None
    dl_iso = ""
    if raw_dl:
        dt_dl = None
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw_dl[:19], fmt)
                if fmt == "%Y-%m-%d":
                    parsed = parsed.replace(hour=23, minute=59, second=59)
                dt_dl = parsed.replace(tzinfo=IST)
                break
            except ValueError:
                continue
        if not dt_dl:
            dt_dl = _parse_date_text(raw_dl)
        if dt_dl:
            dl_label = dt_dl.strftime("%d %b %Y, %I:%M %p")
            dl_ts = int(dt_dl.timestamp() * 1000)
            dl_iso = dt_dl.isoformat()

    item = {
        "id": uuid.uuid4().hex[:8],
        "section": target_sec,
        "title": req.title.strip()[:140],
        "message": req.message.strip()[:1500],
        "priority": req.priority,
        "eventDate": ev_label,
        "eventDateIso": ev_iso,
        "eventTime": ev_time_label,
        "eventTimeIso": ev_time_iso,
        "eventTs": ev_ts,
        "deadlineDate": dl_label,
        "deadlineTs": dl_ts,
        "deadlineIso": dl_iso,
        "author": user["name"],
        "role": user["role"].upper(),
        "createdAt": now_ist.strftime("%d %b %Y, %I:%M %p"),
        "createdAtIso": now_ist.isoformat(),
    }
    with _DATA_LOCK:
        items = _read_json(ANNOUNCEMENTS_FILE, [])
        items.insert(0, item)
        items = items[:120]
        _write_json(ANNOUNCEMENTS_FILE, items)
    broadcast_announcement_event(item)
    return {"ok": True, "item": item, "announcements": _filter_by_section(items, user["section"]) if user["role"] != "admin" else items}


@app.delete("/api/cr/announcements/{item_id}")
def delete_announcement(item_id: str, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    with _DATA_LOCK:
        items = _read_json(ANNOUNCEMENTS_FILE, [])
        target = next((i for i in items if i.get("id") == item_id), None)
        if target and user["role"] != "admin" and normalize_section(target.get("section") or "I") != normalize_section(user["section"]):
            raise HTTPException(status_code=403, detail="You can only delete announcements in your own section.")
        items = [i for i in items if i.get("id") != item_id]
        _write_json(ANNOUNCEMENTS_FILE, items)
    return {"ok": True, "announcements": items}


def _validate_optional_http_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Resource URL must start with http:// or https://")
    return url


@app.post("/api/cr/assignments")
def create_cr_assignment(req: CrAssignmentReq, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    safe_url = _validate_optional_http_url(req.downloadUrl)
    target_sec = (
        ("ALL" if (req.section or "").strip().upper() == "ALL" else normalize_section(req.section))
        if user["role"] == "admin" and req.section
        else normalize_section(user["section"])
    )
    raw_due = req.dueDate.strip()
    due_label = raw_due
    due_ts = None
    due_iso = ""
    if raw_due:
        dt_due = None
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw_due[:19], fmt)
                if fmt == "%Y-%m-%d":
                    parsed = parsed.replace(hour=23, minute=59, second=59)
                dt_due = parsed.replace(tzinfo=IST)
                break
            except ValueError:
                continue
        if not dt_due:
            dt_due = _parse_date_text(raw_due)
        if dt_due:
            due_label = dt_due.strftime("%d %b %Y, %I:%M %p")
            due_ts = int(dt_due.timestamp() * 1000)
            due_iso = dt_due.isoformat()

    item = {
        "id": uuid.uuid4().hex[:8],
        "section": target_sec,
        "title": req.title.strip()[:140],
        "subject": req.subject.strip()[:120],
        "dueDate": due_label,
        "dueTs": due_ts,
        "dueIso": due_iso,
        "downloadUrl": safe_url[:1000],
        "notes": req.notes.strip()[:800],
        "postedBy": user["name"],
        "createdAt": datetime.now(IST).strftime("%d %b %Y, %I:%M %p"),
    }
    with _DATA_LOCK:
        items = _read_json(CR_ASSIGNMENTS_FILE, [])
        items.insert(0, item)
        items = items[:150]
        _write_json(CR_ASSIGNMENTS_FILE, items)
    broadcast_assignment_event(item)
    return {"ok": True, "item": item, "crAssignments": _filter_by_section(items, user["section"]) if user["role"] != "admin" else items}


@app.delete("/api/cr/assignments/{item_id}")
def delete_cr_assignment(item_id: str, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    with _DATA_LOCK:
        items = _read_json(CR_ASSIGNMENTS_FILE, [])
        target = next((i for i in items if i.get("id") == item_id), None)
        if target and user["role"] != "admin" and normalize_section(target.get("section") or "I") != normalize_section(user["section"]):
            raise HTTPException(status_code=403, detail="You can only delete assignments in your own section.")
        items = [i for i in items if i.get("id") != item_id]
        _write_json(CR_ASSIGNMENTS_FILE, items)
    return {"ok": True, "crAssignments": items}


@app.get("/api/cr/whitelist")
def get_whitelist(
    section: Optional[str] = Query(default=None),
    user: Dict[str, Any] = Depends(require_cr_or_admin),
):
    wl = load_whitelist()
    eff_sec = _effective_section(user, section)
    students = wl.get("students", [])
    if eff_sec != "ALL":
        students = [s for s in students if normalize_section(s.get("section") or "I") == eff_sec]
    return {"section": eff_sec, "sections": wl.get("sections", []), "students": students}


@app.post("/api/cr/whitelist")
def add_to_whitelist(req: WhitelistAddReq, user: Dict[str, Any] = Depends(require_cr_or_admin)):
    prn = req.prn.strip()
    email = req.email.strip().lower()
    name = req.name.strip() or prn or email
    roll_no = req.rollNo.strip()
    target_sec = (
        normalize_section(req.section)
        if user["role"] == "admin" and req.section
        else normalize_section(user["section"])
    )
    if not prn and not email:
        raise HTTPException(status_code=400, detail="Provide at least a Student PRN or Email.")
    with _DATA_LOCK:
        ov = _load_whitelist_overrides()
        # Un-remove if previously removed
        keys_low = {k for k in (prn.lower(), email) if k}
        ov["removed"] = [r for r in ov["removed"] if str(r or "").strip().lower() not in keys_low]
        wl = load_whitelist()
        exists = any(
            (prn and str(s.get("prn") or "").strip().lower() == prn.lower())
            or (email and str(s.get("email") or "").strip().lower() == email)
            for s in wl["students"]
        )
        if not exists:
            ov["added"] = [
                a for a in ov["added"]
                if not ((prn and str(a.get("prn") or "").strip().lower() == prn.lower())
                        or (email and str(a.get("email") or "").strip().lower() == email))
            ]
            ov["added"].append({
                "rollNo": roll_no,
                "prn": prn,
                "email": email,
                "name": name,
                "section": target_sec,
            })
        _write_json(WHITELIST_OVERRIDES_FILE, ov)
    return {"ok": True, "section": target_sec}


@app.delete("/api/cr/whitelist/{key}")
def remove_from_whitelist(key: str, user: Dict[str, Any] = Depends(require_admin)):
    k = key.strip().lower()
    if not k:
        raise HTTPException(status_code=400, detail="Missing student key.")
    with _DATA_LOCK:
        ov = _load_whitelist_overrides()
        # Find both PRN and email for the student so removing by either key blocks both
        wl = load_whitelist()
        keys_to_remove = {k}
        for s in wl["students"]:
            s_prn = str(s.get("prn") or "").strip().lower()
            s_email = str(s.get("email") or "").strip().lower()
            if s_prn == k or s_email == k:
                if s_prn:
                    keys_to_remove.add(s_prn)
                if s_email:
                    keys_to_remove.add(s_email)
        ov["added"] = [
            a for a in ov["added"]
            if str(a.get("prn") or "").strip().lower() not in keys_to_remove
            and str(a.get("email") or "").strip().lower() not in keys_to_remove
        ]
        existing_rem = {str(r or "").strip().lower() for r in ov["removed"]}
        for rk in keys_to_remove:
            if rk and rk not in existing_rem:
                ov["removed"].append(rk)
                existing_rem.add(rk)
        _write_json(WHITELIST_OVERRIDES_FILE, ov)
    return {"ok": True}


@app.get("/api/admin/overview")
def admin_overview(user: Dict[str, Any] = Depends(require_admin)):
    _ensure_portal_sessions_loaded()
    wl_data = load_whitelist()
    wl = wl_data.get("students", [])
    sections = wl_data.get("sections", [])
    lb = _read_json(LEADERBOARD_FILE, {})
    auth_db = _read_json(PORTAL_AUTH_FILE, {})
    legacy_sc = _read_json(SYNC_CACHE_FILE, {})
    sync_cache = {**(legacy_sc if isinstance(legacy_sc, dict) else {}), **_SYNC_MEM_CACHE}
    anns = _read_json(ANNOUNCEMENTS_FILE, [])
    asgns = _read_json(CR_ASSIGNMENTS_FILE, [])
    sec_crs = load_section_crs()
    helpers, helper_by_prn = compute_helper_rankings(None)

    active_devices_by_prn = _count_active_sessions_by_prn()

    wl_by_prn = {str(s.get("prn") or "").strip(): s for s in wl if s.get("prn")}

    # Merge PRNs from leaderboard_cache, portal_auth, sync_cache, and active sessions
    synced_prns = set()
    for d in (lb, auth_db, sync_cache):
        if isinstance(d, dict):
            for k in d.keys():
                ks = str(k or "").strip()
                if ks and ks != "-":
                    synced_prns.add(ks)
    synced_prns.update(active_devices_by_prn.keys())

    synced_list: List[Dict[str, Any]] = []
    for prn in synced_prns:
        lb_e = lb.get(prn, {}) if isinstance(lb, dict) else {}
        au_e = auth_db.get(prn, {}) if isinstance(auth_db, dict) else {}
        sc_e = sync_cache.get(prn, {}) if isinstance(sync_cache, dict) else {}
        wl_e = wl_by_prn.get(prn, {})

        sec = normalize_section(
            wl_e.get("section") or lb_e.get("section") or au_e.get("section")
            or (sc_e.get("profile") or {}).get("section") or "I"
        )
        raw_name = (
            lb_e.get("name") or (sc_e.get("profile") or {}).get("name")
            or au_e.get("name") or wl_e.get("name") or prn
        )
        disp_name = _resolve_display_name(raw_name, prn, wl_e.get("email", ""))
        ov = sc_e.get("overall") or {}
        att_pct = float(lb_e.get("attendancePct", ov.get("current_pct", 0)) or 0)
        present = int(lb_e.get("present", ov.get("present", 0)) or 0)
        conducted = int(lb_e.get("conducted", ov.get("conducted", 0)) or 0)
        marks_obt = float(lb_e.get("marksObtained", ov.get("marksObtained", 0)) or 0)
        marks_max = float(lb_e.get("marksMax", ov.get("marksEvaluatedMax") or ov.get("marksMax") or 0) or 0)
        marks_pct = float(lb_e.get("marksPct", (round((marks_obt / marks_max) * 100.0, 2) if marks_max > 0 else 0.0)) or 0)
        upd_ms = int(lb_e.get("updatedAt") or sc_e.get("syncedAtMs") or 0)
        upd_label = str(lb_e.get("updatedLabel") or sc_e.get("syncedAt") or au_e.get("updatedAt") or "Synced")
        courses_cnt = len(lb_e.get("subjects") or sc_e.get("courses") or [])

        synced_list.append({
            "prn": prn,
            "rollNo": str(wl_e.get("rollNo") or lb_e.get("rollNo") or au_e.get("rollNo") or ""),
            "email": str(wl_e.get("email") or au_e.get("email") or ""),
            "section": sec,
            "name": disp_name,
            "avatarUrl": _avatar_ref(prn, lb_e.get("avatarUrl") or ""),
            "attendancePct": round(att_pct, 2),
            "present": present,
            "conducted": conducted,
            "marksObtained": round(marks_obt, 2),
            "marksMax": round(marks_max, 2),
            "marksPct": round(marks_pct, 2),
            "coursesCount": courses_cnt,
            "activeDevices": active_devices_by_prn.get(prn, 0),
            "hasSteadyAuth": prn in auth_db if isinstance(auth_db, dict) else False,
            "updatedAt": upd_ms,
            "updatedLabel": upd_label,
        })

    synced_list.sort(key=lambda x: (x["updatedAt"], x["activeDevices"], x["name"].lower()), reverse=True)

    cr_prns_set = set()
    cr_emails_set = set()
    for crs in sec_crs.values():
        for c in crs:
            if c.get("prn"):
                cr_prns_set.add(str(c["prn"]).strip())
            if c.get("email"):
                cr_emails_set.add(str(c["email"]).strip().lower())

    students_enriched = [
        {
            **s,
            "section": normalize_section(s.get("section") or "I"),
            "helperCredits": int(helper_by_prn.get(str(s.get("prn") or "").strip(), {}).get("credits", 0)),
            "bioTitle": helper_by_prn.get(str(s.get("prn") or "").strip(), {}).get("bioTitle", ""),
            "isSynced": str(s.get("prn") or "").strip() in synced_prns,
            "activeDevices": active_devices_by_prn.get(str(s.get("prn") or "").strip(), 0),
            "isCr": (str(s.get("prn") or "").strip() in cr_prns_set) or (str(s.get("email") or "").strip().lower() in cr_emails_set),
        }
        for s in wl
    ]
    return {
        "whitelistCount": len(wl),
        "sectionsCount": len(sections),
        "sections": sections,
        "sectionCrs": sec_crs,
        "syncedStudentsCount": len(synced_list),
        "activeSessionsCount": sum(active_devices_by_prn.values()),
        "announcementsCount": len(anns),
        "crAssignmentsCount": len(asgns),
        "students": students_enriched,
        "helpers": helpers,
        "syncedStudents": synced_list,
        "announcements": anns,
        "crAssignments": asgns,
    }


@app.post("/api/admin/section-cr")
def admin_assign_section_cr(req: SectionCrReq, user: Dict[str, Any] = Depends(require_admin)):
    sec = normalize_section(req.section)
    prn = req.prn.strip()
    email = req.email.strip().lower()
    if not prn and not email:
        raise HTTPException(status_code=400, detail="Provide a Student PRN or Email.")
    rec = find_student_record(email, prn) or {}
    final_prn = prn or str(rec.get("prn") or "").strip()
    final_email = email or str(rec.get("email") or "").strip().lower()
    final_name = req.name.strip() or rec.get("name") or final_prn or final_email

    with _DATA_LOCK:
        sec_crs = load_section_crs()
        lst = sec_crs.setdefault(sec, [])
        exists = any(
            (final_prn and str(c.get("prn") or "").strip() == final_prn)
            or (final_email and str(c.get("email") or "").strip().lower() == final_email)
            for c in lst
        )
        if not exists:
            lst.append({"prn": final_prn, "email": final_email, "name": final_name})
            _write_json(SECTION_CRS_FILE, sec_crs)
    return {"ok": True, "section": sec, "sectionCrs": sec_crs}


@app.delete("/api/admin/section-cr/{section}/{key}")
def admin_remove_section_cr(section: str, key: str, user: Dict[str, Any] = Depends(require_admin)):
    sec = normalize_section(section)
    k = key.strip().lower()
    with _DATA_LOCK:
        sec_crs = load_section_crs()
        if sec in sec_crs:
            sec_crs[sec] = [
                c for c in sec_crs[sec]
                if str(c.get("prn") or "").strip().lower() != k and str(c.get("email") or "").strip().lower() != k
            ]
            if not sec_crs[sec]:
                sec_crs.pop(sec, None)
            _write_json(SECTION_CRS_FILE, sec_crs)
    return {"ok": True, "sectionCrs": sec_crs}


@app.post("/api/admin/credits/reset/{prn}")
def admin_reset_user_credits(prn: str, user: Dict[str, Any] = Depends(require_admin)):
    target_prn = prn.strip()
    if not target_prn:
        raise HTTPException(status_code=400, detail="PRN is required.")
    with _DATA_LOCK:
        credits_db = _read_json(HELPER_CREDITS_FILE, {})
        credits_db[target_prn] = 0
        _write_json(HELPER_CREDITS_FILE, credits_db)
    return {"ok": True, "prn": target_prn, "credits": 0}


@app.post("/api/admin/credits/reset-all")
def admin_reset_all_credits(user: Dict[str, Any] = Depends(require_admin)):
    with _DATA_LOCK:
        _write_json(HELPER_CREDITS_FILE, {})
    return {"ok": True}




# --- REAL-TIME NOTIFICATIONS (SSE + WEB PUSH) ROUTES ---
@app.post("/api/portal/sse-ticket")
def issue_sse_ticket(user: Dict[str, Any] = Depends(require_user)):
    now = time.time()
    ticket = secrets.token_urlsafe(24)
    with _SSE_LOCK:
        for k in [k for k, v in list(_SSE_TICKETS.items()) if v["expires"] < now]:
            _SSE_TICKETS.pop(k, None)
        _SSE_TICKETS[ticket] = {
            "prn": user["prn"],
            "section": normalize_section(user.get("section") or "I"),
            "role": user.get("role", "student"),
            "expires": now + 60.0,
        }
    return {"ticket": ticket, "expiresIn": 60}


@app.get("/api/portal/events")
async def portal_events_stream(ticket: str = Query(...)):
    now = time.time()
    with _SSE_LOCK:
        t_obj = _SSE_TICKETS.pop(ticket.strip(), None)
    if not t_obj or float(t_obj.get("expires", 0) or 0) < now:
        raise HTTPException(status_code=401, detail="Invalid or expired SSE ticket.")

    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=32)
    entry = {
        "prn": t_obj["prn"],
        "section": normalize_section(t_obj.get("section") or "I"),
        "role": t_obj.get("role", "student"),
        "loop": loop,
        "queue": q,
    }
    # Cap concurrent SSE streams per PRN (max 8) — evict oldest cleanly if exceeded
    with _SSE_LOCK:
        same_prn = [s for s in _SSE_SUBSCRIBERS if s.get("prn") == entry["prn"]]
        while len(same_prn) >= 8:
            oldest = same_prn.pop(0)
            if oldest in _SSE_SUBSCRIBERS:
                _SSE_SUBSCRIBERS.remove(oldest)
            try:
                oldest["loop"].call_soon_threadsafe(oldest["queue"].put_nowait, None)
            except Exception:
                pass
        _SSE_SUBSCRIBERS.append(entry)

    async def event_gen():
        try:
            yield "event: connected\ndata: {}\n\n"
            while True:
                try:
                    data = await asyncio.wait_for(q.get(), timeout=25.0)
                    if data is None:
                        break
                    ev_name = "announcement"
                    try:
                        parsed_ev = json.loads(data)
                        if parsed_ev.get("type") == "assignment":
                            ev_name = "assignment"
                    except Exception:
                        pass
                    yield f"event: {ev_name}\ndata: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with _SSE_LOCK:
                if entry in _SSE_SUBSCRIBERS:
                    _SSE_SUBSCRIBERS.remove(entry)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/push/vapid-key")
def get_vapid_public_key(user: Dict[str, Any] = Depends(require_user)):
    keys = _get_vapid_keys()
    return {
        "enabled": bool(keys),
        "publicKey": keys["publicKey"] if keys else "",
    }


@app.post("/api/push/subscribe")
def push_subscribe(req: PushSubReq, user: Dict[str, Any] = Depends(require_user)):
    ep = _validate_push_endpoint(str((req.subscription or {}).get("endpoint") or ""))
    with _DATA_LOCK:
        subs = _read_json(PUSH_SUBS_FILE, [])
        subs = [s for s in subs if (s.get("subscription") or {}).get("endpoint") != ep]
        subs.append({
            "prn": str(user["prn"]).strip(),
            "section": normalize_section(user["section"]),
            "subscription": req.subscription,
            "updatedAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
        })
        _write_json(PUSH_SUBS_FILE, subs)
    return {"ok": True}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(req: PushSubReq, user: Dict[str, Any] = Depends(require_user)):
    ep = str((req.subscription or {}).get("endpoint") or "").strip()
    with _DATA_LOCK:
        subs = _read_json(PUSH_SUBS_FILE, [])
        subs = [s for s in subs if (s.get("subscription") or {}).get("endpoint") != ep]
        _write_json(PUSH_SUBS_FILE, subs)
    return {"ok": True}


# --- FRIENDS & LIVE LECTURE ATTENDANCE (TICK / CROSS) ROUTES ---
@app.get("/api/friends")
def get_friends_hub(user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user["prn"]).strip()
    now_ist = datetime.now(IST)
    today_iso = now_ist.strftime("%Y-%m-%d")

    fdb = _load_friends_db()
    rsvp_all = _load_rsvp_db()
    rsvp_today = rsvp_all.get(today_iso, {}) if isinstance(rsvp_all, dict) else {}
    lb_all = _read_json(LEADERBOARD_FILE, {})
    profiles = load_user_profiles()
    _, helper_by_prn = compute_helper_rankings(None)
    cr_lookup = _build_cr_lookup()
    wl_by_prn = {
        str(s.get("prn") or "").strip(): s
        for s in load_whitelist().get("students", [])
        if str(s.get("prn") or "").strip()
    }

    friend_prns = [str(p).strip() for p in (fdb.get("friendships", {}).get(my_prn) or []) if str(p).strip() and str(p).strip() != my_prn]
    my_today, my_upcoming = _extract_student_lectures(my_prn, rsvp_today)

    friends_out = []
    friends_by_subj: Dict[str, List[Dict[str, Any]]] = {}

    for fprn in friend_prns:
        brief = _student_brief(fprn, lb_all, profiles, helper_by_prn, rec_override=wl_by_prn.get(fprn, {}), cr_lookup=cr_lookup)
        f_today, f_upcoming = _extract_student_lectures(fprn, rsvp_today)
        for lec in f_today:
            friends_by_subj.setdefault(lec["subjectCode"], []).append({
                "prn": fprn,
                "name": brief["name"],
                "avatarUrl": brief["avatarUrl"],
                "section": brief["section"],
                "status": lec["status"],
                "schedule": lec["schedule"],
            })
        friends_out.append({
            **brief,
            "hasLectureToday": len(f_today) > 0,
            "todayLectures": f_today,
            "upcomingLectures": f_upcoming[:6],
        })

    for lec in my_today:
        peers = friends_by_subj.get(lec["subjectCode"], [])
        lec["friendsComing"] = [p for p in peers if p["status"] == "coming"]
        lec["friendsSkipping"] = [p for p in peers if p["status"] == "skipping"]
        lec["friendsUndecided"] = [p for p in peers if not p["status"]]

    incoming = []
    outgoing = []
    for r in fdb.get("requests", []):
        f_prn = str(r.get("fromPrn") or "").strip()
        t_prn = str(r.get("toPrn") or "").strip()
        if t_prn == my_prn and f_prn:
            incoming.append({
                **_student_brief(f_prn, lb_all, profiles, helper_by_prn, rec_override=wl_by_prn.get(f_prn, {}), cr_lookup=cr_lookup),
                "createdAt": r.get("createdAt") or "",
            })
        elif f_prn == my_prn and t_prn:
            outgoing.append({
                **_student_brief(t_prn, lb_all, profiles, helper_by_prn, rec_override=wl_by_prn.get(t_prn, {}), cr_lookup=cr_lookup),
                "createdAt": r.get("createdAt") or "",
            })

    friends_out.sort(key=lambda x: (
        1 if any(l.get("status") for l in x["todayLectures"]) else 0,
        1 if x["hasLectureToday"] else 0,
        x["name"].lower(),
    ), reverse=True)

    return {
        "todayLabel": now_ist.strftime("%A, %d %b %Y"),
        "todayIso": today_iso,
        "myLecturesToday": my_today,
        "myUpcomingLectures": my_upcoming[:6],
        "friends": friends_out,
        "incomingRequests": incoming,
        "outgoingRequests": outgoing,
        "pendingCount": len(incoming),
    }


@app.get("/api/friends/discover")
def discover_students_for_friends(
    section: Optional[str] = Query(default="ALL"),
    q: Optional[str] = Query(default=""),
    user: Dict[str, Any] = Depends(require_user),
):
    my_prn = str(user["prn"]).strip()
    my_sec = normalize_section(user.get("section") or "I")
    wl_data = load_whitelist()
    students = wl_data.get("students", [])
    sections = wl_data.get("sections", [])
    fdb = _load_friends_db()
    lb_all = _read_json(LEADERBOARD_FILE, {})
    profiles = load_user_profiles()
    _, helper_by_prn = compute_helper_rankings(None)
    cr_lookup = _build_cr_lookup()

    # Precompute O(1) friendship relation sets once
    my_friends_set = {str(p).strip() for p in (fdb.get("friendships", {}).get(my_prn) or []) if str(p).strip()}
    outgoing_set = {
        str(r.get("toPrn") or "").strip()
        for r in fdb.get("requests", [])
        if str(r.get("fromPrn") or "").strip() == my_prn
    }
    incoming_set = {
        str(r.get("fromPrn") or "").strip()
        for r in fdb.get("requests", [])
        if str(r.get("toPrn") or "").strip() == my_prn
    }

    req_sec = (section or "ALL").strip()
    eff_sec = "ALL" if req_sec.upper() == "ALL" else normalize_section(req_sec)
    query = (q or "").strip().lower()

    section_counts: Dict[str, int] = {}
    seen_prns: set = set()
    results: List[Dict[str, Any]] = []

    def _add_candidate(prn_val: str, rec_obj: Dict[str, Any]):
        prn = str(prn_val or "").strip()
        if not prn or prn == "-" or prn == my_prn or prn in seen_prns:
            return
        seen_prns.add(prn)
        sec = normalize_section(rec_obj.get("section") or "I")
        section_counts[sec] = section_counts.get(sec, 0) + 1
        if eff_sec != "ALL" and sec != eff_sec:
            return
        brief = _student_brief(prn, lb_all, profiles, helper_by_prn, rec_override=rec_obj, cr_lookup=cr_lookup)
        if query:
            hay = f"{brief['name']} {prn} {brief['rollNo']} {sec} {brief['bio']}".lower()
            if query not in hay:
                return
        if prn in my_friends_set:
            f_st = "friends"
        elif prn in outgoing_set:
            f_st = "outgoing"
        elif prn in incoming_set:
            f_st = "incoming"
        else:
            f_st = "none"
        results.append({
            **brief,
            "friendStatus": f_st,
        })

    for s in students:
        _add_candidate(s.get("prn"), s)
    # Also include any synced student in leaderboard_cache missing from static whitelist
    if isinstance(lb_all, dict):
        for lb_prn, lb_entry in lb_all.items():
            if isinstance(lb_entry, dict):
                _add_candidate(lb_prn, lb_entry)

    results.sort(key=lambda x: (0 if x["section"] == my_sec else 1, x["name"].lower()))
    return {
        "section": eff_sec,
        "userSection": my_sec,
        "sections": sections,
        "sectionCounts": section_counts,
        "totalAll": len(seen_prns),
        "students": results[:200],
        "total": len(results),
    }


@app.post("/api/friends/request")
def send_friend_request(req: FriendTargetReq, user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user["prn"]).strip()
    target_prn = req.targetPrn.strip()
    if not target_prn or target_prn == my_prn:
        raise HTTPException(status_code=400, detail="Invalid student PRN.")
    if not find_student_record("", target_prn) and target_prn not in _read_json(LEADERBOARD_FILE, {}):
        raise HTTPException(status_code=404, detail="Student not found.")

    with _DATA_LOCK:
        db = _load_friends_db()
        rel = _friend_relation(db, my_prn, target_prn)
        if rel == "friends":
            return {"ok": True, "status": "friends"}
        if rel == "outgoing":
            return {"ok": True, "status": "outgoing"}
        if rel == "incoming":
            db["requests"] = [
                r for r in db["requests"]
                if not (str(r.get("fromPrn") or "").strip() == target_prn and str(r.get("toPrn") or "").strip() == my_prn)
            ]
            db["friendships"].setdefault(my_prn, [])
            db["friendships"].setdefault(target_prn, [])
            if target_prn not in db["friendships"][my_prn]:
                db["friendships"][my_prn].append(target_prn)
            if my_prn not in db["friendships"][target_prn]:
                db["friendships"][target_prn].append(my_prn)
            _save_friends_db(db)
            return {"ok": True, "status": "friends"}

        db["requests"].insert(0, {
            "fromPrn": my_prn,
            "toPrn": target_prn,
            "createdAt": datetime.now(IST).strftime("%d %b, %I:%M %p"),
        })
        _save_friends_db(db)
    return {"ok": True, "status": "outgoing"}


@app.post("/api/friends/respond")
def respond_friend_request(req: FriendRespondReq, user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user["prn"]).strip()
    from_prn = req.fromPrn.strip()
    action = req.action.strip().lower()
    if action not in ("accept", "decline"):
        raise HTTPException(status_code=400, detail="Action must be 'accept' or 'decline'.")

    with _DATA_LOCK:
        db = _load_friends_db()
        has_req = any(
            str(r.get("fromPrn") or "").strip() == from_prn and str(r.get("toPrn") or "").strip() == my_prn
            for r in db["requests"]
        )
        if not has_req:
            raise HTTPException(status_code=404, detail="Friend request not found.")
        db["requests"] = [
            r for r in db["requests"]
            if not (str(r.get("fromPrn") or "").strip() == from_prn and str(r.get("toPrn") or "").strip() == my_prn)
        ]
        if action == "accept":
            db["friendships"].setdefault(my_prn, [])
            db["friendships"].setdefault(from_prn, [])
            if from_prn not in db["friendships"][my_prn]:
                db["friendships"][my_prn].append(from_prn)
            if my_prn not in db["friendships"][from_prn]:
                db["friendships"][from_prn].append(my_prn)
        _save_friends_db(db)
    return {"ok": True, "status": "friends" if action == "accept" else "none"}


@app.post("/api/friends/cancel")
def cancel_friend_request(req: FriendTargetReq, user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user["prn"]).strip()
    target_prn = req.targetPrn.strip()
    with _DATA_LOCK:
        db = _load_friends_db()
        db["requests"] = [
            r for r in db["requests"]
            if not (str(r.get("fromPrn") or "").strip() == my_prn and str(r.get("toPrn") or "").strip() == target_prn)
        ]
        _save_friends_db(db)
    return {"ok": True, "status": "none"}


@app.delete("/api/friends/{target_prn}")
def remove_friend(target_prn: str, user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user["prn"]).strip()
    t_prn = target_prn.strip()
    with _DATA_LOCK:
        db = _load_friends_db()
        if my_prn in db["friendships"]:
            db["friendships"][my_prn] = [p for p in db["friendships"][my_prn] if str(p).strip() != t_prn]
        if t_prn in db["friendships"]:
            db["friendships"][t_prn] = [p for p in db["friendships"][t_prn] if str(p).strip() != my_prn]
        _save_friends_db(db)
    return {"ok": True, "status": "none"}


@app.post("/api/lectures/rsvp")
def set_lecture_rsvp(req: LectureRsvpReq, user: Dict[str, Any] = Depends(require_user)):
    my_prn = str(user["prn"]).strip()
    lkey = req.lectureKey.strip()
    st = req.status.strip().lower()
    if st not in ("coming", "skipping", "clear"):
        raise HTTPException(status_code=400, detail="Status must be 'coming', 'skipping', or 'clear'.")

    now_ist = datetime.now(IST)
    today_iso = now_ist.strftime("%Y-%m-%d")

    # Strictly enforce: user can ONLY mark Tick/Cross when they actually have this lecture scheduled today!
    today_lecs, _ = _extract_student_lectures(my_prn, None)
    matched = next((l for l in today_lecs if l["lectureKey"] == lkey), None)
    if not matched:
        raise HTTPException(
            status_code=400,
            detail="You can only mark Coming / Not Coming when you have this lecture scheduled today.",
        )

    with _DATA_LOCK:
        db = _prune_old_rsvps(_load_rsvp_db(), now_ist)
        day_map = db.setdefault(today_iso, {})
        user_map = day_map.setdefault(my_prn, {})
        if st == "clear":
            user_map.pop(lkey, None)
        else:
            user_map[lkey] = {
                "subjectCode": matched["subjectCode"],
                "subjectShort": matched["subjectShort"],
                "subjectName": matched["subjectName"],
                "schedule": matched["schedule"],
                "status": st,
                "updatedAt": now_ist.strftime("%I:%M %p"),
            }
        _write_json(LECTURE_RSVP_FILE, db)

    updated_today, _ = _extract_student_lectures(my_prn, db.get(today_iso, {}))
    return {"ok": True, "status": "" if st == "clear" else st, "todayLectures": updated_today}


# =====================================================================
# 7. MULTI-PAGE HTML & PWA STATIC ROUTES
# =====================================================================
def _serve(filename: str, media_type: str = "text/html") -> Response:
    p = ROOT_DIR / filename
    if not p.exists():
        return HTMLResponse(f"<h2>Missing {filename}</h2>", status_code=404, headers=NO_CACHE_HEADERS)
    return Response(content=p.read_text(encoding="utf-8"), media_type=media_type, headers=NO_CACHE_HEADERS)


@app.get("/health")
def health_check():
    return JSONResponse(content={"ok": True}, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
@app.get("/login", response_class=HTMLResponse)
def page_login(): return _serve("login.html")

@app.get("/dashboard", response_class=HTMLResponse)
def page_dashboard(): return _serve("dashboard.html")

@app.get("/attendance", response_class=HTMLResponse)
def page_attendance(): return _serve("attendance.html")

@app.get("/leaderboard", response_class=HTMLResponse)
def page_leaderboard(): return _serve("leaderboard.html")

@app.get("/notes", response_class=HTMLResponse)
def page_notes(): return _serve("notes.html")

@app.get("/people", response_class=HTMLResponse)
def page_people(): return _serve("people.html")

@app.get("/profile", response_class=HTMLResponse)
def page_profile(): return _serve("profile.html")

@app.get("/friends", response_class=HTMLResponse)
def page_friends(): return _serve("friends.html")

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

def _serve_asset(rel_path: str, media_type: str) -> Response:
    p = ROOT_DIR / rel_path
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"Missing {rel_path}")
    return Response(
        content=p.read_bytes(),
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )

@app.get("/sw.js")
def asset_sw(): return _serve("sw.js", "application/javascript")

@app.get("/logo.png")
def asset_logo(): return _serve_asset("assets/logo.png", "image/png")

@app.get("/icon-192.png")
def asset_icon_192(): return _serve_asset("assets/icon-192.png", "image/png")

@app.get("/icon-512.png")
def asset_icon_512(): return _serve_asset("assets/icon-512.png", "image/png")

@app.get("/apple-touch-icon.png")
def asset_apple_icon(): return _serve_asset("assets/apple-touch-icon.png", "image/png")

@app.get("/favicon.png")
def asset_favicon_png(): return _serve_asset("assets/favicon.png", "image/png")

@app.get("/favicon.ico")
def asset_favicon_ico(): return _serve_asset("assets/favicon.ico", "image/x-icon")


# =====================================================================
# 8. SERVER STARTUP, PORT FORWARDING & CROSS-PLATFORM NGROK WATCHDOG
# =====================================================================
def _start_android_dns_proxy() -> int:
    import socket
    import select
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(32)
    proxy_port = srv.getsockname()[1]

    def _pipe(a, b):
        try:
            while True:
                r, _, _ = select.select([a, b], [], [], 30)
                if not r:
                    break
                for s in r:
                    data = s.recv(8192)
                    if not data:
                        return
                    (b if s is a else a).sendall(data)
        except Exception:
            pass
        finally:
            try:
                a.close()
            except Exception:
                pass
            try:
                b.close()
            except Exception:
                pass

    def _handle(client):
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = client.recv(4096)
                if not chunk:
                    client.close()
                    return
                req += chunk
            first_line = req.split(b"\r\n", 1)[0].decode("latin1")
            parts = first_line.split()
            if len(parts) >= 2 and parts[0].upper() == "CONNECT":
                host, _, p_str = parts[1].partition(":")
                remote = socket.create_connection((host, int(p_str or 443)), timeout=15)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                _pipe(client, remote)
            elif len(parts) >= 2:
                from urllib.parse import urlsplit
                u = urlsplit(parts[1])
                host = u.hostname
                rport = u.port or 80
                remote = socket.create_connection((host, rport), timeout=15)
                path = (u.path or "/") + (f"?{u.query}" if u.query else "")
                rebuilt = f"{parts[0]} {path} HTTP/1.1\r\n".encode("latin1") + req.split(b"\r\n", 1)[1]
                remote.sendall(rebuilt)
                _pipe(client, remote)
        except Exception:
            try:
                client.close()
            except Exception:
                pass

    def _accept_loop():
        while True:
            try:
                c, _ = srv.accept()
                threading.Thread(target=_handle, args=(c,), daemon=True).start()
            except Exception:
                break

    threading.Thread(target=_accept_loop, daemon=True).start()
    return proxy_port


def _kill_existing_ngrok():
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/IM", "ngrok.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.run(
                ["pkill", "-f", "ngrok"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def _start_ngrok_watchdog(port: int, ngrok_token: str, static_domain: str):
    if not ngrok_token or not static_domain:
        print("[!] Ngrok token or static_domain missing in config.json — running local/port-forward only.", flush=True)
        return

    def _run():
        try:
            from pyngrok import conf, installer
            ngrok_bin = conf.get_default().ngrok_path
            if not os.path.exists(ngrok_bin):
                installer.install_ngrok(ngrok_bin)
        except Exception as e:
            print(f"[!] pyngrok not ready ({e}). Install with: pip install pyngrok", flush=True)
            return

        cfg_dir = Path.home() / ".config" / "ngrok"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = cfg_dir / "ngrok.yml"

        is_android = "ANDROID_ROOT" in os.environ or "ANDROID_DATA" in os.environ
        cfg_lines = [
            "version: '2'",
            f"authtoken: {ngrok_token}",
            "crl_noverify: true",
            "dns_resolver_ips:",
            "  - 8.8.8.8",
            "  - 1.1.1.1",
        ]
        if is_android:
            try:
                p_port = _start_android_dns_proxy()
                cfg_lines.append(f"proxy_url: http://127.0.0.1:{p_port}")
            except Exception:
                pass
        cfg_file.write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")

        _kill_existing_ngrok()
        time.sleep(0.5)

        flag_variants = [
            f"--url=https://{static_domain}",
            f"--domain={static_domain}",
            f"--hostname={static_domain}",
        ]
        variant_idx = 0

        while True:
            flag = flag_variants[variant_idx % len(flag_variants)]
            cmd = [ngrok_bin, "http", f"--config={cfg_file}", flag, f"http://127.0.0.1:{port}"]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                time.sleep(3)
                if proc.poll() is not None:
                    err_out = (proc.stderr.read() or "").strip()
                    print(f"[!] Ngrok exited ({flag}): {err_out[:240]}", flush=True)
                    variant_idx += 1
                    time.sleep(3)
                    continue

                print("============================================================")
                print(f"  LOCAL    : http://127.0.0.1:{port}/login")
                print(f"  LIVE URL : https://{static_domain}")
                print(f"  LOGIN    : https://{static_domain}/login")
                print(f"  CR PANEL : https://{static_domain}/cr")
                print(f"  ADMIN    : https://{static_domain}/admin")
                print("============================================================", flush=True)

                # Monitor until process exits, then auto-reconnect
                proc.wait()
                print("[!] Ngrok tunnel disconnected — reconnecting in 5s...", flush=True)
                time.sleep(5)
            except Exception as e:
                print(f"[!] Ngrok watchdog error: {e}", flush=True)
                time.sleep(6)

    threading.Thread(target=_run, daemon=True).start()


if __name__ == "__main__":
    load_whitelist()
    port = int(os.getenv("PORT", "8000"))
    if not os.getenv("RENDER"):
        NGROK_TOKEN = (os.getenv("NGROK_TOKEN") or CFG.get("ngrok_token") or "").strip()
        STATIC_DOMAIN = (os.getenv("NGROK_DOMAIN") or CFG.get("static_domain") or "").strip()
        if NGROK_TOKEN and STATIC_DOMAIN:
            _start_ngrok_watchdog(port, NGROK_TOKEN, STATIC_DOMAIN)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
