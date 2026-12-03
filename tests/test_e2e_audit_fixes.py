"""Regression tests for critical/high bugs identified and fixed during E2E audit."""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from backend import database
from backend.app import create_app
from backend.services.auth_service import create_access_token


@pytest.fixture
def audit_env(tmp_path, monkeypatch):
    db_file = str(tmp_path / "audit_fixes.db")
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv("APP_ENV", "testing")
    monkeypatch.setenv("DEMO_MODE", "0")
    monkeypatch.setenv("JWT_SECRET", "audit_test_jwt_secret_key_that_is_very_long_123456")
    monkeypatch.setenv("PRIVATE_UPLOAD_DIR", str(tmp_path / "private_uploads"))
    os.makedirs(str(tmp_path / "private_uploads"), exist_ok=True)
    database.init_db(db_file)
    database.create_community(
        name="Audit Alpha Clinic",
        creator_name="Dr. Alpha",
        creator_email="alpha@clinic.org",
        code="COMM-ALPH1-TEST99",
        community_id="comm_alpha",
        db_path=db_file,
    )
    database.create_community(
        name="Audit Beta Clinic",
        creator_name="Dr. Beta",
        creator_email="beta@clinic.org",
        code="COMM-BETA1-TEST99",
        community_id="comm_beta",
        db_path=db_file,
    )
    database.create_camp(
        name="Alpha Camp",
        expected_records=10,
        camp_id="camp_alpha",
        community_id="comm_alpha",
        camp_code="CAMP-ALPH1",
        db_path=db_file,
    )
    database.create_camp(
        name="Beta Camp",
        expected_records=10,
        camp_id="camp_beta",
        community_id="comm_beta",
        camp_code="CAMP-BETA1",
        db_path=db_file,
    )
    with database.get_db_connection(db_file) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO doctors (id, auth_id, email, full_name, community_id, community_role, is_active, created_at, updated_at)
               VALUES ('doc_alpha', 'doc_alpha', 'alpha@clinic.org', 'Dr. Alpha', 'comm_alpha', 'community_admin', 1, '2026-12-01', '2026-12-01');"""
        )
        conn.commit()
    app = create_app(db_path=db_file)
    monkeypatch.setenv("APP_ENV", "production")
    app.config["TESTING"] = True
    app.config["SUPABASE_ENABLED"] = False
    return app, app.test_client(), db_file


def test_stats_denies_empty_caller_comms_and_cross_org(audit_env):
    """Caller with no authorized community memberships must get 403 even with ?community_id=..."""
    _, client, _ = audit_env
    orphan_tok = create_access_token(
        user_id="orphan_user_1",
        role="community_admin",
        email="orphan@nowhere.org",
    )
    res = client.get(
        "/api/stats?community_id=comm_beta",
        headers={"Authorization": f"Bearer {orphan_tok}"},
    )
    assert res.status_code == 403
    assert res.get_json()["code"] == "MISSING_TENANT_IDENTITY"

    alpha_tok = create_access_token(
        user_id="doc_alpha",
        role="community_admin",
        org_id="comm_alpha",
        email="alpha@clinic.org",
    )
    res_cross = client.get(
        "/api/stats?community_id=comm_beta",
        headers={"Authorization": f"Bearer {alpha_tok}"},
    )
    assert res_cross.status_code == 403


def test_worker_join_blocks_passwordless_takeover_of_password_protected_worker(audit_env):
    """Once a worker joins with a password, subsequent passwordless worker-join attempts must fail with 401."""
    _, client, _ = audit_env
    r1 = client.post(
        "/api/auth/worker-join",
        json={"camp_code": "CAMP-ALPH1", "worker_name": "Nurse Anita", "password": "StrongPass99!"},
    )
    assert r1.status_code == 200
    assert r1.get_json()["has_password"] is True

    # Attempt takeover without password
    r2 = client.post(
        "/api/auth/worker-join",
        json={"camp_code": "CAMP-ALPH1", "worker_name": "Nurse Anita"},
    )
    assert r2.status_code == 401
    assert r2.get_json()["code"] == "PASSWORD_REQUIRED"

    # Attempt takeover with wrong password
    r3 = client.post(
        "/api/auth/worker-join",
        json={"camp_code": "CAMP-ALPH1", "worker_name": "Nurse Anita", "password": "WrongPassword!"},
    )
    assert r3.status_code == 401
    assert r3.get_json()["code"] == "INVALID_CREDENTIALS"

    # Correct password succeeds
    r4 = client.post(
        "/api/auth/worker-join",
        json={"camp_code": "CAMP-ALPH1", "worker_name": "Nurse Anita", "password": "StrongPass99!"},
    )
    assert r4.status_code == 200


def test_worker_cannot_read_other_worker_segregated_records_or_referral_slip(audit_env):
    """Workers in the same camp cannot access another worker's paediatric/adult record or referral slip."""
    _, client, _ = audit_env
    w1 = client.post("/api/auth/worker-join", json={"camp_code": "CAMP-ALPH1", "worker_name": "Worker One"}).get_json()
    w2 = client.post("/api/auth/worker-join", json={"camp_code": "CAMP-ALPH1", "worker_name": "Worker Two"}).get_json()
    tok1 = w1["token"]
    tok2 = w2["token"]

    rec_res = client.post(
        "/api/records",
        headers={"Authorization": f"Bearer {tok1}"},
        json={
            "camp_id": "camp_alpha",
            "person_name": "Student A",
            "age": "10",
            "gender": "Female",
            "target_group": "paediatric",
            "is_paediatric": True,
        },
    )
    assert rec_res.status_code == 201
    rec_id = rec_res.get_json()["id"]

    # Worker 2 gets 403 on single paediatric record and referral slip, and empty filtered camp list
    assert client.get(f"/api/paediatric-records/{rec_id}", headers={"Authorization": f"Bearer {tok2}"}).status_code == 403
    assert client.get(f"/api/records/{rec_id}/referral-slip", headers={"Authorization": f"Bearer {tok2}"}).status_code == 403
    list_w2 = client.get("/api/camps/camp_alpha/paediatric-records", headers={"Authorization": f"Bearer {tok2}"})
    assert list_w2.status_code == 200
    assert list_w2.get_json() == []


def test_ai_status_defaults_and_usage_cross_org_blocked(audit_env):
    """Verify /api/ai/status updated defaults and /api/usage blocks explicit cross-org queries."""
    _, client, _ = audit_env
    alpha_tok = create_access_token(
        user_id="doc_alpha",
        role="community_admin",
        org_id="comm_alpha",
        email="alpha@clinic.org",
    )
    status_res = client.get("/api/ai/status", headers={"Authorization": f"Bearer {alpha_tok}"})
    assert status_res.status_code == 200
    params = status_res.get_json()["guardrail_parameters"]
    assert params["image_max_edge_px"] == 1400
    assert params["timeout_seconds"] == 75

    assert client.get("/api/usage?org_id=comm_beta", headers={"Authorization": f"Bearer {alpha_tok}"}).status_code == 403
    assert client.post(
        "/api/admin/ai-pause",
        headers={"Authorization": f"Bearer {alpha_tok}"},
        json={"org_id": "comm_beta", "paused": True},
    ).status_code == 403


def test_ai_service_does_not_swallow_internal_typeerror(tmp_path, monkeypatch):
    """Runtime TypeError inside extract_from_images should propagate, not re-call without prompt."""
    import io
    from PIL import Image
    from backend.services.ai_service import extract

    db_file = str(tmp_path / "ai_typeerr.db")
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv("APP_ENV", "development")
    database.init_db(db_file)

    # Build non-uniform tiny JPEG bytes so blank-page guard passes
    img = Image.new("RGB", (64, 64), (255, 255, 255))
    for x in range(10, 50):
        img.putpixel((x, x), (0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    sample_jpg = buf.getvalue()

    mock_svc = MagicMock()
    mock_svc.is_available.return_value = True
    mock_svc.is_configured.return_value = True
    mock_svc.provider = "claude"
    mock_svc.extract_from_images.side_effect = TypeError("unsupported operand type(s) for +: 'NoneType' and 'int'")

    with patch("backend.services.ai_service.resolve_ai_service", return_value=mock_svc):
        res = extract(
            sample_jpg,
            sample_jpg,
            camp_id="camp_default",
            db_path=db_file,
            template_ids=["tpl_paediatric_history_v9_3", "tpl_paediatric_exam_v9_4"],
        )

    assert res["success"] is False
    assert mock_svc.extract_from_images.call_count == 1


def test_production_create_app_extract_job_route_has_no_free_var_re(audit_env):
    """Ensure polling /api/extract/jobs/<job_id> does not raise NameError for free variable 're' in production."""
    _, client, _ = audit_env
    alpha_tok = create_access_token(
        user_id="doc_alpha",
        role="community_admin",
        org_id="comm_alpha",
        email="alpha@clinic.org",
    )
    res = client.get(
        "/api/extract/jobs/extjob_1796257661214_a7869959",
        headers={"Authorization": f"Bearer {alpha_tok}"},
    )
    assert res.status_code == 404
    assert res.get_json()["message"] == "Extraction job not found."


def test_pg_create_record_resolves_camp_default_to_active_or_new_camp(audit_env, monkeypatch):
    """Ensure POST /api/records in Postgres mode does not fail on camp_default when org has active camps or zero camps."""
    from backend.services.postgres_service import postgres_service

    app, client, _ = audit_env
    uuid_org = "11111111-1111-4111-8111-111111111111"
    uuid_camp = "22222222-2222-4222-8222-222222222222"
    tok = create_access_token(
        user_id="doc_pg",
        role="worker",
        org_id=uuid_org,
        email="worker@clinic.org",
    )

    fake_sup = MagicMock()
    fake_sup.is_configured.return_value = True
    fake_sup.is_available.return_value = True
    fake_sup.get_user_communities.return_value = [
        {"community_id": uuid_org, "status": "active", "role": "worker"}
    ]
    fake_sup.get_record_by_id.return_value = None
    fake_sup.get_camp_by_id.return_value = None
    fake_sup.invalidate_read_cache.return_value = None

    monkeypatch.setitem(app.config, "SUPABASE_ENABLED", True)
    monkeypatch.setitem(app.config, "supabase_service", fake_sup)
    monkeypatch.setattr(database, "is_postgres_mode", lambda *a, **kw: True)
    monkeypatch.setattr(postgres_service, "get_record_by_id", lambda rid: None)
    monkeypatch.setattr(postgres_service, "get_camp_by_id", lambda cid: None)
    monkeypatch.setattr(postgres_service, "list_worker_assigned_camps", lambda uid, community_id=None: [])

    inserted = []

    def _fake_insert(rec):
        inserted.append(dict(rec))
        return dict(rec)

    monkeypatch.setattr(postgres_service, "insert_record", _fake_insert)

    # Case 1: Org already has an active camp -> resolves camp_default to active_camp.id
    monkeypatch.setattr(
        postgres_service,
        "list_camps",
        lambda community_id=None: [
            {"id": uuid_camp, "name": "Test1", "community_id": uuid_org, "is_archived": False}
        ],
    )
    res1 = client.post(
        "/api/records",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
            "camp_id": "camp_default",
            "person_name": "Vaishnavi",
            "is_paediatric": 1,
        },
    )
    assert res1.status_code == 201, res1.get_json()
    assert res1.get_json()["camp_id"] == uuid_camp
    assert inserted[-1]["camp_id"] == uuid_camp

    # Case 2: Org has zero active camps -> auto-creates General Health Screening Camp in Postgres
    uuid_created = "33333333-3333-4333-8333-333333333333"
    monkeypatch.setattr(postgres_service, "list_camps", lambda community_id=None: [])
    monkeypatch.setattr(
        postgres_service,
        "create_camp",
        lambda data: {**data, "id": uuid_created, "is_archived": False},
    )
    res2 = client.post(
        "/api/records",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2",
            "camp_id": "camp_default",
            "person_name": "Aarav",
            "is_paediatric": 1,
        },
    )
    assert res2.status_code == 201, res2.get_json()
    assert res2.get_json()["camp_id"] == uuid_created


def test_worker_login_prefers_camp_assigned_account_over_legacy_orphan(audit_env, monkeypatch):
    """Ensure /api/auth/worker-login picks the camp-assigned account when duplicate worker names exist, and blocks unassigned logins with 403."""
    from backend.services.auth_service import hash_pin

    app, client, _ = audit_env
    pin_h, pin_s = hash_pin("1234")
    orphan_wrk = {"id": "wrk_orphan_old", "email": "wrk_orphan_old@worker.camp", "full_name": "Jeya Suriya.M", "community_id": "comm_alpha", "pin_hash": pin_h, "pin_salt": pin_s}
    active_wrk = {"id": "wrk_active_new", "email": "wrk_active_new@worker.camp", "full_name": "Jeya Suriya.M", "community_id": "comm_alpha", "pin_hash": pin_h, "pin_salt": pin_s}

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = [orphan_wrk, active_wrk]

    fake_sup = MagicMock()
    fake_sup.is_configured.return_value = True
    fake_sup.is_available.return_value = True
    fake_sup.url = "https://example.supabase.co"
    fake_sup._headers.return_value = {}
    fake_sup._session.get.return_value = fake_resp
    fake_sup.list_worker_assigned_camps.side_effect = lambda wid: (
        [{"id": "camp_alpha", "name": "Alpha Camp", "community_id": "comm_alpha"}] if wid == "wrk_active_new" else []
    )

    monkeypatch.setitem(app.config, "SUPABASE_ENABLED", True)
    monkeypatch.setitem(app.config, "supabase_service", fake_sup)

    res = client.post(
        "/api/auth/worker-login",
        json={"worker_name": "Jeya Suriya.M", "password": "1234"},
    )
    assert res.status_code == 200, res.get_json()
    data = res.get_json()
    assert data["user"]["id"] == "wrk_active_new"
    assert len(data["assigned_camps"]) == 1

    # When NO candidate has an assigned camp -> reject with clear 403 NO_ASSIGNED_CAMP
    fake_resp.json.return_value = [orphan_wrk]
    res_unassigned = client.post(
        "/api/auth/worker-login",
        json={"worker_name": "Jeya Suriya.M", "password": "1234"},
    )
    assert res_unassigned.status_code == 403
    assert res_unassigned.get_json()["code"] == "NO_ASSIGNED_CAMP"


def test_worker_can_toggle_and_save_screening_consent():
    """Ensure consent_given is permitted for Field Workers and #rev-consent-screening stays editable in frontend."""
    from backend.services.field_permissions import validate_field_worker_edits

    allowed, offending = validate_field_worker_edits({"person_name": "TANIA JAIN", "consent_given": 1})
    assert allowed is True
    assert offending == []

    js_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "js", "app.js")
    with open(js_path, "r", encoding="utf-8") as f:
        js_src = f.read()
    assert "'rev-consent-screening'" in js_src
    assert "base.personal_information.consent_screening = $('rev-consent-screening').checked ? 'Yes' : 'No'" in js_src


def test_pg_camps_with_stats_includes_progress_pct_and_frontend_fallback(monkeypatch):
    """Ensure PostgresService.list_camps_with_stats returns progress_pct alongside percent_complete and frontend computes fallback cleanly."""
    from backend.services.postgres_service import PostgresService

    svc = PostgresService()
    monkeypatch.setattr(
        svc,
        "list_camps",
        lambda community_id=None: [
            {"id": "camp_1", "name": "Maharishi", "expected_records": 600, "date_str": None, "community_id": "comm_1"}
        ],
    )
    svc._pg_pool = None
    fake_rec_resp = MagicMock()
    fake_rec_resp.status_code = 200
    fake_rec_resp.json.return_value = [{"camp_id": "camp_1", "status": "approved"}] * 195
    monkeypatch.setattr(svc._session, "get", lambda *a, **kw: fake_rec_resp)

    enriched = svc.list_camps_with_stats(community_id="comm_1")
    assert len(enriched) == 1
    assert enriched[0]["percent_complete"] == 32.5
    assert enriched[0]["progress_pct"] == 32.5

    js_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "js", "app.js")
    with open(js_path, "r", encoding="utf-8") as f:
        js_src = f.read()
    assert "function _computeCampProgressPct(" in js_src
    assert "_computeCampProgressPct(activeCamp)" in js_src


def test_review_attributes_editable_for_worker_and_admin():
    """Ensure verification/review attributes are not disabled in frontend for workers or admins."""
    js_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "js", "app.js")
    with open(js_path, "r", encoding="utf-8") as f:
        js_src = f.read()
    assert "const isReadOnly = isFieldWorker && !isIdentity;" not in js_src
    assert "cursor = 'not-allowed'" not in js_src


def test_paediatric_excel_highlighting_ignores_n_circled_n_and_negated_phrases_while_keeping_abnormal_bmi():
    """Ensure normal N / N (circled) / negated phrases / '- are not red while abnormal BMI remains red."""
    from backend.services.record_service import RecordService

    fn = RecordService._is_paediatric_field_abnormal
    assert fn("vital_signs_details", "N", {}, {}) is False
    assert fn("gait_details", "N", {}, {}) is False
    assert fn("gait_details", "N (circled)", {}, {}) is False
    assert fn("sys_skin", "Normal, no active dermatological lesions (NAD)", {}, {}) is False
    assert fn("specialist_referred_to", "'-", {}, {}) is False
    assert fn("sys_skin", "Eczema rash", {}, {}) is True
    assert fn("specialist_referred_to", "Dentist", {}, {}) is True
    assert fn("bmi", "13.8", {"age": 9, "gender": "Female"}, {}) is True


def test_clinical_date_year_bounds_and_zero_age_preservation():
    """Ensure out-of-range OCR dates like 0002-12-01 are rejected and age=0 is preserved."""
    from backend.services.paediatric_screening import parse_clinical_date, classify_paediatric
    from backend.services.postgres_service import _coerce_iso_date

    assert parse_clinical_date("0002-12-01") is None
    assert _coerce_iso_date("0002-12-01") is None
    assert _coerce_iso_date("2016-05-14") == "2016-05-14"

    res = classify_paediatric({"age": 0, "gender": "Male"})
    assert res["is_paediatric"] is True


def test_analytics_paediatric_bp_stage_and_xml_escape_and_system_exam():
    """Ensure analytics matches Stage 1 HTN/Elevated BP, handles system_examination, and escapes &/< in PDF."""
    from backend.services.analytics_service import (
        compute_camp_analytics_from_rows,
        generate_analytics_pdf_report,
    )

    stats = compute_camp_analytics_from_rows([
        {
            "status": "reviewed",
            "age": 8,
            "gender": "Male",
            "blood_pressure": "110/70",
            "height": "125",
            "weight": "25",
            "structured_record": {
                "system_examination": {
                    "otoscope_right_ear": {"value": "Wax"},
                    "otoscope_left_ear": {"value": "Normal"},
                }
            },
        }
    ], camp_id="camp_x")
    assert stats["abnormal_bp_count"] == 1
    assert stats["ear_screening"]["abnormal"] == 1

    pdf_bytes = generate_analytics_pdf_report(stats, camp_name="St. Mary's & Girls <High> School")
    assert pdf_bytes.startswith(b"%PDF-")


def test_export_audit_mapping_and_pg_list_records_pagination(monkeypatch, tmp_path):
    """Ensure export_audit_log maps export_type & camp_default, and PostgresService.list_records paginates >1000."""
    from backend import database
    from backend.services.postgres_service import PostgresService
    from backend.services import supabase_service as sup_mod

    monkeypatch.setenv("DATABASE_BACKEND", "postgresql")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["payload"] = json
        resp = MagicMock()
        resp.status_code = 201
        resp.text = ""
        return resp

    monkeypatch.setattr(sup_mod.supabase_service, "url", "https://example.supabase.co")
    monkeypatch.setattr(sup_mod.supabase_service, "is_configured", lambda: True)
    monkeypatch.setattr(sup_mod.supabase_service, "_headers", lambda: {})
    monkeypatch.setattr(sup_mod.supabase_service._session, "post", fake_post)

    ok, err = database.log_export_audit(
        community_id="comm_1",
        user_id="doc_123",
        export_type="comprehensive_excel",
        export_scope={},
        row_count=5,
        camp_id="camp_default",
        db_path=str(tmp_path / "unused.db"),
    )
    assert ok is True and err is None
    assert captured["payload"]["export_type"] == "community_excel"
    assert captured["payload"]["camp_id"] is None

    svc = PostgresService(url="https://example.supabase.co", key="service-key")
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        if "offset=0" in url:
            resp.json.return_value = [{"id": f"r_{i}"} for i in range(1000)]
        else:
            resp.json.return_value = [{"id": f"r_{i}"} for i in range(1000, 1205)]
        return resp

    monkeypatch.setattr(svc._session, "get", fake_get)
    rows = svc.list_records(community_id="comm_1", limit=1500)
    assert len(rows) == 1205
    assert len(calls) == 2


def test_app_pg_reconcile_usage_ledger_and_bad_limit(monkeypatch, tmp_path):
    """Ensure PG reconcile maps RPC decision, usage/ledger wires PG, and invalid limit returns 400."""
    from backend import app as app_module
    from backend.services.auth_service import create_access_token
    from backend.services import postgres_service as pg_mod

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("JWT_SECRET", "e2e-audit-secret-key-at-least-32-bytes")
    monkeypatch.setenv("DATABASE_BACKEND", "postgresql")
    monkeypatch.setattr(pg_mod.postgres_service, "assert_healthy", lambda: None)

    app = app_module.create_app(db_path=str(tmp_path / "pg.db"), database_backend="postgresql")
    app.config["TESTING"] = True
    app.config["SUPABASE_ENABLED"] = True
    client = app.test_client()

    tok = create_access_token(user_id="doc_adm1", role="community_admin", org_id="comm_t1", email="adm@t1.org")
    monkeypatch.setattr(pg_mod.postgres_service, "get_doctor_by_email_or_auth", lambda x: {"id": "doc_adm1", "community_id": "comm_t1", "community_role": "community_admin"})
    monkeypatch.setattr(pg_mod.postgres_service, "resolve_billing_org", lambda cid: "org_t1")
    monkeypatch.setattr(app.supabase_service, "get_user_communities", lambda uid: [{"community_id": "comm_t1", "role": "community_admin", "status": "active"}])

    reconcile_calls = []
    monkeypatch.setattr(
        pg_mod.postgres_service,
        "reconcile_held_reservation",
        lambda **kw: reconcile_calls.append(kw) or "bill_settled_no_record",
    )
    r_rec = client.post(
        "/api/admin/reconcile-reservation",
        json={"reservation_id": "res_1", "community_id": "comm_t1", "decision": "settle"},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert r_rec.status_code == 200
    assert r_rec.get_json()["decision"] == "settle"
    assert reconcile_calls[0]["decision"] == "bill_settled_no_record"
    assert reconcile_calls[0]["evidence_ref"] == "admin_reconcile:res_1"

    monkeypatch.setattr(
        pg_mod.postgres_service,
        "get_usage_ledger",
        lambda org_id, limit=50, offset=0: [{"id": "led_1", "org_id": org_id, "action": "reserve"}],
    )
    r_led = client.get("/api/usage/ledger?page=1&limit=10", headers={"Authorization": f"Bearer {tok}"})
    assert r_led.status_code == 200
    assert len(r_led.get_json()["entries"]) == 1

    r_bad = client.get("/api/records?limit=notanumber", headers={"Authorization": f"Bearer {tok}"})
    assert r_bad.status_code == 400


def test_csv_export_filters_record_ids_and_resolves_doctor_names(monkeypatch, tmp_path):
    """Ensure generate_csv_export respects record_ids and maps doctor IDs to full names."""
    from backend import database
    from backend.services.record_service import RecordService

    db_file = str(tmp_path / "csv_test.db")
    database.init_db(db_file)
    database.get_or_create_doctor(email="asha@clinic.org", full_name="Dr. Asha", auth_id="wrk_asha", db_path=db_file)
    camp = database.create_camp("School Camp", 10, camp_id="cmp_1", target_group="paediatric", db_path=db_file)
    database.insert_record({"id": "rec_1", "camp_id": camp["id"], "person_name": "Child A", "scanned_by": "wrk_asha", "reviewed_by": "wrk_asha"}, db_path=db_file)
    database.insert_record({"id": "rec_2", "camp_id": camp["id"], "person_name": "Child B", "scanned_by": "wrk_asha"}, db_path=db_file)

    csv_text = RecordService(db_file).generate_csv_export(camp_id=camp["id"], record_ids=["rec_1"])
    assert "Child A" in csv_text
    assert "Child B" not in csv_text
    assert "Dr. Asha" in csv_text


def test_frontend_sw_and_mobile_integrity_contracts():
    """Ensure frontend v95 contracts, toast export, no stale loadData, SW 206 guard, and RN single onFileDownload."""
    base = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(base, "frontend", "js", "app.js"), "r", encoding="utf-8") as f:
        app_js = f.read()
    with open(os.path.join(base, "frontend", "sw.js"), "r", encoding="utf-8") as f:
        sw_js = f.read()
    with open(os.path.join(base, "mobile", "App.js"), "r", encoding="utf-8") as f:
        mob_js = f.read()

    assert "loadData(" not in app_js
    assert "\n  toast,\n" in app_js
    assert "yr >= 1900 && yr <= maxYr" in app_js
    assert "response.status !== 206" in sw_js
    assert "CACHE_VERSION = 'ink2i-v20261203_v95'" in sw_js
    assert mob_js.count("onFileDownload={") == 1


def test_camp_post_defaults_paediatric_and_put_handles_bad_expected_records(tmp_path):
    """Ensure POST /api/camps defaults to paediatric and PUT /api/camps ignores invalid expected_records."""
    from backend.app import create_app
    from backend import database
    from backend.services.auth_service import create_access_token

    db_file = str(tmp_path / "camp_defaults.db")
    app = create_app(db_path=db_file)
    app.config["TESTING"] = True
    database.get_or_create_doctor(
        email="admin_camp@test.org",
        full_name="Dr Admin",
        auth_id="doc_admin_camp",
        community_id="comm_camp_test",
        community_role="community_admin",
        db_path=db_file,
    )
    tok = create_access_token(
        user_id="doc_admin_camp",
        role="community_admin",
        org_id="comm_camp_test",
        email="admin_camp@test.org",
    )
    with app.test_client() as client:
        res_create = client.post(
            "/api/camps",
            headers={"Authorization": f"Bearer {tok}"},
            json={"name": "Default Paed School Camp", "expected_records": 75, "community_id": "comm_camp_test"},
        )
        assert res_create.status_code == 201
        created = res_create.get_json()
        assert created["target_group"] == "paediatric"

        res_put = client.put(
            f"/api/camps/{created['id']}",
            headers={"Authorization": f"Bearer {tok}"},
            json={"name": "Default Paed School Camp", "expected_records": "not-a-number"},
        )
        assert res_put.status_code == 200
        assert res_put.get_json()["expected_records"] == 75









