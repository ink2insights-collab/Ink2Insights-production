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






