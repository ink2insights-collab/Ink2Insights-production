"""PostgreSQL integration service for Ink2Insights.
Provides authoritative PostgreSQL persistence for Staging (and future Production).

Enforces:
1. Strict database backend mode ('sqlite' vs 'postgresql').
2. NO silent fallback to SQLite when PostgreSQL is configured.
3. Decoupled paediatric and adult clinical record routing.
4. Student identity management and atomic duplicate screening prevention.
5. Multi-tenant Row Level Security (RLS) context establishment.
"""

import os
import re
import json
import time
import secrets
import logging
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timezone
import requests
try:
    from backend.services.supabase_service import mount_idempotent_retry_adapter
except ImportError:
    from services.supabase_service import mount_idempotent_retry_adapter

try:
    import psycopg2
    from psycopg2 import pool, extras
    PSYCOPG2_AVAILABLE = True
except ImportError:
    PSYCOPG2_AVAILABLE = False

logger = logging.getLogger("doc_scanner.postgres")

class DuplicateScreeningError(Exception):
    """Raised when a student has already been screened in the specified camp session."""
    pass

# Explicit schema columns for strict mapping and payload sanitation
TABLE_COLUMNS = {
    "communities": {
        'id', 'name', 'code', 'creator_name', 'creator_email', 'created_at', 'expires_at'
    },
    "doctors": {
        'id', 'auth_id', 'email', 'full_name', 'specialization', 'avatar_url',
        'phone', 'community_id', 'community_code', 'community_role', 'is_active',
        'pin_hash', 'pin_salt', 'created_at', 'updated_at'
    },
    "camps": {
        'id', 'name', 'date_str', 'expected_records', 'location', 'created_by',
        'community_id', 'target_group', 'camp_code', 'is_archived', 'created_at', 'updated_at'
    },
    "camp_members": {
        'id', 'camp_id', 'community_id', 'user_id', 'joined_via', 'joined_at', 'is_active'
    },
    "record_audit_log": {
        'id', 'record_id', 'org_id', 'user_id', 'user_role', 'action',
        'field_name', 'old_value', 'new_value', 'created_at'
    },
    "students": {
        'id', 'community_id', 'school_name', 'canonical_school_name', 'admission_id',
        'canonical_admission_id', 'full_name', 'canonical_name', 'dob', 'gender',
        'parent_guardian_name', 'emergency_contact_phone', 'address', 'created_at', 'updated_at'
    },
    "screening_events": {
        'id', 'camp_id', 'student_id', 'community_id', 'class_and_section', 'status', 'created_at'
    },
    "files": {
        'id', 'org_id', 'record_id', 'file_type', 'original_filename', 'storage_path', 'mime_type', 'file_size', 'created_at'
    },
    "records": {
        'id', 'camp_id', 'person_name', 'age', 'gender', 'height', 'weight',
        'blood_pressure', 'examination_details', 'referral_details', 'missing_fields',
        'uncertain_fields', 'extraction_notes', 'structured_record', 'status',
        'page1_preview', 'page2_preview', 'reviewer_notes', 'reviewed_by',
        'reviewed_at', 'scanned_by', 'community_id', 'target_group', 'is_paediatric',
        'paediatric_alerts', 'created_at', 'updated_at', 'edit_history', 'version',
        'confidence_scores', 'consent_given', 'consent_signature', 'locked_by',
        'locked_at', 'approved_by', 'approved_at', 'original_ai_extraction',
        'quality_warning_bypassed', 'quality_bypassed', 'template_id',
        'template_version', 'form_family'
    },
    "paediatric_records": {
        'id', 'camp_id', 'community_id', 'student_id', 'screening_event_id',
        'person_name', 'age', 'gender', 'height', 'weight', 'bmi', 'bmi_centile',
        'bmi_classification', 'blood_pressure', 'bp_percentile', 'bp_classification',
        'pulse', 'spinal_caliper_atr', 'head_circumference', 'muac', 'screening_type',
        'school_name', 'class_and_section', 'admission_id', 'moc_doc_id', 'dob',
        'blood_group', 'parent_guardian_name', 'emergency_contact_phone', 'address',
        'birth_history', 'milestones', 'immunization_status', 'dietary_habits',
        'known_allergies', 'vital_signs_status', 'gait_status', 'ears_hearing_status',
        'otoscopy_findings', 'oral_cavity_throat', 'lymph_nodes', 'systemic_findings',
        'vision_distant_right', 'vision_distant_left', 'color_vision',
        'squint_strabismus', 'dental_caries', 'malocclusion', 'oral_hygiene',
        'examination_details', 'referral_specialist', 'referral_reason',
        'referral_details', 'doctor_advice', 'paediatric_alerts', 'consent_given', 'consent_signature',
        'status', 'missing_fields', 'uncertain_fields', 'extraction_notes',
        'structured_record', 'page1_preview', 'page2_preview', 'reviewer_notes',
        'reviewed_by', 'reviewed_at', 'approved_by', 'approved_at', 'scanned_by',
        'edit_history', 'version', 'confidence_scores', 'locked_by', 'locked_at',
        'original_ai_extraction', 'quality_warning_bypassed', 'created_at',
        'updated_at', 'quality_bypassed', 'template_id', 'template_version', 'form_family'
    },
    "adult_records": {
        'id', 'camp_id', 'community_id', 'person_name', 'age', 'gender', 'height',
        'weight', 'blood_pressure', 'pulse', 'rbs', 'waist_circumference',
        'ecg_notes', 'echo_notes', 'examination_details', 'referral_details',
        'marital_status', 'parent_spouse_name', 'no_of_children', 'address',
        'mobile_number', 'blood_group', 'dob', 'admission_id', 'moc_doc_id',
        'school_college_name', 'staff_student_type', 'shift', 'year_of_study',
        'course_dept', 'section', 'medical_history', 'family_history',
        'vision_category', 'distant_vision_right', 'distant_vision_left',
        'dental_status', 'dental_abnormality', 'dental_advice', 'consent_given',
        'consent_signature', 'status', 'missing_fields', 'uncertain_fields',
        'extraction_notes', 'structured_record', 'page1_preview', 'page2_preview',
        'reviewer_notes', 'reviewed_by', 'reviewed_at', 'approved_by',
        'approved_at', 'scanned_by', 'edit_history', 'version', 'confidence_scores',
        'locked_by', 'locked_at', 'original_ai_extraction',
        'quality_warning_bypassed', 'created_at', 'updated_at', 'quality_bypassed',
        'template_id', 'template_version', 'form_family'
    }
}

JSON_FIELDS = {
    "missing_fields", "uncertain_fields", "structured_record",
    "paediatric_alerts", "original_ai_extraction",
    "edit_history", "confidence_scores"
}

BOOLEAN_FIELDS = {
    "quality_warning_bypassed", "quality_bypassed", "is_paediatric", "is_active", "consent_given"
}

INT_RECORD_FIELDS = {"age", "pulse", "no_of_children", "version"}
NUMERIC_RECORD_FIELDS = {
    "height", "weight", "bmi", "bmi_centile", "bp_percentile",
    "spinal_caliper_atr", "head_circumference", "muac", "rbs", "waist_circumference"
}
DATE_RECORD_FIELDS = {"dob"}
DOCTOR_FK_FIELDS = {"reviewed_by", "approved_by", "scanned_by"}


def _coerce_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(round(val))
    s = str(val).strip()
    if not s:
        return None
    m = re.search(r"-?\d+", s)
    return int(m.group(0)) if m else None


def _coerce_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _coerce_iso_date(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    max_yr = datetime.now(timezone.utc).year + 1
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.year < 1900 or dt.year > max_yr:
                return None
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _is_valid_uuid_str(val: Any) -> bool:
    if not val:
        return False
    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", str(val).strip()))


def sanitize_for_table(table_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize and format fields for the target PostgreSQL table."""
    valid_cols = TABLE_COLUMNS.get(table_name, set())
    is_record_table = table_name in ("records", "paediatric_records", "adult_records")
    sanitized: Dict[str, Any] = {}
    for k, v in payload.items():
        if valid_cols and k not in valid_cols:
            continue
        if k in BOOLEAN_FIELDS:
            if isinstance(v, list):
                v = bool(len(v) > 0)
            elif isinstance(v, (int, str)):
                v = v in (1, "1", "true", "True", True)
            elif v is not None:
                v = bool(v)
        elif k in JSON_FIELDS and isinstance(v, str):
            try:
                v = json.loads(v)
            except Exception:
                pass
        elif is_record_table and k in INT_RECORD_FIELDS:
            v = _coerce_int(v)
        elif is_record_table and k in NUMERIC_RECORD_FIELDS:
            v = _coerce_float(v)
        elif is_record_table and k in DATE_RECORD_FIELDS:
            v = _coerce_iso_date(v)
        elif is_record_table and k in DOCTOR_FK_FIELDS:
            if isinstance(v, str) and not v.strip():
                v = None
        elif is_record_table and k in ("community_id", "camp_id", "student_id", "screening_event_id") and v == "":
            v = None
        sanitized[k] = v
    return sanitized


def _hydrate_record(rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Parse JSON-serialized text columns (e.g. from legacy records table) into dicts/lists."""
    if not isinstance(rec, dict):
        return rec
    out = dict(rec)
    json_defaults: Dict[str, Any] = {
        "missing_fields": [],
        "uncertain_fields": [],
        "paediatric_alerts": [],
        "edit_history": [],
        "structured_record": {},
        "original_ai_extraction": {},
        "confidence_scores": {},
    }
    for key, default in json_defaults.items():
        val = out.get(key)
        if val is None:
            continue
        # Handle single- or double-encoded JSON strings
        for _ in range(2):
            if isinstance(val, str):
                stripped = val.strip()
                if not stripped:
                    val = list(default) if isinstance(default, list) else dict(default)
                    break
                try:
                    val = json.loads(stripped)
                except Exception:
                    val = list(default) if isinstance(default, list) else dict(default)
                    break
            else:
                break
        if isinstance(default, dict) and not isinstance(val, dict):
            val = dict(default)
        elif isinstance(default, list) and not isinstance(val, list):
            val = list(default)
        out[key] = val
    sr = out.get("structured_record")
    if isinstance(sr, dict) and isinstance(sr.get("paediatric_screening"), dict) and not out.get("paediatric_screening"):
        out["paediatric_screening"] = sr["paediatric_screening"]
    return out

class PostgresService:
    def __init__(self, url: Optional[str] = None, key: Optional[str] = None, db_url: Optional[str] = None):
        self.backend_mode = os.getenv("DATABASE_BACKEND", "sqlite").strip().lower()
        self.supabase_url = (url or os.getenv("SUPABASE_URL", "")).rstrip("/")
        self.supabase_key = key or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or os.getenv("SUPABASE_KEY", "")
        self.db_url = db_url or os.getenv("DATABASE_URL", "")
        
        self._session = requests.Session()
        mount_idempotent_retry_adapter(self._session, pool_connections=20, pool_maxsize=50)
        self._pg_pool = None
        self._cache_lock = threading.RLock()
        self._overall_stats_cache: Dict[str, Tuple[float, Dict[str, int]]] = {}
        self._worker_camps_cache: Dict[Tuple[str, str], Tuple[float, List[Dict[str, Any]]]] = {}
        self._async_emit_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pg-live-ev")
        
        if self.db_url and PSYCOPG2_AVAILABLE:
            try:
                self._pg_pool = pool.ThreadedConnectionPool(1, 10, self.db_url)
                logger.info("Direct PostgreSQL connection pool initialized.")
            except Exception as e:
                logger.warning("Could not initialize direct psycopg2 pool: %s", e)

    def _invalidate_read_caches(self, community_id: Optional[str] = None, user_id: Optional[str] = None) -> None:
        """Invalidate short-lived overall stats and worker camp membership caches."""
        lock = getattr(self, "_cache_lock", None)
        if lock is None:
            return
        with lock:
            stats_cache = getattr(self, "_overall_stats_cache", None)
            if stats_cache is not None:
                if community_id:
                    stats_cache.pop(str(community_id), None)
                    stats_cache.pop("__all__", None)
                else:
                    stats_cache.clear()
            worker_cache = getattr(self, "_worker_camps_cache", None)
            if worker_cache is not None:
                if user_id:
                    for key in [k for k in worker_cache if k[0] == str(user_id)]:
                        worker_cache.pop(key, None)
                else:
                    worker_cache.clear()

    def _emit_live_event_async(
        self,
        camp_id: Optional[str],
        community_id: Optional[str],
        event_type: str = "CAMP_DATA_UPDATED",
    ) -> None:
        """Dispatch non-critical camp live notification off the critical request thread in production."""
        if not camp_id or not community_id:
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            self.emit_camp_live_event(camp_id, community_id, event_type)
            return
        executor = getattr(self, "_async_emit_executor", None)
        if executor is None:
            self.emit_camp_live_event(camp_id, community_id, event_type)
            return
        try:
            executor.submit(self.emit_camp_live_event, camp_id, community_id, event_type)
        except Exception:
            pass

    def is_postgresql_mode(self) -> bool:
        """Return True if backend is explicitly configured for PostgreSQL."""
        mode = os.getenv("DATABASE_BACKEND", self.backend_mode).strip().lower()
        return mode in ("postgresql", "postgres")

    def _headers(self) -> Dict[str, str]:
        """Headers for Supabase PostgreSQL REST execution."""
        return {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation"
        }

    def _rpc(self, fn_name: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """Execute a PostgreSQL 003 RPC via Supabase PostgREST using service-role credentials."""
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/rpc/{fn_name}",
            headers=self._headers(),
            json=params or {},
            timeout=10,
        )
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f"RPC {fn_name} failed ({r.status_code}): {r.text[:250]}")
        if r.status_code == 204:
            return None
        try:
            return r.json()
        except Exception:
            return None

    def resolve_billing_org(self, community_id: str) -> Optional[str]:
        """Resolve billing org_id from community_billing_orgs; returns None if unmapped."""
        if not community_id:
            return None
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/community_billing_orgs?community_id=eq.{community_id}&select=org_id&limit=1",
            headers=self._headers(),
            timeout=5,
        )
        if r.status_code == 200 and r.json():
            return r.json()[0].get("org_id")
        return None

    def reserve_paper(
        self,
        community_id: str,
        org_id: str,
        request_id: str,
        request_fingerprint: str,
        img_hash: str,
        worker_id: str,
        record_id: Optional[str] = None,
        lease_seconds: int = 60,
    ) -> Dict[str, Any]:
        out = self._rpc(
            "rpc_reserve_paper",
            {
                "p_community_id": community_id,
                "p_org_id": org_id,
                "p_request_id": request_id,
                "p_request_fingerprint": request_fingerprint,
                "p_img_hash": img_hash,
                "p_worker_id": worker_id,
                "p_record_id": record_id,
                "p_lease_seconds": lease_seconds,
            },
        )
        return out[0] if isinstance(out, list) and out else (out or {})

    def mark_extraction_dispatched(
        self,
        execution_id: str,
        worker_id: str,
        lease_token: int,
        attempt_id: str,
        attempt_no: int,
        model: str,
        is_fallback: bool = False,
        lease_seconds: int = 240,
    ) -> bool:
        return bool(
            self._rpc(
                "rpc_mark_extraction_dispatched",
                {
                    "p_execution_id": execution_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                    "p_attempt_id": attempt_id,
                    "p_attempt_no": attempt_no,
                    "p_model": model,
                    "p_is_fallback": is_fallback,
                    "p_lease_seconds": lease_seconds,
                },
            )
        )

    def complete_extraction_execution(
        self,
        execution_id: str,
        worker_id: str,
        lease_token: int,
        attempt_id: str,
        http_status: int,
        tokens_in: int,
        tokens_out: int,
        tokens_think: int,
        seconds: float,
        cost_rs: float,
        notes: str,
        result_json: Dict[str, Any],
    ) -> bool:
        return bool(
            self._rpc(
                "rpc_complete_extraction_execution",
                {
                    "p_execution_id": execution_id,
                    "p_worker_id": worker_id,
                    "p_lease_token": lease_token,
                    "p_attempt_id": attempt_id,
                    "p_http_status": http_status,
                    "p_tokens_in": tokens_in,
                    "p_tokens_out": tokens_out,
                    "p_tokens_think": tokens_think,
                    "p_seconds": seconds,
                    "p_cost_rs": cost_rs,
                    "p_notes": notes,
                    "p_result_json": result_json,
                },
            )
        )

    def fail_or_mark_unknown_extraction(
        self,
        execution_id: str,
        worker_id: str,
        lease_token: int,
        outcome: str,
        error_code: str,
        attempt_id: Optional[str] = None,
        http_status: Optional[int] = None,
        reason: str = "extraction_failed",
    ) -> str:
        res = self._rpc(
            "rpc_fail_or_mark_unknown_extraction",
            {
                "p_execution_id": execution_id,
                "p_worker_id": worker_id,
                "p_lease_token": lease_token,
                "p_outcome": outcome,
                "p_error_code": error_code,
                "p_attempt_id": attempt_id,
                "p_http_status": http_status,
                "p_reason": reason,
            },
        )
        return str(res or "")

    def release_paper(
        self,
        community_id: str,
        org_id: str,
        record_id: Optional[str] = None,
        reservation_id: Optional[str] = None,
        reason: str = "manual_release",
    ) -> int:
        res = self._rpc(
            "rpc_release_paper",
            {
                "p_community_id": community_id,
                "p_org_id": org_id,
                "p_record_id": record_id,
                "p_reservation_id": reservation_id,
                "p_reason": reason,
            },
        )
        return int(res or 0)

    def reconcile_held_reservation(
        self,
        reservation_id: str,
        org_id: str,
        admin_user_id: str,
        decision: str,
        reason: str,
        evidence_ref: str,
    ) -> str:
        res = self._rpc(
            "rpc_reconcile_held_reservation",
            {
                "p_reservation_id": reservation_id,
                "p_org_id": org_id,
                "p_admin_user_id": admin_user_id,
                "p_decision": decision,
                "p_reason": reason,
                "p_evidence_ref": evidence_ref,
            },
        )
        return str(res or "")

    def release_expired_reservations(self, expiry_days: int = 7) -> int:
        out = self._rpc("rpc_release_expired_reservations", {"p_expiry_days": expiry_days})
        row = out[0] if isinstance(out, list) and out else (out if isinstance(out, dict) else {})
        return int(row.get("released_count", 0))

    def get_usage_ledger(self, org_id: str, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/usage_ledger?org_id=eq.{org_id}&order=created_at.desc&limit={limit}&offset={offset}",
            headers=self._headers(),
            timeout=5,
        )
        return r.json() if r.status_code == 200 else []

    def get_daily_cap_status(self, org_id: str) -> Dict[str, Any]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/orgs?id=eq.{org_id}&select=id,papers_included,papers_used,daily_cap&limit=1",
            headers=self._headers(),
            timeout=5,
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return {}

    def has_held_reservation_for_record(self, record_id: str, org_id: Optional[str] = None) -> bool:
        """Return True if record_id has an active outcome_unknown or provider_dispatched reservation."""
        if not record_id:
            return False
        q = (
            f"{self.supabase_url}/rest/v1/paper_reservations"
            f"?record_id=eq.{urllib.parse.quote(str(record_id))}"
            f"&status=in.(outcome_unknown,provider_dispatched)&select=id&limit=1"
        )
        if org_id:
            q += f"&org_id=eq.{urllib.parse.quote(str(org_id))}"
        r = self._session.get(q, headers=self._headers(), timeout=5)
        return bool(r.status_code == 200 and r.json())

    def list_held_reservations(self, org_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """List held/uncertain reservations for an org without any PHI."""
        if not org_id:
            return []
        q = (
            f"{self.supabase_url}/rest/v1/paper_reservations"
            f"?org_id=eq.{urllib.parse.quote(str(org_id))}"
            f"&status=in.(outcome_unknown,provider_dispatched)"
            f"&select=id,record_id,status,created_at&order=created_at.desc&limit={max(1, int(limit))}"
        )
        r = self._session.get(q, headers=self._headers(), timeout=5)
        if r.status_code != 200:
            return []
        now_dt = datetime.now(timezone.utc)
        items: List[Dict[str, Any]] = []
        for row in (r.json() or []):
            created_at = row.get("created_at")
            age_seconds = None
            if created_at:
                try:
                    dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
                    age_seconds = max(0, int((now_dt - dt).total_seconds()))
                except Exception:
                    age_seconds = None
            items.append({
                "reservation_id": row.get("id"),
                "record_id": row.get("record_id"),
                "state": row.get("status"),
                "age_seconds": age_seconds,
                "created_at": created_at,
            })
        return items

    def assert_healthy(self):
        """Verify PostgreSQL connectivity. Fail fast if configured as PostgreSQL."""
        if not self.is_postgresql_mode():
            return
        
        # Ensure credentials re-loaded from current environment
        url = (os.getenv("SUPABASE_URL", "") or self.supabase_url).rstrip("/")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or os.getenv("SUPABASE_KEY", "") or self.supabase_key
        
        if not url or not key:
            raise RuntimeError(
                "DATABASE_BACKEND is configured as 'postgresql', but SUPABASE_URL or SUPABASE_KEY is missing. "
                "Silent fallback to SQLite is prohibited."
            )
            
        try:
            r = self._session.get(
                f"{url}/rest/v1/",
                headers={"apikey": key, "Authorization": f"Bearer {key}"},
                timeout=(3.0, 8.0)
            )
            if r.status_code != 200:
                raise RuntimeError(
                    f"PostgreSQL backend responded with HTTP {r.status_code}: {r.text[:200]}. "
                    "Silent fallback to SQLite is prohibited."
                )
        except Exception as e:
            raise RuntimeError(
                f"PostgreSQL connection check failed: {e}. Silent fallback to SQLite is prohibited."
            )

    # -------------------------------------------------------------------------
    # COMMUNITIES & DOCTORS
    # -------------------------------------------------------------------------
    def get_community_by_id(self, community_id: str) -> Optional[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/communities?id=eq.{community_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def get_community_by_code(self, code: str) -> Optional[Dict[str, Any]]:
        clean_code = str(code).strip()
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/communities?code=ilike.{clean_code}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def create_community(self, comm_data: Dict[str, Any]) -> Dict[str, Any]:
        clean = sanitize_for_table("communities", comm_data)
        if not clean.get("created_at"):
            clean["created_at"] = datetime.now(timezone.utc).isoformat()
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/communities",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 201) and r.json():
            return r.json()[0]
        raise RuntimeError(f"Failed creating community in PostgreSQL: {r.text}")

    def list_communities(self) -> List[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/communities?select=*&order=created_at.desc",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200:
            return r.json()
        return []

    def get_doctor_by_email_or_auth(self, identifier: str) -> Optional[Dict[str, Any]]:
        clean = str(identifier).strip()
        import uuid
        is_uuid = False
        try:
            uuid.UUID(clean)
            is_uuid = True
        except (ValueError, AttributeError):
            is_uuid = False

        if is_uuid:
            query = f"or=(email.ilike.{clean.lower()},auth_id.eq.{clean},id.eq.{clean})"
        else:
            query = f"or=(email.ilike.{clean.lower()},id.eq.{clean})"

        r = self._session.get(
            f"{self.supabase_url}/rest/v1/doctors?{query}&select=*&limit=1",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def get_doctor_profile(self, doctor_id: str) -> Optional[Dict[str, Any]]:
        doc = self.get_doctor_by_email_or_auth(doctor_id)
        if not doc or not isinstance(doc, dict):
            return doc
        enriched = dict(doc)
        comm_id = enriched.get("community_id")
        try:
            if comm_id:
                rc = self._session.get(
                    f"{self.supabase_url}/rest/v1/communities?id=eq.{comm_id}&select=name,code&limit=1",
                    headers=self._headers(),
                    timeout=5,
                )
                if rc.status_code == 200 and isinstance(rc.json(), list) and rc.json():
                    crow = rc.json()[0]
                    if crow.get("name"):
                        enriched["community_name"] = crow["name"]
                    if crow.get("code"):
                        enriched["community_code"] = crow["code"]
                rm = self._session.get(
                    f"{self.supabase_url}/rest/v1/doctors?community_id=eq.{comm_id}&select=id",
                    headers=self._headers(),
                    timeout=5,
                )
                if rm.status_code == 200 and isinstance(rm.json(), list):
                    enriched["community_members_count"] = len(rm.json())

            # Count scans, reviews & camps served for this clinician (or community camps for admins)
            keys = {str(enriched.get("id") or "").strip(), str(enriched.get("auth_id") or "").strip(), str(enriched.get("full_name") or "").strip()}
            keys.discard("")
            rec_url = f"{self.supabase_url}/rest/v1/records?select=camp_id,scanned_by,reviewed_by,approved_by&limit=5000"
            if comm_id:
                rec_url += f"&community_id=eq.{comm_id}"
            rr = self._session.get(rec_url, headers=self._headers(), timeout=6)
            if rr.status_code == 200 and isinstance(rr.json(), list):
                rows = rr.json()
                scanned = sum(1 for x in rows if str(x.get("scanned_by") or "").strip() in keys)
                reviewed = sum(
                    1 for x in rows
                    if str(x.get("reviewed_by") or "").strip() in keys or str(x.get("approved_by") or "").strip() in keys
                )
                camp_set = {
                    x.get("camp_id") for x in rows
                    if x.get("camp_id") and (
                        str(x.get("scanned_by") or "").strip() in keys
                        or str(x.get("reviewed_by") or "").strip() in keys
                        or str(x.get("approved_by") or "").strip() in keys
                    )
                }
                if str(enriched.get("community_role") or "").lower() == "community_admin" and scanned == 0 and reviewed == 0:
                    # Admin overseeing clinic camps: show total community verified/camps when admin hasn't personally scanned
                    reviewed = sum(1 for x in rows if x.get("approved_by") or x.get("reviewed_by"))
                    scanned = len(rows)
                    camp_set = {x.get("camp_id") for x in rows if x.get("camp_id")}
                enriched.setdefault("total_scans", scanned)
                enriched.setdefault("total_reviews", reviewed)
                enriched.setdefault("camps_count", len(camp_set))
        except Exception as e:
            logger.debug("PG get_doctor_profile enrichment notice: %s", e)
        enriched.setdefault("total_scans", 0)
        enriched.setdefault("total_reviews", 0)
        enriched.setdefault("camps_count", 0)
        return enriched

    def resolve_doctor_id(self, identifier: Optional[str]) -> Optional[str]:
        """Resolve an auth UUID, email, or doctor id into canonical public.doctors.id."""
        clean = str(identifier or "").strip()
        if not clean:
            return None
        try:
            doc = self.get_doctor_by_email_or_auth(clean)
            if doc and doc.get("id"):
                return str(doc["id"])
        except Exception:
            pass
        return None

    def get_doctor_names_map(self, identifiers: Optional[List[str]] = None) -> Dict[str, str]:
        """Map public.doctors id/auth_id/email values to human display names."""
        out: Dict[str, str] = {}
        try:
            r = self._session.get(
                f"{self.supabase_url}/rest/v1/doctors?select=id,auth_id,email,full_name&limit=1000",
                headers=self._headers(),
                timeout=5,
            )
            if r.status_code != 200 or not isinstance(r.json(), list):
                return out
            for row in r.json():
                name = str(row.get("full_name") or "").strip()
                email = str(row.get("email") or "").strip().lower()
                if not name and email and "@" in email:
                    name = email.split("@")[0]
                if not name:
                    continue
                if row.get("id"):
                    out[str(row["id"])] = name
                if row.get("auth_id"):
                    out[str(row["auth_id"])] = name
                if email:
                    out[email] = name
        except Exception:
            pass
        return out

    def create_doctor(self, doc_data: Dict[str, Any]) -> Dict[str, Any]:
        clean = sanitize_for_table("doctors", doc_data)
        now = datetime.now(timezone.utc).isoformat()
        if not clean.get("created_at"):
            clean["created_at"] = now
        if not clean.get("updated_at"):
            clean["updated_at"] = now
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/doctors",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 201) and r.json():
            return r.json()[0]
        raise RuntimeError(f"Failed creating doctor in PostgreSQL: {r.text}")

    def get_or_create_doctor(self, email: str, full_name: str, specialization: str = "General Physician",
                            avatar_url: Optional[str] = None, auth_id: Optional[str] = None,
                            community_id: Optional[str] = None, community_code: Optional[str] = None,
                            community_role: Optional[str] = None) -> Dict[str, Any]:
        existing = self.get_doctor_by_email_or_auth(email)
        if existing:
            return existing
        clean_role = str(community_role).strip().lower() if community_role else None
        if clean_role not in ("community_admin", "worker"):
            clean_role = None
        doc_data = {
            "id": f"doc_{os.urandom(4).hex()}",
            "auth_id": auth_id,
            "email": email.strip().lower(),
            "full_name": full_name.strip(),
            "specialization": specialization.strip(),
            "avatar_url": avatar_url,
            "community_id": community_id,
            "community_code": community_code,
            "community_role": clean_role
        }
        return self.create_doctor(doc_data)

    # -------------------------------------------------------------------------
    # CAMPS
    # -------------------------------------------------------------------------
    def list_camps(self, community_id: Optional[str] = None) -> List[Dict[str, Any]]:
        url = f"{self.supabase_url}/rest/v1/camps?select=*&order=created_at.desc"
        if community_id:
            url += f"&community_id=eq.{community_id}"
        r = self._session.get(url, headers=self._headers(), timeout=5)
        if r.status_code == 200:
            return r.json()
        return []

    def list_camps_with_stats(self, community_id: Optional[str] = None) -> List[Dict[str, Any]]:
        camps = self.list_camps(community_id)
        if not camps:
            return []

        counts: Dict[str, Dict[str, int]] = {}
        # Fast path: use direct pooled PostgreSQL GROUP BY aggregation if DATABASE_URL pool is active
        if self._pg_pool is not None:
            conn = None
            try:
                conn = self._pg_pool.getconn()
                with conn.cursor() as cur:
                    if community_id:
                        cur.execute(
                            """
                            SELECT camp_id,
                                   COUNT(*) AS total,
                                   SUM(CASE WHEN LOWER(status) = 'needs_review' THEN 1 ELSE 0 END) AS to_check,
                                   SUM(CASE WHEN LOWER(status) IN ('reviewed', 'approved') THEN 1 ELSE 0 END) AS reviewed
                            FROM records
                            WHERE community_id = %s
                            GROUP BY camp_id;
                            """,
                            (community_id,),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT camp_id,
                                   COUNT(*) AS total,
                                   SUM(CASE WHEN LOWER(status) = 'needs_review' THEN 1 ELSE 0 END) AS to_check,
                                   SUM(CASE WHEN LOWER(status) IN ('reviewed', 'approved') THEN 1 ELSE 0 END) AS reviewed
                            FROM records
                            GROUP BY camp_id;
                            """
                        )
                    for cid, tot, tc, rev in cur.fetchall():
                        if cid:
                            counts[str(cid)] = {"total": int(tot or 0), "to_check": int(tc or 0), "reviewed": int(rev or 0)}
            except Exception as pg_err:
                logger.debug("PG pool camp stats fallback to PostgREST: %s", pg_err)
                counts = {}
            finally:
                if conn is not None:
                    self._pg_pool.putconn(conn)

        if not counts:
            # PostgREST fallback scoped strictly to camp_id + status (paginated beyond 1000 rows)
            camp_ids = [str(c.get("id")) for c in camps if c.get("id")]
            base_url = f"{self.supabase_url}/rest/v1/records?select=camp_id,status"
            if community_id:
                base_url += f"&community_id=eq.{community_id}"
            elif camp_ids and len(camp_ids) <= 100:
                base_url += f"&camp_id=in.({','.join(camp_ids)})"
            records: List[Dict[str, Any]] = []
            offset = 0
            while offset < 20000:
                r_rec = self._session.get(f"{base_url}&limit=1000&offset={offset}", headers=self._headers(), timeout=8)
                if r_rec.status_code != 200 or not isinstance(r_rec.json(), list):
                    break
                batch = r_rec.json()
                records.extend(batch)
                if len(batch) < 1000:
                    break
                offset += 1000
            for rec in records:
                cid = rec.get("camp_id")
                if not cid:
                    continue
                if cid not in counts:
                    counts[cid] = {"total": 0, "to_check": 0, "reviewed": 0}
                counts[cid]["total"] += 1
                st = str(rec.get("status", "")).lower()
                if st == "needs_review":
                    counts[cid]["to_check"] += 1
                elif st in ("reviewed", "approved"):
                    counts[cid]["reviewed"] += 1

        enriched = []
        for c in camps:
            cid = c.get("id")
            stats = counts.get(cid, {"total": 0, "to_check": 0, "reviewed": 0})
            exp = c.get("expected_records") or 100
            scanned = stats["total"]
            pct = round((scanned / exp * 100), 1) if exp > 0 else 0.0
            enriched.append({
                "id": cid,
                "name": c.get("name"),
                "date_str": c.get("date_str"),
                "expected_records": exp,
                "location": c.get("location"),
                "created_by": c.get("created_by"),
                "community_id": c.get("community_id"),
                "target_group": c.get("target_group", "adult"),
                "camp_code": c.get("camp_code"),
                "is_archived": bool(c.get("is_archived", False)),
                "created_at": c.get("created_at"),
                "total_scanned": scanned,
                "to_check": stats["to_check"],
                "reviewed": stats["reviewed"],
                "percent_complete": pct,
                "progress_pct": min(100.0, pct),
                "status": "completed" if (exp > 0 and scanned >= exp) else "in_progress"
            })
        return enriched

    @staticmethod
    def _normalize_camp_id(camp_id: Optional[str]) -> Optional[str]:
        if not camp_id:
            return camp_id
        clean = str(camp_id).strip()
        if clean == "camp_default":
            return "00000000-0000-0000-0000-000000000001"
        return clean

    def get_camp_by_id(self, camp_id: str) -> Optional[Dict[str, Any]]:
        norm_id = self._normalize_camp_id(camp_id)
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/camps?id=eq.{norm_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def create_camp(self, camp_data: Dict[str, Any]) -> Dict[str, Any]:
        clean = sanitize_for_table("camps", camp_data)
        now = datetime.now(timezone.utc).isoformat()
        if not clean.get("id"):
            clean["id"] = f"camp_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.urandom(3).hex()}"
        if not clean.get("created_at"):
            clean["created_at"] = now
        if not clean.get("updated_at"):
            clean["updated_at"] = now
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/camps",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 201) and r.json():
            res = r.json()[0]
            self._invalidate_read_caches(community_id=res.get("community_id"))
            self._emit_live_event_async(res.get("id"), res.get("community_id"), "CAMP_DATA_UPDATED")
            return res
        raise RuntimeError(f"Failed creating camp in PostgreSQL: {r.text}")

    def update_camp(self, camp_id: str, camp_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        clean = sanitize_for_table("camps", camp_data)
        clean["updated_at"] = datetime.now(timezone.utc).isoformat()
        r = self._session.patch(
            f"{self.supabase_url}/rest/v1/camps?id=eq.{camp_id}",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 204):
            updated = self.get_camp_by_id(camp_id)
            if updated:
                self._invalidate_read_caches(community_id=updated.get("community_id"))
                self._emit_live_event_async(camp_id, updated.get("community_id"), "CAMP_DATA_UPDATED")
            return updated
        return None

    def get_camp_by_code(self, camp_code: str) -> Optional[Dict[str, Any]]:
        """Fetch camp by camp_code."""
        code = (camp_code or "").strip().upper()
        if not code:
            return None
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/camps?camp_code=eq.{code}&select=*&limit=1",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def archive_camp(self, camp_id: str, is_archived: bool = True) -> bool:
        """Set camp is_archived status."""
        r = self._session.patch(
            f"{self.supabase_url}/rest/v1/camps?id=eq.{camp_id}",
            headers=self._headers(),
            json={"is_archived": is_archived, "updated_at": datetime.now(timezone.utc).isoformat()},
            timeout=5
        )
        return r.status_code in (200, 204)

    def delete_camp(self, camp_id: str) -> bool:
        """Delete camp ONLY if empty. Fails closed if camp contains clinical records."""
        # 1. Pre-check if camp contains records or events
        r_rec = self._session.get(f"{self.supabase_url}/rest/v1/records?camp_id=eq.{camp_id}&select=id&limit=1", headers=self._headers(), timeout=5)
        if r_rec.status_code == 200 and r_rec.json():
            raise ValueError("CAMP_DELETE_FORBIDDEN: Camp contains clinical records. Archive the camp instead.")
        r_p = self._session.get(f"{self.supabase_url}/rest/v1/paediatric_records?camp_id=eq.{camp_id}&select=id&limit=1", headers=self._headers(), timeout=5)
        if r_p.status_code == 200 and r_p.json():
            raise ValueError("CAMP_DELETE_FORBIDDEN: Camp contains paediatric records. Archive the camp instead.")
        r_se = self._session.get(f"{self.supabase_url}/rest/v1/screening_events?camp_id=eq.{camp_id}&select=id&limit=1", headers=self._headers(), timeout=5)
        if r_se.status_code == 200 and r_se.json():
            raise ValueError("CAMP_DELETE_FORBIDDEN: Camp contains screening history. Archive the camp instead.")

        # Clean up camp_members for this empty camp before deleting the camp row
        try:
            self._session.delete(
                f"{self.supabase_url}/rest/v1/camp_members?camp_id=eq.{camp_id}",
                headers=self._headers(),
                timeout=5
            )
        except Exception:
            pass

        r = self._session.delete(
            f"{self.supabase_url}/rest/v1/camps?id=eq.{camp_id}",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 409 or "CAMP_DELETE_FORBIDDEN" in r.text or "23503" in r.text:
            raise ValueError("CAMP_DELETE_FORBIDDEN: Camp contains clinical history and cannot be physically deleted. Archive the camp instead.")
        return r.status_code in (200, 204)

    def join_camp_by_code(
        self,
        camp_code: str,
        user_id: str,
        user_role: str = "worker",
        user_community_id: Optional[str] = None,
        is_verified: bool = False,
        joined_via: str = "camp_code"
    ) -> Dict[str, Any]:
        """Join camp via camp code using deployed Migration 002 camp_members schema."""
        if not is_verified:
            raise PermissionError("EMAIL_NOT_VERIFIED: Verified email required to join a camp")
        if str(user_role or "").strip().lower() != "worker":
            raise PermissionError(
                "ROLE_INELIGIBLE: Only workers can join camps via camp code. "
                "Administrators inherit community-wide camp access."
            )

        code = (camp_code or "").strip().upper()
        camp = self.get_camp_by_code(code)
        if not camp:
            raise LookupError("CAMP_NOT_FOUND: Invalid camp code")
        if bool(camp.get("is_archived")):
            raise PermissionError("CAMP_ARCHIVED: Cannot join an archived camp")

        camp_id = camp["id"]
        camp_comm = camp.get("community_id")
        if user_community_id and camp_comm and user_community_id != camp_comm:
            raise PermissionError("COMMUNITY_MISMATCH: Worker cannot join a camp outside their registered community")

        # Check existing membership using deployed user_id column
        r_chk = self._session.get(
            f"{self.supabase_url}/rest/v1/camp_members?camp_id=eq.{camp_id}&user_id=eq.{user_id}&select=id,is_active",
            headers=self._headers(),
            timeout=5
        )
        if r_chk.status_code == 200 and r_chk.json():
            existing_mem = r_chk.json()[0]
            return {
                "success": True,
                "status": "ALREADY_MEMBER",
                "membership_id": existing_mem.get("id"),
                "camp_id": camp_id,
                "camp_name": camp.get("name"),
                "camp_code": camp.get("camp_code"),
                "community_id": camp_comm
            }

        # Ensure worker/user exists in public.doctors to satisfy camp_members_user_id_fkey
        try:
            now_d = datetime.now(timezone.utc).isoformat()
            doc_payload = sanitize_for_table("doctors", {
                "id": user_id,
                "email": f"{user_id}@worker.camp" if str(user_id).startswith("wrk_") else f"{user_id}@clinic.camp",
                "full_name": "Field Worker",
                "specialization": "Field Worker",
                "community_id": camp_comm,
                "community_role": "worker",
                "is_active": True,
                "created_at": now_d,
                "updated_at": now_d,
            })
            self._session.post(
                f"{self.supabase_url}/rest/v1/doctors",
                headers={**self._headers(), "Prefer": "resolution=merge-duplicates,return=minimal"},
                json=doc_payload,
                timeout=5,
            )
        except Exception as doc_err:
            logger.debug("Postgres worker doctor upsert notice: %s", doc_err)

        mid = f"cm_{os.urandom(8).hex()}"
        payload = sanitize_for_table("camp_members", {
            "id": mid,
            "camp_id": camp_id,
            "community_id": camp_comm,
            "user_id": user_id,
            "joined_via": joined_via if joined_via in ("camp_code", "invite", "admin_assigned") else "camp_code",
            "joined_at": datetime.now(timezone.utc).isoformat(),
            "is_active": True
        })
        r_ins = self._session.post(
            f"{self.supabase_url}/rest/v1/camp_members",
            headers=self._headers(),
            json=payload,
            timeout=5
        )
        if r_ins.status_code in (200, 201):
            self._invalidate_read_caches(community_id=camp_comm, user_id=user_id)
            return {
                "success": True,
                "status": "JOINED",
                "membership_id": mid,
                "camp_id": camp_id,
                "camp_name": camp.get("name"),
                "camp_code": camp.get("camp_code"),
                "community_id": camp_comm
            }
        err_text = r_ins.text or ""
        if r_ins.status_code == 409 and ("23505" in err_text or "uq_camp_member" in err_text):
            return {
                "success": True,
                "status": "ALREADY_MEMBER",
                "camp_id": camp_id,
                "camp_name": camp.get("name"),
                "camp_code": camp.get("camp_code"),
                "community_id": camp_comm
            }
        raise RuntimeError(f"Failed to join camp ({r_ins.status_code}): {err_text}")

    def list_worker_assigned_camps(self, user_id: str, community_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List active camps assigned to this worker using deployed camp_members.user_id."""
        cache_key = (str(user_id), str(community_id or ""))
        use_cache = not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        lock = getattr(self, "_cache_lock", None)
        cache = getattr(self, "_worker_camps_cache", None)
        if use_cache and lock is not None and cache is not None:
            with lock:
                entry = cache.get(cache_key)
                if entry and entry[0] > time.monotonic():
                    return [dict(c) for c in entry[1]]

        url_mem = f"{self.supabase_url}/rest/v1/camp_members?user_id=eq.{user_id}&is_active=eq.true&select=camp_id"
        if community_id:
            url_mem += f"&community_id=eq.{community_id}"
        r = self._session.get(url_mem, headers=self._headers(), timeout=5)
        if r.status_code != 200 or not r.json():
            return []
        camp_ids = [m["camp_id"] for m in r.json() if m.get("camp_id")]
        if not camp_ids:
            return []
        url = f"{self.supabase_url}/rest/v1/camps?id=in.({','.join(camp_ids)})&order=created_at.desc"
        if community_id:
            url += f"&community_id=eq.{community_id}"
        r_camps = self._session.get(url, headers=self._headers(), timeout=5)
        if r_camps.status_code == 200:
            active_camps = [c for c in r_camps.json() if not bool(c.get("is_archived"))]
            if active_camps:
                counts_map: Dict[str, Dict[str, int]] = {}
                try:
                    cids = [str(c.get("id")) for c in active_camps if c.get("id")]
                    if cids:
                        r_cnt = self._session.get(
                            f"{self.supabase_url}/rest/v1/records?select=camp_id,status&camp_id=in.({','.join(cids)})&limit=5000",
                            headers=self._headers(),
                            timeout=5,
                        )
                        if r_cnt.status_code == 200 and isinstance(r_cnt.json(), list):
                            for rec in r_cnt.json():
                                cid_r = str(rec.get("camp_id") or "")
                                if not cid_r:
                                    continue
                                if cid_r not in counts_map:
                                    counts_map[cid_r] = {"total": 0, "to_check": 0, "reviewed": 0}
                                counts_map[cid_r]["total"] += 1
                                st = str(rec.get("status") or "").lower()
                                if st == "needs_review":
                                    counts_map[cid_r]["to_check"] += 1
                                elif st in ("reviewed", "approved"):
                                    counts_map[cid_r]["reviewed"] += 1
                except Exception:
                    counts_map = {}
                for c in active_camps:
                    cid_r = str(c.get("id") or "")
                    st_c = counts_map.get(cid_r, {"total": 0, "to_check": 0, "reviewed": 0})
                    exp = int(c.get("expected_records") or 100)
                    scanned = int(st_c["total"])
                    pct = round((scanned / exp * 100), 1) if exp > 0 else 0.0
                    c.setdefault("total_scanned", scanned)
                    c.setdefault("to_check", st_c["to_check"])
                    c.setdefault("reviewed", st_c["reviewed"])
                    c.setdefault("percent_complete", pct)
                    c.setdefault("progress_pct", min(100.0, pct))
                    c.setdefault("status", "completed" if (exp > 0 and scanned >= exp) else "in_progress")
            if use_cache and lock is not None and cache is not None:
                with lock:
                    cache[cache_key] = (time.monotonic() + 15.0, [dict(c) for c in active_camps])
            return active_camps
        return []

    # -------------------------------------------------------------------------
    # STUDENTS & SCREENING EVENTS (DUPLICATE PREVENTION)
    # -------------------------------------------------------------------------
    def create_student(self, student_data: Dict[str, Any]) -> Dict[str, Any]:
        import re
        clean = sanitize_for_table("students", student_data)
        now = datetime.now(timezone.utc).isoformat()
        if not clean.get("id"):
            clean["id"] = f"stu_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.urandom(3).hex()}"
        if not clean.get("created_at"):
            clean["created_at"] = now
        if not clean.get("updated_at"):
            clean["updated_at"] = now
        if not clean.get("canonical_school_name"):
            clean["canonical_school_name"] = re.sub(r'[^a-z0-9]', '', str(clean.get("school_name", "")).lower()) or "unknownschool"
        if not clean.get("canonical_admission_id"):
            clean["canonical_admission_id"] = re.sub(r'[^a-z0-9]', '', str(clean.get("admission_id", "")).lower()) or "unknownadm"
        if not clean.get("canonical_name"):
            clean["canonical_name"] = re.sub(r'[^a-z0-9]', '', str(clean.get("full_name", "")).lower()) or "unknownname"
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/students",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 201) and r.json():
            ev = r.json()[0]
            self.emit_camp_live_event(clean.get("camp_id"), clean.get("community_id"), "INTAKE_COMPLETED")
            return ev
        raise RuntimeError(f"Failed creating student in PostgreSQL: {r.text}")

    def get_student_by_id(self, student_id: str) -> Optional[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/students?id=eq.{student_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def update_student(self, student_id: str, update_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Update permitted student profile fields with canonical search-key recomputation."""
        existing = self.get_student_by_id(student_id)
        if not existing:
            return None
        allowed = (
            "school_name", "admission_id", "full_name", "dob",
            "gender", "parent_guardian_name", "emergency_contact_phone", "address"
        )
        patch_payload: Dict[str, Any] = {}
        for k in allowed:
            if k in update_data:
                patch_payload[k] = update_data[k]
                if k == "school_name":
                    patch_payload["canonical_school_name"] = re.sub(r"[^a-z0-9]", "", str(update_data[k] or "").lower())
                elif k == "admission_id":
                    patch_payload["canonical_admission_id"] = re.sub(r"[^a-z0-9]", "", str(update_data[k] or "").lower())
                elif k == "full_name":
                    patch_payload["canonical_name"] = re.sub(r"[^a-z0-9]", "", str(update_data[k] or "").lower())
        if not patch_payload:
            return existing
        patch_payload["updated_at"] = datetime.now(timezone.utc).isoformat()
        clean = sanitize_for_table("students", patch_payload)
        r = self._session.patch(
            f"{self.supabase_url}/rest/v1/students?id=eq.{student_id}",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code not in (200, 201, 204):
            raise RuntimeError(f"Failed updating student in PostgreSQL ({r.status_code}): {r.text}")
        return self.get_student_by_id(student_id)

    def get_student_screening_history(self, student_id: str) -> List[Dict[str, Any]]:
        """Fetch screening events and associated camp metadata for a student."""
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/screening_events?student_id=eq.{student_id}&select=*,camps(name,date_str,location)&order=created_at.desc",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code != 200:
            raise RuntimeError(f"Failed fetching student screening history ({r.status_code}): {r.text}")
        rows = r.json() or []
        results: List[Dict[str, Any]] = []
        for row in rows:
            camp_info = row.pop("camps", None) or {}
            if isinstance(camp_info, dict):
                row["camp_name"] = camp_info.get("name")
                row["date_str"] = camp_info.get("date_str")
                row["camp_location"] = camp_info.get("location")
            results.append(row)
        return results

    def create_screening_event(self, event_data: Dict[str, Any]) -> Dict[str, Any]:
        """Insert screening event. Enforces atomic uniqueness on (camp_id, student_id)."""
        clean = sanitize_for_table("screening_events", event_data)
        if not clean.get("id"):
            clean["id"] = f"se_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.urandom(3).hex()}"
        if not clean.get("created_at"):
            clean["created_at"] = datetime.now(timezone.utc).isoformat()

        r = self._session.post(
            f"{self.supabase_url}/rest/v1/screening_events",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 201) and r.json():
            ev = r.json()[0]
            self.emit_camp_live_event(clean.get("camp_id"), clean.get("community_id"), "INTAKE_COMPLETED")
            return ev
        
        err_msg = r.text
        if "uq_screening_event_student_camp" in err_msg or "23505" in err_msg or r.status_code == 409:
            raise DuplicateScreeningError(
                f"Student '{clean.get('student_id')}' has already been screened in camp '{clean.get('camp_id')}'."
            )
        raise RuntimeError(f"Failed creating screening event in PostgreSQL: {r.text}")

    # -------------------------------------------------------------------------
    # CLINICAL RECORDS (DECOUPLED PAEDIATRIC & ADULT)
    # -------------------------------------------------------------------------
    def insert_record(self, record_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Inserts a clinical record, routing to paediatric_records or adult_records,
        and synchronizing the concrete records table for backward compatibility.
        """
        rec_id = record_data.get("id") or f"rec_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.urandom(3).hex()}"
        record_data["id"] = rec_id
        now = datetime.now(timezone.utc).isoformat()
        if not record_data.get("created_at"):
            record_data["created_at"] = now
        if not record_data.get("updated_at"):
            record_data["updated_at"] = now

        is_paed = bool(record_data.get("is_paediatric") or str(record_data.get("target_group", "")).lower() == "paediatric")
        record_data["is_paediatric"] = is_paed
        record_data["target_group"] = "paediatric" if is_paed else "adult"

        # Atomic record + reservation attachment via 003 RPC (replaces 2-step POST + DELETE)
        target_table = "paediatric_records" if is_paed else "adult_records"
        exec_id = record_data.get("execution_id")
        res_id = record_data.get("reservation_id")
        req_id = record_data.get("request_id")
        clean_spec = sanitize_for_table(target_table, record_data)
        clean_rec = sanitize_for_table("records", record_data)
        try:
            rpc_res = self._rpc(
                "rpc_create_record_and_attach_reservation",
                {
                    "p_record_json": clean_rec,
                    "p_detail_json": clean_spec,
                    "p_is_paediatric": bool(is_paed),
                    "p_community_id": str(record_data.get("community_id") or ""),
                    "p_org_id": record_data.get("org_id"),
                    "p_execution_id": exec_id,
                    "p_reservation_id": res_id,
                    "p_request_id": req_id,
                },
            )
            if not rpc_res:
                raise RuntimeError("Failed atomic rpc_create_record_and_attach_reservation in PostgreSQL.")
        except RuntimeError as rpc_err:
            if "404" in str(rpc_err) or "PGRST202" in str(rpc_err):
                from backend.services.supabase_service import supabase_service
                supabase_service.insert_record(record_data)
            else:
                raise

        # Link uploaded scan files in PostgreSQL files table (record_id IS NULL) so field workers can fetch previews
        try:
            self.link_record_files(
                record_id=rec_id,
                page1_preview=record_data.get("page1_preview"),
                page2_preview=record_data.get("page2_preview"),
            )
        except Exception as lf_err:
            logger.debug("Postgres link_record_files notice for %s: %s", rec_id, lf_err)

        # Emit zero-PHI realtime notification asynchronously in production so save isn't blocked
        cid = record_data.get("camp_id")
        comm_id = record_data.get("community_id")
        self._invalidate_read_caches(community_id=comm_id)
        if cid and comm_id:
            self._emit_live_event_async(cid, comm_id, "INTAKE_COMPLETED")

        return record_data

    def get_record_by_id(self, record_id: str) -> Optional[Dict[str, Any]]:
        # Check canonical records table FIRST (1 round-trip instead of probing 3 tables sequentially)
        r_r = self._session.get(
            f"{self.supabase_url}/rest/v1/records?id=eq.{record_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r_r.status_code == 200 and r_r.json():
            return _hydrate_record(r_r.json()[0])

        # Fallback to legacy split tables only if absent from records
        r_p = self._session.get(
            f"{self.supabase_url}/rest/v1/paediatric_records?id=eq.{record_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r_p.status_code == 200 and r_p.json():
            rec = r_p.json()[0]
            rec["is_paediatric"] = True
            rec["target_group"] = "paediatric"
            return _hydrate_record(rec)

        r_a = self._session.get(
            f"{self.supabase_url}/rest/v1/adult_records?id=eq.{record_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r_a.status_code == 200 and r_a.json():
            rec = r_a.json()[0]
            rec["is_paediatric"] = False
            rec["target_group"] = "adult"
            return _hydrate_record(rec)

        return None

    def get_paediatric_record_by_id(self, record_id: str) -> Optional[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/paediatric_records?id=eq.{record_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            rec = r.json()[0]
            rec["is_paediatric"] = True
            rec["target_group"] = "paediatric"
            return _hydrate_record(rec)
        return None

    def get_adult_record_by_id(self, record_id: str) -> Optional[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/adult_records?id=eq.{record_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            rec = r.json()[0]
            rec["is_paediatric"] = False
            rec["target_group"] = "adult"
            return _hydrate_record(rec)
        return None

    def list_records(
        self,
        camp_id: Optional[str] = None,
        status: Optional[str] = None,
        query: Optional[str] = None,
        scanned_by: Optional[str] = None,
        page: Optional[int] = None,
        limit: int = 50,
        community_id: Optional[str] = None,
        org_id: Optional[str] = None,
        select_cols: Optional[str] = None
    ) -> Any:
        """List records with server-side tenant, worker, status, search, camp-name, and pagination support."""
        projection = select_cols or "*,camps(name)"
        base_params = [f"select={projection}", "order=created_at.desc"]
        tenant = (org_id or community_id or "").strip()
        if tenant:
            base_params.append(f"community_id=eq.{urllib.parse.quote(tenant)}")
        if camp_id:
            norm_camp = self._normalize_camp_id(camp_id)
            base_params.append(f"camp_id=eq.{urllib.parse.quote(str(norm_camp))}")
        if status:
            base_params.append(f"status=eq.{urllib.parse.quote(str(status))}")
        if scanned_by:
            base_params.append(f"scanned_by=eq.{urllib.parse.quote(str(scanned_by))}")
        if query and query.strip():
            # Strip PostgREST `or=(...)` reserved grammar characters (, ) ( *) to prevent filter injection
            safe_q = re.sub(r"[(),*]", " ", query.strip())
            safe_q = re.sub(r"\s+", " ", safe_q).strip()
            if safe_q:
                q_enc = urllib.parse.quote(safe_q, safe="")
                base_params.append(
                    f"or=(person_name.ilike.*{q_enc}*,id.ilike.*{q_enc}*,"
                    f"blood_pressure.ilike.*{q_enc}*,examination_details.ilike.*{q_enc}*)"
                )

        headers = self._headers()
        if page is not None and page > 0:
            page_size = max(1, min(int(limit), 200))
            offset = (int(page) - 1) * page_size
            base_params.append(f"limit={page_size}")
            base_params.append(f"offset={offset}")
            headers = {**headers, "Prefer": "count=exact"}
            url = f"{self.supabase_url}/rest/v1/records?{'&'.join(base_params)}"
            r = self._session.get(url, headers=headers, timeout=10)
            if r.status_code not in (200, 206):
                raise RuntimeError(f"Failed listing records from PostgreSQL ({r.status_code}): {r.text}")
            rows = r.json() or []
        else:
            req_limit = max(1, int(limit))
            if req_limit <= 1000:
                base_params.append(f"limit={req_limit}")
                url = f"{self.supabase_url}/rest/v1/records?{'&'.join(base_params)}"
                r = self._session.get(url, headers=headers, timeout=10)
                if r.status_code not in (200, 206):
                    raise RuntimeError(f"Failed listing records from PostgreSQL ({r.status_code}): {r.text}")
                rows = r.json() or []
            else:
                rows = []
                offset = 0
                base_qs = "&".join(base_params)
                while len(rows) < req_limit:
                    batch_sz = min(1000, req_limit - len(rows))
                    url = f"{self.supabase_url}/rest/v1/records?{base_qs}&limit={batch_sz}&offset={offset}"
                    r = self._session.get(url, headers=headers, timeout=12)
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"Failed listing records from PostgreSQL ({r.status_code}): {r.text}")
                    batch = r.json() or []
                    rows.extend(batch)
                    if len(batch) < batch_sz:
                        break
                    offset += batch_sz
        formatted: List[Dict[str, Any]] = []
        for row in rows:
            camp_obj = row.pop("camps", None)
            if isinstance(camp_obj, dict) and camp_obj.get("name"):
                row["camp_name"] = camp_obj["name"]
            formatted.append(_hydrate_record(row))

        if page is not None and page > 0:
            total_count = len(formatted)
            content_range = r.headers.get("Content-Range", "")
            if "/" in content_range:
                total_part = content_range.split("/")[-1].strip()
                if total_part.isdigit():
                    total_count = int(total_part)
            page_size = max(1, min(int(limit), 200))
            total_pages = (total_count + page_size - 1) // page_size if total_count > 0 else 1
            return {
                "records": formatted,
                "total": total_count,
                "page": int(page),
                "limit": page_size,
                "total_pages": total_pages,
                "has_more": int(page) < total_pages
            }

        return formatted

    def list_paediatric_records(self, camp_id: Optional[str] = None, community_id: Optional[str] = None) -> List[Dict[str, Any]]:
        url = f"{self.supabase_url}/rest/v1/paediatric_records?select=*&order=created_at.desc"
        if camp_id:
            url += f"&camp_id=eq.{self._normalize_camp_id(camp_id)}"
        if community_id:
            url += f"&community_id=eq.{community_id}"
        r = self._session.get(url, headers=self._headers(), timeout=5)
        if r.status_code == 200:
            return [_hydrate_record(row) for row in r.json()]
        return []

    def list_adult_records(self, camp_id: Optional[str] = None, community_id: Optional[str] = None) -> List[Dict[str, Any]]:
        url = f"{self.supabase_url}/rest/v1/adult_records?select=*&order=created_at.desc"
        if camp_id:
            url += f"&camp_id=eq.{self._normalize_camp_id(camp_id)}"
        if community_id:
            url += f"&community_id=eq.{community_id}"
        r = self._session.get(url, headers=self._headers(), timeout=5)
        if r.status_code == 200:
            return [_hydrate_record(row) for row in r.json()]
        return []

    def update_record(self, record_id: str, update_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        payload_in = dict(update_data)
        expected_version = payload_in.pop("expected_version", None)
        actor_name = payload_in.pop("_actor_name", None)
        payload_in["updated_at"] = datetime.now(timezone.utc).isoformat()

        existing = self.get_record_by_id(record_id)
        if not existing:
            return None

        if expected_version is not None:
            try:
                if int(expected_version) != int(existing.get("version") or 1):
                    raise ValueError("VERSION_CONFLICT")
            except (TypeError, ValueError) as ve:
                if str(ve) == "VERSION_CONFLICT":
                    raise

        locked_by = (existing.get("locked_by") or "").strip()
        locked_at_raw = existing.get("locked_at")
        if locked_by and actor_name and locked_by != str(actor_name).strip() and locked_at_raw:
            try:
                locked_at = datetime.fromisoformat(str(locked_at_raw).replace("Z", "+00:00"))
                lock_mins = int(os.getenv("RECORD_LOCK_TIMEOUT_MINUTES", "10"))
                if (datetime.now(timezone.utc) - locked_at).total_seconds() < lock_mins * 60:
                    raise PermissionError(f"RECORD_LOCKED:{locked_by}")
            except PermissionError:
                raise
            except Exception:
                pass

        target_table = "paediatric_records" if existing.get("is_paediatric") else "adult_records"
        clean_spec = sanitize_for_table(target_table, payload_in)

        # Update specialized table
        def _patch_table(tbl: str, body: Dict[str, Any]) -> None:
            patch_data = dict(body)
            r_patch = self._session.patch(
                f"{self.supabase_url}/rest/v1/{tbl}?id=eq.{record_id}",
                headers=self._headers(),
                json=patch_data,
                timeout=8
            )
            if r_patch.status_code == 409 and "_fkey" in (r_patch.text or ""):
                err_txt = r_patch.text or ""
                for fk_col in ("reviewed_by", "approved_by", "scanned_by"):
                    if fk_col in err_txt:
                        patch_data.pop(fk_col, None)
                r_patch = self._session.patch(
                    f"{self.supabase_url}/rest/v1/{tbl}?id=eq.{record_id}",
                    headers=self._headers(),
                    json=patch_data,
                    timeout=8
                )
            if r_patch.status_code not in (200, 201, 204):
                raise RuntimeError(f"Failed updating {tbl} in PostgreSQL ({r_patch.status_code}): {r_patch.text}")

        if clean_spec:
            _patch_table(target_table, clean_spec)

        # Update records table
        clean_rec = sanitize_for_table("records", payload_in)
        if clean_rec:
            _patch_table("records", clean_rec)

        # Emit zero-PHI realtime notification asynchronously in production
        cid = existing.get("camp_id")
        comm_id = existing.get("community_id")
        self._invalidate_read_caches(community_id=comm_id)
        if cid and comm_id:
            ev_type = "RECORD_APPROVED" if payload_in.get("status") in ("reviewed", "approved") else "CAMP_DATA_UPDATED"
            self._emit_live_event_async(cid, comm_id, ev_type)

        return self.get_record_by_id(record_id)

    def update_reviewed_record(
        self,
        record_id: str,
        update_data: Dict[str, Any],
        reviewer: str
    ) -> Optional[Dict[str, Any]]:
        """Update fields and set status='reviewed' in PostgreSQL, preserving edit_history and version bump."""
        existing = self.get_record_by_id(record_id)
        if not existing:
            return None

        now = datetime.now(timezone.utc).isoformat()
        edit_history = existing.get("edit_history") or []
        if isinstance(edit_history, str):
            try:
                edit_history = json.loads(edit_history)
            except Exception:
                edit_history = []
        if not isinstance(edit_history, list):
            edit_history = []

        tracked_fields = [
            ("person_name", "Patient Name"),
            ("age", "Age"),
            ("gender", "Gender"),
            ("blood_pressure", "Blood Pressure"),
            ("height", "Height"),
            ("weight", "Weight"),
            ("examination_details", "Examination"),
            ("referral_details", "Referral"),
        ]
        for key, label in tracked_fields:
            if key in update_data:
                old_val = str(existing.get(key) or "")
                new_val = str(update_data.get(key) or "")
                if old_val != new_val and old_val != "":
                    edit_history.append({
                        "field": key,
                        "label": label,
                        "old": old_val,
                        "new": new_val,
                        "by": reviewer,
                        "at": now,
                    })

        review_payload = dict(update_data)
        req_status = str(update_data.get("status") or "").strip().lower()
        review_payload["status"] = req_status if req_status in ("needs_review", "needs_manual") else "reviewed"
        review_payload["reviewed_by"] = reviewer
        review_payload["reviewed_at"] = now
        review_payload["edit_history"] = edit_history
        review_payload["version"] = int(existing.get("version") or 1) + 1
        review_payload["updated_at"] = now
        return self.update_record(record_id, review_payload)

    def approve_record(
        self,
        record_id: str,
        approved_by: str,
        org_id: str = "org_default"
    ) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        """Explicitly approve a record in PostgreSQL with consent and unresolved-flag gates."""
        rec = self.get_record_by_id(record_id)
        if not rec:
            return False, None, "Record not found"

        consent_given = rec.get("consent_given")
        sr = rec.get("structured_record") or {}
        if isinstance(sr, str):
            try:
                sr = json.loads(sr)
            except Exception:
                sr = {}
        p_info = sr.get("personal_information") or {}
        cs = p_info.get("consent_screening")
        cs_val = cs.get("value") if isinstance(cs, dict) else (str(cs) if cs is not None else None)
        if consent_given is False or (cs_val and str(cs_val).strip().lower() in ("no", "false", "denied", "withheld", "0")):
            return False, rec, "consent_withheld"

        uncertain = rec.get("uncertain_fields") or []
        if isinstance(uncertain, str):
            try:
                uncertain = json.loads(uncertain)
            except Exception:
                uncertain = [uncertain]
        if uncertain and len(uncertain) > 0:
            return False, rec, "flags_unresolved"

        if rec.get("status") == "approved":
            return True, rec, None

        if rec.get("reconciliation_hold"):
            return False, rec, "reconciliation_hold"

        comm_id = str(rec.get("community_id") or "")
        try:
            rpc_out = self._rpc(
                "rpc_approve_record_and_settle",
                {
                    "p_record_id": record_id,
                    "p_approved_by": approved_by,
                    "p_community_id": comm_id,
                    "p_org_id": org_id,
                },
            )
            row = rpc_out[0] if isinstance(rpc_out, list) and rpc_out else (rpc_out if isinstance(rpc_out, dict) else {})
            if not row.get("ok"):
                return False, rec, row.get("error_code") or "approval_failed"
            self._invalidate_read_caches(community_id=comm_id)
            return True, row.get("record_json") or self.get_record_by_id(record_id), None
        except RuntimeError as rpc_err:
            if "404" not in str(rpc_err) and "PGRST202" not in str(rpc_err):
                raise
            now_ap = datetime.now(timezone.utc).isoformat()
            patch_body: Dict[str, Any] = {"status": "approved", "approved_at": now_ap, "updated_at": now_ap}
            if approved_by and (self._is_uuid(approved_by) if hasattr(self, "_is_uuid") else len(str(approved_by)) == 36):
                patch_body["approved_by"] = approved_by
            r_ap = self._session.patch(
                f"{self.supabase_url}/rest/v1/records?id=eq.{record_id}",
                headers=self._headers(),
                json=patch_body,
                timeout=8,
            )
            if r_ap.status_code == 409:
                patch_body.pop("approved_by", None)
                r_ap = self._session.patch(
                    f"{self.supabase_url}/rest/v1/records?id=eq.{record_id}",
                    headers=self._headers(),
                    json=patch_body,
                    timeout=8,
                )
        if r_ap.status_code not in (200, 204):
            return False, rec, f"approval_failed_{r_ap.status_code}"
        self._invalidate_read_caches(community_id=comm_id)
        return True, self.get_record_by_id(record_id), None

    def lock_record(self, record_id: str, doctor_name: str) -> Dict[str, Any]:
        """Acquire a review lock on a record in PostgreSQL."""
        now = datetime.now(timezone.utc).isoformat()
        try:
            r = self._session.patch(
                f"{self.supabase_url}/rest/v1/records?id=eq.{record_id}",
                headers=self._headers(),
                json={"locked_by": doctor_name, "locked_at": now},
                timeout=5
            )
            return {"success": r.status_code in (200, 204), "locked": True, "locked_by": doctor_name, "locked_at": now}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def unlock_record(self, record_id: str, doctor_name: Optional[str] = None) -> bool:
        """Release a review lock on a record in PostgreSQL."""
        try:
            r = self._session.patch(
                f"{self.supabase_url}/rest/v1/records?id=eq.{record_id}",
                headers=self._headers(),
                json={"locked_by": None, "locked_at": None},
                timeout=5
            )
            return r.status_code in (200, 204)
        except Exception:
            return False

    def check_duplicate_record(
        self,
        camp_id: str,
        person_name: str,
        phone: Optional[str] = None,
        exclude_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Check for an existing patient with matching name or phone in the camp in PostgreSQL."""
        clean_name = (person_name or "").strip()
        clean_phone = re.sub(r"\D+", "", str(phone or ""))
        if not clean_name and not clean_phone:
            return {"is_duplicate": False}
        norm_camp = self._normalize_camp_id(camp_id) if camp_id else None
        if not norm_camp:
            return {"is_duplicate": False}
        excl_q = f"&id=neq.{urllib.parse.quote(str(exclude_id))}" if exclude_id else ""
        camp_q = f"camp_id=eq.{urllib.parse.quote(str(norm_camp))}"
        try:
            if clean_name:
                q_name = urllib.parse.quote(clean_name, safe="")
                url = (
                    f"{self.supabase_url}/rest/v1/records"
                    f"?{camp_q}&person_name=ilike.{q_name}"
                    f"&select=id,person_name,age,gender,created_at&order=created_at.desc&limit=1{excl_q}"
                )
                r = self._session.get(url, headers=self._headers(), timeout=5)
                if r.status_code == 200 and r.json():
                    return {"is_duplicate": True, "existing_record": r.json()[0]}
            if len(clean_phone) >= 7:
                tail = clean_phone[-10:]
                for tbl, col in (("paediatric_records", "emergency_contact_phone"), ("adult_records", "mobile_number")):
                    p_url = (
                        f"{self.supabase_url}/rest/v1/{tbl}"
                        f"?{camp_q}&{col}=ilike.*{urllib.parse.quote(tail, safe='')}*"
                        f"&select=id,person_name,age,gender,created_at&order=created_at.desc&limit=1{excl_q}"
                    )
                    rp = self._session.get(p_url, headers=self._headers(), timeout=5)
                    if rp.status_code == 200 and rp.json():
                        return {"is_duplicate": True, "existing_record": rp.json()[0]}
        except Exception:
            pass
        return {"is_duplicate": False}

    def log_record_audit(
        self,
        record_id: str,
        org_id: str,
        user_id: str,
        user_role: str,
        action: str,
        field_name: Optional[str] = None,
        old_value: Optional[str] = None,
        new_value: Optional[str] = None
    ) -> str:
        """Insert-only audit trail entry into PostgreSQL record_audit_log."""
        entry_id = f"aud_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(4)}"
        payload = sanitize_for_table("record_audit_log", {
            "id": entry_id,
            "record_id": record_id,
            "org_id": org_id,
            "user_id": user_id,
            "user_role": user_role,
            "action": action,
            "field_name": field_name,
            "old_value": old_value,
            "new_value": new_value,
            "created_at": datetime.now(timezone.utc).isoformat()
        })
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/record_audit_log",
            headers=self._headers(),
            json=payload,
            timeout=5
        )
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Failed writing record_audit_log in PostgreSQL ({r.status_code}): {r.text}")
        return entry_id

    def get_record_audit_log(self, record_id: str) -> List[Dict[str, Any]]:
        """Retrieve audit history for a record in chronological order."""
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/record_audit_log?record_id=eq.{record_id}&select=*&order=created_at.asc",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code != 200:
            raise RuntimeError(f"Failed fetching record_audit_log ({r.status_code}): {r.text}")
        return r.json() or []

    get_record_audit_logs = get_record_audit_log

    def get_camp_analytics(self, camp_id: Optional[str] = None, community_ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """Compute aggregate analytics for clinical dashboard from PostgreSQL records."""
        url = (
            f"{self.supabase_url}/rest/v1/records"
            "?select=status,gender,age,height,weight,blood_pressure,examination_details,"
            "referral_details,extraction_notes,structured_record,is_paediatric,target_group,created_at"
        )
        if camp_id:
            url += f"&camp_id=eq.{urllib.parse.quote(str(camp_id), safe='')}"
        elif community_ids:
            clean_cids = ",".join(urllib.parse.quote(str(c), safe="") for c in community_ids if c)
            if clean_cids:
                url += f"&community_id=in.({clean_cids})"
        r = self._session.get(url, headers=self._headers(), timeout=10)
        if r.status_code != 200:
            raise RuntimeError(f"Failed fetching camp analytics ({r.status_code}): {r.text}")

        rows = r.json() or []
        from backend.services.analytics_service import compute_camp_analytics_from_rows
        res = compute_camp_analytics_from_rows(rows, camp_id=camp_id)
        res["average_age"] = res["avg_age"]
        res["bp_distribution"] = res["bp_classification"]
        res["vision_stats"] = res["vision_screening"]
        res["dental_stats"] = res["dental_screening"]
        res["pallor_stats"] = res["pallor_indicators"]
        res["referral_distribution"] = res["referral_breakdown"]
        return res

    def delete_record(self, record_id: str) -> bool:
        existing = self.get_record_by_id(record_id)
        self._session.delete(f"{self.supabase_url}/rest/v1/paediatric_records?id=eq.{record_id}", headers=self._headers(), timeout=5)
        self._session.delete(f"{self.supabase_url}/rest/v1/adult_records?id=eq.{record_id}", headers=self._headers(), timeout=5)
        r = self._session.delete(f"{self.supabase_url}/rest/v1/records?id=eq.{record_id}", headers=self._headers(), timeout=5)
        if existing and existing.get("camp_id") and existing.get("community_id"):
            self.emit_camp_live_event(existing["camp_id"], existing["community_id"], "CAMP_DATA_UPDATED")
        return r.status_code in (200, 204)

    # -------------------------------------------------------------------------
    # FILES
    # -------------------------------------------------------------------------
    def create_file_record(self, file_data: Dict[str, Any]) -> Dict[str, Any]:
        clean = sanitize_for_table("files", file_data)
        now = datetime.now(timezone.utc).isoformat()
        if not clean.get("created_at"):
            clean["created_at"] = now
        r = self._session.post(
            f"{self.supabase_url}/rest/v1/files",
            headers=self._headers(),
            json=clean,
            timeout=5
        )
        if r.status_code in (200, 201) and r.json():
            ev = r.json()[0]
            self.emit_camp_live_event(clean.get("camp_id"), clean.get("community_id"), "INTAKE_COMPLETED")
            return ev
        raise RuntimeError(f"Failed creating file record in PostgreSQL: {r.text}")

    def get_file_by_id(self, file_id: str) -> Optional[Dict[str, Any]]:
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/files?id=eq.{file_id}&select=*",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()[0]
        return None

    def update_file_storage_path(self, file_id: str, storage_path: str) -> bool:
        r = self._session.patch(
            f"{self.supabase_url}/rest/v1/files?id=eq.{file_id}",
            headers=self._headers(),
            json={"storage_path": storage_path},
            timeout=5
        )
        return r.status_code in (200, 204)

    def link_record_files(
        self,
        record_id: str,
        page1_preview: Optional[str] = None,
        page2_preview: Optional[str] = None,
    ) -> List[str]:
        """Link private file rows (record_id IS NULL) referenced in previews to record_id in PostgreSQL."""
        if not record_id:
            return []
        linked: List[str] = []
        for prev in (page1_preview, page2_preview):
            if not prev or "/api/files/" not in str(prev):
                continue
            fid = str(prev).rsplit("/api/files/", 1)[-1].split("?", 1)[0].strip()
            if not fid or fid in linked:
                continue
            r = self._session.patch(
                f"{self.supabase_url}/rest/v1/files?id=eq.{urllib.parse.quote(fid)}&record_id=is.null",
                headers=self._headers(),
                json={"record_id": record_id},
                timeout=5,
            )
            if r.status_code in (200, 204):
                linked.append(fid)
        return linked

    def log_ai_usage_event(
        self,
        org_id: str,
        usage_data: Dict[str, Any],
        record_id: Optional[str] = None,
    ) -> Optional[str]:
        """Persist per-scan Claude token and INR usage telemetry in public.files."""
        if not org_id or not _is_valid_uuid_str(org_id):
            return None
        event_id = f"aiuse_{int(datetime.now(timezone.utc).timestamp() * 1000)}_{secrets.token_hex(4)}"
        payload = dict(usage_data)
        payload.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        payload.setdefault("record_id", record_id)
        serialized = json.dumps(payload)
        try:
            self.create_file_record({
                "id": event_id,
                "org_id": str(org_id),
                "record_id": record_id,
                "file_type": "ai_usage_log",
                "original_filename": f"{event_id}.json",
                "storage_path": serialized,
                "mime_type": "application/json",
                "file_size": len(serialized),
            })
            return event_id
        except Exception as e:
            logger.warning("Could not persist ai_usage_log event: %s", e)
            return None

    def _read_scan_hash_row(
        self,
        query_filter: str,
        org_id: str,
        max_hours: int = 24,
    ) -> Optional[Dict[str, Any]]:
        """Read and validate a recent scan_hash_cache row from public.files within max_hours."""
        if not org_id or not _is_valid_uuid_str(org_id):
            return None
        try:
            from backend.database import is_valid_cached_extraction
        except ImportError:
            from database import is_valid_cached_extraction

        url = (
            f"{self.supabase_url}/rest/v1/files"
            f"?file_type=eq.scan_hash_cache&org_id=eq.{urllib.parse.quote(str(org_id), safe='')}"
            f"&{query_filter}&select=id,record_id,storage_path,created_at&order=created_at.desc&limit=1"
        )
        try:
            r = self._session.get(url, headers=self._headers(), timeout=5)
            if r.status_code != 200 or not r.json():
                return None
            row = r.json()[0]
            created_raw = row.get("created_at")
            if not created_raw:
                return None
            created_at = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if ((datetime.now(timezone.utc) - created_at).total_seconds() / 3600.0) > max_hours:
                return None
            cached = json.loads(row.get("storage_path") or "{}")
            if is_valid_cached_extraction(cached):
                cached.setdefault("original_record_id", row.get("record_id"))
                return cached
        except Exception as e:
            logger.debug("PG scan hash cache lookup skipped: %s", e)
        return None

    def get_recent_scan_by_hash(
        self,
        image_hash: str,
        org_id: str,
        max_hours: int = 24,
    ) -> Optional[Dict[str, Any]]:
        """Return 24h cached extraction for identical two-page image fingerprint in PostgreSQL mode."""
        if not image_hash:
            return None
        q_hash = urllib.parse.quote(str(image_hash), safe="")
        cached = self._read_scan_hash_row(f"original_filename=eq.{q_hash}", org_id=org_id, max_hours=max_hours)
        if not cached:
            return None
        cached["duplicate_suppressed"] = True
        cached["calls"] = []
        cached["usage"] = {"tokens_in": 0, "tokens_out": 0, "tokens_think": 0, "cost_rs": 0.0, "cached_hit": True}
        return cached

    def get_recent_record_scan_for_retake(
        self,
        record_id: Optional[str],
        org_id: str,
        max_hours: int = 24,
    ) -> Optional[Dict[str, Any]]:
        """Return latest scan_hash_cache entry for (record_id, org_id) to power single-page retake."""
        if not record_id:
            return None
        q_rec = urllib.parse.quote(str(record_id), safe="")
        return self._read_scan_hash_row(f"record_id=eq.{q_rec}", org_id=org_id, max_hours=max_hours)

    def save_scan_hash(
        self,
        image_hash: str,
        record_id: str,
        org_id: str,
        result_data: Dict[str, Any],
        page1_hash: Optional[str] = None,
        page2_hash: Optional[str] = None,
    ) -> None:
        """Persist extraction snapshot by image hash in public.files for 24h dedup and single-page retake."""
        if not image_hash or not org_id or not _is_valid_uuid_str(org_id):
            return
        try:
            from backend.database import build_cached_scan_snapshot
        except ImportError:
            from database import build_cached_scan_snapshot

        snapshot = build_cached_scan_snapshot(result_data, page1_hash=page1_hash, page2_hash=page2_hash)
        serialized = json.dumps(snapshot)
        cache_id = f"shash_{str(org_id)[:8]}_{str(image_hash)[:24]}"
        payload = {
            "id": cache_id,
            "org_id": str(org_id),
            "record_id": str(record_id) if record_id else None,
            "file_type": "scan_hash_cache",
            "original_filename": str(image_hash),
            "storage_path": serialized,
            "mime_type": "application/json",
            "file_size": len(serialized),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            self._session.post(
                f"{self.supabase_url}/rest/v1/files",
                headers={**self._headers(), "Prefer": "resolution=merge-duplicates"},
                json=payload,
                timeout=5,
            )
        except Exception as e:
            logger.debug("PG scan hash cache save skipped: %s", e)
        except Exception as e:
            logger.warning("Could not persist ai_usage_log event: %s", e)
            return None

    def list_ai_usage_events(self, community_ids: List[str], limit: int = 500) -> List[Dict[str, Any]]:
        """Fetch stored per-scan Claude token metering events for the given communities."""
        valid_comms = [str(c).strip() for c in (community_ids or []) if _is_valid_uuid_str(c)]
        if not valid_comms:
            return []
        in_clause = ",".join(valid_comms)
        url = (
            f"{self.supabase_url}/rest/v1/files"
            f"?file_type=eq.ai_usage_log"
            f"&org_id=in.({urllib.parse.quote(in_clause, safe=',')})"
            f"&select=id,org_id,record_id,storage_path,created_at"
            f"&order=created_at.desc&limit={max(1, min(int(limit), 1000))}"
        )
        try:
            r = self._session.get(url, headers=self._headers(), timeout=8)
            if r.status_code != 200:
                return []
            events: List[Dict[str, Any]] = []
            for row in (r.json() or []):
                raw_sp = row.get("storage_path")
                if not raw_sp:
                    continue
                try:
                    ev = json.loads(raw_sp) if isinstance(raw_sp, str) else dict(raw_sp)
                except Exception:
                    continue
                if isinstance(ev, dict):
                    ev.setdefault("record_id", row.get("record_id"))
                    ev.setdefault("created_at", row.get("created_at"))
                    events.append(ev)
            return events
        except Exception:
            return []

    def count_records(self, community_id: Optional[str] = None) -> int:
        """Count records efficiently via Content-Range without loading JSON blobs into RAM."""
        url = f"{self.supabase_url}/rest/v1/records?select=id&limit=1"
        if community_id:
            url += f"&community_id=eq.{urllib.parse.quote(str(community_id), safe='')}"
        headers = {**self._headers(), "Prefer": "count=exact"}
        try:
            r = self._session.get(url, headers=headers, timeout=8)
            if r.status_code not in (200, 206):
                return 0
            cr = r.headers.get("Content-Range", "")
            if "/" in cr:
                total_part = cr.split("/")[-1].strip()
                if total_part.isdigit():
                    return int(total_part)
            return len(r.json() or [])
        except Exception:
            return 0

    def list_record_names_and_count(self, community_ids: List[str]) -> Tuple[Dict[str, str], int]:
        """Fetch only id + person_name across communities to avoid loading 10k full JSON blobs."""
        clean_ids = [str(c).strip() for c in (community_ids or []) if str(c).strip()]
        if not clean_ids:
            return {}, 0
        names: Dict[str, str] = {}
        in_clause = ",".join(urllib.parse.quote(c, safe="") for c in clean_ids)
        url = (
            f"{self.supabase_url}/rest/v1/records"
            f"?community_id=in.({in_clause})&select=id,person_name&order=created_at.desc&limit=5000"
        )
        headers = {**self._headers(), "Prefer": "count=exact"}
        try:
            r = self._session.get(url, headers=headers, timeout=8)
            if r.status_code not in (200, 206):
                return {}, 0
            rows = r.json() or []
            for row in rows:
                if row.get("id") and row.get("person_name"):
                    names[str(row["id"])] = row["person_name"]
            total_count = len(rows)
            cr = r.headers.get("Content-Range", "")
            if "/" in cr:
                total_part = cr.split("/")[-1].strip()
                if total_part.isdigit():
                    total_count = int(total_part)
            return names, total_count
        except Exception:
            return {}, 0

    def get_ai_pause(self, org_id: Optional[str] = None) -> bool:
        """Check whether AI processing is paused globally or for an org in app_settings / orgs."""
        keys = ["ai_paused"]
        if org_id:
            keys.append(f"ai_paused:{org_id}")
        in_clause = ",".join(urllib.parse.quote(k, safe="") for k in keys)
        try:
            r = self._session.get(
                f"{self.supabase_url}/rest/v1/app_settings?key=in.({in_clause})&select=key,value",
                headers=self._headers(),
                timeout=4,
            )
            if r.status_code == 200:
                for row in (r.json() or []):
                    if str(row.get("value", "")).strip().lower() in ("1", "true", "yes"):
                        return True
        except Exception:
            pass
        return False

    def set_ai_pause(self, org_id: Optional[str] = None, paused: bool = True) -> bool:
        """Persist AI pause kill switch in public.app_settings for PostgreSQL mode."""
        key = f"ai_paused:{org_id}" if org_id else "ai_paused"
        payload = {
            "key": key,
            "value": "true" if paused else "false",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            headers = {**self._headers(), "Prefer": "resolution=merge-duplicates,return=representation"}
            r = self._session.post(
                f"{self.supabase_url}/rest/v1/app_settings?on_conflict=key",
                headers=headers,
                json=payload,
                timeout=5,
            )
            return r.status_code in (200, 201, 204)
        except Exception as e:
            logger.warning("Could not persist ai_paused setting in Postgres: %s", e)
            return False

    def get_admin_ai_billing_summary(self, community_ids: List[str]) -> Dict[str, Any]:
        """Compute live AI token + INR billing summary across the admin's communities."""
        from backend.services.unified_pipeline import build_ai_cost_summary

        name_by_id, total_records = self.list_record_names_and_count(community_ids or [])

        events = self.list_ai_usage_events(community_ids)
        for ev in events:
            rid = str(ev.get("record_id") or "")
            if rid and not ev.get("person_name") and rid in name_by_id:
                ev["person_name"] = name_by_id[rid]

        summary = build_ai_cost_summary(total_records=total_records, usage_events=events)
        quota_limit = max(1, int(os.getenv("MONTHLY_QUOTA_LIMIT", "5000")))
        summary["quota_used"] = total_records
        summary["used_scans"] = total_records
        summary["quota_total"] = quota_limit
        summary["monthly_limit"] = quota_limit
        summary["est_claude_cost_inr"] = summary["totals"]["cost_inr"]
        summary["cost_estimate_inr"] = summary["totals"]["cost_inr"]
        summary["est_claude_cost_usd"] = summary["totals"]["cost_usd"]
        summary["backend"] = "postgresql"
        return summary

    # -------------------------------------------------------------------------
    # TEST DATA CLEANUP
    # -------------------------------------------------------------------------
    # REALTIME NOTIFICATION BUS (ZERO-PHI EVENT LOG)
    # -------------------------------------------------------------------------
    def get_overall_stats(self, community_id: Optional[str] = None) -> Dict[str, int]:
        cache_key = str(community_id or "__all__")
        use_cache = not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        lock = getattr(self, "_cache_lock", None)
        cache = getattr(self, "_overall_stats_cache", None)
        if use_cache and lock is not None and cache is not None:
            with lock:
                entry = cache.get(cache_key)
                if entry and entry[0] > time.monotonic():
                    return dict(entry[1])

        base_url = (self.supabase_url or os.getenv("SUPABASE_URL", "")).rstrip("/")
        camps_url = f"{base_url}/rest/v1/camps?select=id"
        recs_base_url = f"{base_url}/rest/v1/records?select=status"
        if community_id:
            camps_url += f"&community_id=eq.{community_id}"
            recs_base_url += f"&community_id=eq.{community_id}"

        headers = self._headers()
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_camps = pool.submit(self._session.get, camps_url, headers=headers, timeout=5)
            f_recs = pool.submit(self._session.get, recs_base_url, headers=headers, timeout=5)
            camps_res = f_camps.result()
            recs_res = f_recs.result()

        total_camps = len(camps_res.json()) if camps_res.status_code == 200 and isinstance(camps_res.json(), list) else 0
        recs = recs_res.json() if recs_res.status_code == 200 and isinstance(recs_res.json(), list) else []
        if len(recs) == 1000:
            offset = 1000
            while offset < 20000:
                next_r = self._session.get(f"{recs_base_url}&limit=1000&offset={offset}", headers=headers, timeout=8)
                if next_r.status_code != 200 or not isinstance(next_r.json(), list):
                    break
                batch = next_r.json()
                recs.extend(batch)
                if len(batch) < 1000:
                    break
                offset += 1000
        total_scanned = len(recs)
        to_check = sum(1 for r in recs if r.get("status") == "needs_review")
        reviewed = sum(1 for r in recs if r.get("status") in ("reviewed", "approved"))
        result = {
            "total_camps": total_camps,
            "total_scanned": total_scanned,
            "to_check": to_check,
            "reviewed": reviewed
        }
        if use_cache and lock is not None and cache is not None:
            with lock:
                cache[cache_key] = (time.monotonic() + 15.0, dict(result))
        return result

    def emit_camp_live_event(self, camp_id: Optional[str], community_id: Optional[str], event_type: str = "CAMP_DATA_UPDATED") -> Optional[Dict[str, Any]]:
        """Emit a zero-PHI realtime notification event to camp_live_events table."""
        if not self.is_postgresql_mode() or not camp_id or not community_id:
            return None
        valid_types = {"CAMP_DATA_UPDATED", "INTAKE_COMPLETED", "RECORD_APPROVED"}
        if event_type not in valid_types:
            event_type = "CAMP_DATA_UPDATED"
        payload = {
            "camp_id": str(camp_id),
            "community_id": str(community_id),
            "event_type": event_type,
            "sequence_num": int(datetime.now(timezone.utc).timestamp() * 1000),
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        try:
            r = self._session.post(
                f"{self.supabase_url}/rest/v1/camp_live_events",
                headers=self._headers(),
                json=payload,
                timeout=3
            )
            if r.status_code in (200, 201):
                return r.json()[0] if r.json() else payload
            if r.status_code == 404:
                logger.debug("camp_live_events table not provisioned in Supabase; skipping realtime emit.")
            else:
                logger.warning("Failed to emit camp live event: status=%s, text=%s", r.status_code, r.text)
        except Exception as e:
            logger.warning("Error emitting camp live event: %s", e)
        return None

    def get_camp_live_events(self, camp_id: str, community_id: str, since_event_id: int = 0, limit: int = 50) -> List[Dict[str, Any]]:
        """Retrieve recent camp live events for a specific camp and community."""
        if not self.is_postgresql_mode():
            return []
        query = f"camp_id=eq.{camp_id}&community_id=eq.{community_id}&order=event_id.asc&limit={limit}"
        if since_event_id > 0:
            query += f"&event_id=gt.{since_event_id}"
        r = self._session.get(
            f"{self.supabase_url}/rest/v1/camp_live_events?{query}",
            headers=self._headers(),
            timeout=5
        )
        if r.status_code == 200 and r.json():
            return r.json()
        return []

    # -------------------------------------------------------------------------
    # TEST DATA CLEANUP
    # -------------------------------------------------------------------------
    def cleanup_test_data(self, prefix: str = "test_"):
        """Safely clean up any test records created during integration tests."""
        headers = self._headers()
        # 0. Delete camp live events matching prefix
        self._session.delete(f"{self.supabase_url}/rest/v1/camp_live_events?camp_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/camp_live_events?community_id=like.{prefix}*", headers=headers)

        # 1. Delete child screening events by prefix on id, student_id, camp_id, or community_id
        self._session.delete(f"{self.supabase_url}/rest/v1/screening_events?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/screening_events?community_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/screening_events?camp_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/screening_events?student_id=like.{prefix}*", headers=headers)

        # 2. Delete files matching prefix on id or org_id
        self._session.delete(f"{self.supabase_url}/rest/v1/files?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/files?org_id=like.{prefix}*", headers=headers)

        # 3. Delete clinical records matching prefix on id, camp_id, or community_id
        self._session.delete(f"{self.supabase_url}/rest/v1/paediatric_records?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/paediatric_records?community_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/adult_records?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/adult_records?community_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/records?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/records?community_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/records?camp_id=like.{prefix}*", headers=headers)

        # 4. Delete students matching prefix on id or community_id
        self._session.delete(f"{self.supabase_url}/rest/v1/students?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/students?community_id=like.{prefix}*", headers=headers)

        # 5. Delete camps matching prefix on id or community_id
        self._session.delete(f"{self.supabase_url}/rest/v1/camps?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/camps?community_id=like.{prefix}*", headers=headers)

        # 6. Delete doctors matching prefix on id, email, or community_id
        self._session.delete(f"{self.supabase_url}/rest/v1/doctors?id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/doctors?community_id=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/doctors?email=like.{prefix}*", headers=headers)

        # 7. Delete communities matching prefix on id, code, or creator_email
        self._session.delete(f"{self.supabase_url}/rest/v1/communities?code=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/communities?creator_email=like.{prefix}*", headers=headers)
        self._session.delete(f"{self.supabase_url}/rest/v1/communities?id=like.{prefix}*", headers=headers)

# Global singleton
postgres_service = PostgresService()
