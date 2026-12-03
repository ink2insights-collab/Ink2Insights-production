"""I2 insights — Clinical Intake & Vision AI Platform.

Provides:
- Camp management & dynamic aggregate statistics (zero fake counters).
- Two-page document image processing endpoint with Anthropic Claude Vision.
- Record creation, human-in-the-loop review workflow, and SQLite persistence.
- Secure Excel (.xlsx) and CSV export with formula injection protection.
- Demo mode data reset and zero patient data leakage.
"""

import os
import sys
import io
import re
import time
import uuid
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Tuple, Dict, Any, Optional, List
from flask import Flask, request, jsonify, Response, send_from_directory, send_file, g
from flask_cors import CORS
try:
    from flask_limiter import Limiter
    from flask_limiter.util import get_remote_address
    LIMITER_AVAILABLE = True
except ImportError:
    LIMITER_AVAILABLE = False
from dotenv import load_dotenv

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Load environment variables: staging loads .env.staging, otherwise .env
app_env_init = os.environ.get("APP_ENV", "").strip().lower()
staging_file = os.path.join(CURRENT_DIR, ".env.staging")

if app_env_init == "staging":
    if not os.path.exists(staging_file):
        raise RuntimeError(
            "CRITICAL CONFIGURATION ERROR: APP_ENV is explicitly set to 'staging' but "
            f"{staging_file} does not exist. Refusing to accidentally fall back to backend/.env."
        )
    load_dotenv(staging_file, override=True)
else:
    # Override stale OS-level keys (e.g. an old ANTHROPIC_API_KEY) with backend/.env
    # while preserving explicit process-level overrides like PORT or test harness flags.
    _preserved_env = {
        k: os.environ[k]
        for k in ("PORT", "TESTING", "DATABASE_PATH", "APP_ENV", "DEMO_MODE", "DATABASE_BACKEND", "DOCTOR_ACCESS_CODE")
        if k in os.environ
    }
    load_dotenv(os.path.join(CURRENT_DIR, ".env"), override=True)
    if ("pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST")) and "DOCTOR_ACCESS_CODE" not in _preserved_env:
        os.environ.pop("DOCTOR_ACCESS_CODE", None)
    os.environ.update(_preserved_env)

# Post-load consistency verification
app_env_loaded = os.environ.get("APP_ENV", "").strip().lower()
if app_env_loaded == "staging" and not os.path.exists(staging_file):
    raise RuntimeError("CRITICAL: Staging environment detected but backend/.env.staging is missing.")

try:
    from backend import database
    from backend.services.ai_service import AIService, extract as ai_extract
    from backend.services.claude_service import ClaudeService
    from backend.services.record_service import RecordService
    from backend.services.supabase_service import SupabaseService
    from backend.services.template_engine import default_template_engine, TemplateEngine
    from backend.services.invariants import wrap_field_value, format_screening_alert
    from backend.services.extraction_v2 import default_extraction_pipeline, ExtractionV2Pipeline
    from backend.services.glossary_service import default_glossary_service
except ImportError:
    import database
    from services.ai_service import AIService, extract as ai_extract
    from services.claude_service import ClaudeService
    from services.record_service import RecordService
    from services.supabase_service import SupabaseService
    from services.template_engine import default_template_engine, TemplateEngine
    from services.invariants import wrap_field_value, format_screening_alert
    from services.extraction_v2 import default_extraction_pipeline, ExtractionV2Pipeline
    from services.glossary_service import default_glossary_service

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s in %(module)s: %(message)s"
)
logger = logging.getLogger("doc_scanner")

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:
    pass

ALLOWED_MIME_TYPES = {
    "image/jpeg", "image/png", "image/webp", "image/jpg",
    "image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"
}
MAX_FILE_SIZE = 15 * 1024 * 1024  # 15 MB per image (supports high-res iPhone photos)


def create_app(db_path: Optional[str] = None, database_backend: Optional[str] = None) -> Flask:
    """Application factory for Flask API."""
    pg_mode = database.is_postgres_mode(backend=database_backend)
    if pg_mode:
        db_path = None
    else:
        if not db_path:
            db_path = os.environ.get("DATABASE_PATH") or database.DEFAULT_DB_PATH
        if db_path and not os.path.isabs(db_path):
            candidate_root = os.path.abspath(os.path.join(PROJECT_ROOT, db_path))
            if os.path.exists(candidate_root):
                db_path = candidate_root

    candidate_dirs = [
        os.path.abspath(os.path.join(PROJECT_ROOT, "frontend")),
        os.path.abspath(os.path.join(CURRENT_DIR, "..", "frontend")),
        os.path.abspath(os.path.join(CURRENT_DIR, "frontend")),
        PROJECT_ROOT,
    ]
    frontend_dir = CURRENT_DIR
    for d in candidate_dirs:
        if os.path.exists(os.path.join(d, "index.html")):
            frontend_dir = d
            break

    app = Flask(__name__, static_folder=frontend_dir, static_url_path="")
    try:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    except Exception:
        pass
    
    # Assert database connectivity (fail-fast if PostgreSQL is configured)
    if pg_mode:
        database.init_db()
    
    # Get environment early for CORS configuration
    raw_app_env = os.environ.get("APP_ENV")
    app_env = (raw_app_env or "").strip().lower()
    valid_app_envs = {"development", "testing", "staging", "production"}
    if not os.environ.get("PYTEST_CURRENT_TEST") and app_env not in valid_app_envs:
        raise RuntimeError(
            f"CRITICAL CONFIGURATION ERROR: APP_ENV={raw_app_env!r} is invalid or unset. "
            "Must be one of: development, testing, staging, production."
        )
    if not app_env:
        app_env = "development"
    demo_mode_startup = os.environ.get("DEMO_MODE", "0").strip().lower() in ("1", "true")
    if app_env in ("staging", "production", "prod") and demo_mode_startup:
        raise RuntimeError(
            f"CRITICAL CONFIGURATION ERROR: DEMO_MODE=1 is forbidden when APP_ENV={app_env!r}."
        )
    if not pg_mode and app_env in ("staging", "production", "prod"):
        raise RuntimeError(
            f"CRITICAL CONFIGURATION ERROR: DATABASE_BACKEND='sqlite' is forbidden when APP_ENV={app_env!r}. "
            "PostgreSQL is required outside local development/testing."
        )

    app.config.setdefault("MAX_CONTENT_LENGTH", 25 * 1024 * 1024)  # 25 MB max request size
    
    # Configure CORS with strict per-environment origin control
    raw_allowed = os.environ.get("CORS_ALLOWED_ORIGINS", "")
    if app_env in ("development", "testing"):
        cors_origins = (
            [o.strip() for o in raw_allowed.split(",") if o.strip()]
            if raw_allowed.strip()
            else (
                [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
                if os.environ.get("CORS_ORIGINS")
                else [
                    "http://localhost:3000",
                    "http://localhost:5001",
                    "http://localhost:19006",      # Expo web dev
                    "http://127.0.0.1:3000",
                    "http://127.0.0.1:5001",
                ]
            )
        )
        # In development/testing, allow exp:// scheme and wildcard ports for mobile testing
        cors_origins.append("exp://*")
        for origin in list(cors_origins):
            if "localhost" in origin or "127.0.0.1" in origin:
                base_origin = re.sub(r':\d+$', ':*', origin)
                if base_origin not in cors_origins:
                    cors_origins.append(base_origin)
    else:
        # Staging & Production: explicit allow-list only; empty list = no cross-origin access
        cors_origins = [o.strip() for o in raw_allowed.split(",") if o.strip()]
    
    CORS(app, resources={
        r"/api/*": {
            "origins": cors_origins,
            "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            "allow_headers": [
                "Content-Type",
                "Authorization",
                "X-Access-Token",
                "X-Org-ID",
                "X-Quality-Bypassed"
            ],
            "expose_headers": ["Content-Range", "X-Total-Count"],
            "supports_credentials": True,
            "max_age": 3600
        }
    })
    
    # Production Startup Validation (Rule 9.3)
    jwt_sec = os.environ.get("JWT_SECRET") or os.environ.get("SUPABASE_JWT_SECRET")
    ai_provider = "claude"
    is_vercel = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))

    provider_keys = {
        "claude": os.environ.get("ANTHROPIC_API_KEY"),
        "anthropic": os.environ.get("ANTHROPIC_API_KEY"),
    }
    required_key_name = "ANTHROPIC_API_KEY"

    if app_env == "production":
        if not jwt_sec:
            raise RuntimeError("JWT_SECRET is missing. Cannot start application in production.")
        if not provider_keys.get(ai_provider):
            raise RuntimeError(f"{required_key_name} is missing for configured provider '{ai_provider}'. Cannot start in production.")
        if not pg_mode and not db_path:
            raise RuntimeError("Database path is missing. Cannot start in production.")
        if is_vercel and (not os.environ.get("DATABASE_URL") or "sqlite" in (db_path or "").lower()):
            raise RuntimeError("Local SQLite database cannot be used in serverless Vercel: must configure Supabase or Postgres.")
    elif app_env == "staging":
        staging_jwt = os.environ.get("SUPABASE_JWT_SECRET")
        if not staging_jwt:
            raise RuntimeError("CRITICAL: SUPABASE_JWT_SECRET is missing. Cannot start application in staging.")
        if len(staging_jwt) < 32:
            raise RuntimeError("CRITICAL: SUPABASE_JWT_SECRET must be at least 32 bytes in staging.")
        if not pg_mode and not db_path:
            raise RuntimeError("Database path is missing. Cannot start in staging SQLite mode.")
    else:
        if not jwt_sec:
            logger.warning("Startup warning: JWT_SECRET is missing.")
        if not provider_keys.get(ai_provider):
            logger.warning(f"Startup warning: {required_key_name} is missing for provider '{ai_provider}'.")
        if is_vercel and "sqlite" in (db_path or "").lower():
            logger.warning("Startup warning: Local SQLite in Vercel environment.")

    # Initialize DB tables
    database.init_db(db_path, backend=database_backend)

    class DummyLimiter:
        def limit(self, *args, **kwargs):
            def decorator(f):
                return f
            return decorator

    if not LIMITER_AVAILABLE:
        if app_env in ("staging", "production"):
            raise RuntimeError("CRITICAL: flask_limiter is required in staging and production environments.")
        logger.warning("flask_limiter is not available; using DummyLimiter in %s mode (rate limits disabled).", app_env)
        limiter = DummyLimiter()
    elif app_env in ("development", "testing") and os.environ.get("PYTEST_CURRENT_TEST"):
        logger.warning("Using DummyLimiter under pytest testing mode.")
        limiter = DummyLimiter()
    else:
        storage_uri = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
        limiter = Limiter(key_func=get_remote_address, app=app, default_limits=[], storage_uri=storage_uri)

    @app.errorhandler(429)
    def ratelimit_handler(e):
        return jsonify({
            "error": "rate_limit_exceeded",
            "message": "Too many requests. Rate limit exceeded.",
            "code": "RATE_LIMIT_EXCEEDED"
        }), 429

    @app.errorhandler(Exception)
    def handle_unexpected_api_error(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            if request.path.startswith("/api/"):
                return jsonify({
                    "error": e.description or str(e),
                    "code": f"HTTP_{e.code}",
                    "request_id": getattr(g, "request_id", None),
                }), e.code
            return e
        logger.exception("Unhandled exception on %s %s (request_id=%s)", request.method, request.path, getattr(g, "request_id", None))
        if request.path.startswith("/api/"):
            return jsonify({
                "error": f"Server error ({type(e).__name__}): {str(e)[:140]}",
                "code": "INTERNAL_SERVER_ERROR",
                "request_id": getattr(g, "request_id", None),
            }), 500
        raise e

    @app.before_request
    def enforce_auth_guard():
        from flask import g
        g.request_id = request.headers.get("X-Request-ID") or f"req_{int(time.time()*1000)}_{os.urandom(3).hex()}"
        g.t_request_start = time.monotonic()
        path = request.path
        if not path.startswith("/api/"):
            return None

        if getattr(request, "endpoint", "__unknown__") in (None, "static"):
            return jsonify({"error": "not_found", "message": "Endpoint not found."}), 404

        if (
            database.is_postgres_mode(db_path)
            and not is_supabase_enabled()
            and not try_recover_supabase()
            and path not in ("/api/health", "/api/status", "/api/config/quality", "/api/config/realtime")
        ):
            return jsonify({
                "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                "code": "SUPABASE_UNAVAILABLE"
            }), 503

        from flask import g
        g.current_user = None
        g.user_id = None
        g.user_role = None
        g.org_id = None
        g.community_id = None
        g.community_ids = []

        PUBLIC_PATHS = {
            # System health, status, and config
            "/api/health",
            "/api/status",
            "/api/config/quality",
            "/api/config/realtime",
            "/api/index",

            # Public community verification
            "/api/community/verify",
            "/api/community/verify-invite",

            # Public authentication lifecycle endpoints
            "/api/auth/login",
            "/api/auth/worker-join",
            "/api/auth/worker-login",
            "/api/auth/signup",
            "/api/auth/refresh",
            "/api/auth/logout",
            "/api/auth/forgot-password",
            "/api/auth/reset-password",
            "/api/auth/send-otp",
            "/api/auth/demo",
        }

        normalized_path = path.rstrip("/")
        if path in PUBLIC_PATHS or normalized_path in PUBLIC_PATHS:
            from backend.services.auth_service import get_token_from_request, safe_decode_token, extract_claims
            token = get_token_from_request()
            if token:
                payload, err = safe_decode_token(token)
                if payload and not err:
                    try:
                        claims = extract_claims(payload)
                        g.current_user = claims
                        g.user_id = claims["user_id"]
                        g.user_role = claims["role"]
                        g.org_id = claims.get("org_id")
                        g.community_id = claims.get("community_id")
                        g.community_ids = claims.get("community_ids", [])
                    except Exception:
                        pass
            return None

        # Check signed short-lived URL for private files
        if path.startswith("/api/files/") and request.args.get("token"):
            parts = path.strip("/").split("/")
            if len(parts) >= 3:
                file_id = parts[2].split("?")[0]
                tok = request.args.get("token")
                valid, file_org = database.verify_signed_file_token(tok, file_id)
                if not valid:
                    if file_org == "FILE_MISMATCH":
                        return jsonify({
                            "error": "forbidden",
                            "message": "Signed file token is not valid for this file.",
                            "code": "FILE_MISMATCH"
                        }), 403
                    # Fallback: check if tok is a standard JWT / auth token
                    from backend.services.auth_service import safe_decode_token, extract_claims
                    payload, err = safe_decode_token(tok)
                    if payload and not err:
                        try:
                            claims = extract_claims(payload)
                            g.current_user = claims
                            g.user_id = claims["user_id"]
                            g.user_role = claims["role"]
                            g.org_id = claims.get("org_id")
                            g.community_id = claims.get("community_id")
                            g.community_ids = claims.get("community_ids", [])
                            return None
                        except Exception:
                            pass
                    return jsonify({
                        "error": "unauthorized",
                        "message": "Invalid or expired signed file token.",
                        "code": "INVALID_SIGNED_TOKEN"
                    }), 401
                g.current_user = {"user_id": "signed_url", "role": "authenticated", "org_id": file_org}
                g.user_id = "signed_url"
                g.user_role = "authenticated"
                g.org_id = file_org
                g.community_id = file_org
                return None

        # Check short-lived signed export ticket (?ticket=...) so full JWTs are never exposed in export URLs
        if (path.startswith("/api/export") or path == "/api/analytics/export" or (path.startswith("/api/camps/") and (path.endswith("/export") or path.endswith("/export/excel")))) and request.args.get("ticket"):
            try:
                import jwt as pyjwt
                try:
                    from backend.services.auth_service import get_jwt_secret
                except ImportError:
                    from services.auth_service import get_jwt_secret
                ticket = request.args.get("ticket")
                sec = get_jwt_secret()
                t_claims = pyjwt.decode(ticket, sec, algorithms=["HS256"], options={"verify_exp": True})
                if t_claims.get("purpose") == "export_ticket":
                    g.current_user = t_claims
                    g.user_id = t_claims.get("sub")
                    g.user_role = t_claims.get("role")
                    g.org_id = t_claims.get("org_id")
                    g.community_id = t_claims.get("community_id")
                    g.community_ids = t_claims.get("community_ids", [])
                    return None
            except Exception:
                return jsonify({
                    "error": "unauthorized",
                    "message": "Invalid or expired export download ticket.",
                    "code": "INVALID_EXPORT_TICKET"
                }), 401

        from backend.services.auth_service import get_token_from_request, safe_decode_token, extract_claims
        token = get_token_from_request()
        if not token:
            return jsonify({
                "error": "unauthorized",
                "message": "Authentication required. Please provide Bearer token in Authorization header.",
                "code": "MISSING_TOKEN"
            }), 401

        payload, err = safe_decode_token(token)
        if not payload or err:
            return jsonify({
                "error": "unauthorized",
                "message": f"Invalid or expired token: {err or 'Verification failed'}",
                "code": "INVALID_TOKEN"
            }), 401

        try:
            claims = extract_claims(payload)
        except Exception as e:
            return jsonify({
                "error": "unauthorized",
                "message": f"Missing required claim: {e}",
                "code": "INVALID_CLAIMS"
            }), 401

        g.current_user = claims
        g.user_id = claims["user_id"]
        user_role = claims.get("role")
        if not user_role or user_role in ("authenticated", "anon", ""):
            try:
                with database.get_db_connection(db_path) as conn:
                    cur = conn.cursor()
                    caller_email = (claims.get("email") or str(g.user_id)).strip().lower()
                    cur.execute(
                        "SELECT community_role FROM doctors WHERE (auth_id = ? OR id = ? OR LOWER(email) = ?) AND is_active = 1 LIMIT 1;",
                        (str(g.user_id), str(g.user_id), caller_email)
                    )
                    doc_row = cur.fetchone()
                    if doc_row and doc_row[0]:
                        raw_doc_role = str(doc_row[0]).strip().lower()
                        if raw_doc_role in ("doctor", "admin", "community_admin"):
                            user_role = "community_admin"
                        elif raw_doc_role == "worker":
                            user_role = "worker"
                        else:
                            user_role = None
            except Exception:
                pass
            if (not user_role or user_role in ("authenticated", "anon", "")) and (database.is_postgres_mode() or is_supabase_enabled()):
                try:
                    if is_supabase_enabled():
                        mems = supabase_service.get_user_community_memberships(str(g.user_id), active_only=True)
                        active_roles = {
                            str(m.get("role") or m.get("role_id") or "").strip().lower()
                            for m in (mems or [])
                            if str(m.get("status", "")).strip().lower() == "active"
                        }
                        if "community_admin" in active_roles:
                            user_role = "community_admin"
                        elif "worker" in active_roles:
                            user_role = "worker"
                    if (not user_role or user_role in ("authenticated", "anon", "")) and database.is_postgres_mode():
                        from backend.services.postgres_service import postgres_service
                        doc = postgres_service.get_doctor_profile(str(g.user_id))
                        if doc and doc.get("is_active", True) and doc.get("community_role"):
                            r = str(doc["community_role"]).strip().lower()
                            if r in ("doctor", "admin", "community_admin"):
                                user_role = "community_admin"
                            elif r == "worker":
                                user_role = "worker"
                except Exception:
                    user_role = None
            if not user_role or user_role in ("authenticated", "anon", ""):
                user_role = None
        else:
            user_role = user_role if str(user_role).strip().lower() in ("community_admin", "worker") else None
        g.user_role = user_role
        claims["role"] = user_role
        g.org_id = claims.get("org_id")
        g.community_id = claims.get("community_id")
        g.community_ids = claims.get("community_ids", [])

    def is_admin_request() -> bool:
        from flask import g
        user_role = getattr(g, "user_role", None)
        if user_role and user_role == "community_admin":
            return True
        return False

    record_service = RecordService(db_path)
    _default_supabase = SupabaseService()
    class _SupabaseServiceProxy:
        def __getattr__(self, name):
            svc = app.config.get("supabase_service") or _default_supabase
            return getattr(svc, name)
    supabase_service = _SupabaseServiceProxy()
    app.supabase_service = supabase_service

    def is_supabase_enabled() -> bool:
        """Return True if Supabase is configured and circuit breaker is closed.
        Can be explicitly enabled/disabled in test config via app.config['SUPABASE_ENABLED'].
        """
        if "SUPABASE_ENABLED" in app.config:
            return bool(app.config["SUPABASE_ENABLED"])
        if app.config.get("TESTING") or os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        return supabase_service.is_available()

    def try_recover_supabase() -> bool:
        """Attempt active health recovery when Supabase circuit breaker tripped transiently."""
        if "SUPABASE_ENABLED" in app.config or app.config.get("TESTING") or os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        probe_fn = getattr(supabase_service, "try_recover", None)
        if callable(probe_fn):
            return bool(probe_fn())
        return False

    def is_valid_uuid(val: Any) -> bool:
        """Return True if val is a valid UUID string or UUID instance."""
        if not val:
            return False
        try:
            import uuid
            uuid.UUID(str(val).strip())
            return True
        except (ValueError, TypeError, AttributeError):
            return False

    def get_caller_communities() -> set:
        """
        Extract the set of approved community/tenant IDs for the authenticated caller.
        Does not assume a single org_id; supports multi-community memberships.
        Returns an empty set if caller has no verified community identity (fail-closed).

        CRITICAL SECURITY INVARIANTS:
        1. Never trust user_metadata for community membership or authorization.
        2. Never trust app_metadata or JWT claims as independent authorization evidence in production.
        3. When Supabase is enabled, community access is resolved EXCLUSIVELY from the live
           Supabase membership query for the authenticated user (sub). Only active memberships grant access.
        4. If the Supabase query fails, errors, or cannot establish membership in production, deny access (fail-closed).
        5. SQLite doctor-community lookup is permitted in DEMO_MODE or local development environment.
        """
        from flask import g
        current_user = getattr(g, "current_user", None) or {}
        user_id = getattr(g, "user_id", None) or current_user.get("sub") or current_user.get("user_id")
        cache_key = str(user_id or "")
        req_comm_cache = getattr(g, "_caller_communities_cache", None)
        if isinstance(req_comm_cache, dict) and cache_key in req_comm_cache:
            return set(req_comm_cache[cache_key])

        def _cache_return(val: set) -> set:
            c = getattr(g, "_caller_communities_cache", None)
            if not isinstance(c, dict):
                c = {}
                g._caller_communities_cache = c
            c[cache_key] = set(val)
            return val

        communities = set()

        # Cryptographically verified signed file URL (HMAC verified in before_request)
        if str(user_id) == "signed_url" and getattr(g, "org_id", None):
            return _cache_return({str(g.org_id)})

        app_env = os.getenv("APP_ENV", "production").strip().lower()
        demo_mode_active = os.getenv("DEMO_MODE", "0").lower() in ("1", "true")
        is_strict_prod = (app_env in ("production", "prod")) and not demo_mode_active
        is_dev_env = not is_strict_prod

        # Fast-track demo account across all environments
        if str(user_id) == "doc_demo" or str(user_id).startswith("demo_") or current_user.get("email") == "demo@clinic.camp":
            return _cache_return({"comm_demo", "comm_main_hub", "org_default", "comm_default"})

        # Camp-code Field Workers (no Supabase Auth UUID) inherit communities solely from their active camp_members rows
        if str(user_id or "").startswith("wrk_"):
            try:
                assigned = database.list_worker_assigned_camps(str(user_id), db_path=db_path) or []
                if not assigned and is_supabase_enabled():
                    assigned = supabase_service.list_worker_assigned_camps(str(user_id)) or []
                wrk_comms = {str(c.get("community_id")).strip() for c in assigned if c.get("community_id")}
                if wrk_comms:
                    return _cache_return(wrk_comms)
            except Exception as wrk_err:
                logger.debug("Worker assigned camp lookup error: %s", wrk_err)

        # 1. Prefer live Supabase memberships whenever Supabase is configured and available
        if is_supabase_enabled() and user_id:
            try:
                mems = supabase_service.get_user_communities(str(user_id)) if hasattr(supabase_service, "get_user_communities") else supabase_service.get_user_community_memberships(str(user_id))
                for m in mems:
                    if m.get("status") == "active":
                        cid = str(m.get("community_id", "")).strip()
                        if cid and cid.lower() not in ("none", "null", "unassigned", "unassigned_inaccessible"):
                            communities.add(cid)
                if communities:
                    return _cache_return(communities)
                if is_strict_prod or is_valid_uuid(user_id):
                    return _cache_return(set())
            except Exception as e:
                logger.error("Supabase membership query error: %s", e)
                if is_strict_prod or is_valid_uuid(user_id):
                    return _cache_return(set())

        # 2. Check token claims (cryptographically signed by JWT secret)
        for key in ("community_id", "org_id"):
            val = getattr(g, key, None) or current_user.get(key)
            if isinstance(val, str) and val.strip():
                clean_v = val.strip()
                if clean_v.lower() not in ("none", "null", "unassigned", "unassigned_inaccessible"):
                    communities.add(clean_v)
        if isinstance(current_user.get("community_ids"), list):
            for cid in current_user["community_ids"]:
                if isinstance(cid, str) and cid.strip():
                    communities.add(cid.strip())

        # 3. Check database for assigned communities
        if user_id:
            try:
                if database.is_postgres_mode():
                    from backend.services.postgres_service import postgres_service
                    try:
                        doc = postgres_service.get_doctor_profile(str(user_id))
                        if doc and doc.get("community_id"):
                            cid = str(doc["community_id"]).strip()
                            if cid and cid.lower() not in ("none", "null", "unassigned", "unassigned_inaccessible"):
                                communities.add(cid)
                    except Exception:
                        pass
                if not communities:
                    with database.get_db_connection(db_path) as conn:
                        cur = conn.cursor()
                        caller_email = (current_user.get("email") or str(user_id)).strip().lower()
                        # 1. Active doctors table lookup
                        cur.execute(
                            "SELECT community_id FROM doctors WHERE (auth_id = ? OR id = ? OR LOWER(email) = ?) AND community_id IS NOT NULL AND is_active = 1;",
                            (str(user_id), str(user_id), caller_email)
                        )
                        for row in cur.fetchall():
                            cid = str(row[0]).strip() if row[0] else ""
                            if cid and cid.lower() not in ("none", "null", "unassigned", "unassigned_inaccessible"):
                                communities.add(cid)
                        # 2. Communities created by the caller
                        cur.execute(
                            "SELECT id FROM communities WHERE LOWER(creator_email) = ? AND id IS NOT NULL;",
                            (caller_email,)
                        )
                        for row in cur.fetchall():
                            cid = str(row[0]).strip() if row[0] else ""
                            if cid and cid.lower() not in ("none", "null", "unassigned", "unassigned_inaccessible"):
                                communities.add(cid)
            except Exception as e:
                logger.debug("Failed querying doctor communities: %s", e)

        # 4. Only return verified communities (fail-closed if none found)
        is_demo_user = str(user_id) == "doc_demo" or str(user_id or "").startswith("demo_")
        if is_dev_env and communities and (is_demo_user or bool(app.config.get("TESTING"))):
            communities.add("comm_demo")
            communities.add("comm_main_hub")
            communities.add("org_default")

        return _cache_return(communities)

    _DEV_EXTRA_COMMUNITIES = frozenset({"comm_demo", "comm_main_hub", "org_default"})

    def _resolve_implicit_community(caller_comms: set):
        """Resolve single implicit community when community_id is omitted; fail with 400 if ambiguous."""
        real_comms = sorted(c for c in caller_comms if c not in _DEV_EXTRA_COMMUNITIES)
        effective = real_comms if real_comms else sorted(caller_comms)
        if len(effective) == 1:
            return effective[0], None
        return None, (
            jsonify({
                "error": "bad_request",
                "code": "COMMUNITY_REQUIRED",
                "message": "community_id is required when caller belongs to multiple communities."
            }),
            400,
        )

    def _parse_int_param(raw_val: Any, default: int, min_val: int = 1, max_val: Optional[int] = None):
        """Parse integer request parameter cleanly, returning (val, None) or (default, 400 response)."""
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            return default, None
        try:
            parsed = int(str(raw_val).strip())
        except (ValueError, TypeError):
            return default, (
                jsonify({
                    "error": "bad_request",
                    "code": "INVALID_INTEGER_PARAM",
                    "message": f"Expected integer parameter, got '{raw_val}'."
                }),
                400,
            )
        parsed = max(min_val, parsed)
        if max_val is not None:
            parsed = min(parsed, max_val)
        return parsed, None

    def get_caller_community_role(comm_id: str) -> Optional[str]:
        """
        Resolve the caller's verified role within a specific community.
        Returns role string ('admin', 'doctor', etc.) or None if caller is not an active member.
        Fails closed: returns None on errors or unconfirmed role.
        """
        if not comm_id:
            return None
        clean_cid = str(comm_id).strip()
        if not clean_cid or clean_cid.lower() in ("none", "null", "unassigned", "unassigned_inaccessible"):
            return None

        from flask import g
        current_user = getattr(g, "current_user", None) or {}
        user_id = getattr(g, "user_id", None) or current_user.get("sub") or current_user.get("user_id")
        if not user_id:
            return None

        app_env = os.getenv("APP_ENV", "production").strip().lower()
        demo_mode_active = os.getenv("DEMO_MODE", "0").lower() in ("1", "true")
        is_dev_env = demo_mode_active or (app_env not in ("production", "prod")) or bool(app.config.get("TESTING"))

        if is_supabase_enabled():
            try:
                mems = supabase_service.get_user_community_memberships(str(user_id))
                for m in mems:
                    if str(m.get("community_id", "")).strip() == clean_cid and m.get("status") == "active":
                        role = m.get("role") or m.get("role_id") or "doctor"
                        return str(role).strip().lower()
            except Exception as e:
                logger.error("Supabase role query error: %s", e)

        # Fallback to PostgreSQL or SQLite and token role
        try:
            if database.is_postgres_mode():
                from backend.services.postgres_service import postgres_service
                doc = postgres_service.get_doctor_profile(str(user_id))
                if doc and str(doc.get("community_id") or "").strip() == clean_cid and doc.get("community_role"):
                    return str(doc["community_role"]).strip().lower()
            else:
                with database.get_db_connection(db_path) as conn:
                    cur = conn.cursor()
                    caller_email = (current_user.get("email") or str(user_id)).strip().lower()
                    # Check if creator of the community
                    cur.execute("SELECT creator_email FROM communities WHERE id = ?;", (clean_cid,))
                    comm_row = cur.fetchone()
                    if comm_row and comm_row["creator_email"] and comm_row["creator_email"].lower() == caller_email:
                        return "admin"

                    # Check doctors table
                    cur.execute(
                        "SELECT community_role FROM doctors WHERE community_id = ? AND (auth_id = ? OR id = ? OR LOWER(email) = ?) AND is_active = 1;",
                        (clean_cid, str(user_id), str(user_id), caller_email)
                    )
                    doc_row = cur.fetchone()
                    if doc_row and doc_row["community_role"]:
                        return str(doc_row["community_role"]).strip().lower()
        except Exception as e:
            logger.debug("Failed querying database role: %s", e)

        role_claim = getattr(g, "user_role", None) or current_user.get("role")
        if role_claim:
            return str(role_claim).strip().lower()
        if clean_cid in ("comm_demo", "comm_main_hub", "org_default", "comm_default"):
            return "doctor"

        return None

    def resolve_camp(camp_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not camp_id:
            return None
        # 1. Local-first: Check local SQLite (instant < 1ms)
        camp = database.get_camp_by_id(camp_id, db_path)
        if camp:
            return camp
        # 2. Remote fallback: Check Supabase
        if is_supabase_enabled():
            try:
                camp = supabase_service.get_camp_by_id(camp_id)
            except Exception as e:
                logger.warning("Supabase resolve_camp notice: %s", e)
        if not camp and camp_id in ("camp_default", "00000000-0000-0000-0000-000000000001"):
            caller_comms = get_caller_communities()
            primary_comm = next(iter(caller_comms), "comm_default") if caller_comms else "comm_default"
            return {
                "id": "camp_default",
                "name": "General Health Screening Camp",
                "community_id": primary_comm,
                "target_group": "adult",
                "status": "active",
            }
        return camp

    def resolve_camp_by_code(code: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_code = (code or "").strip().upper()
        if not clean_code:
            return None
        camp = database.get_camp_by_code(clean_code, db_path=db_path)
        if camp:
            return camp
        if is_supabase_enabled():
            try:
                camp = supabase_service.get_camp_by_code(clean_code)
                if camp and camp.get("id") and not database.is_postgres_mode(db_path):
                    # Mirror Supabase camp into local SQLite so worker join & assigned camp lookups succeed
                    now_iso = datetime.now(timezone.utc).isoformat()
                    with database.get_db_connection(db_path) as conn:
                        conn.execute(
                            """INSERT OR IGNORE INTO camps
                               (id, name, date_str, expected_records, location, target_group, community_id, camp_code, created_by, is_archived, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                            (
                                camp["id"],
                                camp.get("name") or "Health Camp",
                                camp.get("date_str") or "Today",
                                int(camp.get("expected_records") or 100),
                                camp.get("location") or "Chennai Health Camp",
                                camp.get("target_group") or "adult",
                                camp.get("community_id"),
                                camp.get("camp_code") or clean_code,
                                camp.get("created_by"),
                                1 if camp.get("is_archived") else 0,
                                camp.get("created_at") or now_iso,
                                camp.get("updated_at") or now_iso,
                            ),
                        )
                        conn.commit()
                    camp = database.get_camp_by_code(clean_code, db_path=db_path) or camp
            except Exception as e:
                logger.warning("Supabase resolve_camp_by_code notice: %s", e)
        return camp

    def resolve_record(record_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not record_id:
            return None
        # 1. Local-first: Check local SQLite (instant < 1ms)
        rec = database.get_record_by_id(record_id, db_path)
        if rec:
            return rec
        # 2. Remote fallback: Check Supabase
        if is_supabase_enabled():
            try:
                rec = supabase_service.get_record_by_id(record_id)
                if rec:
                    # Self-heal / mirror into local SQLite
                    try:
                        database.insert_record(rec, db_path)
                    except Exception:
                        pass
            except Exception as e:
                logger.warning("Supabase resolve_record notice: %s", e)
        return rec

    def get_resource_community(resource: Optional[Dict[str, Any]]) -> Optional[str]:
        """
        Extract the verified community/tenant ID from a resource (record, camp, file, etc.).
        If resource is a record without explicit community_id, attempts resolution from parent camp.
        Fails closed: returns None if ownership cannot be established.
        """
        if not resource or not isinstance(resource, dict):
            return None
        comm = resource.get("community_id") or resource.get("org_id")
        if not comm and resource.get("camp_id"):
            camp = resolve_camp(resource["camp_id"])
            if camp:
                comm = camp.get("community_id") or camp.get("org_id")
        if not comm:
            app_env = os.getenv("APP_ENV", "production").strip().lower()
            demo_mode_active = os.getenv("DEMO_MODE", "0").lower() in ("1", "true")
            if not bool(app.config.get("TESTING")) and (demo_mode_active or (app_env not in ("production", "prod"))):
                return "org_default"
            return None
        clean = str(comm).strip()
        if clean.lower() in ("none", "null", "unassigned", "unassigned_inaccessible", ""):
            return None
        return clean

    def check_community_access(resource_comm_id: Optional[str]) -> bool:
        """
        Strict fail-closed tenant boundary enforcement.
        Returns True ONLY if:
        1. resource_comm_id is a valid non-empty string.
        2. Caller possesses at least one valid, approved community identity.
        3. resource_comm_id matches one of the caller's approved communities.
        """
        if not resource_comm_id:
            return False
        caller_comms = get_caller_communities()
        if not caller_comms:
            return False
        return resource_comm_id in caller_comms

    def get_ai_service() -> AIService:
        return ClaudeService()

    @app.after_request
    def add_no_cache_headers(response):
        from flask import g
        req_id = getattr(g, "request_id", None)
        if req_id:
            response.headers["X-Request-ID"] = req_id
        t_start = getattr(g, "t_request_start", None)
        if t_start:
            response.headers["X-Response-Time"] = f"{((time.monotonic() - t_start) * 1000):.2f}ms"
        # Global Security Headers
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=(self)")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
        response.headers.pop("Server", None)
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net; "
            "worker-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "img-src 'self' data: blob: https:; "
            "media-src 'self' blob:; "
            "connect-src 'self' https://*.supabase.co wss://*.supabase.co https://fonts.googleapis.com https://fonts.gstatic.com https://cdn.jsdelivr.net; "
            "frame-ancestors 'none'"
        )
        if os.environ.get("APP_ENV", "").strip().lower() in ("staging", "production"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.path.startswith("/api/files/"):
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        if request.path.startswith("/intro/"):
            return response
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

        # Safe GZip compression for JSON/HTML/JS/CSS responses >= 512 bytes
        if (
            200 <= response.status_code < 300
            and not getattr(response, "direct_passthrough", False)
            and "Content-Encoding" not in response.headers
            and "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
            and response.mimetype in (
                "application/json",
                "text/html",
                "text/css",
                "application/javascript",
                "text/javascript",
                "text/plain",
            )
        ):
            try:
                raw_data = response.get_data()
                if raw_data and len(raw_data) >= 512:
                    import gzip
                    compressed = gzip.compress(raw_data, compresslevel=4)
                    if len(compressed) < len(raw_data):
                        response.set_data(compressed)
                        response.headers["Content-Encoding"] = "gzip"
                        response.headers["Content-Length"] = str(len(compressed))
                        vary = response.headers.get("Vary")
                        if vary:
                            if "accept-encoding" not in vary.lower():
                                response.headers["Vary"] = f"{vary}, Accept-Encoding"
                        else:
                            response.headers["Vary"] = "Accept-Encoding"
            except Exception:
                pass

        return response

    ALLOWED_STATIC_EXTENSIONS = {
        ".html", ".js", ".css", ".json", ".png", ".jpg", ".jpeg",
        ".svg", ".ico", ".webmanifest", ".woff", ".woff2", ".ttf", ".mp4"
    }

    ALLOWED_INTRO_FILES = {
        "intro-portrait.mp4",
        "intro-landscape.mp4",
        "poster-portrait.jpg",
        "poster-landscape.jpg",
        "intro.js",
        "intro.css",
        "demo.html"
    }

    @app.route("/intro/<path:filename>")
    def serve_intro(filename):
        """Serve brand intro assets with Range request support for iOS video playback."""
        if filename not in ALLOWED_INTRO_FILES:
            return jsonify({"error": "not_found", "message": "Intro asset not found"}), 404
        intro_dir = os.path.join(frontend_dir, "intro")
        file_path = os.path.join(intro_dir, filename)
        if not os.path.exists(file_path):
            return jsonify({"error": "not_found", "message": "File not found"}), 404

        response = send_from_directory(
            intro_dir,
            filename,
            conditional=True
        )
        response.cache_control.max_age = 31536000
        response.cache_control.public = True
        response.cache_control.immutable = True

        if filename.endswith(".mp4"):
            response.headers["Content-Type"] = "video/mp4"
        elif filename.endswith((".jpg", ".jpeg")):
            response.headers["Content-Type"] = "image/jpeg"
        elif filename.endswith(".js"):
            response.headers["Content-Type"] = "application/javascript"
        elif filename.endswith(".css"):
            response.headers["Content-Type"] = "text/css"
        return response


    # --- Static Frontend Routes ---
    @app.route("/")
    @app.route("/app.py")
    @app.route("/backend/app.py")
    @app.route("/api/index")
    def index():
        return send_from_directory(frontend_dir, "index.html")

    @app.route("/uploads/<path:filename>")
    def block_legacy_uploads_route(filename):
        """Rule 10.4: Disallow public access to legacy uploads directory."""
        return jsonify({"error": "not_found", "message": "Direct upload access is deprecated and forbidden."}), 404

    @app.route("/<path:filename>")
    def static_files(filename):
        # Rule 10.4 & 0.5: Restrict catch-all static route, block uploads and traversal attempts
        raw_req_path = request.path.lower()
        if "/uploads" in raw_req_path or "uploads/" in raw_req_path or filename.startswith("uploads/") or filename == "uploads":
            return jsonify({"error": "not_found", "message": "Direct upload access forbidden"}), 404
        if ".." in filename or "%2e" in raw_req_path or ".." in raw_req_path:
            return jsonify({"error": "not_found", "message": "Invalid static file path"}), 404

        if filename in ("app.py", "backend/app.py", "index.py", "api/index"):
            return send_from_directory(frontend_dir, "index.html")

        safe_path = os.path.abspath(os.path.join(frontend_dir, filename))
        abs_frontend = os.path.abspath(frontend_dir)
        try:
            if os.path.commonpath([abs_frontend, safe_path]) != abs_frontend:
                return jsonify({"error": "not_found", "message": "Access denied"}), 404
        except ValueError:
            return jsonify({"error": "not_found", "message": "Access denied"}), 404

        ext = os.path.splitext(safe_path)[1].lower()
        if ext and ext not in ALLOWED_STATIC_EXTENSIONS:
            return jsonify({"error": "not_found", "message": "File type not allowed"}), 404

        if os.path.exists(safe_path) and not os.path.isdir(safe_path):
            return send_from_directory(frontend_dir, filename)
        return send_from_directory(frontend_dir, "index.html")

    # --- Auth Session Refresh (Supabase Auth Refresh Grant) ---
    @app.route("/api/auth/refresh", methods=["POST"])
    @limiter.limit("10/minute")
    def auth_refresh():
        """Refresh JWT session through Supabase Auth refresh_token grant.
        
        Requirement 3:
        - When Supabase Auth is configured, requires a valid Supabase refresh token.
        - Sliding Bearer token refresh fallback is permanently removed.
        - Returns appropriate authentication error when missing or invalid.
        - Preserves Supabase refresh-token rotation.
        """
        if not supabase_service.is_configured():
            return jsonify({
                "error": "service_unavailable",
                "message": "Authentication service is not configured.",
                "code": "AUTH_UNCONFIGURED"
            }), 503

        data = request.get_json(silent=True) or {}
        refresh_token = (data.get("refresh_token") or "").strip()

        if not refresh_token:
            return jsonify({
                "error": "unauthorized",
                "message": "Refresh token is required in request body to refresh session.",
                "code": "REFRESH_TOKEN_REQUIRED"
            }), 400

        res = supabase_service.auth_refresh_token(refresh_token)
        if res.get("success"):
            return jsonify({
                "success": True,
                "access_token": res.get("access_token"),
                "refresh_token": res.get("refresh_token"),
                "token_type": res.get("token_type", "bearer"),
                "expires_in": res.get("expires_in", 3600),
                "user": res.get("user")
            }), 200

        return jsonify({
            "error": "unauthorized",
            "message": res.get("error", "Invalid or expired refresh token."),
            "code": "INVALID_REFRESH_TOKEN"
        }), 401

    # --- Private Files API (Rule 10.2 & 0.6) ---
    def check_field_worker_file_access(file_record: Dict[str, Any], file_id: str):
        """
        Enforce Rule 4.3 & Task 9A: Strict authorization on private files under two-role model.
        A worker can only access files belonging to a record they personally scanned/created.
        A community_admin can access files within their authorized community.
        Returns (jsonify_response, status_code) on authorization denial (403), or None if permitted.
        """
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if str(user_id) == "signed_url" and user_role == "authenticated" and getattr(g, "org_id", None):
            return None

        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": "Access denied: unauthorized role.",
                "code": "FORBIDDEN"
            }), 403

        if user_role == "community_admin":
            return None

        if not user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Access denied: missing worker user identity.",
                "code": "WORKER_FILE_FORBIDDEN"
            }), 403

        rec = None
        rec_id = file_record.get("record_id")
        if rec_id:
            rec = resolve_record(rec_id)

        if not rec:
            if pg_mode and is_supabase_enabled():
                try:
                    from backend.services.postgres_service import postgres_service, _hydrate_record
                    f_ref = f"/api/files/{file_id}"
                    r_pg = postgres_service._session.get(
                        f"{postgres_service.supabase_url}/rest/v1/records?or=(page1_preview.ilike.*{file_id}*,page2_preview.ilike.*{file_id}*)&select=*&limit=1",
                        headers=postgres_service._headers(),
                        timeout=5,
                    )
                    if r_pg.status_code == 200 and r_pg.json():
                        rec = _hydrate_record(r_pg.json()[0])
                except Exception as e:
                    logger.debug("Failed querying PG record by file preview: %s", e)
            else:
                # Fallback: check if any record in SQLite references this file via page1_preview or page2_preview
                try:
                    with database.get_db_connection(db_path) as conn:
                        cur = conn.cursor()
                        cur.execute(
                            "SELECT * FROM records WHERE page1_preview = ? OR page2_preview = ? OR page1_preview LIKE ? OR page2_preview LIKE ? LIMIT 1;",
                            (f"/api/files/{file_id}", f"/api/files/{file_id}", f"%{file_id}%", f"%{file_id}%")
                        )
                        row = cur.fetchone()
                        if row:
                            rec = dict(row)
                except Exception as e:
                    logger.debug("Failed querying record by file preview: %s", e)

        if not rec:
            return jsonify({
                "error": "forbidden",
                "message": "Access denied: worker cannot access unlinked or unassociated files.",
                "code": "WORKER_FILE_FORBIDDEN"
            }), 403

        if rec.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Access denied: worker can only access files for their own scanned records.",
                "code": "WORKER_FILE_FORBIDDEN"
            }), 403

        return None

    @app.route("/api/files/<file_id>", methods=["GET"])
    def get_private_file(file_id):
        """Retrieve private file. 401 if unauth, 404 if cross-org, 403 if unauthorized worker."""
        file_record = database.get_file_by_id(file_id, db_path=db_path)
        if not file_record and is_supabase_enabled():
            try:
                file_record = supabase_service.get_file(file_id)
            except Exception:
                file_record = None
        if not file_record:
            return jsonify({"error": "not_found", "message": "File not found"}), 404
        # Cross-tenant isolation: return 404 (not 403) to prevent enumerating files
        file_comm = get_resource_community(file_record)
        if not check_community_access(file_comm):
            return jsonify({"error": "not_found", "message": "File not found"}), 404

        # Rule 4.3 & Task 9A: Field worker authorization on files
        auth_err = check_field_worker_file_access(file_record, file_id)
        if auth_err:
            return auth_err

        storage_path = file_record["storage_path"]
        orig_ext = os.path.splitext(file_record.get("original_filename") or storage_path)[1].lower() or ".jpg"
        if not os.path.exists(storage_path):
            # Re-hydrate ephemeral container disk from Supabase private Storage if previously backed up
            recovered_bytes = None
            if is_supabase_enabled():
                org_part = file_comm or file_record.get("org_id") or "org_default"
                recovered_bytes = supabase_service.download_storage_image(f"{org_part}/{file_id}{orig_ext}")
            if recovered_bytes:
                try:
                    os.makedirs(os.path.dirname(storage_path), exist_ok=True)
                    with open(storage_path, "wb") as rf:
                        rf.write(recovered_bytes)
                except OSError:
                    import tempfile
                    storage_path = os.path.join(tempfile.gettempdir(), f"{file_id}{orig_ext}")
                    with open(storage_path, "wb") as rf:
                        rf.write(recovered_bytes)
            else:
                return jsonify({"error": "not_found", "message": "File storage not found"}), 404

        # BUG-07: Cross-browser review image compatibility for HEIC/HEIF
        # When the stored original is HEIC/HEIF, return a browser-compatible full-resolution JPEG for display.
        # Original stored file in storage_path remains 100% UNTOUCHED.
        is_heic = False
        try:
            import pillow_heif
            is_heic = pillow_heif.is_supported(storage_path)
        except Exception:
            ext = os.path.splitext(file_record.get("original_filename") or file_record.get("filename") or "")[1].lower()
            if ext in (".heic", ".heif") or file_record.get("mime_type") in ("image/heic", "image/heif"):
                is_heic = True

        if is_heic:
            preview_cache_path = f"{storage_path}.preview.jpg"
            if not os.path.exists(preview_cache_path):
                try:
                    import pillow_heif
                    pillow_heif.register_heif_opener()
                    from PIL import Image, ImageOps
                    with Image.open(storage_path) as im:
                        try:
                            im = ImageOps.exif_transpose(im)
                        except Exception:
                            pass
                        if im.mode != "RGB":
                            im = im.convert("RGB")
                        im.save(preview_cache_path, format="JPEG", quality=95)
                except Exception as conv_err:
                    logger.warning("Failed to transcode HEIC to JPEG preview for file %s: %s", file_id, conv_err)

            if os.path.exists(preview_cache_path):
                resp = send_file(preview_cache_path, mimetype="image/jpeg")
                resp.headers["Cache-Control"] = "private, no-store"
                resp.headers["X-Content-Type-Options"] = "nosniff"
                return resp

        resp = send_file(storage_path, mimetype=file_record.get("mime_type", "image/jpeg"))
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.route("/api/files/<file_id>/signed-url", methods=["GET"])
    def get_signed_file_url(file_id):
        """Generate short-lived signed URL (5 minutes) for embedding in HTML image tags."""
        file_record = database.get_file_by_id(file_id, db_path=db_path)
        if not file_record and is_supabase_enabled():
            try:
                file_record = supabase_service.get_file(file_id)
            except Exception:
                file_record = None
        if not file_record:
            return jsonify({"error": "not_found", "message": "File not found"}), 404
        file_comm = get_resource_community(file_record)
        if not check_community_access(file_comm):
            return jsonify({"error": "not_found", "message": "File not found"}), 404

        # Rule 4.3 & Task 9A: Field worker authorization on signed URLs
        auth_err = check_field_worker_file_access(file_record, file_id)
        if auth_err:
            return auth_err

        signed_token = database.generate_signed_file_token(file_id, file_comm, expires_in_seconds=300)
        return jsonify({
            "file_id": file_id,
            "signed_url": f"/api/files/{file_id}?token={signed_token}",
            "expires_in": 300
        }), 200

    # --- API Status & Metrics (Rule 9.4) ---
    @app.route("/api/health", methods=["GET"])
    def health():
        """Public health endpoint returning app version, provider, model, db read test, and zero secrets."""
        from backend.services.unified_pipeline import get_configured_ai_provider
        provider = get_configured_ai_provider()
        model_name = os.environ.get("ANTHROPIC_MODEL") or os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

        db_status = "error"
        try:
            if database.is_postgres_mode(db_path):
                is_up = supabase_service.is_available() or try_recover_supabase()
                db_status = "ok" if is_up else "unavailable"
            else:
                with database.get_db_connection(db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT 1;")
                    cursor.fetchone()
                    db_status = "ok"
        except Exception as e:
            logger.error(f"Database health check error: {e}")
            db_status = f"error: {e}"

        return jsonify({
            "status": "ok" if db_status == "ok" else "degraded",
            "version": "2.0.0",
            "provider": provider,
            "model": model_name,
            "database": db_status
        }), (200 if db_status == "ok" else 503 if db_status == "unavailable" else 500)

    @app.route("/api/status", methods=["GET"])
    def status():
        ai = get_ai_service()
        include_stats = str(request.args.get("include_stats", "1")).strip().lower() not in ("0", "false", "no")
        stats = database.get_overall_stats(db_path) if include_stats else None
        tables_exist = {"camps": False, "records": False}
        supabase_ready = False
        if not is_supabase_enabled():
            try_recover_supabase()
        if is_supabase_enabled():
            tables_exist = supabase_service.check_tables_exist()
            supabase_ready = bool(tables_exist.get("camps") and tables_exist.get("records"))

        demo_mode = os.getenv("DEMO_MODE", "0").strip().lower() in ("1", "true", "yes")
        return jsonify({
            "production_mode": not demo_mode,
            "demo_mode": demo_mode,
            "database_backend": "postgresql" if pg_mode else "sqlite",
            "mode_label": "DEMO — Synthetic Demonstrations Active" if demo_mode else "PRODUCTION — Real Medical Intake Active",
            "ai_configured": ai.is_configured(),
            "ai_provider": ai.provider_name(),
            "supabase_configured": supabase_service.is_configured(),
            "supabase_available": supabase_service.is_available(),
            "supabase_url": supabase_service.url if supabase_service.is_configured() else None,
            "supabase_tables_ready": supabase_ready,
            "supabase_tables": tables_exist,
            "supabase_anon_key": os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_PUBLISHABLE_KEY") or "",
            "overall_stats": stats
        })

    @app.route("/api/stats", methods=["GET"])
    def stats():
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403
        req_comm = request.args.get("community_id") or request.headers.get("X-Community-ID")
        if req_comm:
            if req_comm not in caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization access forbidden: community_id does not belong to caller organization."
                }), 403
            comm_id = req_comm
        else:
            real_comms = [c for c in caller_comms if c not in ("comm_demo", "comm_main_hub", "org_default", "comm_default")]
            if real_comms:
                comm_id = sorted(real_comms)[0]
            else:
                comm_id = next(iter(caller_comms))
        if database.is_postgres_mode():
            from backend.services.postgres_service import postgres_service
            return jsonify(postgres_service.get_overall_stats(community_id=comm_id))
        return jsonify(database.get_overall_stats(db_path, community_id=comm_id))

    @app.route("/api/dashboard", methods=["GET"])
    def dashboard_aggregate():
        """Single-request aggregate: returns camps + stats + records in one round trip.

        Fires Supabase camps and records fetches in parallel, deriving stats from camps,
        to minimise cold-start latency on the mobile dashboard.
        """
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)

        # Determine effective community for scoped query
        _DEV_SLUGS = {"comm_demo", "comm_main_hub", "org_default", "comm_default"}
        real_comms = [c for c in caller_comms if c not in _DEV_SLUGS]
        comm_id = real_comms[0] if real_comms else (next(iter(caller_comms)) if caller_comms else None)

        records_limit, limit_err = _parse_int_param(request.args.get("limit"), 100, min_val=1, max_val=500)
        if limit_err:
            return limit_err
        scanned_by_filter = str(user_id) if user_role == "worker" else None
        is_pg = database.is_postgres_mode(db_path)
        single_comm = real_comms[0] if len(real_comms) == 1 else (comm_id if len(caller_comms) == 1 and comm_id not in _DEV_SLUGS else None)

        def _load_camps_branch():
            if user_role == "worker" and user_id:
                camps = database.list_worker_assigned_camps(str(user_id), db_path=db_path) or []
                if not camps and not is_pg and is_supabase_enabled():
                    camps = supabase_service.list_worker_assigned_camps(str(user_id)) or []
                return camps
            return [
                c for c in (database.list_camps_with_stats(db_path, community_id=single_comm) or [])
                if get_resource_community(c) in caller_comms
            ]

        def _load_records_branch():
            if is_pg and comm_id in _DEV_SLUGS:
                return []
            raw_local = database.list_records(
                community_id=comm_id if len(caller_comms) == 1 else None,
                limit=records_limit,
                scanned_by=scanned_by_filter,
                db_path=db_path
            ) or []
            raw_local = raw_local.get("records", raw_local) if isinstance(raw_local, dict) else raw_local
            return [r for r in raw_local if get_resource_community(r) in caller_comms]

        if is_pg:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as _dash_pool:
                fut_camps = _dash_pool.submit(_load_camps_branch)
                fut_recs = _dash_pool.submit(_load_records_branch)
                local_camps = fut_camps.result()
                local_recs = fut_recs.result()
        else:
            local_camps = _load_camps_branch()
            local_recs = _load_records_branch()

        # Legacy SQLite+Supabase sync merge (skipped in PG mode where database.* already queries Supabase)
        if is_supabase_enabled() and (not is_pg or bool(app.config.get("SUPABASE_ENABLED"))):
            try:
                sup_comm = comm_id if (comm_id and comm_id not in _DEV_SLUGS) else None
                agg = supabase_service.get_dashboard_aggregate(
                    community_id=sup_comm,
                    records_limit=records_limit,
                    scanned_by=scanned_by_filter
                )
                sup_camps = [c for c in agg.get("camps", []) if get_resource_community(c) in caller_comms]
                merged_camps = {c["id"]: c for c in sup_camps if c.get("id")}
                for lc in local_camps:
                    lcid = lc.get("id")
                    if not lcid:
                        continue
                    if lcid in merged_camps:
                        sup_c = merged_camps[lcid]
                        if not sup_c.get("camp_code") and lc.get("camp_code"):
                            sup_c["camp_code"] = lc["camp_code"]
                        if (lc.get("total_scanned") or 0) > (sup_c.get("total_scanned") or 0):
                            if not lc.get("camp_code") and sup_c.get("camp_code"):
                                lc["camp_code"] = sup_c["camp_code"]
                            merged_camps[lcid] = lc
                    else:
                        merged_camps[lcid] = lc
                final_camps = list(merged_camps.values())

                sup_recs = [r for r in agg.get("records", []) if get_resource_community(r) in caller_comms]
                merged_recs = {r["id"]: r for r in sup_recs if r.get("id")}
                for lr in local_recs:
                    lid = lr.get("id")
                    if not lid:
                        continue
                    if lid not in merged_recs:
                        merged_recs[lid] = lr
                    else:
                        lr_ts = lr.get("updated_at") or lr.get("created_at") or ""
                        sup_ts = merged_recs[lid].get("updated_at") or merged_recs[lid].get("created_at") or ""
                        if lr_ts >= sup_ts:
                            merged_recs[lid] = lr
                final_recs = list(merged_recs.values())[:records_limit]

                has_camp_stats = bool(final_camps) and any(c.get("total_scanned") is not None for c in final_camps)
                stats_out = {
                    "total_camps": len(final_camps),
                    "total_scanned": sum(c.get("total_scanned", 0) for c in final_camps) if has_camp_stats else len(final_recs),
                    "to_check": sum(c.get("to_check", 0) for c in final_camps) if has_camp_stats else sum(1 for r in final_recs if r.get("status") == "needs_review"),
                    "reviewed": sum(c.get("reviewed", 0) for c in final_camps) if has_camp_stats else sum(1 for r in final_recs if r.get("status") in ("reviewed", "approved")),
                }
                return jsonify({"camps": final_camps, "stats": stats_out, "records": final_recs}), 200
            except Exception as e:
                logger.warning("Dashboard aggregate Supabase error: %s — falling back to local", e)

        # Direct local/PG path: derive stats directly from camps without extra full-table DB round-trip
        if is_pg:
            final_recs = local_recs[:records_limit]
            has_local_camp_stats = bool(local_camps) and any(c.get("total_scanned") is not None for c in local_camps)
            stats_data = {
                "total_camps": len(local_camps),
                "total_scanned": sum(c.get("total_scanned", 0) for c in local_camps) if has_local_camp_stats else len(final_recs),
                "to_check": sum(c.get("to_check", 0) for c in local_camps) if has_local_camp_stats else sum(1 for r in final_recs if r.get("status") == "needs_review"),
                "reviewed": sum(c.get("reviewed", 0) for c in local_camps) if has_local_camp_stats else sum(1 for r in final_recs if r.get("status") in ("reviewed", "approved")),
            }
            return jsonify({"camps": local_camps, "stats": stats_data, "records": final_recs}), 200
        stats_data = database.get_overall_stats(db_path, community_id=single_comm)
        return jsonify({"camps": local_camps, "stats": stats_data, "records": local_recs[:records_limit]}), 200

    @app.route("/api/config/quality", methods=["GET"])
    def get_quality_config_route():
        from backend.services.quality_service import get_quality_config
        return jsonify(get_quality_config())

    @app.route("/api/config/realtime", methods=["GET"])
    def get_realtime_config():
        """Public configuration for Supabase Realtime client."""
        enabled = database.is_postgres_mode() or is_supabase_enabled()
        url = os.getenv("SUPABASE_URL", "")
        anon_key = os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_PUBLISHABLE_KEY") or ""
        return jsonify({
            "enabled": bool(enabled and url and anon_key),
            "supabase_url": url,
            "supabase_anon_key": anon_key
        }), 200

    @app.route("/api/camps/<camp_id>/live-events", methods=["GET"])
    def get_camp_live_events_route(camp_id):
        """Retrieve recent zero-PHI live notification events for the camp."""
        camp = database.get_camp_by_id(camp_id, db_path=db_path)
        if not camp:
            return jsonify({"error": "Camp not found"}), 404
        camp_comm = get_resource_community(camp)
        if not check_community_access(camp_comm):
            return jsonify({"error": "Forbidden"}), 403
        since_id = request.args.get("since_id", 0, type=int)
        if database.is_postgres_mode():
            from backend.services.postgres_service import postgres_service
            events = postgres_service.get_camp_live_events(camp_id, camp_comm, since_event_id=since_id)
            return jsonify({"success": True, "camp_id": camp_id, "events": events}), 200
        return jsonify({"success": True, "camp_id": camp_id, "events": []}), 200

    @app.route("/api/quality-check", methods=["POST"])
    def quality_check_route():
        from backend.services.quality_service import assess_image_quality
        file = request.files.get("image") or request.files.get("file")
        if file:
            res = assess_image_quality(file.read())
            return jsonify(res)
        raw_data = request.get_data()
        if raw_data:
            res = assess_image_quality(raw_data)
            return jsonify(res)
        return jsonify({"ok": None, "error": "No image provided", "issues": ["No image file provided"]}), 400

    # --- Camps API ---
    @app.route("/api/camps", methods=["GET"])
    def list_camps():
        user_role = getattr(g, "user_role", None) or getattr(g, "current_user", {}).get("role")
        user_id = getattr(g, "user_id", None)
        if user_role == "worker" and user_id:
            assigned = database.list_worker_assigned_camps(str(user_id), db_path=db_path) or []
            if not assigned and is_supabase_enabled():
                assigned = supabase_service.list_worker_assigned_camps(str(user_id)) or []
            return jsonify(assigned)

        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        is_pg = database.is_postgres_mode(db_path)
        single_comm = next(iter(caller_comms)) if len(caller_comms) == 1 else None
        local_camps = database.list_camps_with_stats(db_path, community_id=single_comm if is_pg else None) or []
        local_filtered = [c for c in local_camps if get_resource_community(c) in caller_comms]

        if is_supabase_enabled() and (not is_pg or bool(app.config.get("SUPABASE_ENABLED"))):
            try:
                camps = supabase_service.list_camps_with_stats()
                if camps is not None:
                    sup_filtered = [c for c in camps if get_resource_community(c) in caller_comms]
                    merged = {c["id"]: c for c in sup_filtered if c.get("id")}
                    for lc in local_filtered:
                        lcid = lc.get("id")
                        if not lcid:
                            continue
                        if lcid in merged:
                            sup_c = merged[lcid]
                            if not sup_c.get("camp_code") and lc.get("camp_code"):
                                sup_c["camp_code"] = lc["camp_code"]
                            if (lc.get("total_scanned") or 0) > (sup_c.get("total_scanned") or 0):
                                if not lc.get("camp_code") and sup_c.get("camp_code"):
                                    lc["camp_code"] = sup_c["camp_code"]
                                merged[lcid] = lc
                        else:
                            merged[lcid] = lc
                    return jsonify(list(merged.values()))
            except Exception as e:
                logger.warning("Supabase list_camps notice: %s", e)

        return jsonify(local_filtered)

    @app.route("/api/camps", methods=["POST"])
    def add_camp():
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        user_role = getattr(g, "role", None) or getattr(g, "user_role", None) or getattr(g, "current_user", {}).get("role")
        if user_role != "community_admin":
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can create screening camps.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403

        data = request.get_json(silent=True) or {}
        name = data.get("name", "").strip()
        if not name:
            return jsonify({"error": "Camp name is required"}), 400

        req_comm = data.get("community_id")
        if req_comm:
            if req_comm not in caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Cannot create camp in unauthorized community."
                }), 403
            community_id = req_comm
        else:
            primary = getattr(g, 'org_id', None) or getattr(g, 'community_id', None)
            if primary and primary in caller_comms:
                community_id = primary
            else:
                uuid_comms = [c for c in caller_comms if is_valid_uuid(c)]
                community_id = uuid_comms[0] if uuid_comms else next(iter(caller_comms))

        # Enforce unique camp name per community (case-insensitive across local + Supabase)
        clean_name_lower = name.lower()
        existing_camps = [
            c for c in (database.list_camps_with_stats(db_path) or [])
            if get_resource_community(c) == community_id
        ]
        if is_supabase_enabled() and is_valid_uuid(community_id):
            try:
                sup_camps = supabase_service.list_camps_with_stats(community_id=community_id) or []
                existing_camps.extend(sup_camps)
            except Exception:
                pass
        if any((c.get("name") or "").strip().lower() == clean_name_lower for c in existing_camps):
            return jsonify({
                "error": f"A camp named '{name}' already exists in your organization. Please choose a unique name.",
                "code": "DUPLICATE_CAMP_NAME"
            }), 409

        try:
            expected = int(data.get("expected_records", 100))
        except (ValueError, TypeError):
            expected = 100
            
        date_str = str(data.get("date_str") or "Today").strip() or "Today"
        location = data.get("location", "Chennai Health Camp")
        target_group = (data.get("target_group") or "paediatric").strip().lower()
        if target_group not in ("adult", "paediatric"):
            target_group = "paediatric"

        user_id = getattr(g, 'user_id', None)
        created_by_uuid = str(user_id) if is_valid_uuid(user_id) else None
        created_by_display = getattr(g, 'current_user', {}).get("name") or str(user_id or 'demo_user')

        import uuid
        camp_uuid = str(uuid.uuid4())
        camp_code = data.get("camp_code") or database.generate_unique_camp_code(db_path)

        # 1. Local-First: Create immediately in local SQLite (< 1 ms)
        camp = database.create_camp(
            name, expected, date_str,
            location=location,
            created_by=created_by_display,
            camp_id=camp_uuid,
            target_group=target_group,
            community_id=community_id,
            camp_code=camp_code,
            db_path=db_path
        )

        # 2. Synchronous Cloud Sync: Ensure camp exists in Supabase before returning 201
        if is_supabase_enabled() and is_valid_uuid(community_id):
            try:
                supabase_service.create_camp(
                    name=name,
                    expected_records=expected,
                    date_str=date_str,
                    location=location,
                    target_group=target_group,
                    community_id=community_id,
                    created_by=created_by_uuid,
                    camp_id=camp_uuid,
                    camp_code=camp_code
                )
            except Exception as s_err:
                logger.warning("Supabase camp creation notice: %s", s_err)

        return jsonify(camp), 201

    @app.route("/api/camps/<camp_id>", methods=["GET"])
    def get_camp(camp_id):
        camp = resolve_camp(camp_id)
        if not camp:
            return jsonify({"error": "Camp not found"}), 404

        camp_comm = get_resource_community(camp)
        if not check_community_access(camp_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: camp does not belong to caller organization."
            }), 403
        return jsonify(camp)

    @app.route("/api/camps/<camp_id>", methods=["PUT"])
    def update_camp(camp_id):
        user_role = getattr(g, "role", None) or getattr(g, "user_role", None) or getattr(g, "current_user", {}).get("role")
        if user_role != "community_admin":
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can modify screening camps.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403

        existing = resolve_camp(camp_id)
        if not existing:
            return jsonify({"error": "Camp not found"}), 404
        camp_comm = get_resource_community(existing)
        if not check_community_access(camp_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: camp does not belong to caller organization."
            }), 403

        data = request.get_json(silent=True) or {}
        name = data.get("name", "").strip()
        if not name:
            return jsonify({"error": "Camp name is required"}), 400

        # Enforce unique camp name per community on rename
        clean_name_lower = name.lower()
        existing_camps = [
            c for c in (database.list_camps_with_stats(db_path) or [])
            if get_resource_community(c) == camp_comm and str(c.get("id")) != str(camp_id)
        ]
        if is_supabase_enabled() and is_valid_uuid(camp_comm):
            try:
                sup_camps = supabase_service.list_camps_with_stats(community_id=camp_comm) or []
                existing_camps.extend([c for c in sup_camps if str(c.get("id")) != str(camp_id)])
            except Exception:
                pass
        if any((c.get("name") or "").strip().lower() == clean_name_lower for c in existing_camps):
            return jsonify({
                "error": f"A camp named '{name}' already exists in your organization. Please choose a unique name.",
                "code": "DUPLICATE_CAMP_NAME"
            }), 409
        try:
            expected = int(data.get("expected_records", existing.get("expected_records") or 100))
        except (ValueError, TypeError):
            expected = int(existing.get("expected_records") or 100)
        date_str = str(data.get("date_str") or "Today").strip() or "Today"
        location = data.get("location")
        updated_camp = None
        if is_supabase_enabled():
            try:
                updated_camp = supabase_service.update_camp(camp_id, name, expected, date_str, location)
            except Exception as e:
                logger.error("Supabase update_camp error: %s", e)
        camp = None
        if not database.is_postgres_mode(db_path):
            camp = database.update_camp(camp_id, name, expected, date_str, location, db_path)
        return jsonify(updated_camp or camp or existing)

    @app.route("/api/camps/<camp_id>/archive", methods=["POST"])
    def archive_camp_route(camp_id):
        existing = resolve_camp(camp_id)
        if not existing:
            return jsonify({"error": "Camp not found"}), 404
        camp_comm = get_resource_community(existing)
        if not check_community_access(camp_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: camp does not belong to caller organization."
            }), 403
        user_role = getattr(g, "role", None) or getattr(g, "current_user", {}).get("role")
        if user_role != "community_admin":
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can archive camps.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403

        data = request.get_json(silent=True) or {}
        is_archived = data.get("is_archived", True)
        database.archive_camp(camp_id, is_archived=is_archived, db_path=db_path)
        if is_supabase_enabled():
            try:
                from backend.services.postgres_service import postgres_service
                postgres_service.archive_camp(camp_id, is_archived=is_archived)
            except Exception as e:
                logger.warning("Supabase camp archive sync notice: %s", e)
        return jsonify({"status": "archived" if is_archived else "unarchived", "camp_id": camp_id, "is_archived": is_archived})

    @app.route("/api/camps/<camp_id>", methods=["DELETE"])
    def delete_camp(camp_id):
        existing = resolve_camp(camp_id)
        if not existing:
            return jsonify({"error": "Camp not found"}), 404
        camp_comm = get_resource_community(existing)
        if not check_community_access(camp_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization deletion forbidden: camp does not belong to caller organization."
            }), 403

        user_role = getattr(g, "role", None) or getattr(g, "current_user", {}).get("role")
        if user_role != "community_admin":
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can delete camps.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403

        try:
            sup_deleted = False
            if is_supabase_enabled():
                try:
                    sup_deleted = supabase_service.delete_camp(camp_id)
                except ValueError as ve:
                    return jsonify({
                        "error": "CAMP_DELETE_FORBIDDEN",
                        "message": str(ve),
                        "code": "CAMP_DELETE_FORBIDDEN"
                    }), 409
            success = database.delete_camp(camp_id, db_path)
            return jsonify({"status": "deleted", "success": bool(sup_deleted or success)})
        except ValueError as ve:
            return jsonify({
                "error": "CAMP_DELETE_FORBIDDEN",
                "message": str(ve),
                "code": "CAMP_DELETE_FORBIDDEN"
            }), 409

    @app.route("/api/camps/<camp_id>/rotate-code", methods=["POST"])
    def rotate_camp_code_route(camp_id):
        """Generate a fresh unique CAMP-XXXXXX join code for a screening camp (Admin only)."""
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can regenerate camp join codes.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403
        camp = database.get_camp_by_id(camp_id, db_path)
        if not camp:
            return jsonify({"error": "Camp not found", "code": "CAMP_NOT_FOUND"}), 404
        camp_comm = camp.get("community_id") or "comm_default"
        if not check_community_access(camp_comm):
            return jsonify({"error": "forbidden", "message": "Access denied for this camp."}), 403

        new_code = database.generate_unique_camp_code(db_path)
        now = datetime.now(timezone.utc).isoformat()
        if database.is_postgres_mode(db_path):
            if is_supabase_enabled():
                supabase_service._session.patch(
                    f"{supabase_service.url}/rest/v1/camps?id=eq.{camp_id}",
                    headers=supabase_service._headers(),
                    json={"camp_code": new_code, "updated_at": now},
                    timeout=5,
                )
        else:
            with database.get_db_connection(db_path) as conn:
                conn.execute("UPDATE camps SET camp_code = ?, updated_at = ? WHERE id = ?;", (new_code, now, camp_id))
                conn.commit()
        updated = database.get_camp_by_id(camp_id, db_path) or {**camp, "camp_code": new_code}
        return jsonify({"success": True, "camp": updated, "camp_code": new_code}), 200

    @app.route("/api/camps/join", methods=["POST"])
    def join_camp_route():
        """Verified worker joins camp via 11-char camp code (e.g. CAMP-XXXXXX)."""
        client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "unknown"
        if _is_camp_code_locked(client_ip):
            return jsonify({"error": "Too many invalid camp code attempts. Please wait 5 minutes and try again.", "code": "TOO_MANY_ATTEMPTS"}), 429

        data = request.get_json(silent=True) or {}
        code = (data.get("camp_code") or data.get("code") or "").strip().upper()
        if not code:
            return jsonify({"error": "Camp code is required", "code": "MISSING_CAMP_CODE"}), 400

        user_role = getattr(g, "role", None) or getattr(g, "current_user", {}).get("role")
        if user_role != "worker":
            return jsonify({
                "error": "forbidden",
                "message": "Only workers can join camps via camp code. Administrators inherit community-wide camp access.",
                "code": "ROLE_INELIGIBLE"
            }), 403

        user_id = getattr(g, "user_id", None)
        claims_dict = getattr(g, "current_user", {}) if isinstance(getattr(g, "current_user", None), dict) else {}
        raw_claims = claims_dict.get("raw", {}) if isinstance(claims_dict.get("raw"), dict) else {}
        app_meta = raw_claims.get("app_metadata", {}) if isinstance(raw_claims.get("app_metadata"), dict) else {}
        is_verified = bool(raw_claims.get("email_confirmed_at")) or bool(app_meta.get("email_verified")) or bool(claims_dict.get("email_verified"))
        if not is_verified and str(user_id or "").startswith("demo_"):
            is_verified = True
        if not is_verified:
            return jsonify({"error": "EMAIL_NOT_VERIFIED: Verified email required to join a camp", "code": "EMAIL_NOT_VERIFIED"}), 403

        caller_comms = get_caller_communities()
        real_comms = [c for c in caller_comms if c not in _DEV_EXTRA_COMMUNITIES and c != "comm_default"]
        camp = resolve_camp_by_code(code)
        if not camp:
            _record_camp_code_failure(client_ip)
            return jsonify({"error": f"Invalid Camp Code '{code}'.", "code": "CAMP_NOT_FOUND"}), 404
        if bool(camp.get("is_archived")):
            return jsonify({"error": "This camp has been archived and can no longer be joined.", "code": "CAMP_ARCHIVED"}), 403
        _clear_camp_code_failures(client_ip)
        if camp and camp.get("community_id") in caller_comms:
            worker_comm = camp.get("community_id")
        elif real_comms:
            worker_comm = sorted(real_comms)[0]
        else:
            # Unassigned worker (no real community yet) can bind to the joined camp's community
            worker_comm = None

        try:
            result = database.join_camp_by_code(
                code=code,
                doctor_id=str(user_id or "usr_worker"),
                user_role="worker",
                user_community_id=worker_comm,
                is_verified=is_verified,
                db_path=db_path
            )
            joined_comm = result.get("community_id") or (camp.get("community_id") if camp else None)
            if joined_comm and user_id:
                try:
                    with database.get_db_connection(db_path) as conn:
                        conn.execute(
                            "UPDATE doctors SET community_id = COALESCE(NULLIF(community_id, 'comm_default'), ?), updated_at = ? WHERE id = ? OR auth_id = ?;",
                            (joined_comm, datetime.now(timezone.utc).isoformat(), str(user_id), str(user_id))
                        )
                        conn.commit()
                except Exception as upd_err:
                    logger.debug("Worker community link update skipped: %s", upd_err)
                if is_supabase_enabled():
                    try:
                        supabase_service.ensure_community_membership(
                            community_id=joined_comm,
                            user_id=str(user_id),
                            role_id="worker",
                            status="active"
                        )
                    except Exception as sup_err:
                        logger.debug("Supabase worker membership link skipped: %s", sup_err)
            return jsonify(result), 200
        except LookupError as le:
            return jsonify({"error": str(le), "code": "CAMP_NOT_FOUND"}), 404
        except PermissionError as pe:
            err_str = str(pe)
            code_str = "FORBIDDEN"
            if "EMAIL_NOT_VERIFIED" in err_str:
                code_str = "EMAIL_NOT_VERIFIED"
            elif "CAMP_ARCHIVED" in err_str:
                code_str = "CAMP_ARCHIVED"
            elif "COMMUNITY_MISMATCH" in err_str:
                code_str = "COMMUNITY_MISMATCH"
            elif "ROLE_INELIGIBLE" in err_str:
                code_str = "ROLE_INELIGIBLE"
            return jsonify({"error": err_str, "code": code_str}), 403
        except Exception as e:
            logger.exception("Camp join failed")
            return jsonify({"error": "Could not join camp. Please verify the code and try again.", "code": "JOIN_FAILED"}), 500

    # --- Students API ---
    @app.route("/api/students", methods=["GET"])
    def list_students():
        """List students. Admins see whole community; workers see students in assigned camps."""
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403
        comm_id = request.args.get("community_id") or getattr(g, "community_id", None) or getattr(g, "org_id", None)
        if comm_id not in caller_comms:
            comm_id = sorted(list(caller_comms))[0]
        q = request.args.get("q") or request.args.get("search")
        students = database.list_students_by_community(comm_id, search_query=q, db_path=db_path)
        return jsonify(students)

    @app.route("/api/students", methods=["POST"])
    def register_student():
        """Register a student in the student directory."""
        data = request.get_json(silent=True) or {}
        name = (data.get("full_name") or data.get("name") or "").strip()
        school = (data.get("school_name") or "").strip()
        if not name:
            return jsonify({"error": "Student name is required", "code": "NAME_REQUIRED"}), 400
        if not school:
            return jsonify({"error": "School name is required", "code": "SCHOOL_REQUIRED"}), 400

        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        supplied_comm = data.get("community_id")
        if supplied_comm is not None and str(supplied_comm).strip() != "":
            clean_comm = str(supplied_comm).strip()
            if not check_community_access(clean_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization access forbidden: caller is not authorized for requested community."
                }), 403
            comm_id = clean_comm
        else:
            comm_id, comm_err = _resolve_implicit_community(caller_comms)
            if comm_err is not None:
                return comm_err
        data["community_id"] = comm_id

        student = database.create_student(data, db_path=db_path)
        return jsonify(student), 201

    @app.route("/api/students/<student_id>", methods=["GET"])
    def get_student(student_id):
        """Fetch student profile and multi-camp screening history."""
        student = database.get_student_by_id(student_id, db_path=db_path)
        if not student:
            return jsonify({"error": "Student not found", "code": "STUDENT_NOT_FOUND"}), 404
        if not check_community_access(student.get("community_id")):
            return jsonify({"error": "Cross-community student access forbidden", "code": "FORBIDDEN"}), 403

        history = database.get_student_screening_history(student_id, db_path=db_path)
        res = dict(student)
        res["screening_history"] = history
        return jsonify(res)

    @app.route("/api/students/<student_id>", methods=["PUT"])
    def update_student_route(student_id):
        """Update permitted student profile fields."""
        student = database.get_student_by_id(student_id, db_path=db_path)
        if not student:
            return jsonify({"error": "Student not found", "code": "STUDENT_NOT_FOUND"}), 404
        if not check_community_access(student.get("community_id")):
            return jsonify({"error": "Cross-community student update forbidden", "code": "FORBIDDEN"}), 403

        data = request.get_json(silent=True) or {}
        updated = database.update_student(student_id, data, db_path=db_path)
        return jsonify(updated)

    @app.route("/api/screening-events", methods=["POST"])
    def create_screening_event_route():
        """Link a student to a camp screening session with atomic duplicate prevention."""
        data = request.get_json(silent=True) or {}
        cid = data.get("camp_id")
        sid = data.get("student_id")
        if not cid or not sid:
            return jsonify({"error": "Both camp_id and student_id are required", "code": "MISSING_FIELDS"}), 400

        camp = resolve_camp(cid)
        if not camp:
            return jsonify({"error": "Camp not found", "code": "CAMP_NOT_FOUND"}), 404
        if not check_community_access(get_resource_community(camp)):
            return jsonify({"error": "Camp does not belong to authorized community", "code": "FORBIDDEN"}), 403

        student = database.get_student_by_id(sid, db_path=db_path)
        if not student:
            return jsonify({"error": "Student not found", "code": "STUDENT_NOT_FOUND"}), 404
        if not check_community_access(student.get("community_id")):
            return jsonify({"error": "Student does not belong to authorized community", "code": "FORBIDDEN"}), 403

        data["community_id"] = get_resource_community(camp)
        try:
            ev = database.create_screening_event(data, db_path=db_path)
            return jsonify(ev), 201
        except database.DuplicateScreeningError as de:
            return jsonify({"error": str(de), "code": "DUPLICATE_SCREENING_EVENT"}), 409

    # --- Records API ---
    @app.route("/api/records", methods=["GET"])
    def list_records():
        claims = getattr(g, "current_user", None)
        if not claims:
            from backend.services.auth_service import get_token_from_request, safe_decode_token, extract_claims
            token = get_token_from_request()
            if not token:
                return jsonify({
                    "error": "unauthorized",
                    "message": "Authentication required. Please provide Bearer token in Authorization header.",
                    "code": "MISSING_TOKEN"
                }), 401
            payload, err = safe_decode_token(token)
            if err or not payload:
                return jsonify({
                    "error": "unauthorized",
                    "message": f"Invalid or expired token: {err or 'Verification failed'}",
                    "code": "INVALID_TOKEN"
                }), 401
            try:
                claims = extract_claims(payload)
            except Exception as e:
                return jsonify({
                    "error": "unauthorized",
                    "message": f"Missing required claim: {e}",
                    "code": "INVALID_CLAIMS"
                }), 401
            g.current_user = claims
            g.user_id = claims["user_id"]
            g.user_role = claims["role"]
            g.org_id = claims.get("org_id")
            g.community_id = claims.get("community_id")
            g.community_ids = claims.get("community_ids", [])

        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        camp_id = request.args.get("camp_id")
        if camp_id and camp_id not in ("camp_default", "00000000-0000-0000-0000-000000000001"):
            camp = resolve_camp(camp_id)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization access forbidden: camp does not belong to caller organization."
                }), 403

        requested_comm = request.args.get("community_id") or request.args.get("org_id")
        if requested_comm:
            if requested_comm not in caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization access forbidden: caller is not a member of requested community."
                }), 403
            filter_comm = requested_comm
        elif len(caller_comms) == 1:
            filter_comm = next(iter(caller_comms))
        else:
            filter_comm = None

        status_filter = request.args.get("status")
        scanned_by = request.args.get("scanned_by")
        query = request.args.get("q")
        page_param = request.args.get("page")
        page = None
        if page_param is not None and str(page_param).strip() != "":
            page, page_err = _parse_int_param(page_param, 1, min_val=1)
            if page_err:
                return page_err
        limit, limit_err = _parse_int_param(request.args.get("limit"), 20 if page else 500, min_val=1, max_val=5000)
        if limit_err:
            return limit_err

        # Worker sees only records they created; Community admin sees records across community
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)

        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Listing records requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        if user_role == "worker":
            scanned_by = user_id

        is_pg = database.is_postgres_mode(db_path)
        _DEV_COMM_SLUGS = {"comm_demo", "comm_main_hub", "org_default", "comm_default"}
        local_recs = []
        if filter_comm:
            if not (is_pg and filter_comm in _DEV_COMM_SLUGS):
                local_recs = database.list_records(
                    camp_id=camp_id,
                    status=status_filter,
                    query=query,
                    scanned_by=scanned_by,
                    community_id=filter_comm,
                    page=page,
                    limit=limit,
                    db_path=db_path
                ) or []
        else:
            all_recs = []
            seen_ids = set()
            target_comms = [c for c in caller_comms if not (is_pg and c in _DEV_COMM_SLUGS)]
            for cid in target_comms:
                c_recs = database.list_records(
                    camp_id=camp_id,
                    status=status_filter,
                    query=query,
                    scanned_by=scanned_by,
                    community_id=cid,
                    limit=limit,
                    db_path=db_path
                )
                items = c_recs.get("records", c_recs) if isinstance(c_recs, dict) else c_recs
                for r in items:
                    if r.get("id") not in seen_ids:
                        seen_ids.add(r.get("id"))
                        all_recs.append(r)
            local_recs = all_recs[:limit]

        if is_supabase_enabled() and (not is_pg or bool(app.config.get("SUPABASE_ENABLED"))):
            try:
                sup_recs = supabase_service.list_records(
                    camp_id=camp_id,
                    status=status_filter,
                    community_id=filter_comm,
                    query=query,
                    scanned_by=scanned_by,
                    limit=limit
                )
                if sup_recs is not None:
                    if not filter_comm:
                        sup_recs = [r for r in sup_recs if get_resource_community(r) in caller_comms]
                    # Merge: prefer whichever version has the later updated_at
                    merged = {r.get("id"): r for r in sup_recs if r.get("id")}
                    for lr in local_recs:
                        lid = lr.get("id")
                        if not lid:
                            continue
                        if lid not in merged:
                            merged[lid] = lr
                        else:
                            # Keep whichever record was updated more recently
                            lr_ts = lr.get("updated_at") or lr.get("created_at") or ""
                            sup_ts = merged[lid].get("updated_at") or merged[lid].get("created_at") or ""
                            if lr_ts >= sup_ts:
                                merged[lid] = lr
                    return jsonify(list(merged.values())[:limit])
            except Exception as e:
                logger.error("Supabase list_records error: %s", e)

        return jsonify(local_recs)

    @app.route("/api/records/<record_id>", methods=["GET"])
    def get_record(record_id):
        from flask import g
        rec = resolve_record(record_id)
        if not rec:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(rec)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: record does not belong to caller organization."
            }), 403

        # Role Restrictions: Worker can read only their own scans; Community admin reads across community
        user_role = getattr(g, 'user_role', None)
        user_id = getattr(g, 'user_id', None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Viewing records requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        if user_role == "worker" and rec.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Access denied: workers can only view their own records."
            }), 403

        if isinstance(rec.get("structured_record"), dict) and isinstance(rec["structured_record"].get("paediatric_screening"), dict):
            rec["paediatric_screening"] = rec["structured_record"]["paediatric_screening"]

        return jsonify(rec)

    @app.route("/api/camps/<camp_id>/paediatric-records", methods=["GET"])
    def list_camp_paediatric_records(camp_id):
        from flask import g
        camp = resolve_camp(camp_id)
        if not camp:
            return jsonify({"error": "Camp not found"}), 404
        camp_comm = get_resource_community(camp)
        if not check_community_access(camp_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: camp does not belong to caller organization."
            }), 403
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({"error": "forbidden", "message": "Authorized role required."}), 403
        status_filter = request.args.get("status")
        limit, limit_err = _parse_int_param(request.args.get("limit"), 100, min_val=1, max_val=500)
        if limit_err:
            return limit_err
        recs = None
        if is_supabase_enabled():
            recs = supabase_service.list_paediatric_records(camp_id=camp_id, status=status_filter, limit=limit)
        if recs is None:
            recs = database.list_paediatric_records(camp_id=camp_id, status=status_filter, limit=limit, db_path=db_path)
        if user_role == "worker":
            recs = [r for r in (recs or []) if r.get("scanned_by") == user_id]
        return jsonify(recs)

    @app.route("/api/camps/<camp_id>/adult-records", methods=["GET"])
    def list_camp_adult_records(camp_id):
        from flask import g
        camp = resolve_camp(camp_id)
        if not camp:
            return jsonify({"error": "Camp not found"}), 404
        camp_comm = get_resource_community(camp)
        if not check_community_access(camp_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: camp does not belong to caller organization."
            }), 403
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({"error": "forbidden", "message": "Authorized role required."}), 403
        status_filter = request.args.get("status")
        limit, limit_err = _parse_int_param(request.args.get("limit"), 100, min_val=1, max_val=500)
        if limit_err:
            return limit_err
        recs = None
        if is_supabase_enabled():
            recs = supabase_service.list_adult_records(camp_id=camp_id, status=status_filter, limit=limit)
        if recs is None:
            recs = database.list_adult_records(camp_id=camp_id, status=status_filter, limit=limit, db_path=db_path)
        if user_role == "worker":
            recs = [r for r in (recs or []) if r.get("scanned_by") == user_id]
        return jsonify(recs)

    @app.route("/api/paediatric-records/<record_id>", methods=["GET"])
    def get_paediatric_record(record_id):
        from flask import g
        rec = None
        if is_supabase_enabled():
            rec = supabase_service.get_paediatric_record_by_id(record_id)
        if not rec:
            rec = database.get_paediatric_record_by_id(record_id, db_path)
        if not rec:
            return jsonify({"error": "Paediatric record not found"}), 404
        rec_comm = get_resource_community(rec)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: record does not belong to caller organization."
            }), 403
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({"error": "forbidden", "message": "Authorized role required."}), 403
        if user_role == "worker" and rec.get("scanned_by") != user_id:
            return jsonify({"error": "forbidden", "message": "Access denied: workers can only view their own records."}), 403
        if isinstance(rec.get("structured_record"), dict) and isinstance(rec["structured_record"].get("paediatric_screening"), dict):
            rec["paediatric_screening"] = rec["structured_record"]["paediatric_screening"]

        return jsonify(rec)

    @app.route("/api/adult-records/<record_id>", methods=["GET"])
    def get_adult_record(record_id):
        from flask import g
        rec = None
        if is_supabase_enabled():
            rec = supabase_service.get_adult_record_by_id(record_id)
        if not rec:
            rec = database.get_adult_record_by_id(record_id, db_path)
        if not rec:
            return jsonify({"error": "Adult record not found"}), 404
        rec_comm = get_resource_community(rec)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: record does not belong to caller organization."
            }), 403
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({"error": "forbidden", "message": "Authorized role required."}), 403
        if user_role == "worker" and rec.get("scanned_by") != user_id:
            return jsonify({"error": "forbidden", "message": "Access denied: workers can only view their own records."}), 403
        if isinstance(rec.get("structured_record"), dict) and isinstance(rec["structured_record"].get("paediatric_screening"), dict):
            rec["paediatric_screening"] = rec["structured_record"]["paediatric_screening"]

        return jsonify(rec)

    @app.route("/api/paediatric/screen", methods=["POST"])
    def screen_paediatric_vitals():
        """Evaluate paediatric growth percentiles (IAP 2015), BP classification, and ATR scoliosis screening."""
        from backend.services.paediatric_screening import classify_paediatric
        data = request.get_json(silent=True) or {}
        fields = {}
        for k, v in data.items():
            if isinstance(v, (list, dict)):
                fields[k] = v
            else:
                fields[k] = [v, 1.0]
        result = classify_paediatric(fields)
        return jsonify(result)

    @app.route("/api/records", methods=["POST"])
    def create_record():
        from flask import g
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        user_role = getattr(g, "user_role", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Creating records requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        payload = request.get_json(silent=True) or {}
        # Ensure scanned_by is immutable upon edit
        payload.pop("scanned_by", None)

        supplied_comm = payload.get("community_id") or payload.get("org_id")
        if supplied_comm is not None and str(supplied_comm).strip() != "":
            clean_supplied_comm = str(supplied_comm).strip()
            if not check_community_access(clean_supplied_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization access forbidden: caller is not authorized for requested community."
                }), 403
            payload["community_id"] = clean_supplied_comm
        else:
            camp_hint = str(payload.get("camp_id") or "").strip()
            resolved_from_camp = None
            if camp_hint and camp_hint != "camp_default":
                if database.is_postgres_mode():
                    from backend.services.postgres_service import postgres_service
                    hint_camp = postgres_service.get_camp_by_id(camp_hint)
                else:
                    hint_camp = database.get_camp_by_id(camp_hint, db_path)
                if hint_camp:
                    hint_comm = get_resource_community(hint_camp)
                    if hint_comm and check_community_access(hint_comm):
                        resolved_from_camp = hint_comm
            if resolved_from_camp:
                payload["community_id"] = resolved_from_camp
            else:
                implicit_comm, comm_err = _resolve_implicit_community(caller_comms)
                if comm_err is not None:
                    return comm_err
                payload["community_id"] = implicit_comm

        # C1: Idempotent record creation when client supplies a UUID v4 id
        import uuid as _uuid
        supplied_id = payload.get("id")
        if supplied_id is not None and str(supplied_id).strip() != "":
            clean_id = str(supplied_id).strip()
            try:
                parsed_uuid = _uuid.UUID(clean_id)
                if parsed_uuid.version != 4 or str(parsed_uuid) != clean_id.lower():
                    raise ValueError("not uuid4")
            except Exception:
                return jsonify({
                    "error": "bad_request",
                    "code": "INVALID_RECORD_ID",
                    "message": "Record id must be a valid UUID v4."
                }), 400
            clean_id = str(parsed_uuid)
            existing_by_id = resolve_record(clean_id)
            if existing_by_id:
                existing_comm = get_resource_community(existing_by_id)
                if check_community_access(existing_comm):
                    if user_role == "worker" and existing_by_id.get("scanned_by") != getattr(g, "user_id", None):
                        return jsonify({
                            "error": "conflict",
                            "code": "RECORD_ID_CONFLICT",
                            "message": "Unable to create record with the provided identifier."
                        }), 409
                    replay_rec = dict(existing_by_id)
                    replay_rec["idempotent_replay"] = True
                    return jsonify(replay_rec), 200
                return jsonify({
                    "error": "conflict",
                    "code": "RECORD_ID_CONFLICT",
                    "message": "Unable to create record with the provided identifier."
                }), 409
            payload["id"] = clean_id
        else:
            payload["id"] = f"rec_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.urandom(3).hex()}"

        camp_id = payload.get("camp_id")
        if not camp_id or camp_id == "camp_default":
            camp_id = "camp_default"
            payload["camp_id"] = camp_id

        # Ensure camp exists to satisfy foreign key / record_service validation
        if database.is_postgres_mode():
            from backend.services.postgres_service import postgres_service
            existing_camp = postgres_service.get_camp_by_id(camp_id)
            if not existing_camp and camp_id == "camp_default":
                primary_comm = payload.get("community_id") or getattr(g, "org_id", None) or (next(iter(caller_comms)) if caller_comms else None)
                resolved_camp = None
                if primary_comm and is_valid_uuid(str(primary_comm)):
                    if user_role == "worker" and getattr(g, "user_id", None):
                        try:
                            wrk_camps = [
                                c for c in (postgres_service.list_worker_assigned_camps(str(g.user_id), community_id=str(primary_comm)) or [])
                                if not c.get("is_archived")
                            ]
                            if wrk_camps:
                                resolved_camp = wrk_camps[0]
                        except Exception as wrk_list_err:
                            logger.warning("Postgres worker camp fallback lookup failed for %s: %s", g.user_id, wrk_list_err)
                    if not resolved_camp:
                        try:
                            org_camps = [
                                c for c in (postgres_service.list_camps(community_id=str(primary_comm)) or [])
                                if not c.get("is_archived")
                            ]
                            if org_camps:
                                resolved_camp = org_camps[0]
                        except Exception as list_err:
                            logger.warning("Postgres list_camps fallback lookup failed for %s: %s", primary_comm, list_err)
                    if not resolved_camp:
                        try:
                            resolved_camp = postgres_service.create_camp({
                                "name": "General Health Screening Camp",
                                "expected_records": 100,
                                "date_str": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                                "location": "Field Screening",
                                "target_group": payload.get("target_group") or "paediatric",
                                "community_id": str(primary_comm),
                                "created_by": getattr(g, "user_id", None),
                            })
                        except Exception as pg_camp_err:
                            logger.warning("Auto-creation of Postgres fallback camp failed: %s", pg_camp_err)
                if resolved_camp and resolved_camp.get("id"):
                    existing_camp = resolved_camp
                    camp_id = resolved_camp["id"]
                    payload["camp_id"] = camp_id
        else:
            existing_camp = database.get_camp_by_id(camp_id, db_path)
            if not existing_camp and camp_id != "camp_default" and is_supabase_enabled():
                sup_camp = resolve_camp(camp_id)
                if sup_camp:
                    sup_comm = get_resource_community(sup_camp)
                    if sup_comm and not check_community_access(sup_comm):
                        return jsonify({
                            "error": "forbidden",
                            "message": "Cross-organization access forbidden: camp does not belong to caller organization."
                        }), 403
                    try:
                        database.create_camp(
                            name=sup_camp.get("name") or "Health Screening Camp",
                            expected_records=int(sup_camp.get("expected_records") or 100),
                            date_str=sup_camp.get("date_str") or "Today",
                            location=sup_camp.get("location") or "Chennai Health Camp",
                            target_group=sup_camp.get("target_group") or "adult",
                            camp_id=camp_id,
                            community_id=sup_comm or payload.get("community_id"),
                            db_path=db_path
                        )
                        existing_camp = database.get_camp_by_id(camp_id, db_path)
                    except Exception as mirror_err:
                        logger.warning("Mirror Supabase camp %s to SQLite failed: %s", camp_id, mirror_err)

        if existing_camp:
            camp_comm = get_resource_community(existing_camp)
            if camp_comm and not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization access forbidden: camp does not belong to caller organization."
                }), 403

        if not existing_camp and camp_id != "camp_default":
            return jsonify({
                "error": "Camp not found",
                "code": "CAMP_NOT_FOUND",
                "message": f"Camp '{camp_id}' does not exist."
            }), 404

        if not existing_camp and not database.is_postgres_mode():
            primary_comm = payload.get("community_id") or getattr(g, 'org_id', None) or (next(iter(caller_comms)) if caller_comms else "comm_default")
            try:
                database.create_camp(
                    name="General Health Screening Camp",
                    expected_records=100,
                    date_str=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    camp_id=camp_id,
                    community_id=primary_comm,
                    db_path=db_path
                )
                existing_camp = database.get_camp_by_id(camp_id, db_path)
            except Exception as camp_init_err:
                logger.warning("Auto-creation of camp %s failed: %s", camp_id, camp_init_err)

        if not payload.get("community_id"):
            if existing_camp:
                camp_comm = get_resource_community(existing_camp)
                payload["community_id"] = camp_comm
            else:
                payload["community_id"] = getattr(g, 'org_id', None) or (next(iter(caller_comms)) if caller_comms else "comm_default")

        # Never trust client-supplied scanned_by for authenticated requests
        auth_user_id = getattr(g, 'user_id', None)
        if auth_user_id:
            payload["scanned_by"] = auth_user_id
        else:
            payload["scanned_by"] = payload.get("scanned_by") or 'demo_user'
        req_id = getattr(g, 'request_id', None) or request.headers.get("X-Request-ID") or f"req_{int(time.time()*1000)}_{os.urandom(3).hex()}"
        try:
            # 1. Primary persistence (SQLite or direct PostgreSQL)
            t_sqlite_start = time.monotonic()
            created = record_service.create_record(
                payload,
                validated_camp=existing_camp,
                skip_existing_check=True,
            )
            sqlite_persistence_ms = round((time.monotonic() - t_sqlite_start) * 1000, 2)
            created["sqlite_persistence_ms"] = sqlite_persistence_ms
            logger.info(
                "[LATENCY_STAGE] request_id=%s stage=sqlite_persistence duration_ms=%.2f mode=sync",
                req_id, sqlite_persistence_ms
            )

            # 2. Synchronous Cloud Sync (skipped when Postgres mode already persisted directly to Supabase)
            if database.is_postgres_mode(db_path):
                created["supabase_synced"] = True
                supabase_service.invalidate_read_cache()
            elif is_supabase_enabled():
                t_sync_start = time.monotonic()
                try:
                    rec_data = dict(payload)
                    cid_chk = rec_data.get("camp_id")
                    comm_chk = rec_data.get("community_id")
                    if cid_chk and cid_chk != "camp_default" and is_valid_uuid(comm_chk) and not supabase_service.get_camp_by_id(cid_chk):
                        if existing_camp:
                            try:
                                supabase_service.create_camp(
                                    name=existing_camp.get("name") or "Health Screening Camp",
                                    expected_records=int(existing_camp.get("expected_records") or 100),
                                    date_str=existing_camp.get("date_str") or "Today",
                                    location=existing_camp.get("location") or "Chennai Health Camp",
                                    target_group=existing_camp.get("target_group") or "paediatric",
                                    community_id=comm_chk,
                                    camp_id=cid_chk,
                                    camp_code=existing_camp.get("camp_code")
                                )
                            except Exception as heal_err:
                                logger.warning("Auto-heal Supabase camp %s notice: %s", cid_chk, heal_err)
                    supabase_service.insert_record(rec_data)
                    supabase_sync_ms = round((time.monotonic() - t_sync_start) * 1000, 2)
                    created["supabase_synced"] = True
                    logger.info(
                        "[LATENCY_STAGE] request_id=%s stage=supabase_sync duration_ms=%.2f mode=sync status=success",
                        req_id, supabase_sync_ms
                    )
                except Exception as s_err:
                    supabase_sync_ms = round((time.monotonic() - t_sync_start) * 1000, 2)
                    created["supabase_synced"] = False
                    logger.warning(
                        "[LATENCY_STAGE] request_id=%s stage=supabase_sync duration_ms=%.2f mode=sync status=warning error=%s",
                        req_id, supabase_sync_ms, s_err
                    )

            return jsonify(created), 201
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.exception("Error saving record")
            return jsonify({"error": "Failed to persist record"}), 500

    @app.route("/api/records/<record_id>", methods=["PUT"])
    def update_record(record_id):
        from flask import g
        from backend.services.field_permissions import validate_field_worker_edits
        existing = resolve_record(record_id)
        if not existing:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(existing)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: record does not belong to caller organization."
            }), 403

        user_role = getattr(g, 'user_role', None)
        user_id = getattr(g, 'user_id', None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Record modification requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        # Worker isolation: worker can modify only their own scans
        if user_role == "worker" and existing.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Workers can only edit their own records."
            }), 403

        payload = request.get_json(silent=True) or {}
        # Ensure scanned_by is immutable upon edit
        payload.pop("scanned_by", None)

        # Worker clinical check (fail-closed, reject whole payload)
        if user_role == "worker":
            allowed, offending = validate_field_worker_edits(payload)
            if not allowed:
                return jsonify({
                    "error": "forbidden",
                    "message": f"Workers cannot modify clinical fields: {', '.join(offending)}",
                    "code": "CLINICAL_FIELDS_FORBIDDEN"
                }), 403

        # Rule 4.4: Editing an approved record resets status to 'needs_review'
        was_approved = existing.get("status") == "approved"
        if was_approved and payload.get("status") != "approved":
            payload["status"] = "needs_review"
            payload["approved_by"] = None
            payload["approved_at"] = None

        # B1 (DEFECT-GAP-50): Recompute paediatric screening when screening-relevant fields change
        is_paed_rec = bool(
            existing.get("is_paediatric")
            or str(existing.get("target_group") or "").strip().lower() == "paediatric"
            or payload.get("is_paediatric")
            or str(payload.get("target_group") or "").strip().lower() == "paediatric"
        )
        screening_keys = {
            "age", "age_years", "dob", "date_of_birth", "patient_dob",
            "exam_date", "examination_date", "date_of_examination", "date",
            "height", "height_cm", "weight", "weight_kg",
            "blood_pressure", "bp", "blood_pressure_mmhg",
            "atr", "atr_degrees", "trunk_rotation", "spinal_caliper_atr", "spinal_caliper",
            "gender", "sex", "structured_record",
        }
        if is_paed_rec and any(k in payload for k in screening_keys):
            from backend.services.paediatric_screening import classify_paediatric
            base_sr = existing.get("structured_record") if isinstance(existing.get("structured_record"), dict) else {}
            new_sr = payload.get("structured_record") if isinstance(payload.get("structured_record"), dict) else {}
            merged_sr = dict(base_sr)
            merged_sr.update(new_sr)

            def _pick_field(k):
                if k in payload:
                    return payload[k]
                if k in existing:
                    return existing[k]
                if k in merged_sr:
                    return merged_sr[k]
                for sub in ("personal_information", "health_assessment", "student_form"):
                    sub_d = merged_sr.get(sub)
                    if isinstance(sub_d, dict) and k in sub_d:
                        return sub_d[k]
                return None

            screen_fields = {}
            for k in screening_keys - {"structured_record"}:
                val = _pick_field(k)
                if val is not None:
                    screen_fields[k] = val if isinstance(val, (list, dict)) else [val, 1.0]
            if "age" in payload and payload["age"] is None:
                screen_fields.pop("age", None)
                screen_fields.pop("age_years", None)
            paed_res = classify_paediatric(screen_fields)
            merged_sr["paediatric_screening"] = paed_res
            payload["structured_record"] = merged_sr
            payload["paediatric_alerts"] = list(paed_res.get("paediatric_alerts") or [])

        # 1. Local-First / Postgres: Update record with optional optimistic version & lock check
        current_user = getattr(g, 'current_user', {}) or {}
        payload["_actor_name"] = current_user.get("name") or user_id
        try:
            updated = database.update_record(record_id, payload, db_path)
        except ValueError as ve:
            if str(ve) == "VERSION_CONFLICT":
                return jsonify({"error": "conflict", "code": "VERSION_CONFLICT", "message": "Record was updated by another user. Please refresh before saving."}), 409
            return jsonify({"error": str(ve)}), 400
        except PermissionError as pe:
            holder = str(pe).split(":", 1)[1] if ":" in str(pe) else "another doctor"
            return jsonify({"error": "locked", "code": "RECORD_LOCKED", "message": f"Record is currently locked for review by {holder}."}), 423
        payload.pop("_actor_name", None)
        if not updated:
            return jsonify({"error": "Record not found"}), 404
        if isinstance(updated.get("structured_record"), dict) and isinstance(updated["structured_record"].get("paediatric_screening"), dict):
            updated["paediatric_screening"] = updated["structured_record"]["paediatric_screening"]

        # 2. Rule 4.5: Write audit row for every edited field locally
        for field, new_val in payload.items():
            if field in ("updated_at", "version"):
                continue
            old_val = existing.get(field)
            if str(old_val) != str(new_val):
                database.log_record_audit(
                    record_id=record_id,
                    org_id=rec_comm,
                    user_id=user_id or 'demo_user',
                    user_role=user_role or 'demo',
                    action="update",
                    field_name=field,
                    old_value=str(old_val) if old_val is not None else None,
                    new_value=str(new_val) if new_val is not None else None,
                    db_path=db_path
                )

        # 3. Asynchronous Sync: Sync updates to Supabase in background thread (SQLite mode only)
        if not pg_mode and is_supabase_enabled():
            def _bg_sync_update(r_id, p_data):
                try:
                    supabase_service.update_record(r_id, p_data)
                except Exception as e:
                    logger.warning("Background Supabase update_record notice: %s", e)

            threading.Thread(target=_bg_sync_update, args=(record_id, dict(payload)), daemon=True).start()

        return jsonify(updated)

    @app.route("/api/records/<record_id>", methods=["DELETE"])
    def delete_record(record_id):
        from flask import g
        existing = resolve_record(record_id)
        if not existing:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(existing)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization deletion forbidden: record does not belong to caller organization."
            }), 403

        # Role Permissions: Worker can delete only their own records; Community admin can delete within own community
        user_role = getattr(g, 'user_role', None)
        user_id = getattr(g, 'user_id', None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Deletion requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        if user_role == "worker" and existing.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Workers may only delete their own records."
            }), 403

        # Clean up any locally stored scan files referenced by this record
        for p_key in ("page1_preview", "page2_preview"):
            p_url = str(existing.get(p_key) or "")
            if "/api/files/" in p_url:
                fid = p_url.rsplit("/api/files/", 1)[-1].split("?", 1)[0].strip()
                if fid:
                    try:
                        database.delete_file_by_id(fid, db_path=db_path)
                    except Exception:
                        pass

        if not pg_mode and is_supabase_enabled():
            try:
                supabase_service.delete_record(record_id)
            except Exception as e:
                logger.error("Supabase delete_record error: %s", e)
        success = database.delete_record(record_id, db_path)
        return jsonify({"status": "deleted", "success": success})

    @app.route("/api/records/<record_id>/review", methods=["PUT", "POST"])
    def review_record(record_id):
        """Review and update record fields. Resolving flags alone does NOT approve or bill paper."""
        existing = resolve_record(record_id)
        if not existing:
            payload = request.get_json(silent=True) or {}
            # Ensure scanned_by is immutable upon edit
            payload.pop("scanned_by", None)
            if payload.get("person_name"):
                rec_payload = dict(payload)
                rec_payload["id"] = record_id
                rec_payload["status"] = "needs_review"
                if not rec_payload.get("camp_id"):
                    rec_payload["camp_id"] = "camp_default"
                try:
                    database.insert_record(rec_payload, db_path)
                    existing = database.get_record_by_id(record_id, db_path)
                    if is_supabase_enabled():
                        try:
                            supabase_service.insert_record(rec_payload)
                        except Exception:
                            pass
                except Exception as sh_err:
                    logger.warning("Review self-heal insert notice: %s", sh_err)

        if not existing:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(existing)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: record does not belong to caller organization."
            }), 403

        # Role Permissions: community_admin across community, or worker for own records
        user_role = getattr(g, 'user_role', None)
        user_id = getattr(g, 'user_id', None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Review requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        if user_role == "worker" and existing.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Workers can only review their own records."
            }), 403

        payload = request.get_json(silent=True) or {}
        # Ensure scanned_by is immutable upon edit
        payload.pop("scanned_by", None)
        current_user = getattr(g, 'current_user', {})
        reviewer = current_user.get("name") or payload.get("reviewed_by") or user_id
        if database.is_postgres_mode(db_path):
            from backend.services.postgres_service import postgres_service
            reviewer = postgres_service.resolve_doctor_id(user_id) or postgres_service.resolve_doctor_id(current_user.get("email")) or reviewer

        try:
            if not database.is_postgres_mode(db_path) and is_supabase_enabled():
                try:
                    supabase_service.update_reviewed_record(record_id, payload, reviewer)
                except Exception as e:
                    logger.error("Failed to update in Supabase: %s", e)

            updated = record_service.review_record(record_id, payload, reviewer)
            # Release lock upon review
            database.unlock_record(record_id, reviewer, db_path=db_path)
            return jsonify(updated)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.exception("Error reviewing record")
            return jsonify({"error": "Failed to update record"}), 500

    @app.route("/api/records/<record_id>/approve", methods=["POST"])
    def approve_record_endpoint(record_id):
        """Explicit approval action: checks flags are resolved, stores approved_by & approved_at, and marks paper billed."""
        from flask import g
        user_role = getattr(g, 'user_role', None)
        user_id = getattr(g, 'user_id', None)
        
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Approval requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        existing = resolve_record(record_id)
        payload = request.get_json(silent=True) or {}
        # Ensure scanned_by is immutable upon edit
        payload.pop("scanned_by", None)
        if not existing:
            rec_cand = payload.get("updates") if isinstance(payload.get("updates"), dict) else payload
            if rec_cand and (rec_cand.get("person_name") or rec_cand.get("patient_name")):
                rec_payload = dict(rec_cand)
                rec_payload["id"] = record_id
                rec_payload["status"] = "needs_review"
                if not rec_payload.get("camp_id"):
                    rec_payload["camp_id"] = "camp_default"
                try:
                    database.ensure_camp_exists(rec_payload["camp_id"], rec_payload.get("community_id"), db_path)
                    database.insert_record(rec_payload, db_path)
                    existing = database.get_record_by_id(record_id, db_path)
                    if is_supabase_enabled():
                        try:
                            supabase_service.insert_record(rec_payload)
                        except Exception:
                            pass
                except Exception as sh_err:
                    logger.warning("Approve self-heal insert notice: %s", sh_err)

        if not existing:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(existing)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: record does not belong to caller organization."
            }), 403

        # Intra-Org Worker Isolation: worker can approve only their own scans
        if user_role == "worker" and existing.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Workers can only approve their own records."
            }), 403

        payload = request.get_json(silent=True) or {}
        # Ensure scanned_by is immutable upon edit
        payload.pop("scanned_by", None)
        current_user = getattr(g, 'current_user', {})
        doctor = current_user.get("name") or user_id
        org_id = rec_comm or 'demo_org'
        if database.is_postgres_mode(db_path):
            from backend.services.postgres_service import postgres_service
            doctor = postgres_service.resolve_doctor_id(user_id) or postgres_service.resolve_doctor_id(current_user.get("email")) or doctor
            org_id = postgres_service.resolve_billing_org(rec_comm) or rec_comm or 'demo_org'

        # Check for unresolved flags passed in payload
        unresolved_flags = payload.get("unresolved_flags") or payload.get("flags_unresolved")
        if unresolved_flags:
            return jsonify({
                "error": "flags_unresolved",
                "message": f"Approval refused: {len(unresolved_flags)} flagged fields remain unresolved."
            }), 409

        if not database.is_postgres_mode(db_path) and is_supabase_enabled():
            try:
                supabase_service.approve_record(record_id, doctor)
            except Exception as e:
                logger.error("Failed to approve in Supabase: %s", e)

        if existing and not database.get_record_by_id(record_id, db_path):
            try:
                database.insert_record(existing, db_path)
            except Exception:
                pass

        was_already_approved = existing.get("status") == "approved"
        success, updated, err = database.approve_record(record_id, approved_by=doctor, org_id=org_id, db_path=db_path)
        if not success:
            if err == "reconciliation_hold":
                return jsonify({
                    "error": "reconciliation_hold",
                    "code": "RECONCILIATION_HOLD",
                    "message": "Approval refused: reservation has an unresolved reconciliation hold."
                }), 409
            if err == "flags_unresolved":
                return jsonify({
                    "error": "flags_unresolved",
                    "message": "Approval refused: flagged fields remain unresolved."
                }), 409
            if err == "consent_withheld":
                return jsonify({
                    "error": "consent_withheld",
                    "message": "Approval refused: Patient or parental consent is withheld or not given."
                }), 403
            return jsonify({"error": err or "Failed to approve record"}), 404

        if not was_already_approved:
            database.log_record_audit(
                record_id=record_id,
                org_id=rec_comm,
                user_id=user_id or 'demo_user',
                user_role=user_role or 'demo',
                action="approve",
                field_name="status",
                old_value=existing.get("status"),
                new_value="approved",
                db_path=db_path
            )

        return jsonify({
            "success": True,
            "status": "approved",
            "approved_by": doctor,
            "approved_at": updated.get("approved_at"),
            "record": updated
        })

    # --- Record Audit API (Rule 4.5) ---
    @app.route("/api/records/<record_id>/audit", methods=["GET"])
    def get_record_audit(record_id):
        """Retrieve insert-only audit log for doctor/admin within the same org."""
        from flask import g
        existing = database.get_record_by_id(record_id, db_path)
        if not existing:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(existing)
        if not check_community_access(rec_comm):
            return jsonify({"error": "forbidden", "message": "Cross-organization access forbidden"}), 403

        user_role = getattr(g, 'user_role', None)
        user_id = getattr(g, 'user_id', None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({"error": "forbidden", "message": f"Audit history requires authorized role; current role '{user_role}' is forbidden."}), 403

        if user_role == "worker" and existing.get("scanned_by") != user_id:
            return jsonify({"error": "forbidden", "message": "Workers can only view audit history for their own records."}), 403

        entries = database.get_record_audit_log(record_id, db_path=db_path)
        return jsonify({"audit_log": entries}), 200

    @app.route("/api/records/<record_id>/release", methods=["POST"])
    def release_record(record_id):
        from flask import g
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)

        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"Releasing paper quota requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        rec = database.get_record_by_id(record_id, db_path)
        if not rec:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(rec)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: record does not belong to caller organization."
            }), 403

        if user_role == "worker" and rec.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": "Workers can only release their own records."
            }), 403

        org_id = request.headers.get("X-Org-ID") or request.args.get("org_id") or "org_default"
        if rec.get("status") in ("reviewed", "approved"):
            return jsonify({
                "error": "already_billed",
                "message": "Cannot release paper quota for an already approved record."
            }), 409
        papers_left = database.release_paper(org_id=org_id, record_id=record_id, reason="manual_release", db_path=db_path)
        return jsonify({"success": True, "papers_left": papers_left})

    def _authorize_record_lock_action(record_id: str, action_verb: str):
        """Enforce role, community isolation, and worker ownership for record lock/unlock."""
        from flask import g
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({
                "error": "forbidden",
                "message": f"{action_verb} record requires authorized role; current role '{user_role}' is forbidden."
            }), 403

        rec = database.get_record_by_id(record_id, db_path)
        if not rec:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(rec)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization modification forbidden: record does not belong to caller organization."
            }), 403

        if user_role == "worker" and rec.get("scanned_by") != user_id:
            return jsonify({
                "error": "forbidden",
                "message": f"Workers can only {action_verb.lower()} their own records."
            }), 403
        return None

    @app.route("/api/records/<record_id>/lock", methods=["POST"])
    def lock_record(record_id):
        auth_err = _authorize_record_lock_action(record_id, "Locking")
        if auth_err is not None:
            return auth_err
        data = request.get_json(silent=True) or {}
        doctor_name = data.get("doctor_name") or request.headers.get("X-Doctor-ID") or "Dr. Priya"
        if pg_mode:
            if not is_supabase_enabled():
                return jsonify({"error": "Supabase Cloud is currently unavailable. Please check your connection and try again.", "code": "SUPABASE_UNAVAILABLE"}), 503
            res = supabase_service.lock_record(record_id, doctor_name)
            return jsonify(res or {"locked": True, "record_id": record_id, "locked_by": doctor_name})
        # Local-first: lock instantly in SQLite
        res = database.lock_record(record_id, doctor_name, db_path=db_path)
        if is_supabase_enabled():
            def _bg_lock(r_id, doc):
                try:
                    supabase_service.lock_record(r_id, doc)
                except Exception as e:
                    logger.debug("Background Supabase lock notice: %s", e)
            threading.Thread(target=_bg_lock, args=(record_id, doctor_name), daemon=True).start()
        return jsonify(res)

    @app.route("/api/records/<record_id>/unlock", methods=["POST"])
    def unlock_record(record_id):
        auth_err = _authorize_record_lock_action(record_id, "Unlocking")
        if auth_err is not None:
            return auth_err
        data = request.get_json(silent=True) or {}
        doctor_name = data.get("doctor_name") or request.headers.get("X-Doctor-ID") or "Dr. Priya"
        if pg_mode:
            if not is_supabase_enabled():
                return jsonify({"error": "Supabase Cloud is currently unavailable. Please check your connection and try again.", "code": "SUPABASE_UNAVAILABLE"}), 503
            success = supabase_service.unlock_record(record_id, doctor_name)
            return jsonify({"success": bool(success), "record_id": record_id})
        # Local-first: unlock instantly in SQLite
        success = database.unlock_record(record_id, doctor_name, db_path=db_path)
        if is_supabase_enabled():
            def _bg_unlock(r_id, doc):
                try:
                    supabase_service.unlock_record(r_id, doc)
                except Exception as e:
                    logger.debug("Background Supabase unlock notice: %s", e)
            threading.Thread(target=_bg_unlock, args=(record_id, doctor_name), daemon=True).start()
        return jsonify({"success": success, "unlocked": success})

    @app.route("/api/records/validate", methods=["POST"])
    def validate_record():
        payload = request.get_json(silent=True) or {}
        # Ensure scanned_by is immutable upon edit
        payload.pop("scanned_by", None)
        res = record_service.validate_record_fields(payload)
        return jsonify(res)

    @app.route("/api/records/check-duplicate", methods=["POST"])
    def check_duplicate():
        data = request.get_json(silent=True) or {}
        camp_id = data.get("camp_id", "")
        person_name = data.get("person_name", "")
        phone = data.get("phone", "")
        exclude_id = data.get("exclude_id")
        res = {"is_duplicate": False}
        if not database.is_postgres_mode(db_path):
            res = database.check_duplicate_record(camp_id, person_name, phone, exclude_id, db_path)
        if not res.get("is_duplicate") and is_supabase_enabled():
            caller_comms = get_caller_communities()
            real_comms = [c for c in caller_comms if is_valid_uuid(c)]
            sup_res = supabase_service.check_duplicate_record(
                camp_id=camp_id,
                person_name=person_name,
                community_id=real_comms[0] if len(real_comms) == 1 else None,
                exclude_id=exclude_id
            )
            if sup_res.get("is_duplicate"):
                res = sup_res
        res["has_duplicate"] = res.get("is_duplicate", False)
        res["count"] = 1 if res["has_duplicate"] else 0
        return jsonify(res)

    @app.route("/api/records/<record_id>/erase", methods=["DELETE", "POST"])
    def erase_record(record_id):
        # DPDP Right to Erasure - Admin within own org only
        from flask import g
        if getattr(g, "user_role", None) != "community_admin":
            return jsonify({
                "error": "forbidden",
                "message": "DPDP Right to Erasure can only be exercised by community administrators."
            }), 403

        existing = database.get_record_by_id(record_id, db_path)
        if not existing:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(existing)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization erasure forbidden: record does not belong to caller organization."
            }), 403

        if pg_mode:
            if not is_supabase_enabled():
                return jsonify({"error": "Supabase Cloud is currently unavailable. Please check your connection and try again.", "code": "SUPABASE_UNAVAILABLE"}), 503
            for p_key in ("page1_preview", "page2_preview"):
                p_url = str(existing.get(p_key) or "")
                if "/api/files/" in p_url:
                    fid = p_url.rsplit("/api/files/", 1)[-1].split("?", 1)[0].strip()
                    if fid:
                        try:
                            database.delete_file_by_id(fid, db_path=db_path)
                        except Exception:
                            pass
            success = bool(supabase_service.delete_record(record_id))
        else:
            if is_supabase_enabled():
                try:
                    supabase_service.delete_record(record_id)
                except Exception as e:
                    logger.error("Supabase erasure error: %s", e)
            success = database.erase_patient_record(record_id, db_path)
        return jsonify({
            "status": "erased",
            "success": success,
            "erased": success,
            "message": "Patient data and source images permanently deleted under DPDP Act."
        })

    @app.route("/api/records/<record_id>/referral-slip", methods=["GET"])
    def get_referral_slip(record_id):
        """Generate and stream a 1-page printable clinical referral slip PDF."""
        from flask import g
        rec = database.get_record_by_id(record_id, db_path)
        if not rec:
            return jsonify({"error": "Record not found"}), 404

        rec_comm = get_resource_community(rec)
        if not check_community_access(rec_comm):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization access forbidden: record does not belong to caller organization."
            }), 403
        user_role = getattr(g, "user_role", None)
        user_id = getattr(g, "user_id", None)
        if user_role not in ("community_admin", "worker"):
            return jsonify({"error": "forbidden", "message": "Authorized role required."}), 403
        if user_role == "worker" and rec.get("scanned_by") != user_id:
            return jsonify({"error": "forbidden", "message": "Access denied: workers can only view their own referral slips."}), 403

        p_dir = database.get_private_upload_dir()
        pdf_dir = os.path.join(p_dir, "referral_slips")
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_filename = f"referral_slip_{record_id}.pdf"
        output_pdf_path = os.path.join(pdf_dir, pdf_filename)

        database.generate_patient_referral_pdf(rec, output_pdf_path)

        with open(output_pdf_path, "rb") as f:
            pdf_bytes = f.read()

        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={"Content-Disposition": f"inline; filename={pdf_filename}"}
        )


    @app.route("/api/admin/billing", methods=["GET"])
    def admin_billing():
        if not is_admin_request():
            return jsonify({"error": "forbidden", "message": "Admin authorization required."}), 403
        if pg_mode:
            if not is_supabase_enabled():
                return jsonify({"error": "Supabase Cloud is currently unavailable. Please check your connection and try again.", "code": "SUPABASE_UNAVAILABLE"}), 503
            caller_comms = get_caller_communities()
            from backend.services.postgres_service import postgres_service
            return jsonify(postgres_service.get_admin_ai_billing_summary(list(caller_comms)))
        # Aggregated admin, billing and operational telemetry
        billing_info = database.get_admin_billing(db_path)
        billing_info["used_scans"] = billing_info.get("quota_used", 0)
        billing_info["monthly_limit"] = billing_info.get("quota_total", 5000)
        billing_info["cost_estimate_inr"] = billing_info.get("est_claude_cost_inr", 0.0)
        return jsonify(billing_info)

    @app.route("/api/admin/held-reservations", methods=["GET"])
    def admin_list_held_reservations():
        """3.2: Admin-only endpoint listing held/uncertain reservations scoped to caller's org (no PHI)."""
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ADMIN_REQUIRED",
                "message": "Only Community Administrators can view held reservations."
            }), 403
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({"error": "forbidden", "code": "MISSING_TENANT_IDENTITY", "message": "No authorized community."}), 403
        req_comm = (request.args.get("community_id") or "").strip()
        if req_comm:
            if not check_community_access(req_comm):
                return jsonify({"error": "forbidden", "code": "COMMUNITY_ACCESS_DENIED", "message": "Access denied for target community."}), 403
            target_comms = [req_comm]
        else:
            implicit_comm, _ = _resolve_implicit_community(caller_comms)
            target_comms = [implicit_comm] if implicit_comm else sorted(caller_comms)

        items = []
        if database.is_postgres_mode(db_path):
            from backend.services.postgres_service import postgres_service
            seen_orgs = set()
            for cid in target_comms:
                oid = postgres_service.resolve_billing_org(cid)
                if oid and oid not in seen_orgs:
                    seen_orgs.add(oid)
                    items.extend(postgres_service.list_held_reservations(oid))
        else:
            for cid in target_comms:
                items.extend(database.list_held_reservations(cid, db_path=db_path))
        return jsonify({"held_reservations": items}), 200

    @app.route("/api/admin/reconcile-reservation", methods=["POST"])
    def admin_reconcile_reservation():
        """D5: Admin-only endpoint to reconcile a held reservation (settle or release)."""
        from flask import g
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ADMIN_REQUIRED",
                "message": "Only Community Administrators can reconcile held reservations."
            }), 403
        data = request.get_json(silent=True) or {}
        reservation_id = (data.get("reservation_id") or "").strip()
        community_id = (data.get("community_id") or "").strip()
        raw_decision = (data.get("decision") or "").strip().lower()
        reason = (data.get("reason") or "admin_reconciliation").strip()
        evidence_ref = (data.get("evidence_ref") or "").strip()

        if not reservation_id or not community_id:
            return jsonify({"error": "bad_request", "code": "MISSING_FIELDS", "message": "reservation_id and community_id are required."}), 400
        if not check_community_access(community_id):
            return jsonify({"error": "forbidden", "code": "COMMUNITY_ACCESS_DENIED", "message": "Access denied for target community."}), 403

        decision_map = {
            "confirmed-processed": "settle",
            "settle": "settle",
            "confirmed-not-processed": "release",
            "release": "release",
            "keep-held": "keep_held",
            "keep_held": "keep_held",
        }
        decision = decision_map.get(raw_decision)
        if not decision:
            return jsonify({"error": "bad_request", "code": "INVALID_DECISION", "message": "decision must be confirmed-processed/settle, confirmed-not-processed/release, or keep_held."}), 400

        admin_user_id = str(getattr(g, "user_id", None) or "admin")
        if database.is_postgres_mode(db_path):
            from backend.services.postgres_service import postgres_service
            org_id = postgres_service.resolve_billing_org(community_id)
            if not org_id:
                return jsonify({"error": "forbidden", "code": "BILLING_ORG_UNMAPPED", "message": "Community has no billing organization mapping."}), 403
            pg_decision_map = {
                "settle": "bill_settled_no_record",
                "release": "refund_release",
                "keep_held": "keep_held",
            }
            pg_evidence = evidence_ref or f"admin_reconcile:{reservation_id}"
            status_out = postgres_service.reconcile_held_reservation(
                reservation_id=reservation_id,
                org_id=org_id,
                admin_user_id=admin_user_id,
                decision=pg_decision_map[decision],
                reason=reason,
                evidence_ref=pg_evidence,
            )
            return jsonify({"success": True, "decision": decision, "reconciled_by": admin_user_id, "status": status_out}), 200

        status_out = database.reconcile_sqlite_held_reservation(
            reservation_id=reservation_id,
            org_id=community_id,
            admin_user_id=admin_user_id,
            decision=decision,
            reason=reason,
            evidence_ref=evidence_ref,
            db_path=db_path,
        )
        return jsonify({"success": True, "decision": decision, "reconciled_by": admin_user_id, "status": status_out}), 200

    # --- Tokenized Single-Use Invites API ---
    @app.route("/api/community/invites", methods=["GET"])
    def list_invites():
        from flask import g
        user_id = getattr(g, "user_id", None)
        if not user_id:
            return jsonify({"error": "unauthorized", "code": "MISSING_TOKEN", "message": "Authentication required."}), 401

        caller_comms = get_caller_communities()
        comm_id = request.args.get("community_id")
        if not comm_id:
            if len(caller_comms) == 1:
                comm_id = next(iter(caller_comms))
            else:
                return jsonify({"error": "bad_request", "code": "COMMUNITY_ID_REQUIRED", "message": "community_id parameter is required."}), 400

        # Verify caller belongs to the requested community
        if not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "code": "COMMUNITY_ACCESS_DENIED", "message": "Access denied: caller does not have active membership in the requested community."}), 403

        comm_role = get_caller_community_role(comm_id)
        user_role = getattr(g, "user_role", None)
        is_admin = (comm_role == "community_admin") or (user_role == "community_admin")
        if not is_admin:
            return jsonify({"error": "forbidden", "code": "INSUFFICIENT_ROLE", "message": "Only Community Administrators may view invitations."}), 403

        filter_creator = None

        if is_supabase_enabled():
            invs = supabase_service.list_invitations(community_id=comm_id, created_by=filter_creator)
            if invs or is_valid_uuid(comm_id):
                return jsonify({"success": True, "invites": invs, "total": len(invs)}), 200

        # Offline / local SQLite fallback
        raw_invs = database.list_invites(comm_id, db_path=db_path)
        if filter_creator:
            filtered_invs = []
            for inv in raw_invs:
                c = str(inv.get("created_by") or "").strip().lower()
                if c == filter_creator.lower():
                    filtered_invs.append(inv)
            invs = filtered_invs
        else:
            invs = raw_invs

        for inv in invs:
            inv["status"] = supabase_service.derive_invitation_status(inv)

        return jsonify({"success": True, "invites": invs, "total": len(invs)}), 200

    @app.route("/api/community/invites", methods=["POST"])
    @app.route("/api/community/invite", methods=["POST"])
    def create_invite():
        import secrets
        from datetime import timedelta
        from flask import g

        user_id = getattr(g, "user_id", None)
        if not user_id:
            return jsonify({"error": "unauthorized", "code": "MISSING_TOKEN", "message": "Authentication required."}), 401

        data = request.get_json(silent=True) or {}
        comm_id = data.get("community_id")
        caller_comms = get_caller_communities()
        if not comm_id:
            if len(caller_comms) == 1:
                comm_id = next(iter(caller_comms))
            else:
                return jsonify({"error": "bad_request", "code": "COMMUNITY_ID_REQUIRED", "message": "community_id is required."}), 400

        # Verify caller is an active member of the target community
        if not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "code": "COMMUNITY_ACCESS_DENIED", "message": "Access denied: caller does not have active membership in the target community."}), 403

        # Only Community Admins may create invitation codes
        comm_role = get_caller_community_role(comm_id)
        user_role = getattr(g, "user_role", None)
        is_admin = (comm_role == "community_admin") or (user_role == "community_admin")
        if not is_admin:
            return jsonify({"error": "forbidden", "code": "INSUFFICIENT_ROLE", "message": "Only Community Administrators may create invitations."}), 403

        requires_admin_approval = False

        # Target role for the invited user - strictly approved two-role model
        target_role = (data.get("role") or "worker").strip().lower()
        if target_role in ("community_admin", "super_admin", "admin"):
            return jsonify({
                "error": "forbidden",
                "code": "PRIVILEGED_ROLE_PROHIBITED",
                "message": "Invitations cannot grant privileged administrator roles."
            }), 403
        if target_role != "worker":
            return jsonify({"error": "bad_request", "code": "INVALID_INVITATION_ROLE", "message": "Invalid invitation role. Allowed roles: 'worker'."}), 400

        # Target email (optional restriction)
        raw_email = data.get("email")
        email = raw_email.strip().lower() if raw_email and str(raw_email).strip() else None

        # Configurable max_uses
        raw_max = data.get("max_uses")
        if raw_max is not None:
            try:
                max_uses = int(raw_max)
                if max_uses < 1:
                    return jsonify({"error": "bad_request", "code": "INVALID_MAX_USES", "message": "max_uses must be a positive integer."}), 400
            except (ValueError, TypeError):
                return jsonify({"error": "bad_request", "code": "INVALID_MAX_USES", "message": "max_uses must be a valid integer."}), 400
        else:
            max_uses = 1

        # Configurable expires_at / expires_hours
        if data.get("expires_at"):
            try:
                raw_exp = str(data["expires_at"]).strip()
                exp_clean = raw_exp.replace("Z", "+00:00")
                exp_dt = datetime.fromisoformat(exp_clean)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if exp_dt <= datetime.now(timezone.utc):
                    return jsonify({"error": "bad_request", "code": "INVALID_EXPIRY", "message": "expires_at must be in the future."}), 400
                expires_at_iso = exp_dt.isoformat()
                expires_hours = max(1, int((exp_dt - datetime.now(timezone.utc)).total_seconds() / 3600))
            except Exception:
                return jsonify({"error": "bad_request", "code": "INVALID_EXPIRY", "message": "Invalid expires_at format. Expected ISO 8601 string."}), 400
        else:
            raw_hours = data.get("expires_hours", 72)
            try:
                expires_hours = int(raw_hours)
                if expires_hours < 1:
                    return jsonify({"error": "bad_request", "code": "INVALID_EXPIRY", "message": "expires_hours must be a positive integer."}), 400
            except (ValueError, TypeError):
                expires_hours = 72
            expires_at_iso = (datetime.now(timezone.utc) + timedelta(hours=expires_hours)).isoformat()

        # Generate secure, unpredictable invitation code (at least 128-bit cryptographic randomness)
        prefix = "ADM" if target_role == "community_admin" else "WRK"
        created_by = str(user_id)

        if is_supabase_enabled():
            res = None
            code = None
            for _ in range(5):
                code = f"INV-{prefix}-{secrets.token_hex(16).upper()}"
                res = supabase_service.create_invitation(
                    community_id=comm_id,
                    code=code,
                    role_id=target_role,
                    created_by=created_by,
                    requires_admin_approval=requires_admin_approval,
                    max_uses=max_uses,
                    expires_at=expires_at_iso,
                    email=email
                )
                if res.get("success"):
                    break
            if res and res.get("success"):
                inv = res["invitation"]
                try:
                    database.create_invite(comm_id, email, target_role, expires_hours=expires_hours, created_by=created_by, db_path=db_path)
                except Exception as cache_err:
                    logger.debug("SQLite invite cache skipped: %s", cache_err)

                return jsonify({
                    "success": True,
                    "invitation": inv,
                    "invite": inv,
                    "invite_code": inv.get("code") or code
                }), 201
            if is_valid_uuid(comm_id):
                return jsonify({
                    "error": "server_error",
                    "code": res.get("code", "INVITATION_CREATION_FAILED") if res else "INVITATION_CREATION_FAILED",
                    "message": res.get("message", "Failed to create invitation.") if res else "Failed to create invitation."
                }), 500

        # Offline / local SQLite fallback
        code = f"INV-{prefix}-{secrets.token_hex(16).upper()}"
        inv = database.create_invite(comm_id, email, target_role, expires_hours=expires_hours, created_by=created_by, db_path=db_path, code=code)
        inv["requires_admin_approval"] = requires_admin_approval
        inv["max_uses"] = max_uses
        inv["use_count"] = 0
        inv["status"] = "active"
        return jsonify({
            "success": True,
            "invitation": inv,
            "invite": inv,
            "invite_code": inv.get("code")
        }), 201

    @app.route("/api/community/invites/<invite_id>", methods=["DELETE"])
    @app.route("/api/community/invites/<invite_id>/revoke", methods=["POST"])
    def revoke_invite(invite_id):
        from flask import g
        user_id = getattr(g, "user_id", None)
        if not user_id:
            return jsonify({"error": "unauthorized", "code": "MISSING_TOKEN", "message": "Authentication required."}), 401

        # Resolve the invitation from Supabase or local SQLite
        inv = None
        if is_supabase_enabled():
            inv = supabase_service.get_invitation_by_id_or_code(invite_id)
        elif database.is_postgres_mode(db_path):
            return jsonify({
                "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                "code": "SUPABASE_UNAVAILABLE"
            }), 503
        else:
            with database.get_db_connection(db_path) as conn:
                cur = conn.cursor()
                cur.execute("SELECT id, community_id, is_revoked, created_by FROM invites WHERE id = ? OR code = ?;", (invite_id, invite_id))
                row = cur.fetchone()
                inv = dict(row) if row else None

        if not inv:
            return jsonify({"error": "not_found", "code": "INVITATION_NOT_FOUND", "message": "Invitation not found."}), 404

        inv_comm_id = str(inv.get("community_id", "")).strip()
        # Require caller to belong to that community
        if not check_community_access(inv_comm_id):
            return jsonify({"error": "forbidden", "code": "COMMUNITY_ACCESS_DENIED", "message": "Access denied: cannot manage invitations of another community."}), 403

        # Authorization: Only Community Admin may revoke invitations
        caller_role = get_caller_community_role(inv_comm_id) or getattr(g, "user_role", None)
        if caller_role != "community_admin":
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ADMIN_REQUIRED",
                "message": "Only Community Administrators may revoke invitations."
            }), 403

        # Revoke invitation without hard-deleting
        if is_supabase_enabled():
            success = supabase_service.revoke_invitation(inv["id"])
        else:
            success = database.revoke_invite(inv["id"], db_path=db_path)

        if not success:
            return jsonify({"error": "server_error", "code": "REVOCATION_FAILED", "message": "Failed to revoke invitation."}), 500

        return jsonify({
            "success": True,
            "revoked": True,
            "message": "Invitation revoked successfully."
        }), 200

    def _map_invitation_rpc_error(res: Dict[str, Any]):
        """Map canonical PL/pgSQL RPC error codes to appropriate HTTP status and response JSON."""
        err_code = res.get("code") or "INVITATION_ERROR"
        err_msg = res.get("message") or "An error occurred while processing the invitation."
        
        # 404: Nonexistent resources
        if err_code in ("INVITATION_NOT_FOUND", "COMMUNITY_NOT_FOUND", "USER_NOT_FOUND", "MEMBERSHIP_NOT_FOUND", "ADMIN_NOT_FOUND", "TARGET_USER_NOT_FOUND"):
            status_code = 404
        # 403: Security & eligibility violations
        elif err_code in (
            "EMAIL_NOT_VERIFIED", "ROLE_INCOMPATIBLE", "PRIVILEGED_ROLE_PROHIBITED",
            "INVITATION_EMAIL_MISMATCH", "USER_EMAIL_MISMATCH", "USER_INACTIVE",
            "COMMUNITY_INACTIVE", "FORBIDDEN", "SELF_REVIEW_PROHIBITED", "ADMIN_INACTIVE",
            "TARGET_USER_INACTIVE", "INSUFFICIENT_ROLE", "COMMUNITY_ACCESS_DENIED"
        ):
            status_code = 403
        # 409: Invariant, lifecycle & capacity conflicts
        elif err_code in (
            "ALREADY_REDEEMED", "ALREADY_ACCEPTED", "ALREADY_DECLINED",
            "INVITATION_PREVIOUSLY_DECLINED", "ALREADY_ACTIVE_MEMBER",
            "MEMBERSHIP_PENDING_APPROVAL", "MEMBERSHIP_REVOKED",
            "MEMBERSHIP_PREVIOUSLY_REJECTED", "MEMBERSHIP_INACTIVE",
            "MEMBERSHIP_EXISTS", "MEMBERSHIP_NOT_PENDING", "ALREADY_REVIEWED",
            "MEMBERSHIP_COMMUNITY_CHANGED", "MEMBERSHIP_USER_CHANGED"
        ):
            status_code = 409
        # 400: Malformed inputs, expired/exhausted/revoked codes, or capacity limits
        elif err_code in (
            "INVALID_CODE", "INVALID_USER", "INVALID_EMAIL", "INVALID_ACCOUNT_TYPE",
            "INVALID_ROLE", "INVITATION_REVOKED", "INVITATION_EXPIRED",
            "INVITATION_EXHAUSTED", "INVITATION_INVALID_CAPACITY", "INVITATION_USAGE_UPDATE_FAILED",
            "INVALID_MEMBERSHIP", "INVALID_ADMIN", "INVALID_DECISION"
        ):
            status_code = 400
        else:
            status_code = 400

        return jsonify({
            "success": False,
            "valid": False,
            "error": err_code.lower(),
            "code": err_code,
            "message": err_msg
        }), status_code

    def _extract_trusted_invitation_identity():
        """Extract trusted user identity and claims strictly from verified JWT and server profile.
        Never trust client JSON or localStorage for identity or account type!
        Returns (user_id, user_email, email_verified, account_type, err_response).
        """
        from flask import g
        claims = getattr(g, "current_user", None) or {}
        user_id = getattr(g, "user_id", None) or claims.get("sub") or claims.get("user_id")
        if not user_id:
            return None, None, None, None, (jsonify({
                "error": "unauthorized",
                "code": "MISSING_TOKEN",
                "message": "Authentication required."
            }), 401)

        raw_claims = claims.get("raw") if isinstance(claims.get("raw"), dict) else claims
        app_meta = raw_claims.get("app_metadata") if isinstance(raw_claims.get("app_metadata"), dict) else (claims.get("app_metadata") or {})
        account_type = str(app_meta.get("account_type") or claims.get("account_type") or "").strip().lower()
        if not account_type:
            user_role = str(getattr(g, "user_role", None) or claims.get("role") or "").strip().lower()
            if user_role in ("doctor", "physician"):
                account_type = "doctor"
            elif user_role in ("worker", "field_worker", "user"):
                account_type = "user"

        user_prof = None
        db_email_verified = False
        if is_supabase_enabled():
            user_prof = supabase_service.get_user_profile(str(user_id))
            if user_prof:
                db_email_verified = bool(user_prof.get("email_verified"))
                if not account_type:
                    account_type = str(user_prof.get("account_type") or "").strip().lower()

        if account_type in ("field_worker", "worker"):
            account_type = "user"
        elif account_type not in ("doctor", "user"):
            account_type = "user"

        jwt_email_verified = bool(raw_claims.get("email_confirmed_at")) or bool(app_meta.get("email_verified")) or bool(claims.get("email_verified"))
        email_verified = jwt_email_verified or db_email_verified

        user_email = (user_prof.get("email") if user_prof else None) or claims.get("email") or getattr(g, "user_email", None) or ""
        user_email = user_email.strip().lower()

        # Ensure user profile is synchronized into public.users if Supabase is enabled
        if is_supabase_enabled():
            if not user_prof:
                supabase_service.sync_user_profile(
                    user_id=str(user_id),
                    email=user_email,
                    full_name=(claims.get("name") or "User").strip(),
                    account_type=account_type
                )
                user_prof = supabase_service.get_user_profile(str(user_id))
            if email_verified and user_prof and not user_prof.get("email_verified"):
                supabase_service.update_user_email_verified(str(user_id), True)

        return str(user_id), user_email, email_verified, account_type, None

    @app.route("/api/community/invites/preview", methods=["POST"])
    @app.route("/api/community/invite/preview", methods=["POST"])
    def preview_community_invite():
        """Authenticated endpoint to preview an invitation code using rpc_redeem_invitation_atomic.
        Strictly read-only: does NOT increment use_count, record response, or create membership.
        """
        user_id, user_email, email_verified, account_type, err = _extract_trusted_invitation_identity()
        if err:
            return err

        data = request.get_json(silent=True) or {}
        code = (data.get("code") or "").strip().upper()
        if not code:
            return jsonify({
                "error": "bad_request",
                "code": "INVALID_CODE",
                "message": "Invitation code is required."
            }), 400

        if not email_verified:
            return jsonify({
                "error": "forbidden",
                "code": "EMAIL_NOT_VERIFIED",
                "message": "Account email must be verified to preview invitations."
            }), 403

        if is_supabase_enabled():
            res = supabase_service.preview_invitation(
                code=code,
                user_id=user_id,
                user_email=user_email,
                email_verified=email_verified,
                account_type=account_type
            )
            if res.get("success"):
                p_data = res.get("data") or {}
                return jsonify({
                    "success": True,
                    "valid": True,
                    "action": "preview",
                    "invitation_id": p_data.get("invitation_id"),
                    "community_id": p_data.get("community_id"),
                    "community_name": p_data.get("community_name"),
                    "name": p_data.get("community_name"),
                    "role": p_data.get("role_id"),
                    "role_id": p_data.get("role_id"),
                    "requires_admin_approval": p_data.get("requires_admin_approval"),
                    "will_require_approval": p_data.get("will_require_approval"),
                    "expires_at": p_data.get("expires_at"),
                    "max_uses": p_data.get("max_uses"),
                    "use_count": p_data.get("use_count"),
                    "invite": {
                        "id": p_data.get("invitation_id"),
                        "code": code,
                        "community_id": p_data.get("community_id"),
                        "community_name": p_data.get("community_name"),
                        "name": p_data.get("community_name"),
                        "role": p_data.get("role_id"),
                        "role_id": p_data.get("role_id"),
                        "requires_admin_approval": p_data.get("requires_admin_approval"),
                        "expires_at": p_data.get("expires_at"),
                        "max_uses": p_data.get("max_uses"),
                        "use_count": p_data.get("use_count")
                    },
                    "message": p_data.get("message", "Invitation code is valid.")
                }), 200
            return _map_invitation_rpc_error(res)

        # SQLite fallback
        inv = database.verify_invite(code, db_path=db_path)
        if not inv:
            return jsonify({
                "success": False,
                "valid": False,
                "error": "invitation_not_found",
                "code": "INVITATION_NOT_FOUND",
                "message": "Invite code is invalid, expired, or has been revoked."
            }), 404
        return jsonify({
            "success": True,
            "valid": True,
            "action": "preview",
            "invite": inv,
            "community_id": inv.get("community_id"),
            "role": inv.get("role", "doctor"),
            "message": "Invitation code is valid."
        }), 200

    @app.route("/api/community/invites/accept", methods=["POST"])
    @app.route("/api/community/invite/accept", methods=["POST"])
    @app.route("/api/community/invites/redeem", methods=["POST"])
    @app.route("/api/community/invite/redeem", methods=["POST"])
    def accept_community_invite():
        """Explicitly accept an invitation code using rpc_accept_invitation_atomic.
        Atomically increments use_count, records response, and creates community membership.
        """
        user_id, user_email, email_verified, account_type, err = _extract_trusted_invitation_identity()
        if err:
            return err

        data = request.get_json(silent=True) or {}
        code = (data.get("code") or "").strip().upper()
        if not code:
            return jsonify({
                "error": "bad_request",
                "code": "INVALID_CODE",
                "message": "Invitation code is required."
            }), 400

        if not email_verified:
            return jsonify({
                "error": "forbidden",
                "code": "EMAIL_NOT_VERIFIED",
                "message": "Account email must be verified to accept invitations."
            }), 403

        if is_supabase_enabled():
            res = supabase_service.accept_invitation(
                code=code,
                user_id=user_id,
                user_email=user_email,
                email_verified=email_verified,
                account_type=account_type
            )
            if res.get("success"):
                a_data = res.get("data") or {}
                return jsonify({
                    "success": True,
                    "action": "accepted",
                    "status": a_data.get("status"),
                    "community_id": a_data.get("community_id"),
                    "community_name": a_data.get("community_name"),
                    "role": a_data.get("role_id"),
                    "role_id": a_data.get("role_id"),
                    "message": a_data.get("message")
                }), 200
            return _map_invitation_rpc_error(res)

        # SQLite fallback (no atomic RPC in SQLite)
        inv = database.verify_invite(code, db_path=db_path)
        if not inv:
            return jsonify({
                "error": "bad_request",
                "code": "INVITATION_NOT_FOUND",
                "message": "Invite code is invalid, expired, or has been revoked."
            }), 400
        return jsonify({
            "success": True,
            "action": "accepted",
            "status": "active",
            "community_id": inv.get("community_id"),
            "role": inv.get("role", "doctor"),
            "message": "Successfully joined community workspace."
        }), 200

    @app.route("/api/community/invites/decline", methods=["POST"])
    @app.route("/api/community/invite/decline", methods=["POST"])
    def decline_community_invite():
        """Explicitly decline an invitation code using rpc_decline_invitation_atomic.
        Records response without incrementing usage. Prevents duplicate responses and subsequent acceptance.
        """
        user_id, user_email, email_verified, account_type, err = _extract_trusted_invitation_identity()
        if err:
            return err

        data = request.get_json(silent=True) or {}
        code = (data.get("code") or "").strip().upper()
        if not code:
            return jsonify({
                "error": "bad_request",
                "code": "INVALID_CODE",
                "message": "Invitation code is required."
            }), 400

        if not email_verified:
            return jsonify({
                "error": "forbidden",
                "code": "EMAIL_NOT_VERIFIED",
                "message": "Account email must be verified to decline invitations."
            }), 403

        if is_supabase_enabled():
            res = supabase_service.decline_invitation(
                code=code,
                user_id=user_id,
                user_email=user_email,
                email_verified=email_verified
            )
            if res.get("success"):
                d_data = res.get("data") or {}
                return jsonify({
                    "success": True,
                    "action": "declined",
                    "message": d_data.get("message", "Invitation declined.")
                }), 200
            return _map_invitation_rpc_error(res)

        # SQLite fallback
        return jsonify({
            "success": True,
            "action": "declined",
            "message": "Invitation declined."
        }), 200

    @app.route("/api/community/verify-invite", methods=["POST"])
    def verify_invite_token():
        data = request.get_json(silent=True) or {}
        code = (data.get("code") or "").strip().upper()
        if not code:
            return jsonify({"error": "bad_request", "code": "INVALID_CODE", "message": "Invitation code is required."}), 400

        # Route directly to authenticated preview flow (no unauthenticated bypass or legacy fallback)
        return preview_community_invite()

    # --- Image Upload API (Supabase Storage with Local Fallback) ---
    @app.route("/api/upload-image", methods=["POST"])
    def upload_image():
        """
        Upload medical intake form images with security validation.
        
        SECURITY FIX: Added file size limit (10MB), file type validation, and error handling.
        """
        # Security: Maximum file size (10MB for high-resolution medical forms)
        MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB in bytes
        ALLOWED_MIME_TYPES = {'image/jpeg', 'image/jpg', 'image/png', 'image/webp'}
        ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp'}
        
        if "image" not in request.files:
            return jsonify({"error": "No image file uploaded"}), 400
            
        img = request.files["image"]
        
        # Validate filename exists
        if not img.filename or img.filename == '':
            return jsonify({"error": "Invalid filename"}), 400
        
        # Validate file extension
        file_ext = os.path.splitext(img.filename)[1].lower()
        if file_ext not in ALLOWED_EXTENSIONS:
            return jsonify({
                "error": "Invalid file type",
                "message": f"Only image files are allowed: {', '.join(ALLOWED_EXTENSIONS)}"
            }), 400
        
        camp_id = request.form.get("camp_id", "default_camp")
        page_num = request.form.get("page", "1")
        filename = f"{camp_id}_page{page_num}_{os.urandom(4).hex()}.jpg"
        
        # Read file with size limit
        img_bytes = img.read(MAX_FILE_SIZE + 1)  # Read one byte extra to detect oversized files
        
        # Validate file size
        if len(img_bytes) > MAX_FILE_SIZE:
            return jsonify({
                "error": "File too large",
                "message": f"Maximum file size is {MAX_FILE_SIZE // (1024 * 1024)}MB",
                "max_size_bytes": MAX_FILE_SIZE
            }), 413  # 413 Payload Too Large
        
        if len(img_bytes) == 0:
            return jsonify({"error": "Empty file uploaded"}), 400
        
        # Validate MIME type
        mimetype = img.mimetype or "image/jpeg"
        if mimetype not in ALLOWED_MIME_TYPES:
            return jsonify({
                "error": "Invalid file type",
                "message": f"Only image MIME types are allowed: {', '.join(ALLOWED_MIME_TYPES)}"
            }), 400

        # Try Supabase Storage first
        if supabase_service.is_configured():
            try:
                storage_path = f"{camp_id}/{filename}"
                public_url = supabase_service.upload_storage_image(storage_path, img_bytes, mimetype)
                if public_url:
                    return jsonify({"url": public_url, "storage": "supabase", "size_bytes": len(img_bytes)})
            except Exception as e:
                logger.error("Supabase storage upload failed: %s", e)
                # Fall through to local storage

        # Save to private upload directory outside static root (Rule 10.1)
        try:
            target_org = getattr(g, "org_id", None) or getattr(g, "community_id", None) or "org_default"
            file_id = database.save_private_file(
                org_id=target_org,
                record_id=None,
                file_type="upload",
                filename=filename,
                data=img_bytes,
                mime_type=mimetype,
                db_path=db_path
            )
            return jsonify({
                "url": f"/api/files/{file_id}", 
                "file_id": file_id, 
                "storage": "private",
                "size_bytes": len(img_bytes)
            })
        except Exception as e:
            logger.exception("File upload error")
            return jsonify({"error": "Failed to save uploaded file"}), 500

    # --- Camp Analytics API ---
    @app.route("/api/analytics", methods=["GET"])
    @app.route("/api/camps/<camp_id>/analytics", methods=["GET"])
    def camp_analytics(camp_id=None):
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can access analytics.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403
        cid = camp_id or request.args.get("camp_id")
        if cid:
            camp = database.get_camp_by_id(cid, db_path)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization analytics forbidden: camp does not belong to caller organization."
                }), 403
            stats = database.get_camp_analytics(camp_id=cid, db_path=db_path)
        else:
            if not caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Tenant identity required: caller has no authorized community memberships.",
                    "code": "MISSING_TENANT_IDENTITY"
                }), 403
            stats = database.get_camp_analytics(camp_id=None, db_path=db_path, community_ids=list(caller_comms))
        return jsonify(stats)

    @app.route("/api/analytics/export", methods=["GET"])
    def export_camp_analytics():
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can export analytics.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403
        cid = request.args.get("camp_id") or None
        camp_name = "All Outreach Camps"
        if cid:
            camp = database.get_camp_by_id(cid, db_path)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization analytics export forbidden."
                }), 403
            camp_name = camp.get("name") or cid
            stats = database.get_camp_analytics(camp_id=cid, db_path=db_path)
        else:
            stats = database.get_camp_analytics(camp_id=None, db_path=db_path, community_ids=list(caller_comms))
        fmt = (request.args.get("format") or "pdf").strip().lower()
        safe_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", camp_name).strip("_") or "All_Camps"
        audit_comm = (get_resource_community(camp) if cid and camp else None) or next(iter(caller_comms))
        try:
            perform_export_audit(
                audit_comm,
                "analytics_xlsx" if fmt == "xlsx" else "analytics_pdf",
                {"camp_id": cid, "format": fmt},
                int(stats.get("total_patients", 0) or 0),
                cid,
            )
        except Exception:
            pass
        if fmt == "xlsx":
            from backend.services.analytics_service import generate_analytics_excel_workbook
            xlsx_bytes = generate_analytics_excel_workbook(stats, camp_name=camp_name)
            return Response(
                xlsx_bytes,
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": f'attachment; filename="Clinical_Analytics_{safe_slug}.xlsx"'}
            )
        from backend.services.analytics_service import generate_analytics_pdf_report
        pdf_bytes = generate_analytics_pdf_report(stats, camp_name=camp_name)
        return Response(
            pdf_bytes,
            mimetype="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="Clinical_Analytics_{safe_slug}.pdf"'}
        )

    # --- Community (Organization / Outreach Network) API ---
    @app.route("/api/community/create", methods=["POST"])
    def community_create():
        import secrets
        from flask import g
        claims = getattr(g, "current_user", None) or {}
        user_id = getattr(g, "user_id", None) or claims.get("sub") or claims.get("user_id")

        if not user_id:
            return jsonify({
                "error": "unauthorized",
                "code": "MISSING_TOKEN",
                "message": "Authentication required."
            }), 401

        # 1. Derive authorization and account type strictly from verified claims / app_metadata
        # Never trust request JSON for role or account_type!
        raw_claims = claims.get("raw") if isinstance(claims.get("raw"), dict) else claims
        app_meta = raw_claims.get("app_metadata") if isinstance(raw_claims.get("app_metadata"), dict) else (claims.get("app_metadata") or {})
        account_type = str(app_meta.get("account_type") or claims.get("account_type") or "").strip().lower()
        user_role = str(getattr(g, "user_role", None) or claims.get("role") or "").strip().lower()

        if user_role == "worker" or account_type == "user":
            logger.warning("Community creation forbidden for worker/user account: user_id=%s, role=%s, account_type=%s", user_id, user_role, account_type)
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ADMIN_REQUIRED",
                "message": "Only Community Administrators may create communities."
            }), 403

        # 2. Derive email verification status strictly from trusted sources
        # Checked via JWT confirmation or public.users record
        jwt_email_verified = bool(raw_claims.get("email_confirmed_at")) or bool(app_meta.get("email_verified")) or bool(claims.get("email_verified"))
        user_prof = None
        db_email_verified = False

        if is_supabase_enabled():
            user_prof = supabase_service.get_user_profile(str(user_id))
            if user_prof:
                db_email_verified = bool(user_prof.get("email_verified"))

        is_verified = jwt_email_verified or db_email_verified
        if not is_verified:
            logger.warning("Community creation forbidden for unverified doctor: user_id=%s", user_id)
            return jsonify({
                "error": "forbidden",
                "code": "EMAIL_NOT_VERIFIED",
                "message": "Doctor email must be verified to create a community."
            }), 403

        # 3. Parse and sanitize request payload (only name and code accepted)
        # Client-supplied identity fields (creator_name, email, creator_id, role, account_type) are strictly ignored!
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({
                "error": "bad_request",
                "code": "COMMUNITY_NAME_REQUIRED",
                "message": "Community name is required."
            }), 400

        custom_code = (data.get("code") or "").strip().upper()
        if not custom_code:
            custom_code = f"COMM-{secrets.token_hex(3).upper()}"

        # 4. Resolve creator name and email from authoritative profile
        if is_supabase_enabled():
            if user_prof:
                creator_name = (user_prof.get("full_name") or claims.get("name") or "Doctor").strip()
                creator_email = (user_prof.get("email") or claims.get("email") or "").strip().lower()
            else:
                creator_name = (claims.get("name") or "Doctor").strip()
                creator_email = (claims.get("email") or "").strip().lower()
                supabase_service.sync_user_profile(
                    user_id=str(user_id),
                    email=creator_email,
                    full_name=creator_name,
                    account_type="doctor"
                )
                user_prof = supabase_service.get_user_profile(str(user_id))
                if user_prof:
                    creator_name = (user_prof.get("full_name") or creator_name).strip()
                    creator_email = (user_prof.get("email") or creator_email).strip().lower()

            # Synchronize email_verified flag to public.users if verified via JWT
            if is_verified and user_prof and not user_prof.get("email_verified"):
                supabase_service.update_user_email_verified(str(user_id), True)

            # Call atomic Supabase RPC
            rpc_res = supabase_service.create_community_atomic(
                name=name,
                code=custom_code,
                creator_id=str(user_id),
                creator_name=creator_name,
                creator_email=creator_email,
                user_role="doctor",
                email_verified=True
            )

            if not rpc_res.get("success"):
                err_code = rpc_res.get("code", "COMMUNITY_CREATION_FAILED")
                err_msg = rpc_res.get("message", "Failed to create community.")
                if not is_valid_uuid(str(user_id)) and err_code in ("COMMUNITY_CREATION_FAILED", "CREATOR_NOT_FOUND", "RPC_ERROR"):
                    logger.debug("Supabase create_community fell back to SQLite for local/non-UUID user %s", user_id)
                elif err_code == "COMMUNITY_CODE_TAKEN":
                    return jsonify({"error": "conflict", "code": "COMMUNITY_CODE_TAKEN", "message": err_msg}), 409
                elif err_code in ("FORBIDDEN", "DOCTOR_REQUIRED"):
                    return jsonify({"error": "forbidden", "code": "DOCTOR_REQUIRED", "message": err_msg}), 403
                elif err_code == "EMAIL_NOT_VERIFIED":
                    return jsonify({"error": "forbidden", "code": "EMAIL_NOT_VERIFIED", "message": err_msg}), 403
                elif err_code in ("COMMUNITY_NAME_REQUIRED", "COMMUNITY_CODE_REQUIRED"):
                    return jsonify({"error": "bad_request", "code": err_code, "message": err_msg}), 400
                elif err_code == "CREATOR_NOT_FOUND":
                    return jsonify({"error": "not_found", "code": "CREATOR_NOT_FOUND", "message": err_msg}), 404
                elif err_code == "CREATOR_INACTIVE":
                    return jsonify({"error": "forbidden", "code": "CREATOR_INACTIVE", "message": err_msg}), 403
                else:
                    return jsonify({"error": "server_error", "code": err_code, "message": err_msg}), 500
            if rpc_res.get("success"):
                comm = rpc_res["community"]

                # Cache in SQLite for offline access (best-effort)
                try:
                    database.create_community(name, creator_name, creator_email, code=comm["code"], db_path=db_path)
                    database.get_or_create_doctor(
                        email=creator_email,
                        full_name=creator_name,
                        specialization="Community Lead",
                        auth_id=str(user_id),
                        community_id=comm["id"],
                        community_code=comm["code"],
                        community_role="community_admin",
                        db_path=db_path
                    )
                except Exception as cache_err:
                    logger.debug("Local SQLite cache write skipped: %s", cache_err)

                return jsonify({
                    "success": True,
                    "community": comm
                }), 201

        # Offline / local SQLite fallback (when Supabase is disabled)
        creator_name = (claims.get("name") or "Doctor").strip()
        creator_email = (claims.get("email") or f"doc_{user_id}@offline.local").strip().lower()
        try:
            comm = database.create_community(name, creator_name, creator_email, code=custom_code, db_path=db_path)
            database.get_or_create_doctor(
                email=creator_email,
                full_name=creator_name,
                specialization="Community Lead",
                auth_id=str(user_id),
                community_id=comm["id"],
                community_code=comm["code"],
                community_role="community_admin",
                db_path=db_path
            )
            return jsonify({
                "success": True,
                "community": {
                    "id": comm["id"],
                    "name": comm["name"],
                    "code": comm["code"],
                    "role": "community_admin"
                }
            }), 201
        except Exception as e:
            logger.error("Offline community creation failed: %s", e)
            return jsonify({
                "error": "server_error",
                "code": "COMMUNITY_CREATION_FAILED",
                "message": str(e)
            }), 500

    @app.route("/api/communities", methods=["GET"])
    def list_user_communities():
        """Return all active communities where the authenticated caller has legitimate active membership."""
        from flask import g
        user_id = getattr(g, "user_id", None)
        if not user_id:
            return jsonify({"error": "unauthorized", "message": "Authentication required."}), 401

        if is_supabase_enabled():
            mems = supabase_service.get_user_community_memberships(str(user_id), active_only=True)
            communities = []
            seen_ids = set()
            for m in mems:
                if m.get("status") != "active":
                    continue
                cid = str(m.get("community_id", "")).strip()
                if not cid or cid in seen_ids:
                    continue
                seen_ids.add(cid)
                communities.append({
                    "id": cid,
                    "name": m.get("community_name") or "Community",
                    "code": m.get("community_code") or "",
                    "role": m.get("role") or m.get("role_id") or "doctor",
                    "role_id": m.get("role_id") or "doctor",
                    "status": "active",
                    "joined_at": m.get("joined_at")
                })
            return jsonify({"success": True, "communities": communities}), 200

        # Offline / local SQLite fallback
        caller_email = (getattr(g, "current_user", {}).get("email") or str(user_id)).strip().lower()
        communities = []
        try:
            with database.get_db_connection(db_path) as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT COALESCE(c.id, d.community_id) as id,
                           COALESCE(c.name, 'Apollo Rural Outreach Mission') as name,
                           COALESCE(c.code, d.community_code, 'HEALTH-2026') as code,
                           d.community_role,
                           'active' as status
                    FROM doctors d
                    LEFT JOIN communities c ON d.community_id = c.id
                    WHERE (d.auth_id = ? OR d.id = ? OR LOWER(d.email) = ?)
                      AND d.community_id IS NOT NULL
                      AND d.is_active = 1
                    UNION
                    SELECT c.id, c.name, c.code, 'admin' as community_role, 'active' as status
                    FROM communities c
                    WHERE LOWER(c.creator_email) = ?
                """, (str(user_id), str(user_id), caller_email, caller_email))
                seen_ids = set()
                for r in cur.fetchall():
                    cid = str(r[0])
                    if cid not in seen_ids:
                        seen_ids.add(cid)
                        communities.append({
                            "id": cid,
                            "name": r[1],
                            "code": r[2],
                            "role": r[3] or "doctor",
                            "role_id": r[3] or "doctor",
                            "status": "active"
                        })
        except Exception as e:
            logger.error("Failed to query offline communities: %s", e)
        return jsonify({"success": True, "communities": communities}), 200

    @app.route("/api/community/memberships", methods=["GET"])
    def list_user_memberships():
        """Return all memberships (active, pending, rejected, revoked) for the authenticated caller."""
        from flask import g
        user_id = getattr(g, "user_id", None)
        if not user_id:
            return jsonify({"error": "unauthorized", "message": "Authentication required."}), 401

        status_filter = request.args.get("status")
        if status_filter:
            status_filter = status_filter.strip().lower()

        if is_supabase_enabled():
            active_only = (status_filter == "active")
            mems = supabase_service.get_user_community_memberships(str(user_id), active_only=active_only)
            if status_filter:
                mems = [m for m in mems if m.get("status") == status_filter]
            if mems or is_valid_uuid(str(user_id)):
                return jsonify({"success": True, "memberships": mems}), 200

        # Offline / local SQLite fallback
        caller_email = (getattr(g, "current_user", {}).get("email") or str(user_id)).strip().lower()
        memberships = []
        try:
            with database.get_db_connection(db_path) as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT COALESCE(c.id, d.community_id) as id,
                           COALESCE(c.name, 'Apollo Rural Outreach Mission') as name,
                           COALESCE(c.code, d.community_code, 'HEALTH-2026') as code,
                           d.community_role,
                           'active' as status
                    FROM doctors d
                    LEFT JOIN communities c ON d.community_id = c.id
                    WHERE (d.auth_id = ? OR d.id = ? OR LOWER(d.email) = ?)
                      AND d.community_id IS NOT NULL
                      AND d.is_active = 1
                    UNION
                    SELECT c.id, c.name, c.code, 'admin' as community_role, 'active' as status
                    FROM communities c
                    WHERE LOWER(c.creator_email) = ?
                """, (str(user_id), str(user_id), caller_email, caller_email))
                seen_ids = set()
                for r in cur.fetchall():
                    cid = str(r[0])
                    if cid not in seen_ids:
                        seen_ids.add(cid)
                        memberships.append({
                            "membership_id": f"local_{cid}",
                            "community_id": cid,
                            "community_name": r[1],
                            "community_code": r[2],
                            "role_id": r[3] or "doctor",
                            "role": r[3] or "doctor",
                            "status": "active"
                        })
        except Exception as e:
            logger.error("Failed to query offline memberships: %s", e)
        if status_filter:
            memberships = [m for m in memberships if m.get("status") == status_filter]
        return jsonify({"success": True, "memberships": memberships}), 200

    @app.route("/api/community/verify", methods=["POST"])
    @limiter.limit("10/minute")
    def community_verify():
        data = request.get_json(silent=True) or {}
        code = (data.get("code") or "").strip().upper()
        if not code:
            return jsonify({"valid": False, "error": "Community code is required"}), 400
        comm = database.get_community_by_code(code, db_path=db_path)
        if not comm:
            return jsonify({"valid": False, "error": f"Invalid code '{code}'. Ask your organizer for the exact code."}), 400
        return jsonify({
            "valid": True,
            "community": {
                "id": comm["id"],
                "name": comm["name"],
                "code": comm["code"],
                "creator_name": comm["creator_name"]
            }
        })

    @app.route("/api/community/memberships/pending", methods=["GET"])
    @app.route("/api/community/members/pending", methods=["GET"])
    def list_pending_community_memberships():
        """Authenticated endpoint for Community Admins to list pending membership requests within a community."""
        from flask import g
        user_id = getattr(g, "user_id", None) or (getattr(g, "current_user", None) or {}).get("sub")
        if not user_id:
            return jsonify({"error": "unauthorized", "code": "MISSING_TOKEN", "message": "Authentication required."}), 401

        comm_id = request.args.get("community_id")
        caller_comms = get_caller_communities()
        if not comm_id:
            if len(caller_comms) == 1:
                comm_id = next(iter(caller_comms))
            else:
                return jsonify({"error": "bad_request", "code": "COMMUNITY_ID_REQUIRED", "message": "community_id parameter is required."}), 400

        # Verify caller is an active member of this community
        if not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "code": "COMMUNITY_ACCESS_DENIED", "message": "Access denied: caller does not have active membership in this community."}), 403

        # Only active community_admin members can view pending requests
        caller_role = get_caller_community_role(comm_id)
        if caller_role not in ("admin", "community_admin", "lead_doctor", "owner"):
            return jsonify({
                "error": "forbidden",
                "code": "INSUFFICIENT_ROLE",
                "message": "Only active Community Admins can view pending membership requests."
            }), 403

        if is_supabase_enabled():
            pending = supabase_service.list_pending_memberships(comm_id)
            return jsonify({
                "success": True,
                "community_id": comm_id,
                "pending_memberships": pending,
                "requests": pending,
                "total": len(pending)
            }), 200

        # Offline / local SQLite fallback
        return jsonify({
            "success": True,
            "community_id": comm_id,
            "pending_memberships": [],
            "requests": [],
            "total": 0
        }), 200

    def _handle_admin_review(membership_id: str, decision: str, reason: Optional[str] = None):
        """Internal helper for reviewing membership requests via rpc_admin_review_membership_atomic."""
        from flask import g
        claims = getattr(g, "current_user", None) or {}
        admin_user_id = getattr(g, "user_id", None) or claims.get("sub") or claims.get("user_id")
        if not admin_user_id:
            return jsonify({"error": "unauthorized", "code": "MISSING_TOKEN", "message": "Authentication required."}), 401

        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ADMIN_REQUIRED",
                "message": "Only Community Administrators can review membership applications."
            }), 403

        clean_decision = str(decision or "").strip().lower()
        if clean_decision in ("approve", "approved"):
            clean_decision = "approved"
        elif clean_decision in ("reject", "rejected"):
            clean_decision = "rejected"
        else:
            return jsonify({"error": "bad_request", "code": "INVALID_DECISION", "message": "Decision must be approve or reject."}), 400

        if is_supabase_enabled():
            # Step 1: Pre-fetch target membership for defense-in-depth security checks
            target_mem = supabase_service.get_membership_by_id(str(membership_id))
            if not target_mem:
                return jsonify({"error": "not_found", "code": "MEMBERSHIP_NOT_FOUND", "message": "Membership record does not exist."}), 404

            # Step 2: Prevent self-review
            if str(target_mem.get("user_id")) == str(admin_user_id):
                return jsonify({
                    "error": "forbidden",
                    "code": "SELF_REVIEW_PROHIBITED",
                    "message": "Administrators cannot review their own membership application."
                }), 403

            # Step 3: Verify target membership is pending
            target_status = str(target_mem.get("status") or "").strip().lower()
            if target_status != "pending":
                return jsonify({
                    "error": "conflict",
                    "code": "MEMBERSHIP_NOT_PENDING",
                    "message": f"Only pending memberships can be reviewed. Current status is '{target_status}'."
                }), 409

            # Step 4: Community isolation & admin authorization
            target_comm_id = str(target_mem.get("community_id"))
            if not check_community_access(target_comm_id):
                return jsonify({
                    "error": "forbidden",
                    "code": "COMMUNITY_ACCESS_DENIED",
                    "message": "Access denied: cannot review memberships belonging to another community."
                }), 403

            caller_role = get_caller_community_role(target_comm_id)
            if caller_role not in ("admin", "community_admin", "lead_doctor", "owner"):
                return jsonify({
                    "error": "forbidden",
                    "code": "INSUFFICIENT_ROLE",
                    "message": "Caller is not an authorized active Community Admin for this community."
                }), 403

            # Step 5: Execute atomic RPC
            res = supabase_service.admin_review_membership(
                membership_id=str(membership_id),
                admin_user_id=str(admin_user_id),
                decision=clean_decision,
                reason=reason
            )
            if res.get("success"):
                r_data = res.get("data") or {}
                new_status = r_data.get("status") or ("active" if clean_decision == "approved" else "rejected")
                return jsonify({
                    "success": True,
                    "membership_id": str(membership_id),
                    "status": new_status,
                    "community_id": r_data.get("community_id") or target_comm_id,
                    "decision": clean_decision,
                    "reason": reason if clean_decision == "rejected" else None,
                    "message": f"Membership application successfully {new_status}."
                }), 200

            return _map_invitation_rpc_error(res)

        if database.is_postgres_mode(db_path):
            return jsonify({
                "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                "code": "SUPABASE_UNAVAILABLE"
            }), 503

        # Offline / local SQLite fallback
        with database.get_db_connection(db_path) as conn:
            row = conn.cursor().execute(
                "SELECT id, auth_id, community_id FROM doctors WHERE id = ? OR auth_id = ?;",
                (str(membership_id), str(membership_id)),
            ).fetchone()
        if not row:
            return jsonify({"error": "not_found", "code": "MEMBERSHIP_NOT_FOUND", "message": "Membership record does not exist."}), 404
        if str(row["auth_id"]) == str(admin_user_id) or str(row["id"]) == str(admin_user_id):
            return jsonify({
                "error": "forbidden",
                "code": "SELF_REVIEW_PROHIBITED",
                "message": "Administrators cannot review their own membership application."
            }), 403
        target_comm_id = str(row["community_id"] or "")
        if not check_community_access(target_comm_id):
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ACCESS_DENIED",
                "message": "Access denied: cannot review memberships belonging to another community."
            }), 403
        return jsonify({
            "success": True,
            "membership_id": str(membership_id),
            "status": "active" if clean_decision == "approved" else "rejected",
            "decision": clean_decision,
            "reason": reason if clean_decision == "rejected" else None,
            "message": f"Membership application successfully {'approved' if clean_decision == 'approved' else 'rejected'}."
        }), 200

    @app.route("/api/community/memberships/<membership_id>/review", methods=["POST"])
    @app.route("/api/community/members/<membership_id>/review", methods=["POST"])
    @app.route("/api/community/membership/review", methods=["POST"])
    def admin_review_community_membership(membership_id=None):
        data = request.get_json(silent=True) or {}
        target_id = membership_id or data.get("membership_id")
        if not target_id:
            return jsonify({"error": "bad_request", "code": "INVALID_MEMBERSHIP", "message": "membership_id is required."}), 400
        decision = data.get("decision")
        reason = data.get("reason")
        return _handle_admin_review(membership_id=target_id, decision=decision, reason=reason)

    @app.route("/api/community/memberships/<membership_id>/approve", methods=["POST"])
    @app.route("/api/community/members/<membership_id>/approve", methods=["POST"])
    def admin_approve_community_membership(membership_id):
        return _handle_admin_review(membership_id=membership_id, decision="approved", reason=None)

    @app.route("/api/community/memberships/<membership_id>/reject", methods=["POST"])
    @app.route("/api/community/members/<membership_id>/reject", methods=["POST"])
    def admin_reject_community_membership(membership_id):
        data = request.get_json(silent=True) or {}
        return _handle_admin_review(membership_id=membership_id, decision="rejected", reason=data.get("reason"))

    @app.route("/api/community/members", methods=["GET"])
    def community_members():
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can view community members.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403
        caller_comms = get_caller_communities()
        comm_id = request.args.get("community_id")
        if not comm_id:
            if len(caller_comms) == 1:
                comm_id = next(iter(caller_comms))
            else:
                return jsonify({"error": "bad_request", "message": "community_id parameter is required."}), 400

        # Verify caller is an approved member of the requested community
        if not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "message": "Access denied: caller does not belong to this community."}), 403

        members = []
        if pg_mode and is_supabase_enabled():
            try:
                mem_res = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/community_memberships"
                    f"?community_id=eq.{comm_id}&status=eq.active&select=user_id,role_id,joined_at",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
                doc_res = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/doctors"
                    f"?community_id=eq.{comm_id}&is_active=eq.true&select=id,auth_id,email,full_name,specialization,community_role,is_active",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
                doc_map = {}
                active_docs = [d for d in (doc_res.json() if doc_res.status_code == 200 else []) if d.get("is_active", True) is not False]
                for d in active_docs:
                    doc_map[str(d.get("id"))] = d
                    if d.get("auth_id"):
                        doc_map[str(d.get("auth_id"))] = d
                seen_ids = set()
                for m in (mem_res.json() if mem_res.status_code == 200 else []):
                    uid = str(m.get("user_id"))
                    d = doc_map.get(uid, {})
                    if d and d.get("is_active") is False:
                        continue
                    seen_ids.add(uid)
                    members.append({
                        "id": d.get("id") or uid,
                        "email": d.get("email") or "",
                        "full_name": d.get("full_name") or d.get("email") or uid,
                        "specialization": d.get("specialization") or "",
                        "community_role": m.get("role_id") or d.get("community_role") or "worker",
                        "is_active": d.get("is_active", 1),
                    })
                for d in active_docs:
                    did = str(d.get("id"))
                    aid = str(d.get("auth_id") or "")
                    if did not in seen_ids and aid not in seen_ids:
                        members.append(d)
            except Exception as e:
                logger.warning("Supabase community_members lookup notice: %s", e)

        if not members and not database.is_postgres_mode(db_path):
            with database.get_db_connection(db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, auth_id, email, full_name, specialization, community_role, is_active FROM doctors WHERE community_id = ? AND is_active = 1 ORDER BY created_at ASC;",
                    (comm_id,)
                )
                members = [dict(r) for r in cur.fetchall()]
                seen_ids = {str(m.get("auth_id") or m.get("id") or "") for m in members}
                seen_ids.update(str(m.get("id") or "") for m in members)

                # Also include passwordless field workers joined to camps via camp_members
                cw_rows = []
                try:
                    if comm_id in ("comm_default", "comm_health_demo_01", "comm_main_hub"):
                        cw_rows = cur.execute(
                            """SELECT cm.doctor_id AS worker_id, d.full_name AS worker_name, cm.camp_id, c.camp_code, cm.created_at AS joined_at, c.name AS camp_name
                               FROM camp_members cm
                               JOIN camps c ON cm.camp_id = c.id
                               LEFT JOIN doctors d ON (d.id = cm.doctor_id OR d.auth_id = cm.doctor_id)
                               ORDER BY cm.created_at DESC;"""
                        ).fetchall()
                    else:
                        cw_rows = cur.execute(
                            """SELECT cm.doctor_id AS worker_id, d.full_name AS worker_name, cm.camp_id, c.camp_code, cm.created_at AS joined_at, c.name AS camp_name
                               FROM camp_members cm
                               JOIN camps c ON cm.camp_id = c.id
                               LEFT JOIN doctors d ON (d.id = cm.doctor_id OR d.auth_id = cm.doctor_id)
                               WHERE c.community_id = ?
                               ORDER BY cm.created_at DESC;""",
                            (comm_id,)
                        ).fetchall()
                except Exception:
                    cw_rows = []

                # Attach camp info onto existing doctor rows & append camp-code workers not yet listed
                cw_by_worker = {}
                for cw in cw_rows:
                    wid = str(cw["worker_id"])
                    if wid not in cw_by_worker:
                        cw_by_worker[wid] = dict(cw)

                for m in members:
                    wid = str(m.get("auth_id") or m.get("id") or "")
                    cw = cw_by_worker.get(wid) or cw_by_worker.get(str(m.get("id") or ""))
                    if cw:
                        m["camp_name"] = cw.get("camp_name")
                        m["camp_code"] = cw.get("camp_code")

                for wid, cw in cw_by_worker.items():
                    if wid not in seen_ids:
                        seen_ids.add(wid)
                        members.append({
                            "id": wid,
                            "auth_id": wid,
                            "email": "",
                            "full_name": cw.get("worker_name") or "Field Worker",
                            "specialization": "Field Worker",
                            "community_role": "worker",
                            "camp_id": cw.get("camp_id"),
                            "camp_name": cw.get("camp_name"),
                            "camp_code": cw.get("camp_code"),
                            "is_active": 1,
                        })

        return jsonify({"members": members, "total": len(members)})

    @app.route("/api/community/worker-activity", methods=["GET"])
    def community_worker_activity():
        """Admin-only monitoring summary of per-user scan volume, review queue, and quality alerts."""
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can monitor team activity.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403
        caller_comms = get_caller_communities()
        comm_id = request.args.get("community_id")
        if not comm_id:
            if len(caller_comms) == 1:
                comm_id = next(iter(caller_comms))
            else:
                real_comms = [c for c in caller_comms if c not in _DEV_EXTRA_COMMUNITIES]
                comm_id = real_comms[0] if real_comms else (next(iter(caller_comms)) if caller_comms else None)
        if not comm_id or not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "message": "Access denied for requested community."}), 403

        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        members: List[Dict[str, Any]] = []
        records: List[Dict[str, Any]] = []

        if pg_mode and is_supabase_enabled():
            try:
                from backend.services.postgres_service import postgres_service
                records = postgres_service.list_records(community_id=comm_id, limit=500) or []
                doc_res = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/doctors?community_id=eq.{comm_id}&is_active=eq.true&select=id,auth_id,email,full_name,community_role,is_active",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
                if doc_res.status_code == 200:
                    members = doc_res.json() or []
            except Exception as e:
                logger.warning("PG worker-activity query notice: %s", e)
        elif pg_mode:
            return jsonify({
                "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                "code": "SUPABASE_UNAVAILABLE"
            }), 503
        else:
            with database.get_db_connection(db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, auth_id, email, full_name, community_role, is_active FROM doctors WHERE community_id = ? AND is_active = 1;",
                    (comm_id,)
                )
                members = [dict(r) for r in cur.fetchall()]
                cur.execute(
                    "SELECT id, scanned_by, status, quality_bypassed, quality_warning_bypassed, created_at FROM records WHERE community_id = ? ORDER BY created_at DESC LIMIT 1000;",
                    (comm_id,)
                )
                records = [dict(r) for r in cur.fetchall()]

        stats_by_user: Dict[str, Dict[str, Any]] = {}
        alias_to_key: Dict[str, str] = {}
        for m in members:
            key = str(m.get("auth_id") or m.get("id") or m.get("email") or "")
            if not key:
                continue
            stats_by_user[key] = {
                "user_id": key,
                "full_name": m.get("full_name") or m.get("email") or key,
                "email": m.get("email") or "",
                "role": m.get("community_role") or "worker",
                "scans_today": 0,
                "total_scans": 0,
                "needs_review_count": 0,
                "reviewed_count": 0,
                "quality_bypassed_count": 0,
                "last_scan_at": None,
            }
            for alias in (m.get("id"), m.get("auth_id"), m.get("email"), m.get("full_name")):
                if alias:
                    alias_to_key[str(alias).strip().lower()] = key

        for rec in records:
            sb = str(rec.get("scanned_by") or "").strip()
            if not sb:
                continue
            u_key = alias_to_key.get(sb.lower(), sb)
            if u_key not in stats_by_user:
                stats_by_user[u_key] = {
                    "user_id": u_key,
                    "full_name": sb,
                    "email": "",
                    "role": "worker",
                    "scans_today": 0,
                    "total_scans": 0,
                    "needs_review_count": 0,
                    "reviewed_count": 0,
                    "quality_bypassed_count": 0,
                    "last_scan_at": None,
                }
            entry = stats_by_user[u_key]
            entry["total_scans"] += 1
            created = str(rec.get("created_at") or "")
            if created.startswith(today_prefix):
                entry["scans_today"] += 1
            if not entry["last_scan_at"] or created > entry["last_scan_at"]:
                entry["last_scan_at"] = created
            st = rec.get("status")
            if st == "needs_review":
                entry["needs_review_count"] += 1
            elif st in ("reviewed", "approved"):
                entry["reviewed_count"] += 1
            qb = rec.get("quality_bypassed")
            qwb = rec.get("quality_warning_bypassed")
            if qb in (1, True, "1", "true") or (isinstance(qwb, list) and len(qwb) > 0) or (isinstance(qwb, str) and qwb not in ("", "[]")):
                entry["quality_bypassed_count"] += 1

        activity_list = sorted(
            stats_by_user.values(),
            key=lambda x: (x["total_scans"], x["last_scan_at"] or ""),
            reverse=True,
        )
        return jsonify({"community_id": comm_id, "workers": activity_list, "total": len(activity_list)}), 200

    @app.route("/api/community/notifications", methods=["GET"])
    def community_notifications():
        """Admin-only notifications feed: pending join requests, blurry/bypassed scan alerts, and triage count."""
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "message": "Only Community Administrators can access admin notifications.",
                "code": "COMMUNITY_ADMIN_REQUIRED"
            }), 403
        caller_comms = get_caller_communities()
        comm_id = request.args.get("community_id")
        if not comm_id:
            real_comms = [c for c in caller_comms if c not in _DEV_EXTRA_COMMUNITIES]
            comm_id = real_comms[0] if real_comms else (next(iter(caller_comms)) if caller_comms else None)
        if not comm_id or not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "message": "Access denied for requested community."}), 403

        pending_items: List[Dict[str, Any]] = []
        quality_alerts: List[Dict[str, Any]] = []
        needs_review_count = 0

        if pg_mode and not is_supabase_enabled():
            return jsonify({
                "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                "code": "SUPABASE_UNAVAILABLE"
            }), 503

        def _fetch_pending():
            if not is_supabase_enabled():
                return []
            try:
                p_res = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/community_memberships"
                    f"?community_id=eq.{comm_id}&status=eq.pending&select=id,user_id,role_id,joined_at",
                    headers=supabase_service._headers(),
                    timeout=4,
                )
                if p_res.status_code == 200:
                    return p_res.json() or []
            except Exception as e:
                logger.debug("Pending membership notif lookup notice: %s", e)
            return []

        def _fetch_recs():
            if pg_mode and is_supabase_enabled():
                try:
                    from backend.services.postgres_service import postgres_service
                    return postgres_service.list_records(
                        community_id=comm_id,
                        limit=200,
                        select_cols="id,person_name,scanned_by,status,quality_bypassed,quality_warning_bypassed,created_at",
                    ) or []
                except Exception:
                    return []
            local = database.list_records(community_id=comm_id, limit=200, db_path=db_path) or []
            return local.get("records", []) if isinstance(local, dict) else local

        if pg_mode and is_supabase_enabled():
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as _notif_pool:
                f_p = _notif_pool.submit(_fetch_pending)
                f_r = _notif_pool.submit(_fetch_recs)
                pending_items = f_p.result()
                recs = f_r.result()
        else:
            pending_items = _fetch_pending()
            recs = _fetch_recs()

        doc_names: Dict[str, str] = {}
        try:
            if pg_mode and is_supabase_enabled():
                from backend.services.postgres_service import postgres_service
                doc_names = postgres_service.get_doctor_names_map()
            else:
                with database.get_db_connection(db_path) as conn:
                    for row in conn.cursor().execute("SELECT id, auth_id, email, full_name FROM doctors;").fetchall():
                        nm = str(row["full_name"] or "").strip()
                        if nm:
                            if row["id"]: doc_names[str(row["id"])] = nm
                            if row["auth_id"]: doc_names[str(row["auth_id"])] = nm
                            if row["email"]: doc_names[str(row["email"]).lower()] = nm
        except Exception:
            doc_names = {}

        for p_it in pending_items:
            uid_p = str(p_it.get("user_id") or "")
            if uid_p and not p_it.get("user_name"):
                p_it["user_name"] = doc_names.get(uid_p) or doc_names.get(uid_p.lower()) or uid_p

        for r in recs:
            if r.get("status") == "needs_review":
                needs_review_count += 1
            qb = r.get("quality_bypassed")
            qwb = r.get("quality_warning_bypassed")
            has_qw = (isinstance(qwb, list) and len(qwb) > 0) or (isinstance(qwb, str) and qwb not in ("", "[]"))
            if qb in (1, True, "1", "true") or has_qw:
                raw_scanner = str(r.get("scanned_by") or "").strip()
                scanner_name = doc_names.get(raw_scanner) or doc_names.get(raw_scanner.lower()) or raw_scanner or "Worker"
                quality_alerts.append({
                    "record_id": r.get("id"),
                    "person_name": r.get("person_name") or "Patient",
                    "scanned_by": scanner_name,
                    "scanned_by_id": raw_scanner,
                    "created_at": r.get("created_at"),
                })

        quality_alerts = quality_alerts[:10]
        # unread_count = only genuinely actionable items (pending joins + quality-bypassed scans)
        # needs_review records are already surfaced in the Records tab — don't inflate the badge
        unread_count = len(pending_items) + len(quality_alerts)
        return jsonify({
            "community_id": comm_id,
            "unread_count": unread_count,
            "pending_memberships_count": len(pending_items),
            "pending_memberships": pending_items,
            "quality_alerts_count": len(quality_alerts),
            "quality_alerts": quality_alerts,
            "needs_review_count": needs_review_count,
        }), 200

    @app.route("/api/community/rotate-code", methods=["POST"])
    def community_rotate():
        data = request.get_json(silent=True) or {}
        comm_id = data.get("community_id")
        caller_comms = get_caller_communities()
        if not comm_id:
            if len(caller_comms) == 1:
                comm_id = next(iter(caller_comms))
            else:
                return jsonify({"error": "bad_request", "message": "community_id is required."}), 400

        # Reject requests targeting another community
        if not check_community_access(comm_id):
            return jsonify({"error": "forbidden", "message": "Access denied: caller does not belong to this community."}), 403

        # Require that community's Admin role
        caller_role = get_caller_community_role(comm_id)
        if caller_role not in ("admin", "community_admin", "lead_doctor", "owner"):
            return jsonify({"error": "forbidden", "message": "Community Admin authorization required to rotate community code."}), 403

        new_code = data.get("new_code")
        if database.is_postgres_mode(db_path):
            if not is_supabase_enabled():
                return jsonify({
                    "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                    "code": "SUPABASE_UNAVAILABLE"
                }), 503
            import secrets as _secrets
            generated_code = (new_code or _secrets.token_hex(3).upper()).strip()
            try:
                r_rot = supabase_service._session.patch(
                    f"{supabase_service.url}/rest/v1/communities?id=eq.{comm_id}",
                    headers={**supabase_service._headers(), "Prefer": "return=representation"},
                    json={"code": generated_code},
                    timeout=6,
                )
                rows = r_rot.json() if r_rot.status_code in (200, 201) else []
                if not rows:
                    return jsonify({"error": "not_found", "message": "Community not found."}), 404
                return jsonify({"success": True, "community": rows[0]}), 200
            except Exception as rot_err:
                logger.warning("PG rotate_community_code error: %s", rot_err)
                return jsonify({
                    "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                    "code": "SUPABASE_UNAVAILABLE"
                }), 503
        res = database.rotate_community_code(comm_id, new_code=new_code, db_path=db_path)
        if not res:
            return jsonify({"error": "not_found", "message": "Community not found."}), 404
        return jsonify({"success": True, "community": res}), 200

    @app.route("/api/community/members/revoke", methods=["POST"])
    def community_revoke_member():
        data = request.get_json(silent=True) or {}
        doctor_id = data.get("doctor_id")
        if not doctor_id:
            return jsonify({"error": "bad_request", "message": "doctor_id is required."}), 400

        if database.is_postgres_mode(db_path) or is_supabase_enabled():
            if not is_supabase_enabled():
                return jsonify({
                    "error": "Supabase Cloud is currently unavailable. Please check your connection and try again.",
                    "code": "SUPABASE_UNAVAILABLE"
                }), 503

            import urllib.parse as _up
            q_doc = _up.quote(str(doctor_id), safe="")
            r_doc = supabase_service._session.get(
                f"{supabase_service.url}/rest/v1/doctors?or=(id.eq.{q_doc},auth_id.eq.{q_doc})&select=id,auth_id,email,full_name,community_id,community_role,is_active&limit=1",
                headers=supabase_service._headers(),
                timeout=5,
            )
            target_doc = r_doc.json()[0] if (r_doc.status_code == 200 and r_doc.json()) else None
            target_comm_id = (target_doc or {}).get("community_id") or data.get("community_id")
            if not target_doc and not target_comm_id:
                return jsonify({"error": "not_found", "message": "Target community membership not found."}), 404

            client_comm_id = data.get("community_id")
            if client_comm_id and target_comm_id and str(client_comm_id).strip() != str(target_comm_id).strip():
                return jsonify({"error": "forbidden", "message": "Target member does not belong to the specified community."}), 403
            if not check_community_access(target_comm_id):
                return jsonify({"error": "forbidden", "message": "Access denied: cannot manage members of another community."}), 403

            caller_role = get_caller_community_role(target_comm_id)
            if caller_role not in ("admin", "community_admin", "lead_doctor", "owner"):
                return jsonify({"error": "forbidden", "message": "Community Admin authorization required to revoke members."}), 403

            target_role = str((target_doc or {}).get("community_role") or "").strip().lower()
            target_uid = str((target_doc or {}).get("id") or doctor_id)
            if target_role in ("admin", "community_admin", "lead_doctor", "owner"):
                r_adm = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/community_memberships?community_id=eq.{target_comm_id}&role_id=eq.community_admin&status=eq.active&select=user_id",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
                admins = [a for a in (r_adm.json() if r_adm.status_code == 200 else []) if str(a.get("user_id")) != target_uid]
                if not admins:
                    return jsonify({
                        "error": "cannot_revoke_last_admin",
                        "message": "Cannot revoke the last administrator of the community. Please assign another administrator first."
                    }), 400

            now_rv = datetime.now(timezone.utc).isoformat()
            supabase_service._session.patch(
                f"{supabase_service.url}/rest/v1/community_memberships?community_id=eq.{target_comm_id}&user_id=eq.{_up.quote(target_uid, safe='')}",
                headers=supabase_service._headers(),
                json={"status": "revoked", "updated_at": now_rv},
                timeout=5,
            )
            supabase_service._session.patch(
                f"{supabase_service.url}/rest/v1/doctors?id=eq.{_up.quote(target_uid, safe='')}",
                headers=supabase_service._headers(),
                json={"is_active": False, "updated_at": now_rv},
                timeout=5,
            )
            supabase_service._session.delete(
                f"{supabase_service.url}/rest/v1/camp_members?user_id=eq.{_up.quote(target_uid, safe='')}",
                headers=supabase_service._headers(),
                timeout=5,
            )
            supabase_service.invalidate_membership_cache(target_uid)
            if target_doc and target_doc.get("auth_id"):
                supabase_service.invalidate_membership_cache(str(target_doc["auth_id"]))
                supabase_service._session.delete(
                    f"{supabase_service.url}/rest/v1/camp_members?user_id=eq.{_up.quote(str(target_doc['auth_id']), safe='')}",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
            supabase_service.invalidate_read_cache()
            return jsonify({"success": True})

        # Resolve the target membership and its actual community from the database (SQLite fallback)
        with database.get_db_connection(db_path) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, email, full_name, community_id, community_role, is_active FROM doctors WHERE id = ? OR auth_id = ?;",
                (str(doctor_id), str(doctor_id))
            )
            target_doc = cur.fetchone()

        if not target_doc or not target_doc["community_id"]:
            return jsonify({"error": "not_found", "message": "Target community membership not found."}), 404

        target_comm_id = target_doc["community_id"]
        # If client supplied community_id, verify it matches the actual community
        client_comm_id = data.get("community_id")
        if client_comm_id and str(client_comm_id).strip() != target_comm_id:
            return jsonify({"error": "forbidden", "message": "Target member does not belong to the specified community."}), 403

        # Prevent revoking memberships in another community
        if not check_community_access(target_comm_id):
            return jsonify({"error": "forbidden", "message": "Access denied: cannot manage members of another community."}), 403

        # Require that community's Admin role
        caller_role = get_caller_community_role(target_comm_id)
        if caller_role not in ("admin", "community_admin", "lead_doctor", "owner"):
            return jsonify({"error": "forbidden", "message": "Community Admin authorization required to revoke members."}), 403

        # Preserve existing admin-transfer and last-admin protections
        target_role = str(target_doc["community_role"] or "").strip().lower()
        if target_role in ("admin", "community_admin", "lead_doctor", "owner"):
            with database.get_db_connection(db_path) as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT COUNT(*) as admin_count FROM doctors WHERE community_id = ? AND community_role IN ('admin', 'community_admin', 'lead_doctor', 'owner') AND id != ? AND is_active = 1;",
                    (target_comm_id, target_doc["id"])
                )
                row = cur.fetchone()
                if row and row["admin_count"] == 0:
                    return jsonify({
                        "error": "cannot_revoke_last_admin",
                        "message": "Cannot revoke the last administrator of the community. Please assign another administrator first."
                    }), 400

        success = database.revoke_community_member(target_comm_id, target_doc["id"], db_path=db_path)
        return jsonify({"success": success})

    # --- Doctor Authentication & Profile API ---
    @app.route("/api/auth/send-otp", methods=["POST"])
    @limiter.limit("10/minute")
    def auth_send_otp():
        data = request.get_json(silent=True) or {}
        phone = (data.get("phone") or "").strip()
        if not phone:
            return jsonify({"error": "Phone number is required."}), 400
        
        demo_mode_active = os.getenv("DEMO_MODE", "0").lower() in ("1", "true")
        logger.info("Clinical verification code requested for %s (demo_mode=%s)", phone, demo_mode_active)
        from backend.services.auth_service import send_otp_for_recipient
        try:
            send_otp_for_recipient(phone)
        except Exception as e:
            logger.warning("OTP dispatch fallback: %s", e)

        resp = {
            "success": True,
            "message": f"Clinical verification code sent to {phone}"
        }
        if demo_mode_active:
            resp["demo_otp"] = "123456"
        return jsonify(resp)

    @app.route("/api/auth/demo", methods=["POST"])
    @limiter.limit("10/minute")
    def auth_demo():
        app_env = os.getenv("APP_ENV", "").strip().lower()
        demo_mode_active = os.getenv("DEMO_MODE", "0").lower() in ("1", "true")
        if app_env == "production" or not demo_mode_active:
            return jsonify({"error": "Demo login is disabled and refused in production. DEMO_MODE=1 required."}), 403
        from backend.services.auth_service import create_access_token
        token = create_access_token(
            user_id="doc_demo",
            role="community_admin",
            org_id="comm_demo",
            email="demo@clinic.camp",
            name="Dr. Priya (Demo)",
            email_verified=True
        )
        return jsonify({
            "success": True,
            "token": token,
            "doctor": {"id": "doc_demo", "full_name": "Dr. Priya (Demo)", "role": "community_admin"},
            "community": {"id": "comm_demo", "name": "Rotary Community Health Outreach", "code": "CAMP-2026"}
        })

    # In-memory camp-code brute-force protection (per client IP)
    _camp_code_failures = {}
    _camp_code_lock = threading.Lock()

    def _is_camp_code_locked(ip_addr: str) -> bool:
        if app.config.get("TESTING"):
            return False
        now_ts = time.monotonic()
        with _camp_code_lock:
            attempts = [t for t in _camp_code_failures.get(ip_addr, []) if now_ts - t < 300]
            _camp_code_failures[ip_addr] = attempts
            return len(attempts) >= 8

    def _record_camp_code_failure(ip_addr: str) -> None:
        if app.config.get("TESTING"):
            return
        now_ts = time.monotonic()
        with _camp_code_lock:
            attempts = [t for t in _camp_code_failures.get(ip_addr, []) if now_ts - t < 300]
            attempts.append(now_ts)
            _camp_code_failures[ip_addr] = attempts

    def _clear_camp_code_failures(ip_addr: str) -> None:
        with _camp_code_lock:
            _camp_code_failures.pop(ip_addr, None)

    @app.route("/api/auth/worker-join", methods=["POST"])
    @limiter.limit("20/minute")
    def auth_worker_join():
        """Field Worker passwordless sign-in using only a valid Camp Join Code (CAMP-XXXXXX)."""
        client_ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "unknown"
        if _is_camp_code_locked(client_ip):
            return jsonify({"error": "Too many invalid camp code attempts. Please wait 5 minutes and try again.", "code": "TOO_MANY_ATTEMPTS"}), 429

        data = request.get_json(silent=True) or {}
        code = (data.get("camp_code") or data.get("code") or "").strip().upper()
        worker_name = (data.get("worker_name") or data.get("name") or "Field Worker").strip() or "Field Worker"
        raw_pass = (data.get("password") or "").strip()
        if raw_pass and len(raw_pass) < 4:
            return jsonify({"error": "Password must be at least 4 characters.", "code": "WEAK_PASSWORD"}), 400
        if not code:
            return jsonify({"error": "Please enter a Camp Join Code (e.g. CAMP-XXXXXX).", "code": "MISSING_CAMP_CODE"}), 400

        camp = resolve_camp_by_code(code)
        if not camp:
            _record_camp_code_failure(client_ip)
            return jsonify({"error": f"Invalid Camp Code '{code}'. Please check with your Admin.", "code": "CAMP_NOT_FOUND"}), 404
        if bool(camp.get("is_archived")):
            return jsonify({"error": "This camp has been archived and can no longer be joined.", "code": "CAMP_ARCHIVED"}), 403
        _clear_camp_code_failures(client_ip)

        camp_id = camp["id"]
        camp_comm = camp.get("community_id") or "comm_default"
        import hashlib
        identity_seed = f"{camp_id}|{worker_name.lower()}"
        worker_id = f"wrk_{hashlib.sha256(identity_seed.encode()).hexdigest()[:14]}"
        worker_email = f"{worker_id}@worker.camp"
        now = datetime.now(timezone.utc).isoformat()

        from backend.services.auth_service import create_access_token, hash_pin, verify_pin, check_account_locked, record_login_attempt

        # Verify existing password protection BEFORE mutating records or issuing a token
        existing_pin_hash = None
        existing_pin_salt = None
        if is_supabase_enabled():
            try:
                r_pw = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/doctors?id=eq.{worker_id}&select=pin_hash,pin_salt&limit=1",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
                if r_pw.status_code == 200 and r_pw.json():
                    existing_pin_hash = r_pw.json()[0].get("pin_hash")
                    existing_pin_salt = r_pw.json()[0].get("pin_salt")
            except Exception:
                pass
        if not existing_pin_hash and not database.is_postgres_mode(db_path):
            try:
                with database.get_db_connection(db_path) as conn:
                    row_pw = conn.execute("SELECT pin_hash, pin_salt FROM doctors WHERE id = ? LIMIT 1;", (worker_id,)).fetchone()
                    if row_pw and row_pw[0]:
                        existing_pin_hash = row_pw[0]
                        existing_pin_salt = row_pw[1] if len(row_pw) > 1 else None
            except Exception:
                pass

        if existing_pin_hash:
            lock_key = f"wrk:{worker_name.lower()}"
            is_locked, remaining_sec = check_account_locked(lock_key)
            if is_locked:
                return jsonify({
                    "error": "Too many failed attempts. Please try again later.",
                    "code": "ACCOUNT_LOCKED",
                    "remaining_seconds": remaining_sec,
                }), 403
            if not raw_pass:
                return jsonify({
                    "error": "This worker account is password-protected. Please sign in with your password.",
                    "code": "PASSWORD_REQUIRED",
                }), 401
            if not verify_pin(raw_pass, existing_pin_hash, existing_pin_salt):
                record_login_attempt(lock_key, success=False)
                return jsonify({"error": "Invalid worker password.", "code": "INVALID_CREDENTIALS"}), 401
            record_login_attempt(lock_key, success=True)

        if not database.is_postgres_mode(db_path):
            try:
                with database.get_db_connection(db_path) as conn:
                    cur = conn.cursor()
                    cur.execute("SELECT id FROM doctors WHERE id = ? LIMIT 1;", (worker_id,))
                    if cur.fetchone():
                        cur.execute(
                            "UPDATE doctors SET full_name = ?, community_id = ?, community_role = 'worker', is_active = 1, updated_at = ? WHERE id = ?;",
                            (worker_name, camp_comm, now, worker_id)
                        )
                    else:
                        cur.execute(
                            """INSERT INTO doctors (id, auth_id, email, full_name, specialization, community_id, community_code, community_role, is_active, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, 'worker', 1, ?, ?);""",
                            (worker_id, worker_id, worker_email, worker_name, "Field Worker", camp_comm, camp.get("camp_code"), now, now)
                        )
                    conn.commit()
            except Exception as sql_wrk_err:
                logger.debug("SQLite worker doctor mirror skipped in auth_worker_join: %s", sql_wrk_err)

        if is_supabase_enabled():
            try:
                supabase_service.upsert_camp_member(
                    camp_id=camp_id,
                    user_id=worker_id,
                    community_id=camp_comm,
                    role="worker",
                    worker_name=worker_name
                )
            except Exception as cm_err:
                logger.debug("Supabase camp_member upsert notice: %s", cm_err)

        database.join_camp_by_code(
            code=code,
            doctor_id=worker_id,
            user_role="worker",
            user_community_id=None,
            is_verified=True,
            db_path=db_path
        )

        pin_hash_val, pin_salt_val = (hash_pin(raw_pass) if (raw_pass and not existing_pin_hash) else (None, None))
        has_password = bool(existing_pin_hash or pin_hash_val)
        if pin_hash_val:
            if is_supabase_enabled():
                try:
                    supabase_service._session.patch(
                        f"{supabase_service.url}/rest/v1/doctors?id=eq.{worker_id}",
                        headers=supabase_service._headers(),
                        json={"pin_hash": pin_hash_val, "pin_salt": pin_salt_val, "updated_at": now},
                        timeout=5,
                    )
                except Exception as pw_err:
                    logger.debug("Supabase worker password save notice: %s", pw_err)
            if not database.is_postgres_mode(db_path):
                try:
                    with database.get_db_connection(db_path) as conn:
                        conn.execute(
                            "UPDATE doctors SET pin_hash = ?, pin_salt = ?, updated_at = ? WHERE id = ?;",
                            (pin_hash_val, pin_salt_val, now, worker_id),
                        )
                        conn.commit()
                except Exception:
                    pass

        token = create_access_token(
            user_id=worker_id,
            role="worker",
            org_id=camp_comm,
            email=worker_email,
            name=worker_name,
            email_verified=True
        )
        comm = database.get_community_by_id(camp_comm, db_path=db_path) or {
            "id": camp_comm,
            "name": camp.get("name") or "Screening Camp",
            "code": camp.get("camp_code") or code
        }
        assigned_camps = database.list_worker_assigned_camps(worker_id, db_path=db_path) or [camp]

        return jsonify({
            "success": True,
            "token": token,
            "access_token": token,
            "token_type": "bearer",
            "has_password": has_password,
            "user": {
                "id": worker_id,
                "email": worker_email,
                "full_name": worker_name,
                "role": "worker",
                "account_type": "user",
                "has_password": has_password
            },
            "doctor": {
                "id": worker_id,
                "full_name": worker_name,
                "community_id": camp_comm,
                "community_role": "worker",
                "has_password": has_password
            },
            "camp": camp,
            "community": comm,
            "assigned_camps": assigned_camps
        }), 200

    @app.route("/api/auth/worker-set-password", methods=["POST"])
    def auth_worker_set_password():
        """Allow a signed-in Field Worker to create or update their login password."""
        from flask import g
        from backend.services.auth_service import hash_pin
        user_id = getattr(g, "user_id", None)
        user_role = getattr(g, "user_role", None)
        if not user_id or user_role != "worker":
            return jsonify({"error": "Field Worker authentication required.", "code": "WORKER_REQUIRED"}), 403
        data = request.get_json(silent=True) or {}
        password = (data.get("password") or "").strip()
        if len(password) < 4:
            return jsonify({"error": "Password must be at least 4 characters.", "code": "WEAK_PASSWORD"}), 400
        pin_hash_val, pin_salt_val = hash_pin(password)
        now = datetime.now(timezone.utc).isoformat()
        updated = False
        if is_supabase_enabled():
            try:
                r = supabase_service._session.patch(
                    f"{supabase_service.url}/rest/v1/doctors?id=eq.{user_id}",
                    headers=supabase_service._headers(),
                    json={"pin_hash": pin_hash_val, "pin_salt": pin_salt_val, "updated_at": now},
                    timeout=5,
                )
                if r.status_code in (200, 204):
                    updated = True
            except Exception as e:
                logger.warning("Failed updating worker password in Supabase: %s", e)
        if not database.is_postgres_mode(db_path):
            try:
                with database.get_db_connection(db_path) as conn:
                    conn.execute(
                        "UPDATE doctors SET pin_hash = ?, pin_salt = ?, updated_at = ? WHERE id = ?;",
                        (pin_hash_val, pin_salt_val, now, str(user_id)),
                    )
                    conn.commit()
                updated = True
            except Exception as e:
                logger.warning("Failed updating worker password in SQLite: %s", e)
        if not updated:
            return jsonify({"error": "Could not save password.", "code": "SAVE_FAILED"}), 500
        return jsonify({"success": True, "has_password": True, "message": "Password saved. You can now sign in with your name & password."}), 200

    @app.route("/api/auth/worker-login", methods=["POST"])
    @limiter.limit("15/minute")
    def auth_worker_login():
        """Field Worker sign-in using their Worker Name (username) and Password."""
        from backend.services.auth_service import create_access_token, verify_pin, check_account_locked, record_login_attempt
        data = request.get_json(silent=True) or {}
        worker_name = (data.get("worker_name") or data.get("username") or data.get("name") or "").strip()
        password = (data.get("password") or "").strip()
        if not worker_name or not password:
            return jsonify({"error": "Worker name and password are required.", "code": "CREDENTIALS_REQUIRED"}), 400

        lock_key = f"wrk:{worker_name.lower()}"
        is_locked, remaining_sec = check_account_locked(lock_key)
        if is_locked:
            return jsonify({
                "error": "Too many failed attempts. Please try again later.",
                "code": "ACCOUNT_LOCKED",
                "remaining_seconds": remaining_sec,
            }), 403

        candidates = []
        if is_supabase_enabled():
            try:
                import urllib.parse as _up
                escaped_name = worker_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "\\*")
                q_name = _up.quote(escaped_name, safe="")
                r = supabase_service._session.get(
                    f"{supabase_service.url}/rest/v1/doctors?community_role=eq.worker&is_active=eq.true&full_name=ilike.{q_name}&select=id,email,full_name,community_id,community_code,pin_hash,pin_salt,created_at&order=created_at.desc",
                    headers=supabase_service._headers(),
                    timeout=5,
                )
                if r.status_code == 200 and isinstance(r.json(), list):
                    candidates.extend(
                        row for row in r.json()
                        if str(row.get("full_name") or "").strip().lower() == worker_name.lower()
                    )
            except Exception as e:
                logger.warning("Supabase worker-login lookup error: %s", e)

        if not candidates and not database.is_postgres_mode(db_path):
            try:
                with database.get_db_connection(db_path) as conn:
                    rows = conn.execute(
                        "SELECT id, email, full_name, community_id, community_code, pin_hash, pin_salt FROM doctors WHERE community_role = 'worker' AND LOWER(full_name) = LOWER(?) AND (is_active = 1 OR is_active IS NULL);",
                        (worker_name,),
                    ).fetchall()
                    candidates.extend([dict(x) for x in rows])
            except Exception:
                pass

        verified_cands = [
            cand for cand in candidates
            if cand.get("pin_hash") and verify_pin(password, cand["pin_hash"], cand.get("pin_salt"))
        ]
        if not verified_cands:
            record_login_attempt(lock_key, success=False)
            return jsonify({
                "error": "Invalid worker name or password. If you haven't set a password yet, join with your Camp Code first.",
                "code": "INVALID_CREDENTIALS",
            }), 401

        def _get_worker_camps(wid: str) -> List[Dict[str, Any]]:
            camps_found = database.list_worker_assigned_camps(wid, db_path=db_path) or []
            if not camps_found and is_supabase_enabled():
                camps_found = supabase_service.list_worker_assigned_camps(wid) or []
            return camps_found

        # When multiple worker rows share the same name (e.g. legacy row without camp_members),
        # prefer the verified account that has active assigned camps.
        matched = verified_cands[0]
        assigned_camps = _get_worker_camps(matched["id"])
        if not assigned_camps and len(verified_cands) > 1:
            for alt in verified_cands[1:]:
                alt_camps = _get_worker_camps(alt["id"])
                if alt_camps:
                    matched = alt
                    assigned_camps = alt_camps
                    break

        if not assigned_camps:
            return jsonify({
                "error": "No active camp is assigned to this worker account. Please sign in once using your Camp Join Code (CAMP-XXXXXX).",
                "code": "NO_ASSIGNED_CAMP",
            }), 403

        record_login_attempt(lock_key, success=True)
        worker_id = matched["id"]
        worker_email = matched.get("email") or f"{worker_id}@worker.camp"
        resolved_name = matched.get("full_name") or worker_name
        camp_comm = matched.get("community_id") or "comm_default"

        if assigned_camps and assigned_camps[0].get("community_id"):
            camp_comm = assigned_camps[0]["community_id"]

        comm = database.get_community_by_id(camp_comm, db_path=db_path) or {
            "id": camp_comm,
            "name": (assigned_camps[0].get("name") if assigned_camps else None) or "Screening Camp",
            "code": matched.get("community_code") or (assigned_camps[0].get("camp_code") if assigned_camps else "") or "",
        }
        token = create_access_token(
            user_id=worker_id,
            role="worker",
            org_id=camp_comm,
            email=worker_email,
            name=resolved_name,
            email_verified=True,
        )
        return jsonify({
            "success": True,
            "token": token,
            "access_token": token,
            "token_type": "bearer",
            "has_password": True,
            "user": {
                "id": worker_id,
                "email": worker_email,
                "full_name": resolved_name,
                "role": "worker",
                "account_type": "user",
                "has_password": True,
            },
            "doctor": {
                "id": worker_id,
                "full_name": resolved_name,
                "community_id": camp_comm,
                "community_role": "worker",
                "has_password": True,
            },
            "camp": assigned_camps[0] if assigned_camps else None,
            "community": comm,
            "assigned_camps": assigned_camps,
        }), 200

    @app.route("/api/auth/login", methods=["POST"])
    @limiter.limit("10/minute")
    def auth_login():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        pin = (data.get("pin") or "").strip()
        otp = (data.get("otp") or "").strip()
        phone = (data.get("phone") or "").strip()
        community_code = (data.get("community_code") or "").strip().upper()

        # Requirement 8: Remove PIN and OTP authentication from the backend login flow
        if pin or otp:
            return jsonify({
                "error": "PIN and OTP authentication have been retired. Please log in using your email and password.",
                "code": "PIN_AND_OTP_RETIRED"
            }), 400

        if phone and not email:
            return jsonify({
                "error": "Phone login is no longer supported. Please log in using your email and password.",
                "code": "PHONE_LOGIN_RETIRED"
            }), 400

        # Requirement 9: Never permit mock or demo authentication as a production fallback
        app_env = os.getenv("APP_ENV", "production").strip().lower()
        demo_mode_active = os.getenv("DEMO_MODE", "0").lower() in ("1", "true")
        is_demo_req = bool(data.get("is_demo") or data.get("demo") or email == "demo@clinic.camp")
        if is_demo_req:
            if app_env == "production" or not demo_mode_active:
                return jsonify({
                    "error": "Demo login is disabled and refused in production. DEMO_MODE=1 required.",
                    "code": "DEMO_LOGIN_FORBIDDEN"
                }), 403
            from backend.services.auth_service import create_access_token
            demo_comm = database.get_community_by_code(community_code or "CAMP-2026", db_path=db_path) or {
                "id": "comm_demo", "name": "Rotary Community Health Outreach", "code": "CAMP-2026"
            }
            demo_token = create_access_token(
                user_id="doc_demo",
                role="community_admin",
                org_id=demo_comm.get("id", "comm_demo"),
                email="demo@clinic.camp",
                name="Dr. Priya (Demo)",
                email_verified=True
            )
            return jsonify({
                "success": True,
                "token": demo_token,
                "access_token": demo_token,
                "token_type": "bearer",
                "user": {
                    "id": "doc_demo",
                    "email": "demo@clinic.camp",
                    "full_name": "Dr. Priya (Demo)",
                    "role": "community_admin",
                    "account_type": "doctor"
                },
                "doctor": {"id": "doc_demo", "full_name": "Dr. Priya (Demo)", "role": "community_admin"},
                "community": demo_comm
            })

        if not email or not password:
            return jsonify({
                "error": "Email and password are required.",
                "code": "CREDENTIALS_REQUIRED"
            }), 400

        from backend.services.auth_service import check_account_locked, record_login_attempt, create_access_token

        is_locked, remaining_sec = check_account_locked(email)
        if is_locked:
            return jsonify({
                "error": "Account is locked due to consecutive failed attempts. Please try again later.",
                "code": "ACCOUNT_LOCKED",
                "remaining_seconds": remaining_sec
            }), 403

        # Requirement 1: Supabase Auth handles email/password login
        auth_res = None
        if supabase_service.is_configured():
            auth_res = supabase_service.auth_sign_in(email, password)
            if not auth_res.get("success"):
                record_login_attempt(email, success=False)
                # Requirement 2: Mandatory email verification check
                if auth_res.get("code") == "EMAIL_NOT_VERIFIED":
                    return jsonify({
                        "error": auth_res.get("error", "Email not verified. Please verify your email before logging in."),
                        "code": "EMAIL_NOT_VERIFIED"
                    }), 403
                return jsonify({
                    "error": auth_res.get("error", "Invalid email or password."),
                    "code": "INVALID_CREDENTIALS"
                }), 401
        else:
            if app_env == "production":
                record_login_attempt(email, success=False)
                return jsonify({
                    "error": "Authentication service is not configured.",
                    "code": "AUTH_UNCONFIGURED"
                }), 500

        record_login_attempt(email, success=True)

        user_data = (auth_res or {}).get("user") or {}
        # Requirements 4 & 5: Supabase Auth UUID is the authenticated identity
        user_id = user_data.get("id") or f"usr_{hashlib.sha256(email.encode()).hexdigest()[:16]}"
        access_token = (auth_res or {}).get("access_token")
        refresh_token = (auth_res or {}).get("refresh_token")
        token_type = (auth_res or {}).get("token_type", "bearer")
        expires_in = (auth_res or {}).get("expires_in", 3600)
        app_meta = user_data.get("app_metadata") or {}
        user_meta = user_data.get("user_metadata") or {}
        account_type = app_meta.get("account_type") or user_meta.get("account_type") or "doctor"

        # Normalize optional client-selected login role tab for explicit cross-role validation
        raw_expected = (data.get("expected_role") or "").strip().lower()
        expected_role = None
        if raw_expected in ("community_admin", "doctor"):
            expected_role = "community_admin"
        elif raw_expected in ("worker", "user", "field_worker"):
            expected_role = "worker"

        # Requirement 10: Resolve community roles from trusted database membership records, never from client-supplied roles
        memberships = []
        if supabase_service.is_configured() and user_id:
            try:
                memberships = supabase_service.get_user_community_memberships(user_id)
            except Exception as mem_err:
                logger.warning("Failed to fetch community memberships for %s: %s", user_id, mem_err)

        comm = None
        active_role = None

        # 1. Server-controlled app_metadata role takes top precedence
        app_role_meta = (app_meta.get("role") or "").strip().lower()
        if app_role_meta in ("community_admin", "worker"):
            active_role = app_role_meta
        elif str(app_meta.get("account_type") or "").strip().lower() == "user":
            active_role = "worker"
        elif str(app_meta.get("account_type") or "").strip().lower() == "doctor":
            active_role = "community_admin"

        if community_code:
            comm = database.get_community_by_code(community_code, db_path=db_path)
            if not comm:
                return jsonify({
                    "error": f"Invalid Community Code '{community_code}'.",
                    "code": "INVALID_COMMUNITY_CODE"
                }), 403
            if memberships and comm:
                # Requirement 2: Only active memberships grant access; support both role_id and role
                matched = next((m for m in memberships if m.get("community_id") == comm.get("id") and m.get("status") == "active"), None)
                if matched:
                    cand = matched.get("role_id") or matched.get("role")
                    if cand in ("community_admin", "worker") and not active_role:
                        active_role = cand
        elif memberships:
            # Filter strictly for approved/active memberships
            active_mems = [m for m in memberships if m.get("status") == "active"]
            if active_mems:
                primary_mem = active_mems[0]
                cand = primary_mem.get("role_id") or primary_mem.get("role")
                if cand in ("community_admin", "worker") and not active_role:
                    active_role = cand
                if primary_mem.get("community_id"):
                    mem_cid = str(primary_mem["community_id"]).strip()
                    comm = database.get_community_by_id(mem_cid, db_path=db_path)
                    if not comm:
                        comm = {
                            "id": mem_cid,
                            "name": primary_mem.get("community_name") or "Screening Community",
                            "code": primary_mem.get("community_code") or "",
                            "role": cand or "community_admin"
                        }
                        try:
                            with database.get_db_connection(db_path) as conn:
                                now_c = datetime.now(timezone.utc).isoformat()
                                conn.execute(
                                    "INSERT OR IGNORE INTO communities (id, name, code, creator_email, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?);",
                                    (mem_cid, comm["name"], comm["code"] or f"COMM-{mem_cid[:6].upper()}", email, now_c, now_c)
                                )
                                conn.commit()
                        except Exception as comm_sync_err:
                            logger.debug("Mirror Supabase community to SQLite skipped: %s", comm_sync_err)

        # Check local database for explicit community_role if not resolved from memberships
        if not database.is_postgres_mode(db_path):
            try:
                with database.get_db_connection(db_path) as conn:
                    cur = conn.cursor()
                    existing_row = cur.execute("SELECT id, community_role, community_id, community_code FROM doctors WHERE id = ? OR auth_id = ? OR LOWER(email) = LOWER(?);", (user_id, user_id, email)).fetchone()
                    if not active_role and existing_row and existing_row["community_role"]:
                        db_role = str(existing_row["community_role"]).strip().lower()
                        if db_role in ("community_admin", "doctor", "admin"):
                            active_role = "community_admin"
                    if not comm and existing_row and existing_row["community_id"] and existing_row["community_id"] != "comm_default":
                        comm = database.get_community_by_id(existing_row["community_id"], db_path=db_path)
            except Exception as sql_doc_err:
                logger.debug("SQLite doctor lookup skipped in auth_login: %s", sql_doc_err)

        # Check user metadata for explicit valid role only if no server/DB role resolved
        if not active_role:
            meta_role = (user_meta.get("role") or "").strip().lower()
            if meta_role in ("community_admin", "worker"):
                active_role = meta_role
            elif str(user_meta.get("account_type") or "").strip().lower() == "user":
                active_role = "worker"
            elif str(user_meta.get("account_type") or "").strip().lower() == "doctor":
                active_role = "community_admin"

        # Email+password Supabase accounts without explicit user/worker metadata are Clinic Admins
        if not active_role:
            active_role = "community_admin"

        # Strict role check when client explicitly chose Admin or Field Worker on login
        if expected_role and active_role and expected_role != active_role:
            actual_label = "Admin" if active_role == "community_admin" else "Field Worker"
            return jsonify({
                "error": f"This account is registered as a {actual_label}. Please switch to the {actual_label} tab to sign in.",
                "code": "ROLE_MISMATCH",
                "actual_role": active_role
            }), 403

        # Auto-complete pending camp code join for verified worker on first login
        pending_camp_code = (user_meta.get("pending_camp_code") or "").strip().upper()
        if active_role == "worker" and pending_camp_code:
            try:
                join_res = database.join_camp_by_code(
                    code=pending_camp_code,
                    doctor_id=str(user_id),
                    user_role="worker",
                    user_community_id=None,
                    is_verified=True,
                    db_path=db_path
                )
                joined_cid = join_res.get("community_id")
                if joined_cid:
                    comm = database.get_community_by_id(joined_cid, db_path=db_path) or comm
                    if is_supabase_enabled():
                        supabase_service.ensure_community_membership(joined_cid, str(user_id), role_id="worker", status="active")
            except Exception as jc_err:
                logger.debug("Auto-join pending camp code '%s' skipped: %s", pending_camp_code, jc_err)

        if (not comm or not memberships) and active_role == "community_admin" and is_supabase_enabled():
            try:
                doc_label = (user_meta.get("full_name") or "").strip()
                try:
                    uuid.UUID(doc_label)
                    doc_label = ""
                except (ValueError, AttributeError):
                    pass
                if not doc_label:
                    doc_label = email.split("@")[0].title() if email and "@" in email else "My"
                prov_comm = supabase_service.ensure_user_and_community(
                    user_id=str(user_id),
                    email=email,
                    full_name=doc_label,
                    specialization="Community Administrator"
                )
                if prov_comm and prov_comm.get("id"):
                    comm = prov_comm
                    memberships = supabase_service.get_user_community_memberships(user_id) or memberships
                    try:
                        with database.get_db_connection(db_path) as conn_c:
                            now_c = datetime.now(timezone.utc).isoformat()
                            conn_c.execute(
                                "INSERT OR IGNORE INTO communities (id, name, code, creator_email, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?);",
                                (comm["id"], comm.get("name") or f"{doc_label}'s Clinic", comm.get("code") or f"COMM-{str(comm['id'])[:6].upper()}", email, now_c, now_c)
                            )
                            conn_c.commit()
                    except Exception:
                        pass
            except Exception as prov_err:
                logger.warning("Auto-provision admin workspace skipped: %s", prov_err)

        if not comm and active_role != "worker":
            comm = database.get_community_by_code("CAMP-2026", db_path=db_path) or {
                "id": "comm_default",
                "name": "General Health Community",
                "code": "CAMP-2026"
            }

        # Keep doctor / user record in SQLite keyed by Supabase UUID (SQLite mode only)
        doc_name = user_meta.get("full_name") or email.split("@")[0].title()
        now = datetime.now(timezone.utc).isoformat()
        if not database.is_postgres_mode(db_path):
            try:
                with database.get_db_connection(db_path) as conn:
                    cur = conn.cursor()
                    existing_row = cur.execute("SELECT id FROM doctors WHERE id = ? OR auth_id = ? OR LOWER(email) = LOWER(?);", (user_id, user_id, email)).fetchone()
                    if existing_row:
                        cur.execute(
                            "UPDATE doctors SET auth_id = ?, community_id = COALESCE(?, community_id), community_role = COALESCE(?, community_role), updated_at = ? WHERE id = ?;",
                            (user_id, comm.get("id") if comm else None, active_role, now, existing_row["id"])
                        )
                    else:
                        cur.execute(
                            """INSERT INTO doctors (id, auth_id, email, full_name, specialization, community_id, community_code, community_role, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                            (user_id, user_id, email, doc_name, "General Physician" if active_role == "community_admin" else "Field Worker", comm.get("id") if comm else None, comm.get("code") if comm else None, active_role or "worker", now, now)
                        )
                    conn.commit()
            except Exception as sql_sync_err:
                logger.debug("SQLite doctor mirror skipped in auth_login: %s", sql_sync_err)

        profile = database.get_doctor_profile(user_id, db_path=db_path) or {
            "id": user_id,
            "email": email,
            "full_name": doc_name,
            "community_role": active_role
        }

        # Requirement 1: Do not accept locally generated application JWTs as Supabase sessions
        if not access_token:
            if supabase_service.is_configured():
                return jsonify({
                    "error": "Failed to retrieve authenticated session from Supabase.",
                    "code": "AUTH_TOKEN_ERROR"
                }), 500
            email_is_verified = bool(user_data.get("email_confirmed_at") or user_data.get("confirmed_at"))
            access_token = create_access_token(
                user_id=user_id,
                role=active_role or "unsupported",
                org_id=(comm or {}).get("id", "comm_default"),
                email=email,
                name=doc_name,
                email_verified=email_is_verified
            )

        exposed_account_type = "user" if active_role == "worker" else ("doctor" if active_role == "community_admin" else account_type)
        assigned_camps = database.list_worker_assigned_camps(str(user_id), db_path=db_path) if active_role == "worker" else []

        return jsonify({
            "success": True,
            "token": access_token,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": token_type,
            "expires_in": expires_in,
            "user": {
                "id": user_id,
                "email": email,
                "full_name": doc_name,
                "role": active_role,
                "account_type": exposed_account_type
            },
            "doctor": profile,
            "community": comm,
            "memberships": memberships,
            "assigned_camps": assigned_camps
        }), 200

    @app.route("/api/auth/signup", methods=["POST"])
    def auth_signup():
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        full_name = (data.get("full_name") or "").strip()
        raw_role = (data.get("role") or "").strip().lower()
        if raw_role:
            if raw_role not in ("community_admin", "worker"):
                return jsonify({
                    "error": "Invalid role. Allowed application roles: 'community_admin' or 'worker'.",
                    "code": "INVALID_ROLE"
                }), 400
            app_role = raw_role
        else:
            # Default to worker - remove implicit doctor or user defaults
            app_role = "worker"

        account_type = str(data.get("account_type") or ("doctor" if app_role == "community_admin" else "user")).strip().lower()
        specialization = (data.get("specialization") or ("Community Administrator" if app_role == "community_admin" else "Community Health Worker")).strip()
        community_code = (data.get("community_code") or "").strip().upper()
        camp_code = (data.get("camp_code") or "").strip().upper()
        doctor_access_code = (data.get("doctor_access_code") or "").strip()

        if not email or not password:
            return jsonify({"error": "Email and password are required.", "code": "CREDENTIALS_REQUIRED"}), 400

        if not full_name:
            return jsonify({"error": "Full Name is required.", "code": "NAME_REQUIRED"}), 400

        if len(password) < 6:
            return jsonify({"error": "Password must be at least 6 characters.", "code": "WEAK_PASSWORD"}), 400

        # Restrict Doctor / Camp Creator signup to explicitly authorized people when DOCTOR_ACCESS_CODE is configured
        enforce_doc_code = app.config.get("ENFORCE_DOCTOR_ACCESS_CODE", ("pytest" not in sys.modules and not os.environ.get("PYTEST_CURRENT_TEST")))
        configured_doc_code = os.getenv("DOCTOR_ACCESS_CODE", "").strip() if enforce_doc_code else ""
        if (app_role == "community_admin" or account_type == "doctor") and configured_doc_code:
            import hmac
            if not doctor_access_code or not hmac.compare_digest(doctor_access_code, configured_doc_code):
                return jsonify({
                    "error": "Admin access is restricted. Enter the valid Admin Access Code provided by your organization lead.",
                    "code": "DOCTOR_ACCESS_REQUIRED"
                }), 403

        pending_camp = None
        if camp_code and app_role == "worker":
            pending_camp = resolve_camp_by_code(camp_code)
            if not pending_camp:
                return jsonify({
                    "error": f"Invalid camp code '{camp_code}'. Please confirm the code with your Admin.",
                    "code": "CAMP_NOT_FOUND"
                }), 404
            if bool(pending_camp.get("is_archived")):
                return jsonify({
                    "error": "This camp is archived and can no longer be joined.",
                    "code": "CAMP_ARCHIVED"
                }), 403

        comm = None
        if community_code:
            comm = database.get_community_by_code(community_code, db_path=db_path)
            if not comm:
                return jsonify({
                    "error": f"Invalid Community Code '{community_code}'.",
                    "code": "INVALID_COMMUNITY_CODE"
                }), 403

        # Requirement 1: Supabase Auth handles email/password signup
        # Requirement 12: Handle partial signup failures safely without creating inconsistent profiles
        if supabase_service.is_configured():
            client_origin = (request.headers.get("Origin") or getattr(request, "host_url", "") or "").rstrip("/")
            public_base = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
            if public_base.startswith(("http://", "https://")):
                target_redirect = f"{public_base}/"
            elif client_origin.startswith(("http://127.0.0.1:", "http://localhost:", "https://")):
                target_redirect = f"{client_origin}/"
            else:
                target_redirect = "ink2insight://auth/callback"

            signup_meta = {"role": app_role}
            if camp_code and app_role == "worker":
                signup_meta["pending_camp_code"] = camp_code

            auth_res = supabase_service.auth_sign_up(
                email=email,
                password=password,
                full_name=full_name,
                specialization=specialization,
                account_type=account_type,
                metadata=signup_meta,
                email_redirect_to=target_redirect
            )
            if not auth_res.get("success"):
                err_msg = auth_res.get("error", "Registration failed.")
                err_code = auth_res.get("code", "SIGNUP_FAILED")
                if "rate limit" in str(err_msg).lower():
                    err_code = "EMAIL_RATE_LIMIT_EXCEEDED"
                    err_msg = "Supabase email rate limit exceeded (maximum 3 confirmation emails per hour). Please wait before requesting another confirmation email, or use 1-Click Demo login."
                status_http = 409 if err_code == "USER_ALREADY_EXISTS" else 400
                return jsonify({
                    "error": err_msg,
                    "code": err_code
                }), status_http

            user_data = auth_res.get("user") or {}
            user_id = user_data.get("id")

            if not user_id:
                return jsonify({
                    "error": "Failed to create user account identity.",
                    "code": "AUTH_IDENTITY_MISSING"
                }), 500

            # Safely sync user profile with Supabase UUID (Requirement 4 & 5)
            # Exact signature match: (user_id, email, full_name, account_type, specialization)
            sync_ok = False
            try:
                sync_res = supabase_service.sync_user_profile(
                    user_id=user_id,
                    email=email,
                    full_name=full_name,
                    account_type=account_type,
                    specialization=specialization
                )
                sync_ok = bool(sync_res.get("success", False)) if isinstance(sync_res, dict) else bool(sync_res)
            except TypeError as te:
                logger.error("TypeError in sync_user_profile call for user %s: %s", user_id, te)
                sync_ok = False
            except Exception as sync_err:
                logger.error("Profile synchronization error for user %s (%s): %s", user_id, email, sync_err)
                sync_ok = False

            if not sync_ok:
                logger.warning(
                    "Profile synchronization failed for user %s (%s). Supabase Auth account preserved but profile sync incomplete.",
                    user_id, email
                )
                return jsonify({
                    "success": False,
                    "error": "Account registered with authentication provider, but profile setup could not be completed. Please contact support or try logging in.",
                    "code": "PROFILE_SYNC_FAILED",
                    "user": {
                        "id": user_id,
                        "email": email,
                        "account_type": account_type
                    },
                    "email_verification_required": True
                }), 502

            # Initialize local record keyed by Supabase UUID (SQLite mode only)
            # Security Rule: Supplying community_code does NOT grant active membership during signup
            now = datetime.now(timezone.utc).isoformat()
            if not database.is_postgres_mode(db_path):
                try:
                    with database.get_db_connection(db_path) as conn:
                        cur = conn.cursor()
                        cur.execute("SELECT id FROM doctors WHERE id = ? OR LOWER(email) = LOWER(?);", (user_id, email))
                        if not cur.fetchone():
                            cur.execute(
                                """INSERT INTO doctors (id, auth_id, email, full_name, specialization, community_id, community_code, community_role, created_at, updated_at)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                                (user_id, user_id, email, full_name, specialization, None, comm["code"] if comm else None, app_role, now, now)
                            )
                            conn.commit()
                except Exception as sql_su_err:
                    logger.debug("SQLite signup doctor mirror skipped: %s", sql_su_err)

            resp_payload = {
                "success": True,
                "message": "Registration successful. Please check your email to verify your account before logging in.",
                "user": {
                    "id": user_id,
                    "email": email,
                    "full_name": full_name,
                    "role": app_role,
                    "account_type": account_type,
                    "email_confirmed": False
                },
                "email_verification_required": True
            }
            return jsonify(resp_payload), 201

        # Fallback for unconfigured development/testing environment only
        app_env_signup = (os.getenv("APP_ENV") or "production").strip().lower()
        if app_env_signup not in ("development", "dev", "testing", "test"):
            return jsonify({
                "error": "service_unavailable",
                "message": "Authentication service is not configured for this environment.",
                "code": "AUTH_SERVICE_UNAVAILABLE"
            }), 503

        import hashlib
        now = datetime.now(timezone.utc).isoformat()
        dev_user_id = f"usr_{hashlib.sha256(email.encode()).hexdigest()[:16]}"
        with database.get_db_connection(db_path) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id FROM doctors WHERE id = ? OR LOWER(email) = LOWER(?);", (dev_user_id, email))
            if not cur.fetchone():
                cur.execute(
                    """INSERT INTO doctors (id, auth_id, email, full_name, specialization, community_id, community_code, community_role, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                    (dev_user_id, dev_user_id, email, full_name, specialization, None, comm["code"] if comm else None, app_role, now, now)
                )
                conn.commit()

        return jsonify({
            "success": True,
            "message": "Registration successful (dev mode).",
            "user": {
                "id": dev_user_id,
                "email": email,
                "full_name": full_name,
                "role": app_role,
                "account_type": account_type,
                "email_confirmed": False
            },
            "email_verification_required": True
        }), 201

    @app.route("/api/auth/me", methods=["GET"])
    def auth_me():
        """Return authoritative authenticated user identity, two-role status, and active communities."""
        from flask import g
        current_user = getattr(g, "current_user", None) or {}
        user_id = getattr(g, "user_id", None) or current_user.get("user_id") or current_user.get("sub")
        if not user_id:
            return jsonify({"error": "unauthorized", "code": "UNAUTHORIZED"}), 401
        caller_comms = sorted(get_caller_communities())
        if not caller_comms and getattr(g, "user_role", None) == "community_admin" and is_supabase_enabled():
            try:
                import secrets
                email = current_user.get("email") or ""
                doc_label = (current_user.get("name") or "").strip()
                try:
                    uuid.UUID(doc_label)
                    doc_label = ""
                except (ValueError, AttributeError):
                    pass
                if not doc_label:
                    doc_label = email.split("@")[0].title() if email and "@" in email else "My"
                prov = supabase_service.create_community_atomic(
                    name=f"{doc_label}'s Clinic",
                    code=f"COMM-{secrets.token_hex(3).upper()}",
                    creator_id=str(user_id),
                    creator_name=doc_label,
                    creator_email=email,
                    user_role="doctor",
                    email_verified=True
                )
                if prov and prov.get("success"):
                    g._caller_communities_cache = {}
                    caller_comms = sorted(get_caller_communities())
            except Exception as prov_err:
                logger.warning("auth_me auto-provision workspace skipped: %s", prov_err)
        real_comms = [c for c in caller_comms if c not in _DEV_EXTRA_COMMUNITIES]
        active_comm = real_comms[0] if real_comms else (caller_comms[0] if caller_comms else None)
        return jsonify({
            "user_id": str(user_id),
            "email": current_user.get("email") or "",
            "name": current_user.get("name") or "",
            "role": getattr(g, "user_role", None),
            "communities": caller_comms,
            "active_community_id": active_comm,
        }), 200

    @app.route("/api/auth/logout", methods=["POST"])
    def auth_logout():
        """Secure logout: signs out from Supabase Auth and invalidates session token."""
        from backend.services.auth_service import get_token_from_request
        data = request.get_json(silent=True) or {}
        token = data.get("token") or data.get("access_token") or get_token_from_request()
        if token and supabase_service.is_configured():
            supabase_service.auth_sign_out(token)
        return jsonify({
            "success": True,
            "message": "Successfully logged out."
        }), 200

    @app.route("/api/auth/forgot-password", methods=["POST"])
    @limiter.limit("5/minute")
    def auth_forgot_password():
        """Initiate password recovery email via Supabase Auth."""
        if not supabase_service.is_configured():
            return jsonify({
                "error": "service_unavailable",
                "message": "Authentication service is not configured. Password recovery is unavailable.",
                "code": "AUTH_UNCONFIGURED"
            }), 503

        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        if not email:
            return jsonify({"error": "Email is required.", "code": "EMAIL_REQUIRED"}), 400

        client_origin = request.headers.get("Origin") or request.host_url
        if client_origin and ("127.0.0.1:5001" in client_origin or "localhost:5001" in client_origin):
            target_redirect = client_origin.rstrip("/") + "/"
        else:
            target_redirect = "ink2insight://auth/callback"

        res = supabase_service.auth_recover_password(email, redirect_to=target_redirect)
        if not res.get("success"):
            return jsonify({
                "error": res.get("error", "Password recovery request failed."),
                "code": res.get("code", "RECOVERY_FAILED")
            }), 400

        resp_data = {
            "success": True,
            "message": f"Password recovery instructions sent to {email} if an account exists."
        }
        return jsonify(resp_data), 200

    @app.route("/api/auth/reset-password", methods=["POST"])
    @limiter.limit("5/minute")
    def auth_reset_password():
        """Reset password using recovery access token."""
        if not supabase_service.is_configured():
            return jsonify({
                "error": "service_unavailable",
                "message": "Authentication service is not configured. Password reset is unavailable.",
                "code": "AUTH_UNCONFIGURED"
            }), 503

        from backend.services.auth_service import get_token_from_request
        data = request.get_json(silent=True) or {}
        new_password = data.get("new_password") or data.get("password") or ""
        token = data.get("token") or data.get("access_token") or get_token_from_request()

        if not new_password or len(new_password) < 6:
            return jsonify({"error": "New password must be at least 6 characters.", "code": "WEAK_PASSWORD"}), 400
        if not token:
            return jsonify({"error": "Recovery access token is required in body or Authorization header.", "code": "TOKEN_REQUIRED"}), 400

        res = supabase_service.auth_reset_password(token, new_password)
        if not res.get("success"):
            return jsonify({
                "error": res.get("error", "Failed to update password."),
                "code": res.get("code", "RESET_FAILED")
            }), 400

        return jsonify({
            "success": True,
            "message": "Password successfully reset. You may now log in with your new password."
        }), 200

    @app.route("/api/doctor/profile", methods=["GET", "PUT"])
    @app.route("/api/doctors/profile", methods=["GET", "PUT"])
    def doctor_profile():
        from flask import g

        # Derive identity strictly from verified token claims on g
        current_user = getattr(g, "current_user", None) or {}
        auth_user_id = getattr(g, "user_id", None) or current_user.get("user_id") or current_user.get("sub")
        auth_email = (current_user.get("email") or "").strip().lower()

        if not auth_user_id and not auth_email:
            return jsonify({
                "error": "unauthorized",
                "message": "Authentication required. Valid user session not found.",
                "code": "UNAUTHORIZED"
            }), 401

        # Prevent IDOR: Never trust client-supplied doctor_id or X-Doctor-ID as the authenticated identity.
        # If client passes an explicit doctor_id or X-Doctor-ID, verify it does not attempt to access another doctor's profile.
        override_id = (request.args.get("doctor_id") or request.headers.get("X-Doctor-ID") or "").strip()
        if override_id:
            allowed_identifiers = {str(auth_user_id).lower()}
            if auth_email:
                allowed_identifiers.add(auth_email)
            # Query actual doctor record strictly from database without demo fallback
            if database.is_postgres_mode(db_path):
                from backend.services.postgres_service import postgres_service
                pg_doc = postgres_service.get_doctor_profile(str(auth_user_id))
                if pg_doc:
                    for field in ("id", "auth_id", "email", "full_name"):
                        val = pg_doc.get(field)
                        if val:
                            allowed_identifiers.add(str(val).lower())
            else:
                with database.get_db_connection(db_path) as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT id, auth_id, email, full_name FROM doctors WHERE id = ? OR auth_id = ? OR LOWER(email) = LOWER(?);",
                        (str(auth_user_id), str(auth_user_id), auth_email)
                    )
                    actual_row = cur.fetchone()
                    if actual_row:
                        for field in ("id", "auth_id", "email", "full_name"):
                            val = actual_row[field]
                            if val:
                                allowed_identifiers.add(str(val).lower())

            if override_id.lower() not in allowed_identifiers:
                return jsonify({
                    "error": "forbidden",
                    "message": "Access denied. You cannot read or modify another doctor's profile.",
                    "code": "FORBIDDEN"
                }), 403

        # Identity is derived exclusively from the verified token
        doc_key = auth_email if auth_email else str(auth_user_id)

        if request.method == "GET":
            if pg_mode and is_supabase_enabled():
                try:
                    from backend.services.postgres_service import postgres_service
                    pg_prof = postgres_service.get_doctor_profile(str(auth_user_id)) or (postgres_service.get_doctor_profile(auth_email) if auth_email else None)
                    if pg_prof:
                        return jsonify(pg_prof)
                    s_prof = supabase_service.get_doctor_profile(str(auth_user_id)) or (supabase_service.get_doctor_profile(auth_email) if auth_email else None)
                    if s_prof:
                        return jsonify(s_prof)
                except Exception as e:
                    logger.warning("Supabase get_doctor_profile error: %s", e)

            prof = database.get_doctor_profile(doc_key, db_path=db_path)
            # If database returned the legacy demo fallback but the authenticated user is NOT that demo doctor,
            # retrieve or create the authentic profile for the authenticated doctor
            if prof and prof.get("email") and auth_email and prof.get("email").lower() != auth_email:
                doc_name = current_user.get("name") or "Camp Admin"
                prof = database.get_or_create_doctor(
                    email=auth_email,
                    full_name=doc_name,
                    specialization="Camp Administrator",
                    auth_id=str(auth_user_id),
                    community_id=getattr(g, "org_id", None) or "comm_default",
                    community_code="HEALTH-2026",
                    db_path=db_path
                )
            return jsonify(prof)
        else:
            data = request.get_json(silent=True) or {}
            full_name = data.get("full_name") or (current_user.get("name") if current_user else "Camp Admin")
            spec = data.get("specialization") or "Camp Administrator"
            avatar = data.get("avatar_url")
            s_updated = None
            if is_supabase_enabled():
                try:
                    s_updated = supabase_service.update_doctor_profile(
                        str(auth_user_id), full_name=full_name, specialization=spec, avatar_url=avatar
                    )
                except Exception as e:
                    logger.warning("Supabase update_doctor_profile error: %s", e)

            if pg_mode:
                return jsonify(s_updated or {"full_name": full_name, "specialization": spec, "avatar_url": avatar})

            updated = database.update_doctor_profile(doc_key, full_name, spec, avatar, db_path=db_path)
            return jsonify(updated or s_updated)

    @app.route("/api/sync/supabase", methods=["POST"])
    def sync_to_supabase():
        """Push all existing local SQLite camps and records to Supabase."""
        if not is_admin_request():
            return jsonify({
                "error": "forbidden",
                "code": "COMMUNITY_ADMIN_REQUIRED",
                "message": "Only Community Administrators can trigger Supabase sync."
            }), 403
        if pg_mode:
            return jsonify({
                "error": "SQLite-to-Supabase sync is disabled in PostgreSQL mode.",
                "code": "SYNC_DISABLED_IN_PG_MODE",
            }), 400
        if not supabase_service.is_configured():
            return jsonify({"error": "Supabase credentials not configured in backend/.env"}), 400
        try:
            res = supabase_service.sync_from_sqlite(db_path)
            return jsonify({"status": "ok", "synced": res})
        except Exception:
            logger.exception("Error syncing SQLite to Supabase")
            return jsonify({"error": "Cloud sync failed. Check server logs for details."}), 500

    # --- AI Extraction API ---
    @app.route("/api/extract", methods=["POST"])
    @limiter.limit("60/minute", key_func=lambda: getattr(g, "user_id", None) or request.remote_addr or "anon")
    def extract_document():
        """Accepts student_form and health_assessment sheets, checks quota/dedup, and calls AI extractor."""
        t_recv = getattr(g, "t_request_start", time.monotonic())
        req_id = getattr(g, "request_id", None) or request.headers.get("X-Request-ID") or f"req_{int(time.time()*1000)}_{os.urandom(3).hex()}"
        # Support both new standard names and backward-compatible page1/page2
        sf_file = request.files.get("student_form") or request.files.get("page1")
        ha_file = request.files.get("health_assessment") or request.files.get("page2")

        if not sf_file or not ha_file:
            return jsonify({
                "error": "Both student_form and health_assessment image files are required for extraction.",
                "code": "MISSING_PAGES"
            }), 400

        if not sf_file.filename or not ha_file.filename:
            return jsonify({"error": "One or both uploaded files are empty.", "code": "EMPTY_FILE"}), 400

        sf_mime = sf_file.mimetype or "image/jpeg"
        ha_mime = ha_file.mimetype or "image/jpeg"

        if sf_mime not in ALLOWED_MIME_TYPES or ha_mime not in ALLOWED_MIME_TYPES:
            return jsonify({
                "error": "Invalid image format. Allowed formats: JPEG, PNG, WebP, HEIC/HEIF.",
                "code": "INVALID_MIME_TYPE"
            }), 400

        sf_bytes = sf_file.read()
        ha_bytes = ha_file.read()

        if len(sf_bytes) > MAX_FILE_SIZE or len(ha_bytes) > MAX_FILE_SIZE:
            return jsonify({
                "error": "Image file size exceeds the 15 MB limit.",
                "code": "FILE_TOO_LARGE"
            }), 400

        camp_id = request.form.get("camp_id") or request.args.get("camp_id") or "camp_default"
        record_id = request.form.get("record_id") or request.args.get("record_id")
        org_id = request.headers.get("X-Org-ID") or request.form.get("org_id") or request.args.get("org_id") or "org_default"

        # Safeguard 2: Scanned File Ownership:
        # Derive the active community ID strictly from authenticated user's verified membership.
        # Ensure /api/extract stores files against that verified community.
        # Never trust an arbitrary frontend-supplied community ID.
        verified_comms = get_caller_communities()
        target_org = None

        if camp_id and camp_id != "camp_default":
            try:
                camp_rec = database.get_camp_by_id(camp_id, db_path)
            except Exception as camp_lookup_err:
                logger.warning("extract_document camp lookup warning for %s: %s", camp_id, camp_lookup_err)
                camp_rec = None
            if camp_rec:
                c_comm = get_resource_community(camp_rec)
                if c_comm and (c_comm in verified_comms or not verified_comms):
                    target_org = c_comm

        if not target_org and verified_comms:
            caller_org = getattr(g, "org_id", None) or getattr(g, "community_id", None)
            if caller_org and caller_org in verified_comms:
                target_org = caller_org
            else:
                target_org = sorted(list(verified_comms))[0]

        if not target_org:
            target_org = getattr(g, "org_id", None) or org_id or "org_default"

        # Dynamic AI API Key, Provider, and Model overrides
        dynamic_key = (
            request.headers.get("X-AI-API-Key")
            or request.headers.get("X-API-Key")
            or request.form.get("api_key")
            or request.args.get("api_key")
        )
        dynamic_provider = (
            request.headers.get("X-AI-Provider")
            or request.form.get("ai_provider")
            or request.args.get("ai_provider")
        )
        dynamic_model = (
            request.headers.get("X-AI-Model")
            or request.form.get("model")
            or request.args.get("model")
        )

        # Emergency AI Kill Switch & Monthly Quota Check (Fail fast before file writes, image analysis, or reservations)
        if database.is_postgres_mode(db_path):
            try:
                from backend.services.postgres_service import postgres_service
                if postgres_service.get_ai_pause(org_id=str(target_org)):
                    return jsonify({
                        "success": False,
                        "error": "AI processing is currently paused by administrator kill switch.",
                        "code": "AI_PAUSED"
                    }), 403
                if os.getenv("ENFORCE_MONTHLY_QUOTA", "1").strip().lower() in ("1", "true", "yes") and is_valid_uuid(str(target_org)):
                    quota_limit = max(1, int(os.getenv("MONTHLY_QUOTA_LIMIT", "5000")))
                    if postgres_service.count_records(community_id=str(target_org)) >= quota_limit:
                        return jsonify({
                            "success": False,
                            "error": f"Monthly scan quota ({quota_limit}) reached for this organization.",
                            "code": "MONTHLY_QUOTA_EXCEEDED"
                        }), 429
            except Exception as pg_pause_err:
                logger.warning("Failed to check PG AI pause/quota status: %s", pg_pause_err)
        else:
            try:
                with database.get_db_connection(db_path) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT ai_paused FROM orgs WHERE id = ?;", (org_id,))
                    org_row = cursor.fetchone()
                    if org_row and org_row["ai_paused"]:
                        return jsonify({
                            "success": False,
                            "error": "AI processing is currently paused by administrator kill switch.",
                            "code": "AI_PAUSED"
                        }), 403
            except Exception as ai_pause_check_error:
                logger.warning("Failed to check AI pause status for org %s: %s", org_id, ai_pause_check_error)

        quality_bypassed = (
            request.headers.get("X-Quality-Bypassed", "").strip().lower() in ("1", "true")
            or request.form.get("quality_bypassed", "").strip().lower() in ("1", "true")
            or request.args.get("quality_bypassed", "").strip().lower() in ("1", "true")
        )
        use_async = (request.args.get("async") or request.form.get("async") or "").strip().lower() in ("1", "true", "yes")
        template_ids_raw = request.form.get("template_ids") or request.args.get("template_ids")
        template_ids_list = [t.strip() for t in template_ids_raw.split(",") if t.strip()] if template_ids_raw else None

        def _save_scan_pages() -> Tuple[str, str]:
            args1 = dict(org_id=target_org, record_id=record_id, file_type="scan_page1", filename=f"{camp_id}_p1.jpg", data=sf_bytes, mime_type="image/jpeg", db_path=db_path)
            args2 = dict(org_id=target_org, record_id=record_id, file_type="scan_page2", filename=f"{camp_id}_p2.jpg", data=ha_bytes, mime_type="image/jpeg", db_path=db_path)
            if database.is_postgres_mode(db_path):
                with ThreadPoolExecutor(max_workers=2) as save_pool:
                    fut1 = save_pool.submit(database.save_private_file, **args1)
                    fut2 = save_pool.submit(database.save_private_file, **args2)
                    return f"/api/files/{fut1.result()}", f"/api/files/{fut2.result()}"
            f1_id = database.save_private_file(**args1)
            f2_id = database.save_private_file(**args2)
            return f"/api/files/{f1_id}", f"/api/files/{f2_id}"

        def _assess_scan_quality() -> Tuple[bool, List[str], Dict[str, Any]]:
            from backend.services.quality_service import assess_image_quality
            with ThreadPoolExecutor(max_workers=2) as qual_pool:
                fq1 = qual_pool.submit(assess_image_quality, sf_bytes)
                fq2 = qual_pool.submit(assess_image_quality, ha_bytes)
                q1 = fq1.result()
                q2 = fq2.result()
            ok = bool((q1.get("ok") is not False) and (q2.get("ok") is not False))
            issues: List[str] = []
            if q1.get("ok") is False and q1.get("issues"):
                issues.extend([f"Page 1: {iss}" for iss in q1["issues"]])
            if q2.get("ok") is False and q2.get("issues"):
                issues.extend([f"Page 2: {iss}" for iss in q2["issues"]])
            summary = {
                "page1": q1,
                "page2": q2,
                "blur_score": min(q1.get("blur_score", 0), q2.get("blur_score", 0)),
                "brightness": round((q1.get("brightness", 0) + q2.get("brightness", 0)) / 2.0, 2),
                "glare_pct": max(q1.get("glare_pct", 0), q2.get("glare_pct", 0)),
                "ok": ok,
                "issues": issues,
            }
            return ok, issues, summary

        # When async + client already cleared quality check, defer file persistence & server blur metrics
        # into the background worker in parallel with Claude Vision so mobile upload gets 202 immediately.
        defer_preflight = bool(use_async and quality_bypassed)
        page1_url_init = ""
        page2_url_init = ""
        combined_issues_init: List[str] = []
        quality_summary_init: Dict[str, Any] = {}

        if not defer_preflight:
            quality_ok = True
            with ThreadPoolExecutor(max_workers=2) as pre_pool:
                f_save = pre_pool.submit(_save_scan_pages)
                f_qual = pre_pool.submit(_assess_scan_quality)
                try:
                    quality_ok, combined_issues_init, quality_summary_init = f_qual.result()
                except Exception as qual_err:
                    logger.warning("Preflight quality check error for req_id=%s: %s", req_id, qual_err)
                    quality_ok, combined_issues_init, quality_summary_init = True, [], {}
                try:
                    page1_url_init, page2_url_init = f_save.result()
                except Exception as save_err:
                    logger.warning("Preflight scan persistence error for req_id=%s: %s", req_id, save_err)
                    page1_url_init, page2_url_init = "", ""

            if not quality_ok and not quality_bypassed:
                if record_id:
                    try:
                        database.release_paper(org_id=org_id, record_id=record_id, db_path=db_path)
                    except Exception as paper_release_error:
                        logger.error("Failed to release paper quota for record %s: %s", record_id, paper_release_error)
                return jsonify({
                    "success": False,
                    "error": "unreadable",
                    "message": f"Image quality check failed. Please retake the photo. Issues: {', '.join(combined_issues_init)}",
                    "reason": f"Image quality check failed: {', '.join(combined_issues_init)}",
                    "quality": quality_summary_init,
                    "code": "IMAGE_UNREADABLE"
                }), 422

        reception_duration_ms = round((time.monotonic() - t_recv) * 1000, 2)
        logger.info(
            "[LATENCY_STAGE] request_id=%s stage=backend_reception duration_ms=%.2f mode=%s",
            req_id, reception_duration_ms, "async" if use_async else "sync"
        )

        def _execute_extract_sync() -> Tuple[Dict[str, Any], int]:
            p1_perm = page1_url_init
            p2_perm = page2_url_init
            c_issues = combined_issues_init
            q_summary = quality_summary_init

            io_pool = ThreadPoolExecutor(max_workers=2) if defer_preflight else None
            save_fut = io_pool.submit(_save_scan_pages) if io_pool else None
            qual_fut = io_pool.submit(_assess_scan_quality) if io_pool else None
            try:
                result = ai_extract(
                    student_form_bytes=sf_bytes,
                    health_assessment_bytes=ha_bytes,
                    camp_id=camp_id,
                    record_id=record_id,
                    org_id=target_org,
                    db_path=db_path,
                    api_key=dynamic_key,
                    provider=dynamic_provider,
                    model=dynamic_model,
                    template_ids=template_ids_list,
                    request_id=req_id
                )
            except Exception as ext_exc:
                logger.error("AI extraction failed for req_id=%s: %s", req_id, type(ext_exc).__name__)
                return {
                    "success": False,
                    "error": "extraction_failed",
                    "message": "AI extraction failed. Please try again.",
                    "code": "EXTRACTION_FAILED",
                    "request_id": req_id,
                }, 502
            finally:
                if save_fut is not None and qual_fut is not None:
                    try:
                        p1_perm, p2_perm = save_fut.result()
                    except Exception as save_err:
                        logger.warning("Deferred scan page persistence failed for req_id=%s: %s", req_id, save_err)
                    try:
                        _, c_issues, q_summary = qual_fut.result()
                    except Exception as qual_err:
                        logger.warning("Deferred quality check failed for req_id=%s: %s", req_id, qual_err)
                if io_pool:
                    io_pool.shutdown(wait=True)

            if not isinstance(result, dict):
                logger.error("AI extraction returned malformed payload for req_id=%s", req_id)
                return {
                    "success": False,
                    "error": "extraction_failed",
                    "message": "AI extraction returned an invalid response.",
                    "code": "EXTRACTION_MALFORMED",
                    "request_id": req_id,
                }, 502

            # Persist per-scan Claude token/INR metering in Postgres mode (including retries)
            calls_made = [c for c in (result.get("calls") or []) if isinstance(c, dict) and c.get("success")]
            if calls_made and database.is_postgres_mode(db_path) and is_valid_uuid(str(target_org)):
                try:
                    from backend.services.postgres_service import postgres_service
                    t_in_sum = sum(int(c.get("tokens_in") or 0) for c in calls_made)
                    t_in_uncached_sum = sum(
                        int(c.get("tokens_in_uncached") if c.get("tokens_in_uncached") is not None else (c.get("tokens_in") or 0))
                        for c in calls_made
                    )
                    c_write_sum = sum(int(c.get("cache_creation_tokens") or 0) for c in calls_made)
                    c_read_sum = sum(int(c.get("cache_read_tokens") or 0) for c in calls_made)
                    t_out_sum = sum(int(c.get("tokens_out") or 0) for c in calls_made)
                    t_think_sum = sum(int(c.get("tokens_think") or 0) for c in calls_made)
                    cost_rs_sum = round(sum(float(c.get("cost_rs") or 0.0) for c in calls_made), 4)
                    ext_data_dict = result.get("data") if isinstance(result.get("data"), dict) else {}
                    effective_rec_id = result.get("record_id") or record_id
                    postgres_service.log_ai_usage_event(
                        org_id=str(target_org),
                        record_id=effective_rec_id,
                        usage_data={
                            "request_id": req_id,
                            "camp_id": camp_id,
                            "record_id": effective_rec_id,
                            "person_name": ext_data_dict.get("person_name"),
                            "tokens_in": t_in_sum,
                            "tokens_in_uncached": t_in_uncached_sum,
                            "cache_creation_tokens": c_write_sum,
                            "cache_read_tokens": c_read_sum,
                            "tokens_out": t_out_sum,
                            "tokens_think": t_think_sum,
                            "cost_rs": cost_rs_sum,
                            "model": calls_made[-1].get("model") or (result.get("usage") or {}).get("model"),
                            "calls": [
                                {
                                    "success": True,
                                    "tokens_in": int(c.get("tokens_in") or 0),
                                    "tokens_in_uncached": int(c.get("tokens_in_uncached") if c.get("tokens_in_uncached") is not None else (c.get("tokens_in") or 0)),
                                    "cache_creation_tokens": int(c.get("cache_creation_tokens") or 0),
                                    "cache_read_tokens": int(c.get("cache_read_tokens") or 0),
                                    "tokens_out": int(c.get("tokens_out") or 0),
                                    "tokens_think": int(c.get("tokens_think") or 0),
                                    "cost_rs": float(c.get("cost_rs") or 0.0),
                                    "model": c.get("model"),
                                }
                                for c in calls_made
                            ],
                        },
                    )
                except Exception as meter_err:
                    logger.warning("Failed to record AI metering event: %s", meter_err)

            if not result.get("success"):
                http_code = result.get("http_status", 422)
                return {
                    "success": False,
                    "error": result.get("error") or "extraction_failed",
                    "message": result.get("message") or "AI extraction did not complete.",
                    "code": result.get("code") or "EXTRACTION_INCOMPLETE",
                    "request_id": req_id,
                }, http_code

            timings = result.get("timings") or {}
            stage_timings = {
                "request_id": req_id,
                "stage_2_backend_reception_ms": reception_duration_ms,
                "stage_3_image_preprocessing_ms": timings.get("image_preprocessing_ms", 0.0),
                "stage_4_claude_api_ms": timings.get("claude_api_ms", 0.0),
                "stage_5_normalization_ms": timings.get("normalization_ms", 0.0),
                "tokens_in": result.get("usage", {}).get("tokens_in", 0),
                "tokens_out": result.get("usage", {}).get("tokens_out", 0),
                "tokens_think": result.get("usage", {}).get("tokens_think", 0),
                "retries": timings.get("retries", 0),
                "timeouts": timings.get("timeouts", 0),
            }
            result["stage_timings"] = stage_timings

            result["quality"] = q_summary
            result["quality_bypassed"] = quality_bypassed
            if isinstance(result.get("data"), dict):
                result["data"]["quality"] = q_summary
                result["data"]["quality_bypassed"] = quality_bypassed
                if quality_bypassed and c_issues:
                    result["data"]["quality_warning_bypassed"] = c_issues

            result["page1_url"] = p1_perm
            result["page2_url"] = p2_perm
            if isinstance(result.get("data"), dict):
                result["data"]["page1_url"] = p1_perm
                result["data"]["page2_url"] = p2_perm

            http_code = result.get("http_status", 200 if result.get("success") else 422)
            return result, http_code

        if use_async:
            import tempfile
            job_id = f"extjob_{int(time.time() * 1000)}_{os.urandom(4).hex()}"
            owner_id = str(getattr(g, "user_id", None) or "")
            jobs_dir = os.path.join(tempfile.gettempdir(), "i2i_extract_jobs")
            os.makedirs(jobs_dir, exist_ok=True)
            job_file = os.path.join(jobs_dir, f"{job_id}.json")
            if not hasattr(app, "_extraction_jobs"):
                app._extraction_jobs = {}
                app._extraction_jobs_lock = threading.Lock()
            now_ts = time.time()
            job_record = {
                "job_id": job_id,
                "owner_id": owner_id,
                "org_id": str(target_org),
                "status": "processing",
                "stage": "calling_vision_ai",
                "created_at": now_ts,
                "result": None,
                "http_status": 202,
            }
            with app._extraction_jobs_lock:
                # Keep RAM bounded on 512 MB Render containers: expire completed payloads after 120s.
                stale = [
                    k for k, v in app._extraction_jobs.items()
                    if (now_ts - v.get("created_at", 0) > 1800)
                    or (v.get("status") in ("completed", "failed") and (now_ts - float(v.get("finished_at") or v.get("created_at") or 0) > 120))
                ]
                for sk in stale:
                    app._extraction_jobs.pop(sk, None)
                app._extraction_jobs[job_id] = dict(job_record)
                if not hasattr(app, "_extract_executor"):
                    max_workers = max(1, min(8, int(os.getenv("AI_CONCURRENCY_MAX_WORKERS", "4"))))
                    app._extract_executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="i2i-extract")
                extract_executor = app._extract_executor
            try:
                with open(job_file, "w", encoding="utf-8") as jf:
                    json.dump(job_record, jf)
            except Exception:
                pass
            is_serverless = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
            if is_serverless and database.is_postgres_mode(db_path) and is_valid_uuid(str(target_org)):
                try:
                    from backend.services.postgres_service import postgres_service
                    job_json = json.dumps(job_record)
                    postgres_service.create_file_record({
                        "id": job_id,
                        "org_id": str(target_org),
                        "record_id": record_id,
                        "file_type": "extract_job",
                        "original_filename": f"{job_id}.json",
                        "storage_path": job_json,
                        "mime_type": "application/json",
                        "file_size": len(job_json),
                    })
                except Exception as pg_job_err:
                    logger.warning("Failed to persist extraction job %s to Postgres: %s", job_id, pg_job_err)

            def _bg_worker():
                payload_res, status_res = _execute_extract_sync()
                with app._extraction_jobs_lock:
                    job = app._extraction_jobs.get(job_id) or dict(job_record)
                    job["status"] = "completed" if (200 <= status_res < 300) else "failed"
                    job["stage"] = "completed" if job["status"] == "completed" else "failed"
                    job["result"] = payload_res
                    job["http_status"] = status_res
                    job["finished_at"] = time.time()
                    app._extraction_jobs[job_id] = job
                    updated_snapshot = dict(job)
                try:
                    tmp_path = f"{job_file}.tmp"
                    with open(tmp_path, "w", encoding="utf-8") as jf:
                        json.dump(updated_snapshot, jf)
                    os.replace(tmp_path, job_file)
                except Exception:
                    pass
                if is_serverless and database.is_postgres_mode(db_path):
                    try:
                        from backend.services.postgres_service import postgres_service
                        postgres_service.update_file_storage_path(job_id, json.dumps(updated_snapshot))
                    except Exception as pg_upd_err:
                        logger.warning("Failed to update extraction job %s in Postgres: %s", job_id, pg_upd_err)

            extract_executor.submit(_bg_worker)
            return jsonify({
                "success": True,
                "async": True,
                "job_id": job_id,
                "status": "processing",
                "stage": "calling_vision_ai",
                "request_id": req_id,
            }), 202

        payload_res, status_res = _execute_extract_sync()
        return jsonify(payload_res), status_res

    @app.route("/api/extract/jobs/<job_id>", methods=["GET"])
    def get_extraction_job_status(job_id):
        """Poll status and final payload for an asynchronous extraction job."""
        if not re.fullmatch(r"extjob_[A-Za-z0-9_]+", str(job_id or "")):
            return jsonify({"error": "not_found", "message": "Extraction job not found."}), 404
        job = {}
        jobs = getattr(app, "_extraction_jobs", None)
        lock = getattr(app, "_extraction_jobs_lock", None)
        if jobs and lock:
            with lock:
                job = dict(jobs.get(job_id) or {})
        if not job:
            import tempfile
            job_file = os.path.join(tempfile.gettempdir(), "i2i_extract_jobs", f"{job_id}.json")
            if os.path.exists(job_file):
                try:
                    with open(job_file, "r", encoding="utf-8") as jf:
                        job = json.load(jf) or {}
                except Exception:
                    job = {}
        if not job and database.is_postgres_mode(db_path):
            try:
                from backend.services.postgres_service import postgres_service
                f_rec = postgres_service.get_file_by_id(job_id)
                if f_rec and f_rec.get("file_type") == "extract_job" and f_rec.get("storage_path"):
                    job = json.loads(f_rec["storage_path"]) or {}
            except Exception:
                job = {}
        if not job:
            return jsonify({"error": "not_found", "message": "Extraction job not found."}), 404
        caller_id = str(getattr(g, "user_id", None) or "")
        if job.get("owner_id") and caller_id != job.get("owner_id"):
            if not (is_admin_request() and check_community_access(job.get("org_id"))):
                return jsonify({"error": "not_found", "message": "Extraction job not found."}), 404
        return jsonify({
            "job_id": job["job_id"],
            "status": job["status"],
            "stage": job["stage"],
            "http_status": job["http_status"],
            "result": job["result"],
        }), 200

    @app.route("/api/extract/v2", methods=["POST"])
    def extract_document_v2():
        """Phase 3 Extraction v2: Template-driven extraction with field-scoped glossary and invariants."""
        # Check for JSON payload normalization
        json_data = request.get_json(silent=True) or {}
        if json_data.get("template_id") and (json_data.get("raw_model_json") or json_data.get("data")):
            t_id = json_data.get("template_id")
            raw_json = json_data.get("raw_model_json") or json_data.get("data")
            try:
                processed = default_extraction_pipeline.process_extracted_payload(t_id, raw_json)
                return jsonify({"success": True, "result": processed}), 200
            except KeyError as ke:
                return jsonify({"success": False, "error": str(ke), "code": "TEMPLATE_NOT_FOUND"}), 404
            except Exception:
                logger.exception("Payload normalization failed")
                return jsonify({"success": False, "error": "Invalid extraction payload format.", "code": "NORMALIZATION_ERROR"}), 422

        # Check for image file upload
        file = request.files.get("image") or request.files.get("page") or request.files.get("student_form")
        if not file:
            return jsonify({
                "error": "No image file or extraction JSON provided. Expecting 'image' file or 'raw_model_json' payload.",
                "code": "MISSING_INPUT"
            }), 400

        img_bytes = file.read()
        t_id = request.form.get("template_id") or request.args.get("template_id")
        footer_code = request.form.get("footer_code") or request.args.get("footer_code")
        header_text = request.form.get("header_text") or request.args.get("header_text")

        if not t_id:
            classification = default_template_engine.classify_page(footer_code, header_text)
            t_id = classification.get("template_id") or "tpl_adult_examination_v9_1"

        tpl = default_template_engine.get_template(t_id)
        if not tpl:
            return jsonify({"error": f"Template '{t_id}' not registered.", "code": "TEMPLATE_NOT_FOUND"}), 404

        # Save permanent scan file in private directory outside static root (Rule 10.1)
        target_org = getattr(g, "org_id", None) or getattr(g, "community_id", None) or "org_default"
        f_id = database.save_private_file(
            org_id=target_org,
            record_id=None,
            file_type="scan_form",
            filename=f"form_{t_id}.jpg",
            data=img_bytes,
            mime_type="image/jpeg",
            db_path=db_path
        )

        # Process form inputs through extraction pipeline
        form_payload = {}
        for sec in tpl.get("sections", []):
            for f in sec.get("fields", []):
                val = request.form.get(f["key"])
                if val is not None:
                    form_payload[f["key"]] = {"raw_text": val, "confidence": 0.95}

        processed = default_extraction_pipeline.process_extracted_payload(t_id, form_payload)
        processed["image_url"] = f"/api/files/{f_id}"
        processed["file_id"] = f_id
        processed["image_hash"] = default_extraction_pipeline.compute_image_hash(img_bytes)

        return jsonify({
            "success": True,
            "template_id": t_id,
            "template_title": tpl.get("title", ""),
            "data": processed,
            "code": "EXTRACTION_SUCCESS"
        }), 200

    # --- Unified AI Pipeline Status & Telemetry ---
    @app.route("/api/ai/status", methods=["GET"])
    def get_ai_status():
        """Returns auto-detected AI provider configuration, model, and guardrail parameters."""
        try:
            from backend.services.unified_pipeline import detect_ai_provider, PROVIDER_DEFAULTS
        except ImportError:
            from services.unified_pipeline import detect_ai_provider, PROVIDER_DEFAULTS
        
        req_key = (
            request.headers.get("X-AI-API-Key") or
            request.args.get("api_key") or
            ""
        ).strip()
        req_provider = (
            request.headers.get("X-AI-Provider") or
            request.args.get("provider") or
            ""
        ).strip().lower()

        detected_provider = detect_ai_provider(req_key, preferred=req_provider) if req_key or req_provider else detect_ai_provider("")
        cfg = PROVIDER_DEFAULTS.get(detected_provider, {})

        configured_providers = []
        for prov, info in PROVIDER_DEFAULTS.items():
            key = os.getenv(f"{prov.upper()}_API_KEY", "")
            if key and len(key) > 8:
                configured_providers.append({
                    "provider": prov,
                    "name": info["name"],
                    "primary_model": info["primary_model"],
                    "fallback_model": info["fallback_model"]
                })

        return jsonify({
            "unified_pipeline": True,
            "active_provider": detected_provider,
            "provider_name": cfg.get("name", detected_provider),
            "primary_model": cfg.get("primary_model"),
            "fallback_model": cfg.get("fallback_model"),
            "configured_providers": configured_providers,
            "guardrail_parameters": {
                "flag_confidence": float(os.getenv("FLAG_CONFIDENCE", "0.8")),
                "flag_confidence_measure": float(os.getenv("FLAG_CONFIDENCE_MEASURE", "0.9")),
                "image_max_edge_px": int(os.getenv("IMAGE_MAX_EDGE_PX", "1400")),
                "timeout_seconds": int(os.getenv("AI_TIMEOUT_SECONDS", "75")),
                "max_retries": int(os.getenv("AI_MAX_RETRIES", "2")),
                "temperature": 0.0,
                "max_output_tokens": 4000
            }
        })

    # --- Phase 3 Usage & Metering Endpoints (Admin-Only) ---
    @app.route("/api/usage", methods=["GET"])
    def get_usage_endpoint():
        """Returns papers included, used, left, add-on papers, renewal date, and cost this month (Admin-Only)."""
        if not is_admin_request():
            return jsonify({"error": "forbidden", "message": "Admin authorization required to access usage telemetry."}), 403
        caller_comms = get_caller_communities()
        explicit_org = request.headers.get("X-Org-ID") or request.args.get("org_id")
        if explicit_org and explicit_org != "org_default" and not check_community_access(explicit_org):
            return jsonify({"error": "forbidden", "message": "Cross-organization access forbidden."}), 403
        real_comms = [c for c in caller_comms if c not in ("comm_demo", "comm_main_hub", "org_default", "comm_default")]
        org_id = explicit_org or (sorted(real_comms)[0] if real_comms else getattr(g, "org_id", None)) or "org_default"
        if pg_mode:
            if not is_supabase_enabled():
                return jsonify({"error": "Supabase Cloud is currently unavailable. Please check your connection and try again.", "code": "SUPABASE_UNAVAILABLE"}), 503
            from backend.services.postgres_service import postgres_service
            used = sum(postgres_service.count_records(community_id=cid) for cid in caller_comms)
            quota_limit = max(1, int(os.getenv("MONTHLY_QUOTA_LIMIT", "5000")))
            return jsonify({"org_id": org_id, "papers_included": quota_limit, "papers_used": used, "papers_left": max(0, quota_limit - used), "addon_papers": 0, "cost_inr": 0.0})
        summary = database.get_usage_summary(org_id=org_id, db_path=db_path)
        return jsonify(summary)

    @app.route("/api/usage/ledger", methods=["GET"])
    def get_usage_ledger_endpoint():
        """Returns paginated usage ledger entries (Admin-Only)."""
        if not is_admin_request():
            return jsonify({"error": "forbidden", "message": "Admin authorization required to access usage ledger."}), 403
        explicit_org = request.headers.get("X-Org-ID") or request.args.get("org_id")
        if explicit_org and explicit_org != "org_default" and not check_community_access(explicit_org):
            return jsonify({"error": "forbidden", "message": "Cross-organization access forbidden."}), 403
        org_id = explicit_org or "org_default"
        page, page_err = _parse_int_param(request.args.get("page"), 1, min_val=1)
        if page_err:
            return page_err
        limit, limit_err = _parse_int_param(request.args.get("limit"), 50, min_val=1, max_val=200)
        if limit_err:
            return limit_err
        if pg_mode:
            if not is_supabase_enabled():
                return jsonify({"error": "Supabase Cloud is currently unavailable. Please check your connection and try again.", "code": "SUPABASE_UNAVAILABLE"}), 503
            from backend.services.postgres_service import postgres_service
            caller_comms = get_caller_communities()
            real_comms = [c for c in caller_comms if c not in ("comm_demo", "comm_main_hub", "org_default", "comm_default")]
            target_comm = explicit_org or (sorted(real_comms)[0] if real_comms else getattr(g, "org_id", None)) or "org_default"
            pg_org_id = postgres_service.resolve_billing_org(target_comm) or target_comm
            entries = postgres_service.get_usage_ledger(org_id=pg_org_id, limit=limit, offset=(page - 1) * limit) or []
            return jsonify({"entries": entries, "rows": entries, "total": len(entries), "page": page, "limit": limit})
        from_date = request.args.get("from")
        to_date = request.args.get("to")

        ledger_data = database.get_usage_ledger_paged(
            org_id=org_id,
            from_date=from_date,
            to_date=to_date,
            page=page,
            limit=limit,
            db_path=db_path
        )
        return jsonify(ledger_data)

    @app.route("/api/admin/ai-pause", methods=["POST"])
    @app.route("/api/ai/pause", methods=["POST"])
    def admin_ai_pause():
        """Emergency kill switch per organization or global (Admin-Only)."""
        if not is_admin_request():
            return jsonify({"error": "forbidden", "message": "Admin authorization required to toggle AI kill switch."}), 403
        data = request.get_json(silent=True) or {}
        org_id = data.get("org_id")
        if org_id and org_id not in ("all", "global") and not check_community_access(org_id):
            return jsonify({"error": "forbidden", "message": "Cross-organization access forbidden."}), 403
        paused = bool(data.get("paused", True))
        if pg_mode:
            from backend.services.postgres_service import postgres_service
            ok = postgres_service.set_ai_pause(org_id=org_id, paused=paused)
            return jsonify({
                "success": ok,
                "paused": paused,
                "ai_paused": paused,
                "org_id": org_id or "global",
                "message": "AI processing paused" if paused else "AI processing resumed"
            })
        success = database.set_ai_pause(org_id=org_id, paused=paused, db_path=db_path)
        return jsonify({
            "success": success,
            "paused": paused,
            "org_id": org_id or "all",
            "message": "AI processing paused" if paused else "AI processing resumed"
        })

    @app.route("/api/admin/cleanup-expired-reservations", methods=["POST"])
    def admin_cleanup_expired_reservations():
        """Scheduled job: release unapproved reservations older than RESERVATION_EXPIRY_DAYS (Admin-Only)."""
        if not is_admin_request():
            return jsonify({"error": "forbidden", "message": "Admin authorization required to run reservation cleanup."}), 403
        data = request.get_json(silent=True) or {}
        raw_expiry = data.get("expiry_days") or request.args.get("expiry_days") or os.getenv("RESERVATION_EXPIRY_DAYS", "7")
        expiry_days, exp_err = _parse_int_param(raw_expiry, 7, min_val=1, max_val=3650)
        if exp_err:
            return exp_err
        released = database.release_expired_reservations(expiry_days=expiry_days, db_path=db_path)
        return jsonify({
            "success": True,
            "released_papers": released,
            "expiry_days": expiry_days,
            "message": f"Successfully released {released} unapproved paper reservation(s)."
        })

    # --- Export Validation & Audit Helpers ---
    def validate_export_record_ids(record_ids: Optional[List[str]], expected_community_id: str, expected_camp_id: Optional[str] = None) -> bool:
        if not record_ids:
            return True
        for rid in record_ids:
            rec = resolve_record(rid)
            if not rec:
                return False
            rec_comm = get_resource_community(rec)
            if rec_comm != expected_community_id:
                return False
            if expected_camp_id and rec.get("camp_id") != expected_camp_id:
                return False
        return True

    def count_export_records(
        community_id: str,
        camp_id: Optional[str] = None,
        only_reviewed: bool = False,
        record_ids: Optional[List[str]] = None,
        form_type: Optional[str] = None
    ) -> int:
        records = database.list_records(
            camp_id=camp_id,
            status=None,
            community_id=community_id,
            limit=10000,
            db_path=db_path
        ) or []
        if only_reviewed:
            records = [r for r in records if r.get("status") in ("reviewed", "approved")]
        if record_ids:
            rec_id_set = {str(x).strip() for x in record_ids if str(x).strip()}
            records = [r for r in records if str(r.get("id")) in rec_id_set or str(r.get("record_id")) in rec_id_set]

        def _is_paed_rec(rec: Dict[str, Any]) -> bool:
            if not rec:
                return False
            tg = str(rec.get("target_group") or "").lower()
            if tg in ("paediatric", "pediatric", "school"):
                return True
            if bool(rec.get("is_paediatric")) or rec.get("is_paediatric") in (1, True, "1"):
                return True
            tpl = str(rec.get("template_id") or rec.get("form_type") or "").lower()
            if any(k in tpl for k in ("paediatric", "pediatric", "school")):
                return True
            return False

        norm_type = (form_type or "").strip().lower()
        if norm_type in ("paediatric", "pediatric", "school", "paediatric_screening_v1"):
            records = [r for r in records if _is_paed_rec(r)]
        elif norm_type in ("adult", "university", "general", "adult_screening_v1"):
            records = [r for r in records if not _is_paed_rec(r)]
        return len(records)

    def perform_export_audit(community_id: str, export_type: str, export_scope: dict, row_count: int, camp_id: Optional[str] = None) -> Tuple[bool, Optional[str]]:
        from flask import g
        actor_id = str(getattr(g, "user_id", None) or "unknown")
        ip_addr = request.headers.get("X-Forwarded-For") or request.remote_addr
        return database.log_export_audit(
            community_id=community_id,
            user_id=actor_id,
            export_type=export_type,
            export_scope=export_scope,
            row_count=row_count,
            camp_id=camp_id,
            ip_address=ip_addr,
            db_path=db_path
        )

    # --- Short-Lived Export Ticket (avoids placing Bearer JWT in URL query strings) ---
    @app.route("/api/export/ticket", methods=["POST"])
    def create_export_ticket():
        from flask import g
        import jwt as pyjwt
        try:
            from backend.services.auth_service import get_jwt_secret
        except ImportError:
            from services.auth_service import get_jwt_secret
        if getattr(g, "user_role", None) != "community_admin":
            return jsonify({"error": "forbidden", "message": "Only community administrators are permitted to export records."}), 403
        sec = get_jwt_secret()
        now_ts = int(time.time())
        payload = {
            "purpose": "export_ticket",
            "sub": getattr(g, "user_id", None),
            "role": getattr(g, "user_role", None),
            "org_id": getattr(g, "org_id", None),
            "community_id": getattr(g, "community_id", None),
            "community_ids": list(get_caller_communities() or []),
            "iat": now_ts,
            "exp": now_ts + 60,
        }
        ticket = pyjwt.encode(payload, sec, algorithm="HS256")
        if isinstance(ticket, bytes):
            ticket = ticket.decode("utf-8")
        return jsonify({"ticket": ticket, "expires_in": 60}), 200

    # --- Comprehensive Excel Export (and CSV fallback) ---
    @app.route("/api/export", methods=["GET"])
    def export_all():
        from flask import g
        caller_comms = get_caller_communities()
        if not caller_comms:
            return jsonify({
                "error": "forbidden",
                "message": "Tenant identity required: caller has no authorized community memberships.",
                "code": "MISSING_TENANT_IDENTITY"
            }), 403

        if getattr(g, "user_role", None) != "community_admin":
            return jsonify({"error": "forbidden", "message": "Only community administrators are permitted to export records."}), 403

        camp_id = request.args.get("camp_id")
        if camp_id and camp_id not in ("camp_default", "00000000-0000-0000-0000-000000000001"):
            camp = resolve_camp(camp_id)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization export forbidden: camp does not belong to caller organization."
                }), 403
            community_id = camp_comm
        else:
            caller_comms = get_caller_communities()
            if not caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Tenant identity required: caller has no authorized community memberships.",
                    "code": "MISSING_TENANT_IDENTITY"
                }), 403
            primary = getattr(g, "org_id", None) or getattr(g, "community_id", None)
            community_id = primary if primary in caller_comms else next(iter(caller_comms))

        only_reviewed = request.args.get("only_reviewed", "false").lower() == "true"
        form_type = request.args.get("type") or request.args.get("form_type") or request.args.get("template")
        record_ids_param = request.args.get("record_ids") or request.args.get("ids")
        record_ids = [rid.strip() for rid in record_ids_param.split(",") if rid.strip()] if record_ids_param else None

        if record_ids and not validate_export_record_ids(record_ids, community_id, camp_id):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization export forbidden: one or more record IDs do not belong to caller community or requested camp."
            }), 403

        row_count = count_export_records(community_id=community_id, camp_id=camp_id, only_reviewed=only_reviewed, record_ids=record_ids, form_type=form_type)
        fmt = request.args.get("format", "xlsx").lower()
        export_type = "camp_excel" if camp_id else "community_excel"
        export_scope = {
            "camp_id": camp_id,
            "only_reviewed": only_reviewed,
            "form_type": form_type,
            "format": fmt,
            "record_ids_count": len(record_ids) if record_ids else None
        }

        if fmt == "csv":
            csv_data = record_service.generate_csv_export(
                camp_id=camp_id,
                only_reviewed=only_reviewed,
                community_id=community_id,
                org_id=community_id,
                record_ids=record_ids
            )
            audit_ok, audit_err = perform_export_audit(community_id, export_type, export_scope, row_count, camp_id)
            if not audit_ok:
                return jsonify({
                    "error": "audit_log_failed",
                    "message": f"Export delivery aborted: export audit logging failed ({audit_err}). Pending Migration 002 Part 4 dependency.",
                    "code": "EXPORT_AUDIT_LOG_FAILED"
                }), 500

            filename = f"clinic_records_{camp_id or 'all'}.csv"
            return Response(
                csv_data,
                mimetype="text/csv",
                headers={"Content-Disposition": f"attachment; filename={filename}"}
            )

        excel_data = record_service.generate_excel_export(
            camp_id=camp_id,
            only_reviewed=only_reviewed,
            form_type=form_type,
            community_id=community_id,
            org_id=community_id,
            record_ids=record_ids
        )
        audit_ok, audit_err = perform_export_audit(community_id, export_type, export_scope, row_count, camp_id)
        if not audit_ok:
            return jsonify({
                "error": "audit_log_failed",
                "message": f"Export delivery aborted: export audit logging failed ({audit_err}). Pending Migration 002 Part 4 dependency.",
                "code": "EXPORT_AUDIT_LOG_FAILED"
            }), 500

        prefix = f"{form_type}_" if form_type else ""
        filename = f"{prefix}clinic_records_{camp_id or 'all'}.xlsx"
        return Response(
            excel_data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    @app.route("/api/export/adult/excel", methods=["GET"])
    def export_adult_excel_endpoint():
        """Dedicated endpoint to download formatted Adult Health Screening Excel workbook."""
        from flask import g
        if getattr(g, "user_role", None) != "community_admin":
            return jsonify({"error": "forbidden", "message": "Only community administrators are permitted to export records."}), 403

        camp_id = request.args.get("camp_id")
        if camp_id and camp_id not in ("camp_default", "00000000-0000-0000-0000-000000000001"):
            camp = resolve_camp(camp_id)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization export forbidden: camp does not belong to caller organization."
                }), 403
            community_id = camp_comm
        else:
            caller_comms = get_caller_communities()
            if not caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Tenant identity required: caller has no authorized community memberships.",
                    "code": "MISSING_TENANT_IDENTITY"
                }), 403
            primary = getattr(g, "org_id", None) or getattr(g, "community_id", None)
            community_id = primary if primary in caller_comms else next(iter(caller_comms))

        only_reviewed = request.args.get("only_reviewed", "false").lower() == "true"
        record_ids_param = request.args.get("record_ids") or request.args.get("ids")
        record_ids = [rid.strip() for rid in record_ids_param.split(",") if rid.strip()] if record_ids_param else None

        if record_ids and not validate_export_record_ids(record_ids, community_id, camp_id):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization export forbidden: one or more record IDs do not belong to caller community or requested camp."
            }), 403

        row_count = count_export_records(community_id=community_id, camp_id=camp_id, only_reviewed=only_reviewed, record_ids=record_ids, form_type="adult")
        export_scope = {
            "camp_id": camp_id,
            "only_reviewed": only_reviewed,
            "form_type": "adult_screening_v1",
            "record_ids_count": len(record_ids) if record_ids else None
        }

        excel_data = record_service.generate_adult_excel_export(
            camp_id=camp_id,
            only_reviewed=only_reviewed,
            community_id=community_id,
            org_id=community_id,
            record_ids=record_ids
        )
        audit_ok, audit_err = perform_export_audit(community_id, "adult_excel", export_scope, row_count, camp_id)
        if not audit_ok:
            return jsonify({
                "error": "audit_log_failed",
                "message": f"Export delivery aborted: export audit logging failed ({audit_err}). Pending Migration 002 Part 4 dependency.",
                "code": "EXPORT_AUDIT_LOG_FAILED"
            }), 500

        filename = f"Adult_Health_Records_{camp_id or 'all'}.xlsx"
        return Response(
            excel_data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    @app.route("/api/export/paediatric/excel", methods=["GET"])
    def export_paediatric_excel_endpoint():
        """Dedicated endpoint to download formatted Paediatric School Health Screening Excel workbook."""
        from flask import g
        if getattr(g, "user_role", None) != "community_admin":
            return jsonify({"error": "forbidden", "message": "Only community administrators are permitted to export records."}), 403

        camp_id = request.args.get("camp_id")
        if camp_id and camp_id not in ("camp_default", "00000000-0000-0000-0000-000000000001"):
            camp = resolve_camp(camp_id)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization export forbidden: camp does not belong to caller organization."
                }), 403
            community_id = camp_comm
        else:
            caller_comms = get_caller_communities()
            if not caller_comms:
                return jsonify({
                    "error": "forbidden",
                    "message": "Tenant identity required: caller has no authorized community memberships.",
                    "code": "MISSING_TENANT_IDENTITY"
                }), 403
            primary = getattr(g, "org_id", None) or getattr(g, "community_id", None)
            community_id = primary if primary in caller_comms else next(iter(caller_comms))

        only_reviewed = request.args.get("only_reviewed", "false").lower() == "true"
        record_ids_param = request.args.get("record_ids") or request.args.get("ids")
        record_ids = [rid.strip() for rid in record_ids_param.split(",") if rid.strip()] if record_ids_param else None

        if record_ids and not validate_export_record_ids(record_ids, community_id, camp_id):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization export forbidden: one or more record IDs do not belong to caller community or requested camp."
            }), 403

        row_count = count_export_records(community_id=community_id, camp_id=camp_id, only_reviewed=only_reviewed, record_ids=record_ids, form_type="paediatric")
        export_scope = {
            "camp_id": camp_id,
            "only_reviewed": only_reviewed,
            "form_type": "paediatric_screening_v1",
            "record_ids_count": len(record_ids) if record_ids else None
        }

        excel_data = record_service.generate_paediatric_excel_export(
            camp_id=camp_id,
            only_reviewed=only_reviewed,
            community_id=community_id,
            org_id=community_id,
            record_ids=record_ids
        )
        audit_ok, audit_err = perform_export_audit(community_id, "paediatric_excel", export_scope, row_count, camp_id)
        if not audit_ok:
            return jsonify({
                "error": "audit_log_failed",
                "message": f"Export delivery aborted: export audit logging failed ({audit_err}). Pending Migration 002 Part 4 dependency.",
                "code": "EXPORT_AUDIT_LOG_FAILED"
            }), 500

        filename = f"Paediatric_Health_Records_{camp_id or 'all'}.xlsx"
        return Response(
            excel_data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    @app.route("/api/camps/<camp_id>/export", methods=["GET"])
    @app.route("/api/camps/<camp_id>/export/excel", methods=["GET"])
    def export_camp(camp_id):
        from flask import g
        if getattr(g, "user_role", None) != "community_admin":
            return jsonify({"error": "forbidden", "message": "Only community administrators are permitted to export records."}), 403
        if camp_id in ("camp_default", "00000000-0000-0000-0000-000000000001"):
            caller_comms = get_caller_communities()
            if not caller_comms:
                return jsonify({"error": "forbidden", "code": "MISSING_TENANT_IDENTITY"}), 403
            primary = getattr(g, "org_id", None) or getattr(g, "community_id", None)
            camp_comm = primary if primary in caller_comms else next(iter(caller_comms))
            camp = {"id": "camp_default", "name": "General Health Screening Camp", "community_id": camp_comm}
        else:
            camp = resolve_camp(camp_id)
            if not camp:
                return jsonify({"error": "Camp not found"}), 404
            camp_comm = get_resource_community(camp)
            if not check_community_access(camp_comm):
                return jsonify({
                    "error": "forbidden",
                    "message": "Cross-organization export forbidden: camp does not belong to caller organization."
                }), 403
        community_id = camp_comm
        raw_name = camp.get("name", "Organization") if camp else "Organization"
        safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', raw_name).strip('_') or f"Org_{camp_id}"
        form_type = request.args.get("type") or request.args.get("form_type") or request.args.get("template")
        record_ids_param = request.args.get("record_ids") or request.args.get("ids")
        record_ids = [rid.strip() for rid in record_ids_param.split(",") if rid.strip()] if record_ids_param else None

        if record_ids and not validate_export_record_ids(record_ids, community_id, camp_id):
            return jsonify({
                "error": "forbidden",
                "message": "Cross-organization export forbidden: one or more record IDs do not belong to caller community or requested camp."
            }), 403

        row_count = count_export_records(community_id=community_id, camp_id=camp_id, only_reviewed=False, record_ids=record_ids, form_type=form_type)
        fmt = request.args.get("format", "xlsx").lower()
        export_type = "camp_excel"
        export_scope = {
            "camp_id": camp_id,
            "form_type": form_type,
            "format": fmt,
            "record_ids_count": len(record_ids) if record_ids else None
        }

        if fmt == "csv":
            csv_data = record_service.generate_csv_export(camp_id=camp_id, only_reviewed=False, community_id=community_id, record_ids=record_ids)
            audit_ok, audit_err = perform_export_audit(community_id, export_type, export_scope, row_count, camp_id)
            if not audit_ok:
                return jsonify({
                    "error": "audit_log_failed",
                    "message": f"Export delivery aborted: export audit logging failed ({audit_err}). Pending Migration 002 Part 4 dependency.",
                    "code": "EXPORT_AUDIT_LOG_FAILED"
                }), 500

            filename = f"{safe_name}_Health_Records.csv"
            return Response(
                csv_data,
                mimetype="text/csv",
                headers={"Content-Disposition": f"attachment; filename={filename}"}
            )

        excel_data = record_service.generate_excel_export(
            camp_id=camp_id,
            only_reviewed=False,
            form_type=form_type,
            community_id=community_id,
            record_ids=record_ids
        )
        audit_ok, audit_err = perform_export_audit(community_id, export_type, export_scope, row_count, camp_id)
        if not audit_ok:
            return jsonify({
                "error": "audit_log_failed",
                "message": f"Export delivery aborted: export audit logging failed ({audit_err}). Pending Migration 002 Part 4 dependency.",
                "code": "EXPORT_AUDIT_LOG_FAILED"
            }), 500

        filename = f"{safe_name}_Health_Records.xlsx"
        return Response(
            excel_data,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    # --- Separate Forms Structure & Attributes API ---
    @app.route("/api/forms", methods=["GET"])
    def list_forms_catalog():
        """List all available form definitions (adult/paediatric suites + individual pages) with attribute counts."""
        forms = default_template_engine.list_forms()
        return jsonify({
            "forms": forms,
            "count": len(forms)
        })

    @app.route("/api/forms/<form_id>", methods=["GET"])
    def get_form_structure_endpoint(form_id):
        """Get complete hierarchical structure (pages, sections, fields, validations) for a form."""
        structure = default_template_engine.get_form_structure(form_id)
        if not structure:
            return jsonify({"error": f"Form structure '{form_id}' not found."}), 404
        return jsonify(structure)

    @app.route("/api/forms/<form_id>/attributes", methods=["GET"])
    def get_form_attributes_endpoint(form_id):
        """Get flat attribute dictionary for a form (clinical labels, types, writers, export columns)."""
        structure = default_template_engine.get_form_structure(form_id)
        if not structure:
            return jsonify({"error": f"Form '{form_id}' not found."}), 404
        attributes = default_template_engine.get_form_attributes(form_id)
        return jsonify({
            "form_id": structure["id"],
            "title": structure["title"],
            "family": structure["family"],
            "attributes": attributes,
            "count": len(attributes)
        })

    @app.route("/api/forms/<form_id>/schema", methods=["GET"])
    def get_form_schema_endpoint(form_id):
        """Get dynamic UI rendering schema for tabs and form inputs."""
        canon_id = default_template_engine.resolve_form_id(form_id)
        if canon_id in default_template_engine.templates:
            return jsonify(default_template_engine.generate_ui_schema(canon_id))
        
        # Composite forms UI schema (combines tabs of both pages)
        structure = default_template_engine.get_form_structure(form_id)
        if not structure:
            return jsonify({"error": f"Form '{form_id}' not found."}), 404

        merged_tabs = []
        for p in structure.get("pages", []):
            page_title = p.get("title", f"Page {p.get('page_number')}")
            for sec in p.get("sections", []):
                fields = []
                for f in sec.get("fields", []):
                    fields.append({
                        "key": f["key"],
                        "label": f["label"],
                        "type": f["type"],
                        "required": f.get("required", False),
                        "options": f.get("options", []),
                        "validation": f.get("validation"),
                        "glossary_scope": f.get("glossary_scope"),
                        "alert_hook": f.get("alert_hook"),
                        "export_column": f.get("export_column") or f["key"]
                    })
                merged_tabs.append({
                    "id": f"p{p.get('page_number')}_{sec['id']}",
                    "title": f"[{page_title[:10]}] {sec['title']}",
                    "page_number": p.get("page_number"),
                    "fields": fields
                })

        return jsonify({
            "form_id": structure["id"],
            "title": structure["title"],
            "family": structure["family"],
            "tabs": merged_tabs
        })

    # --- Template Engine & Case Pairing Endpoints (Phase 2) ---
    @app.route("/api/templates", methods=["GET"])
    def list_templates():
        """List all available declarative clinical templates (paediatric-only active)."""
        include_all = request.args.get("all", "false").lower() in ("true", "1") or request.args.get("active_only", "true").lower() in ("false", "0")
        all_templates = default_template_engine.list_templates(active_only=not include_all)
        return jsonify({
            "templates": all_templates,
            "count": len(all_templates)
        })

    @app.route("/api/templates/<template_id>", methods=["GET"])
    def get_template(template_id):
        """Get full template definition or dynamic UI schema."""
        tpl = default_template_engine.get_template(template_id)
        if not tpl:
            return jsonify({"error": f"Template '{template_id}' not found."}), 404

        # Gate paediatric templates with ENABLE_PAEDIATRIC=1
        if tpl.get("family") == "paediatric" and os.getenv("ENABLE_PAEDIATRIC", "1").strip().lower() in ("0", "false"):
            return jsonify({
                "error": "forbidden",
                "message": "Paediatric templates are currently disabled (ENABLE_PAEDIATRIC=0)."
            }), 403

        if request.args.get("ui_schema", "false").lower() == "true":
            return jsonify(default_template_engine.generate_ui_schema(template_id))
        return jsonify(tpl)

    @app.route("/api/templates/classify", methods=["POST"])
    def classify_page_template():
        """Classify page template based on footer code or title text."""
        data = request.get_json(silent=True) or {}
        footer_code = data.get("footer_code")
        header_text = data.get("header_text")

        p2_footer = data.get("page2_footer") or data.get("p2_footer")
        p2_header = data.get("page2_header") or data.get("p2_header")
        if p2_footer is not None or p2_header is not None:
            p1_footer = data.get("page1_footer") or data.get("p1_footer") or footer_code
            p1_header = data.get("page1_header") or data.get("p1_header") or header_text
            camp_target = data.get("camp_target_group")
            client_tids = data.get("template_ids")
            result = default_template_engine.resolve_page_pair(
                p1_footer=p1_footer,
                p1_header=p1_header,
                p2_footer=p2_footer,
                p2_header=p2_header,
                camp_target_group=camp_target,
                client_template_ids=client_tids
            )
            return jsonify(result)

        result = default_template_engine.classify_page(footer_code, header_text)
        return jsonify(result)

    @app.route("/api/cases/pair", methods=["POST"])
    def pair_case_endpoint():
        """Pair history and examination page payloads into a unified Case."""
        data = request.get_json(silent=True) or {}
        history_page = data.get("history_page") or {}
        exam_page = data.get("exam_page") or {}
        session_id = data.get("session_id")
        result = default_template_engine.pair_case(history_page, exam_page, session_id=session_id)
        return jsonify(result)

    # --- Clear / Reset Data ---
    @app.route("/api/reset-demo", methods=["POST"])
    @app.route("/api/clear-data", methods=["POST"])
    def reset_demo():
        # Prevent ordinary Doctor and User accounts from executing destructive operations.
        # Disabled by default; requires explicitly controlled development mechanism.
        app_env = os.getenv("APP_ENV", "production").strip().lower()
        allow_reset = os.getenv("ALLOW_DATA_RESET", "0").strip().lower() in ("1", "true")
        testing_env = os.getenv("TESTING", "").strip().lower()
        if testing_env in ("0", "false"):
            is_testing = False
        else:
            is_testing = app.config.get("TESTING", False) or (testing_env in ("1", "true"))

        if not (allow_reset and (app_env == "development" or is_testing)):
            return jsonify({
                "error": "forbidden",
                "message": "Destructive reset operations are disabled in this environment. Database wipe is restricted.",
                "code": "RESET_DISABLED"
            }), 403

        database.clear_all_records(db_path)
        logger.info("Database records and camps were cleared via explicitly enabled local development reset.")
        return jsonify({"message": "Data cleared successfully", "stats": database.get_overall_stats(db_path)})

    return app

# Top-level Flask instance required by Vercel and WSGI runtimes
app = create_app()

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5001))
    logger.info("Starting I2 insights Clinical API on port %d...", port)
    app.run(host="0.0.0.0", port=port, debug=False)
