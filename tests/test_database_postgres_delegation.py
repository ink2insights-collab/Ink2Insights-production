"""Focused tests for F-01 Stage 3: PostgreSQL Database Delegation."""

from unittest.mock import MagicMock
import pytest

from backend import database
from backend.services import postgres_service as pg_module
from backend.services.postgres_service import PostgresService


def _make_pg_svc():
    svc = PostgresService(url="https://example.supabase.co", key="test-service-key")
    svc._session = MagicMock()
    return svc


def _resp(status_code=200, json_data=None, text="", headers=None):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = json_data if json_data is not None else []
    r.text = text or ""
    r.headers = headers or {}
    return r


@pytest.fixture
def pg_mode(monkeypatch):
    svc = _make_pg_svc()
    monkeypatch.setenv("DATABASE_BACKEND", "postgresql")
    monkeypatch.setattr(pg_module, "postgres_service", svc)
    return svc


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    db_path = str(tmp_path / "test_stage3.db")
    database.init_db(db_path)
    return db_path


def test_list_records_delegates_to_postgres_with_worker_isolation(pg_mode):
    pg_mode._session.get.return_value = _resp(
        206,
        [
            {
                "id": "rec_1",
                "person_name": "Aarav",
                "camp_id": "cmp_1",
                "scanned_by": "usr_w1",
                "camps": {"name": "Camp Alpha"},
            }
        ],
        headers={"Content-Range": "0-0/1"},
    )

    res = database.list_records(
        camp_id="cmp_1",
        status="needs_review",
        scanned_by="usr_w1",
        page=1,
        limit=25,
        community_id="comm_1",
        db_path="unused.db",
    )

    assert res["total"] == 1
    assert len(res["records"]) == 1
    assert res["records"][0]["id"] == "rec_1"
    called_url = pg_mode._session.get.call_args.args[0]
    assert "camp_id=eq.cmp_1" in called_url
    assert "status=eq.needs_review" in called_url
    assert "scanned_by=eq.usr_w1" in called_url
    assert "community_id=eq.comm_1" in called_url


def test_update_reviewed_record_delegates_to_postgres(pg_mode):
    existing = {
        "id": "rec_1",
        "person_name": "Old Name",
        "age": 9,
        "status": "needs_review",
        "version": 1,
        "edit_history": [],
    }
    updated = {
        "id": "rec_1",
        "person_name": "New Name",
        "age": 9,
        "status": "reviewed",
        "reviewed_by": "doc_1",
        "version": 2,
        "edit_history": [{"field": "person_name", "old": "Old Name", "new": "New Name", "by": "doc_1"}],
    }
    pg_mode._session.get.side_effect = [
        _resp(200, [existing]),  # update_reviewed_record -> get_record_by_id
        _resp(200, []),          # paediatric_records lookup
        _resp(200, []),          # adult_records lookup
        _resp(200, [existing]),  # update_record -> get_record_by_id
        _resp(200, []),          # paediatric_records lookup
        _resp(200, []),          # adult_records lookup
        _resp(200, [updated]),   # update_record final fetch
        _resp(200, []),          # paediatric_records lookup
        _resp(200, []),          # adult_records lookup
    ]
    pg_mode._session.patch.return_value = _resp(200, [updated])

    res = database.update_reviewed_record(
        "rec_1",
        {"person_name": "New Name"},
        reviewer="doc_1",
        db_path="unused.db",
    )

    assert res["status"] == "reviewed"
    assert res["reviewed_by"] == "doc_1"
    assert res["version"] == 2
    patch_payload = pg_mode._session.patch.call_args.kwargs["json"]
    assert patch_payload["status"] == "reviewed"
    assert patch_payload["reviewed_by"] == "doc_1"
    assert patch_payload["version"] == 2
    assert len(patch_payload["edit_history"]) == 1
    assert patch_payload["edit_history"][0]["field"] == "person_name"


def test_approve_record_delegates_to_postgres(pg_mode):
    pg_mode._session.get.side_effect = [
        _resp(200, [{"id": "rec_1", "org_id": "org_1", "status": "needs_review", "version": 1}]),
        _resp(200, []),
        _resp(200, []),
        _resp(200, [{"id": "rec_1", "org_id": "org_1", "status": "needs_review", "version": 1}]),
        _resp(200, []),
        _resp(200, []),
        _resp(200, [{"id": "rec_1", "org_id": "org_1", "status": "reviewed", "version": 2}]),
        _resp(200, []),
        _resp(200, []),
    ]
    pg_mode._session.patch.return_value = _resp(200, [{"id": "rec_1", "status": "reviewed", "version": 2}])
    pg_mode._session.post.return_value = _resp(200, [{"ok": True, "record_json": {"id": "rec_1", "status": "approved", "version": 2}}])

    ok, rec, err = database.approve_record("rec_1", approved_by="admin_1", org_id="org_1", db_path="unused.db")
    assert ok is True
    assert err is None
    assert rec["status"] == "approved"


def test_record_audit_log_delegates_to_postgres(pg_mode):
    pg_mode._session.post.return_value = _resp(201, [{"id": "aud_123"}])
    audit_id = database.log_record_audit(
        record_id="rec_1",
        org_id="org_1",
        user_id="usr_1",
        user_role="community_admin",
        action="field_edit",
        field_name="person_name",
        old_value="A",
        new_value="B",
        db_path="unused.db",
    )
    assert audit_id.startswith("aud_")
    assert pg_mode._session.post.call_args.kwargs["json"]["id"] == audit_id

    pg_mode._session.get.return_value = _resp(
        200,
        [{"id": audit_id, "record_id": "rec_1", "action": "field_edit"}],
    )
    logs_singular = database.get_record_audit_log("rec_1", db_path="unused.db")
    logs_plural = database.get_record_audit_logs("rec_1", db_path="unused.db")
    assert len(logs_singular) == 1
    assert logs_singular[0]["id"] == audit_id
    assert logs_plural == logs_singular


def test_student_functions_delegate_to_postgres(pg_mode):
    pg_mode._session.get.side_effect = [
        _resp(200, [{"id": "stu_1", "full_name": "Old Student"}]),
        _resp(200, [{"id": "stu_1", "full_name": "Updated Student"}]),
        _resp(200, [{"id": "evt_1", "student_id": "stu_1", "camps": {"name": "School Camp"}}]),
    ]
    pg_mode._session.patch.return_value = _resp(200, [{"id": "stu_1", "full_name": "Updated Student"}])
    updated = database.update_student("stu_1", {"full_name": "Updated Student"}, db_path="unused.db")
    assert updated["full_name"] == "Updated Student"

    history = database.get_student_screening_history("stu_1", db_path="unused.db")
    assert len(history) == 1
    assert history[0]["id"] == "evt_1"


def test_join_camp_by_code_forwards_identity_and_verification(pg_mode):
    # Unverified user must be rejected via PostgresService (not bypassed)
    with pytest.raises(PermissionError, match="EMAIL_NOT_VERIFIED"):
        database.join_camp_by_code(
            "CAMP-123",
            "usr_w1",
            user_role="worker",
            user_community_id="comm_1",
            is_verified=False,
            db_path="unused.db",
        )

    # Verified worker with matching community succeeds and posts deployed columns
    pg_mode._session.get.side_effect = [
        _resp(200, [{"id": "cmp_1", "name": "Camp 1", "camp_code": "CAMP-123", "community_id": "comm_1", "is_archived": False}]),
        _resp(200, []),
    ]
    pg_mode._session.post.return_value = _resp(201, [{"id": "cm_1"}])

    res = database.join_camp_by_code(
        "CAMP-123",
        "usr_w1",
        user_role="worker",
        user_community_id="comm_1",
        is_verified=True,
        db_path="unused.db",
    )
    assert res["status"] == "JOINED"
    posted = pg_mode._session.post.call_args.kwargs["json"]
    assert posted["user_id"] == "usr_w1"
    assert posted["community_id"] == "comm_1"
    assert posted["is_active"] is True


def test_postgres_failure_propagates_without_sqlite_fallback(pg_mode, tmp_path):
    # Even with a valid SQLite file present, PG errors must propagate, never fall back.
    pg_mode._session.get.return_value = _resp(500, text="Internal Server Error")
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        database.list_records(db_path=str(tmp_path / "should_not_read.db"))


def test_non_empty_camp_analytics_parity_sqlite_vs_postgres(tmp_path, monkeypatch):
    # 1. Populate SQLite with a camp and two paediatric records
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    db_path = str(tmp_path / "parity.db")
    database.init_db(db_path)

    camp = database.create_camp("Parity Camp", 10, "2026-11-26", "City", db_path=db_path)
    camp_id = camp["id"]

    rec1 = database.insert_record(
        {
            "camp_id": camp_id,
            "person_name": "Child One",
            "age": 8,
            "gender": "Male",
            "form_type": "paediatric",
            "status": "reviewed",
            "blood_pressure": "100/65",
            "examination_details": "Vision 6/6, dental normal",
            "referral_details": "None",
            "triage": "green",
        },
        db_path=db_path,
    )
    rec2 = database.insert_record(
        {
            "camp_id": camp_id,
            "person_name": "Child Two",
            "age": 14,
            "gender": "Female",
            "form_type": "paediatric",
            "status": "needs_review",
            "blood_pressure": "145/95",
            "examination_details": "Vision 6/18 deficit, dental caries, conjunctival pallor",
            "referral_details": "Hospital ophthalmology",
            "triage": "red",
        },
        db_path=db_path,
    )

    sqlite_stats = database.get_camp_analytics(camp_id, db_path=db_path)

    # 2. Switch to PostgreSQL mode with the same two records mocked from PostgREST
    svc = _make_pg_svc()
    monkeypatch.setenv("DATABASE_BACKEND", "postgresql")
    monkeypatch.setattr(pg_module, "postgres_service", svc)

    pg_records = [
        {
            "status": "reviewed",
            "gender": "Male",
            "age": 8,
            "blood_pressure": "100/65",
            "examination_details": "Vision 6/6, dental normal",
            "referral_details": "None",
            "extraction_notes": "",
            "created_at": rec1["created_at"],
        },
        {
            "status": "needs_review",
            "gender": "Female",
            "age": 14,
            "blood_pressure": "145/95",
            "examination_details": "Vision 6/18 deficit, dental caries, conjunctival pallor",
            "referral_details": "Hospital ophthalmology",
            "extraction_notes": "",
            "created_at": rec2["created_at"],
        },
    ]
    svc._session.get.return_value = _resp(200, pg_records)

    pg_stats = database.get_camp_analytics(camp_id)

    assert pg_stats["camp_id"] == sqlite_stats["camp_id"]
    assert pg_stats["total_patients"] == sqlite_stats["total_patients"] == 2
    assert pg_stats["reviewed"] == sqlite_stats["reviewed"] == 1
    assert pg_stats["needs_review"] == sqlite_stats["needs_review"] == 1
    assert pg_stats["failed"] == sqlite_stats["failed"] == 0
    assert pg_stats["review_rate_pct"] == sqlite_stats["review_rate_pct"] == 50.0
    assert pg_stats["avg_age"] == sqlite_stats["avg_age"] == 11.0
    assert pg_stats["average_age"] == sqlite_stats["avg_age"]
    assert pg_stats["abnormal_bp_count"] == sqlite_stats["abnormal_bp_count"] == 1
    assert pg_stats["gender_distribution"] == sqlite_stats["gender_distribution"]
    assert pg_stats["age_distribution"] == sqlite_stats["age_distribution"]
    assert pg_stats["bp_classification"] == sqlite_stats["bp_classification"]
    assert pg_stats["bp_distribution"] == sqlite_stats["bp_classification"]
    assert pg_stats["vision_screening"] == sqlite_stats["vision_screening"]
    assert pg_stats["vision_stats"] == sqlite_stats["vision_screening"]
    assert pg_stats["dental_screening"] == sqlite_stats["dental_screening"]
    assert pg_stats["dental_stats"] == sqlite_stats["dental_screening"]
    assert pg_stats["pallor_indicators"] == sqlite_stats["pallor_indicators"]
    assert pg_stats["pallor_stats"] == sqlite_stats["pallor_indicators"]
    assert pg_stats["referral_breakdown"] == sqlite_stats["referral_breakdown"]
    assert pg_stats["referral_distribution"] == sqlite_stats["referral_breakdown"]
    assert pg_stats["daily_volume"] == sqlite_stats["daily_volume"]


def test_sqlite_mode_preserved_for_delegated_functions(sqlite_db, monkeypatch):
    # Ensure postgres_service is NOT called in SQLite mode
    mock_pg = MagicMock()
    monkeypatch.setattr(pg_module, "postgres_service", mock_pg)

    camp = database.create_camp("Local Camp", 10, "2026-11-26", "Town", db_path=sqlite_db)
    rec = database.insert_record(
        {"camp_id": camp["id"], "person_name": "Local Patient", "age": 10, "status": "needs_review"},
        db_path=sqlite_db,
    )

    listed = database.list_records(camp_id=camp["id"], db_path=sqlite_db)
    assert len(listed) == 1

    updated = database.update_reviewed_record(rec["id"], {"person_name": "Local Edited"}, reviewer="doc_local", db_path=sqlite_db)
    assert updated["status"] == "reviewed"
    assert updated["person_name"] == "Local Edited"

    ok, approved, err = database.approve_record(rec["id"], approved_by="admin_local", db_path=sqlite_db)
    assert ok is True
    assert err is None
    assert approved["status"] == "approved"

    aud_id = database.log_record_audit(
        rec["id"], "org_default", "admin_local", "community_admin", "approved", db_path=sqlite_db
    )
    assert aud_id
    logs = database.get_record_audit_log(rec["id"], db_path=sqlite_db)
    assert len(logs) >= 1

    analytics = database.get_camp_analytics(camp["id"], db_path=sqlite_db)
    assert analytics["total_patients"] == 1

    student = database.create_student({"full_name": "Stu One"}, db_path=sqlite_db)
    stu_up = database.update_student(student["id"], {"full_name": "Stu Two"}, db_path=sqlite_db)
    assert stu_up["full_name"] == "Stu Two"
    hist = database.get_student_screening_history(student["id"], db_path=sqlite_db)
    assert hist == []

    mock_pg.assert_not_called()
