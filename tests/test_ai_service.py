"""Unit tests for Claude Vision AI service abstraction and error handling."""

import os
import io
import pytest
from unittest.mock import patch, MagicMock
from PIL import Image
from backend.services.claude_service import ClaudeService, DEFAULT_CLAUDE_MODEL


def _valid_test_image_bytes():
    buf = io.BytesIO()
    img = Image.new("RGB", (100, 100), color=(255, 255, 255))
    img.save(buf, format="JPEG")
    return buf.getvalue()


def test_claude_service_unconfigured():
    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
        service = ClaudeService(api_key="")
        assert not service.is_configured()
        res = service.extract_from_images(b"fake_p1", "image/jpeg", b"fake_p2", "image/jpeg")
        assert res["success"] is False
        assert res["code"] == "AI_NOT_CONFIGURED"
        assert res["manual_entry_allowed"] is True


def test_claude_service_configured_flag():
    service = ClaudeService(api_key="sk-ant-test-12345678901234567890")
    assert service.is_configured()


def test_claude_service_default_model_and_override():
    service = ClaudeService(api_key="sk-ant-test-12345678901234567890")
    assert DEFAULT_CLAUDE_MODEL in service.provider_name()

    custom_service = ClaudeService(api_key="sk-ant-test-12345678901234567890", model="claude-3-7-sonnet-20250219")
    assert "claude-3-7-sonnet-20250219" in custom_service.provider_name()


@patch("requests.post")
def test_claude_service_auth_error(mock_post):
    mock_resp = MagicMock()
    mock_resp.status_code = 401
    mock_resp.text = "Invalid API key"
    mock_post.return_value = mock_resp

    service = ClaudeService(api_key="sk-ant-invalid_key_testing")
    img = _valid_test_image_bytes()
    res = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")
    assert res["success"] is False
    assert res["code"] == "AUTH_ERROR"
    assert res["manual_entry_allowed"] is True


@patch("requests.post")
def test_claude_service_successful_extraction(mock_post):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "content": [
            {
                "type": "text",
                "text": '{"person_name": "Rohan M", "age": "42", "gender": "Male", "height": "168 cm", "weight": "68 kg", "blood_pressure": "118/78", "examination_details": "Normal", "referral_details": null, "missing_fields": [], "uncertain_fields": [], "extraction_notes": "Clean scan"}'
            }
        ],
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 400
        }
    }
    mock_post.return_value = mock_resp

    service = ClaudeService(api_key="sk-ant-valid_testing_key")
    img = _valid_test_image_bytes()
    res = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")
    assert res["success"] is True
    assert res["data"]["person_name"] == "Rohan M"
    assert res["data"]["age"] == "42"
    assert res["data"]["gender"] == "Male"

    # Verify Anthropic request headers and payload structure
    assert mock_post.called
    call_args, call_kwargs = mock_post.call_args
    headers = call_kwargs.get("headers", {})
    payload = call_kwargs.get("json", {})
    assert headers.get("x-api-key") == "sk-ant-valid_testing_key"
    assert headers.get("anthropic-version") == "2023-06-01"
    assert payload.get("model") == DEFAULT_CLAUDE_MODEL
    messages = payload.get("messages", [])
    assert len(messages) == 1
    content_blocks = messages[0].get("content", [])
    assert any(b.get("type") == "image" for b in content_blocks)
    assert any(b.get("type") == "text" for b in content_blocks)


@patch("backend.services.unified_pipeline.requests.post")
def test_claude_service_parses_preamble_and_fenced_json(mock_post):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "content": [
            {
                "type": "text",
                "text": (
                    "Here are the extracted fields:\n"
                    "```json\n"
                    '{"person_name": ["Aarav K", 0.96], "age": ["11", 0.94], "gender": ["Male", 0.99],}\n'
                    "```\n"
                    "Please review carefully."
                ),
            }
        ],
        "usage": {"input_tokens": 100, "output_tokens": 50},
    }
    mock_post.return_value = mock_resp

    service = ClaudeService(api_key="sk-ant-valid_testing_key")
    img = _valid_test_image_bytes()
    res = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")
    assert res["success"] is True
    assert res["data"]["person_name"] == "Aarav K"
    assert res["data"]["age"] == "11"
    assert res["data"]["gender"] == "Male"


@patch("backend.services.unified_pipeline.requests.post")
def test_claude_service_rejects_unparseable_output_instead_of_blank_success(mock_post):
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "content": [{"type": "text", "text": "Sorry, I could not read this form."}],
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
    mock_post.return_value = mock_resp

    service = ClaudeService(api_key="sk-ant-valid_testing_key")
    img = _valid_test_image_bytes()
    res = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")
    assert res["success"] is False
    assert res["code"] == "EXTRACTION_PARSE_FAILED"
    assert mock_post.call_count == 2


@patch("backend.services.unified_pipeline.requests.post")
def test_claude_service_uses_ephemeral_prompt_cache_and_parses_cache_billing(mock_post):
    """Prompt lives in cacheable system block and cache write (1.25x) / read (0.10x) billing is exact."""
    import json
    from backend.services.ai_service import PAEDIATRIC_EXTRACTION_PROMPT
    from backend.services.unified_pipeline import build_ai_cost_summary

    json_body = json.dumps({
        "person_name": ["Aarav K", 0.96],
        "dob": ["10/04/2014", 0.95],
        "age": ["11", 0.94],
        "gender": ["Male", 0.99],
        "height": ["140", 0.95],
        "weight": ["35", 0.95],
        "blood_pressure": ["108/70", 0.95],
    })
    resp_miss = MagicMock(status_code=200)
    resp_miss.json.return_value = {
        "content": [{"type": "text", "text": json_body}],
        "usage": {
            "input_tokens": 7200,
            "cache_creation_input_tokens": 4700,
            "cache_read_input_tokens": 0,
            "output_tokens": 1300,
        },
    }
    resp_hit = MagicMock(status_code=200)
    resp_hit.json.return_value = {
        "content": [{"type": "text", "text": json_body}],
        "usage": {
            "input_tokens": 7200,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 4700,
            "output_tokens": 1300,
        },
    }
    mock_post.side_effect = [resp_miss, resp_hit]

    service = ClaudeService(api_key="sk-ant-valid_testing_key")
    service.usd_inr = 97.0
    img = _valid_test_image_bytes()

    r1 = service.extract_from_images(img, "image/jpeg", img, "image/jpeg", prompt=PAEDIATRIC_EXTRACTION_PROMPT)
    r2 = service.extract_from_images(img, "image/jpeg", img, "image/jpeg", prompt=PAEDIATRIC_EXTRACTION_PROMPT)

    assert r1["success"] is True and r2["success"] is True

    # Verify top-level system prompt block carries ephemeral cache_control breakpoint
    sent_payload = mock_post.call_args_list[0].kwargs["json"]
    assert isinstance(sent_payload.get("system"), list)
    assert sent_payload["system"][0]["text"] == PAEDIATRIC_EXTRACTION_PROMPT
    assert sent_payload["system"][0]["cache_control"] == {"type": "ephemeral"}

    # Exact billing math ($3/1M in, $15/1M out, INR 97/USD)
    # Call 1 (cache write 1.25x): (7200 + 1.25*4700)*3e-6*97 + 1300*15e-6*97 = 5.6963
    expected_miss = round(((7200 + 1.25 * 4700) * 3.0 + 1300 * 15.0) / 1_000_000.0 * 97.0, 4)
    # Call 2 (cache read 0.10x): (7200 + 0.10*4700)*3e-6*97 + 1300*15e-6*97 = 4.1235 (~₹4.12)
    expected_hit = round(((7200 + 0.10 * 4700) * 3.0 + 1300 * 15.0) / 1_000_000.0 * 97.0, 4)
    assert r1["usage"]["cost_rs"] == expected_miss
    assert r1["usage"]["cache_creation_tokens"] == 4700
    assert r1["usage"]["cache_read_tokens"] == 0
    assert r2["usage"]["cost_rs"] == expected_hit
    assert r2["usage"]["cache_read_tokens"] == 4700
    assert r2["usage"]["tokens_in_uncached"] == 7200
    assert r2["usage"]["tokens_in"] == 11900

    # Admin telemetry card reflects cached pricing rather than uncached 1.0x
    summary = build_ai_cost_summary(
        total_records=2,
        usage_events=[
            {"record_id": "r1", **r1["usage"], "calls": r1["calls"]},
            {"record_id": "r2", **r2["usage"], "calls": r2["calls"]},
        ],
        usd_inr=97.0,
    )
    expected_avg = round((expected_miss + expected_hit) / 2.0, 2)
    assert summary["per_scan"]["cost_inr"] == expected_avg
    assert summary["per_scan"]["cache_read_tokens"] == 2350
    assert summary["per_scan"]["cache_hit_savings_inr"] > 0
    assert summary["totals"]["cost_inr"] == round(expected_miss + expected_hit, 2)


@patch("backend.services.unified_pipeline.requests.post")
def test_blank_omitted_keys_vs_illegible_null_confidence(mock_post):
    """Omitted blank keys never flag uncertain/escalate, required omitted keys hit missing_fields,
    while [null, 0.3] illegible marks DO trigger uncertain_fields and fallback escalation."""
    import json

    # Case A: Clean form with blank optional & omitted blood_pressure/age -> NO escalation, required missing_fields intact
    omitted_payload = {
        "person_name": ["Rohan M", 0.98],
        "dob": ["12/05/2015", 0.96],
        "gender": ["Male", 0.99],
        "height": ["140", 0.95],
        "weight": ["34", 0.95],
        # age, blood_pressure, otoscope_right_ear, hair_d intentionally omitted
    }
    resp_omitted = MagicMock(status_code=200)
    resp_omitted.json.return_value = {
        "content": [{"type": "text", "text": json.dumps(omitted_payload)}],
        "usage": {"input_tokens": 7000, "cache_read_input_tokens": 4700, "output_tokens": 600},
    }
    mock_post.return_value = resp_omitted

    service = ClaudeService(
        api_key="sk-ant-valid_testing_key",
        model="claude-sonnet-primary",
        fallback_model="claude-sonnet-fallback",
    )
    img = _valid_test_image_bytes()
    res_omitted = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")

    assert res_omitted["success"] is True
    assert len(res_omitted["calls"]) == 1  # Never escalated on omitted blanks
    assert "otoscope_right_ear" not in res_omitted["uncertain_fields"]
    assert "blood_pressure" not in res_omitted["uncertain_fields"]
    assert "blood_pressure" in res_omitted["missing_fields"]
    assert "age" in res_omitted["missing_fields"]

    # Case B: Illegible blood_pressure [null, 0.3] -> MUST flag uncertain_fields and trigger escalation
    illegible_payload = {
        **omitted_payload,
        "age": ["11", 0.96],
        "blood_pressure": [None, 0.3],
    }
    recovered_payload = {
        **omitted_payload,
        "age": ["11", 0.96],
        "blood_pressure": ["110/72", 0.92],
    }
    r_p1 = MagicMock(status_code=200)
    r_p1.json.return_value = {
        "content": [{"type": "text", "text": json.dumps(illegible_payload)}],
        "usage": {"input_tokens": 7000, "cache_read_input_tokens": 4700, "output_tokens": 620},
    }
    r_fb = MagicMock(status_code=200)
    r_fb.json.return_value = {
        "content": [{"type": "text", "text": json.dumps(recovered_payload)}],
        "usage": {"input_tokens": 7000, "cache_read_input_tokens": 4700, "output_tokens": 640},
    }
    mock_post.reset_mock()
    mock_post.side_effect = [r_p1, r_fb]

    # Check pre-escalation sanitization triggers uncertain_fields + _should_escalate on [null, 0.3]
    from backend.services.ai_service import validate_and_sanitize_extraction
    sanitized_p1 = validate_and_sanitize_extraction(json.dumps(illegible_payload))
    assert "blood_pressure" in sanitized_p1["uncertain_fields"]
    should_esc, esc_reason = service._should_escalate(sanitized_p1)
    assert should_esc is True
    assert "bp" in esc_reason

    sanitized_dict = validate_and_sanitize_extraction(illegible_payload)
    assert "blood_pressure" in sanitized_dict["uncertain_fields"]
    should_esc_dict, _ = service._should_escalate(sanitized_dict)
    assert should_esc_dict is True

    res_esc = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")
    assert res_esc["success"] is True
    assert len(res_esc["calls"]) == 2
    assert res_esc["data"]["escalated"] is True
    assert res_esc["data"]["blood_pressure"] == "110/72 mmHg"


@patch("backend.services.unified_pipeline.requests.post")
def test_single_page_retake_sends_only_changed_image_and_hits_hash_cache(mock_post, tmp_path):
    """Exact repeat hits 24h hash cache (0 AI calls); retaking only Page 2 sends only Page 2 and preserves Page 1."""
    import json
    from PIL import ImageDraw
    from backend import database
    from backend.services.ai_service import extract as ai_extract

    def _doc_img(label: str) -> bytes:
        im = Image.new("RGB", (400, 500), color=(255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.text((20, 460), label, fill=(0, 0, 0))
        b = io.BytesIO()
        im.save(b, format="JPEG")
        return b.getvalue()

    db_file = str(tmp_path / "test_retake.db")
    database.init_db(db_file)
    camp = database.create_camp("School Camp", 100, target_group="paediatric", db_path=db_file)

    p1_bytes = _doc_img("ASF-D&A-PCS-9.3/07/25 Paediatric")
    p2_bytes_orig = _doc_img("ASF-D&A-PCS-9.7/07/26 Health Assessment")
    p2_bytes_retake = _doc_img("ASF-D&A-PCS-9.7/07/26 Health Assessment Clear")

    call1_json = {
        "person_name": ["Lathika S", 0.98],
        "dob": ["12/05/2016", 0.96],
        "age": ["10", 0.95],
        "gender": ["Female", 0.99],
        "school_name": ["Maharishi Vidya Mandir", 0.96],
        "known_allergies": ["Peanuts", 0.92],
        "height": ["135", 0.90],
        "weight": ["32", 0.90],
        "blood_pressure": ["100/64", 0.88],
    }
    call3_page2_only_json = {
        "height": ["136.5", 0.97],
        "weight": ["33.0", 0.97],
        "blood_pressure": ["104/66", 0.96],
        "otoscope_right_ear": ["Normal", 0.95],
    }
    r1 = MagicMock(status_code=200)
    r1.json.return_value = {
        "content": [{"type": "text", "text": json.dumps(call1_json)}],
        "usage": {"input_tokens": 7000, "cache_creation_input_tokens": 4700, "output_tokens": 900},
    }
    r3 = MagicMock(status_code=200)
    r3.json.return_value = {
        "content": [{"type": "text", "text": json.dumps(call3_page2_only_json)}],
        "usage": {"input_tokens": 3500, "cache_read_input_tokens": 4700, "output_tokens": 420},
    }
    mock_post.side_effect = [r1, r3]

    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-valid_testing_key_123"}):
        # 1. Initial 2-page extraction
        res1 = ai_extract(p1_bytes, p2_bytes_orig, camp_id=camp["id"], record_id="rec_lat_1", db_path=db_file)
        assert res1["success"] is True
        assert mock_post.call_count == 1
        blocks1 = mock_post.call_args_list[0].kwargs["json"]["messages"][0]["content"]
        assert sum(1 for b in blocks1 if b.get("type") == "image") == 2

        # 2. Identical resubmit within 24h -> 0 AI calls, 0 cost
        res2 = ai_extract(p1_bytes, p2_bytes_orig, camp_id=camp["id"], record_id="rec_lat_1", db_path=db_file)
        assert res2["success"] is True
        assert res2.get("cached") is True
        assert mock_post.call_count == 1
        assert res2["usage"]["cost_rs"] == 0.0

        # 3. Retake Page 2 ONLY (p1_bytes unchanged, p2_bytes_retake new) -> sends ONLY 1 image + preserves Page 1!
        res3 = ai_extract(p1_bytes, p2_bytes_retake, camp_id=camp["id"], record_id="rec_lat_1", db_path=db_file)
        assert res3["success"] is True
        assert mock_post.call_count == 2
        assert res3.get("single_page_retake") == 2
        blocks3 = mock_post.call_args_list[1].kwargs["json"]["messages"][0]["content"]
        assert sum(1 for b in blocks3 if b.get("type") == "image") == 1
        # Page 1 preserved cleanly
        assert res3["data"]["person_name"] == "Lathika S"
        assert res3["normalized_fields"]["known_allergies"]["normalized_value"] == "Peanuts"
        # Page 2 updated cleanly
        assert res3["normalized_fields"]["height"]["normalized_value"] == "136.5"
        assert res3["normalized_fields"]["blood_pressure"]["normalized_value"] == "104/66"
        assert res3["normalized_fields"]["otoscope_right_ear"]["normalized_value"] == "Normal examination"


@patch("backend.services.unified_pipeline.requests.post")
def test_retry_after_529_jittered_backoff_and_dispatch_pacing(mock_post):
    """429 Retry-After + 529 overloaded retry with jitter, preserve status_code on exhaustion, and pace dispatch."""
    import json
    import threading
    from backend.services.unified_pipeline import _pace_anthropic_dispatch, _compute_retry_delay

    r_429 = MagicMock(status_code=429, text="Rate limited", headers={"Retry-After": "1.2"})
    r_529 = MagicMock(status_code=529, text="Overloaded", headers={})
    r_200 = MagicMock(status_code=200)
    r_200.json.return_value = {
        "content": [{"type": "text", "text": json.dumps({"person_name": ["Kavya R", 0.98], "age": ["11", 0.95]})}],
        "usage": {"input_tokens": 500, "output_tokens": 80},
    }
    mock_post.side_effect = [r_429, r_529, r_200]

    sleep_delays = []
    with patch("backend.services.unified_pipeline.time.sleep", side_effect=lambda s: sleep_delays.append(s)):
        service = ClaudeService(api_key="sk-ant-valid_testing_key_123")
        img = _valid_test_image_bytes()
        res = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")

    assert res["success"] is True
    assert res["data"]["person_name"] == "Kavya R"
    assert len(sleep_delays) == 2
    assert 1.2 <= sleep_delays[0] <= 2.0  # Retry-After: 1.2 + small jitter

    # Exhausted 429 preserves exact HTTP 429 status_code
    mock_post.side_effect = [r_429, r_429, r_429]
    with patch("backend.services.unified_pipeline.time.sleep"):
        service2 = ClaudeService(api_key="sk-ant-valid_testing_key_123")
        res_fail = service2.extract_from_images(img, "image/jpeg", img, "image/jpeg")
    assert res_fail["success"] is False
    assert res_fail["status_code"] == 429

    # Dispatch pacing spaces 3 simultaneous calls cleanly without serializing inside lock
    assert 0.25 <= _compute_retry_delay(r_429, 0) <= 2.0
    stamps = []
    stamp_lock = threading.Lock()

    def _hit():
        _pace_anthropic_dispatch(40)
        with stamp_lock:
            stamps.append(len(stamps))

    threads = [threading.Thread(target=_hit) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2)
    assert len(stamps) == 3


@patch("backend.services.unified_pipeline.requests.post")
def test_salvage_truncated_json_recovers_fields_without_second_call(mock_post):
    """Truncated JSON at max_tokens recovers valid fields locally for Rs.0 instead of firing a 2nd Vision call."""
    r_trunc = MagicMock(status_code=200)
    r_trunc.json.return_value = {
        "content": [{
            "type": "text",
            "text": '{"person_name":["Ananya P",0.97],"age":["11",0.95],"gender":["Female",0.99],"doctor_advice":["Drink plenty',
        }],
        "usage": {"input_tokens": 5000, "output_tokens": 120},
    }
    mock_post.return_value = r_trunc

    service = ClaudeService(api_key="sk-ant-valid_testing_key_123")
    img = _valid_test_image_bytes()
    res = service.extract_from_images(img, "image/jpeg", img, "image/jpeg")

    assert res["success"] is True
    assert mock_post.call_count == 1
    assert res["data"]["person_name"] == "Ananya P"
    assert res["data"]["age"] == "11"
    assert res["data"]["gender"] == "Female"


def test_blank_solid_page_guard_rejects_flat_image_before_ai(tmp_path):
    """Blank solid page is rejected locally for Rs.0 instead of sending to Claude Vision."""
    import io
    from PIL import Image, ImageDraw
    from backend.services.ai_service import _is_blank_solid_page, extract

    buf_blank = io.BytesIO()
    Image.new("RGB", (128, 128), (255, 255, 255)).save(buf_blank, format="JPEG", quality=90)
    blank_bytes = buf_blank.getvalue()

    buf_ink = io.BytesIO()
    im_ink = Image.new("RGB", (128, 128), (255, 255, 255))
    draw = ImageDraw.Draw(im_ink)
    draw.rectangle([15, 20, 110, 45], outline=(20, 20, 20), width=3)
    draw.line([15, 70, 105, 70], fill=(10, 10, 10), width=3)
    im_ink.save(buf_ink, format="JPEG", quality=90)
    ink_bytes = buf_ink.getvalue()

    assert _is_blank_solid_page(blank_bytes) is True
    assert _is_blank_solid_page(ink_bytes) is False

    res = extract(
        student_form_bytes=blank_bytes,
        health_assessment_bytes=ink_bytes,
        camp_id="camp_default",
        org_id="org_default",
        db_path=str(tmp_path / "blank_guard.db"),
    )
    assert res["success"] is False
    assert res["code"] == "BLANK_PAGE_DETECTED"
    assert res["http_status"] == 422


def test_storage_recovery_rehydrates_missing_local_file(monkeypatch, tmp_path):
    """If ephemeral local scan file vanishes on Render restart, /api/files/<id> recovers from Supabase Storage."""
    from backend import app as app_module
    from backend import database
    from backend.services.auth_service import create_access_token

    db_file = str(tmp_path / "storage_recovery.db")
    monkeypatch.setenv("DATABASE_BACKEND", "sqlite")
    monkeypatch.setenv("PRIVATE_UPLOAD_DIR", str(tmp_path / "uploads"))
    database.init_db(db_file)
    app = app_module.create_app(db_path=db_file, database_backend="sqlite")
    app.config["TESTING"] = True
    app.config["SUPABASE_ENABLED"] = True
    client = app.test_client()

    fid = database.save_private_file(
        org_id="comm_store",
        record_id="rec_store_1",
        file_type="scan_page1",
        filename="p1.jpg",
        data=b"\xff\xd8\xff\xe0initial-bytes",
        db_path=db_file,
    )
    frec = database.get_file_by_id(fid, db_path=db_file)
    os.remove(frec["storage_path"])
    assert not os.path.exists(frec["storage_path"])

    monkeypatch.setattr(app.supabase_service, "download_storage_image", lambda path: b"\xff\xd8\xff\xe0recovered-jpg")
    monkeypatch.setattr(app.supabase_service, "get_user_communities", lambda uid: [{"community_id": "comm_store", "role": "community_admin", "status": "active"}])
    tok = create_access_token(user_id="u_store_adm", role="community_admin", org_id="comm_store", email="adm@store.org")

    resp = client.get(f"/api/files/{fid}", headers={"Authorization": f"Bearer {tok}"})
    assert resp.status_code == 200
    assert resp.data == b"\xff\xd8\xff\xe0recovered-jpg"
