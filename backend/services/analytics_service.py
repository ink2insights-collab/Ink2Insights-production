"""Shared Camp Analytics Aggregation Service (SQLite & PostgreSQL).

Computes paediatric-aware clinical telemetry (IAP BMI centiles, paediatric/adult BP staging,
Spinal Caliper ATR >= 5 deg, structured dental & vision screening, and referral breakdown)
with zero hardcoded fake fallback percentages.
"""

import json
import re
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape as _xml_escape

try:
    from .paediatric_screening import classify_paediatric
except ImportError:
    from services.paediatric_screening import classify_paediatric


def _extract_val(obj: Any) -> str:
    """Extract a scalar string from raw, list, or {value} structured field values."""
    if isinstance(obj, dict):
        obj = obj.get("value")
    elif isinstance(obj, (list, tuple)) and len(obj) > 0:
        obj = obj[0]
    if obj is None:
        return ""
    return str(obj).strip()


def _parse_structured_record(raw_sr: Any) -> Dict[str, Any]:
    if isinstance(raw_sr, dict):
        return raw_sr
    if isinstance(raw_sr, str) and raw_sr.strip():
        try:
            parsed = json.loads(raw_sr)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def compute_camp_analytics_from_rows(rows: List[Dict[str, Any]], camp_id: Optional[str] = None) -> Dict[str, Any]:
    """Compute aggregate analytics from normalized record rows."""
    total = len(rows)
    reviewed = sum(1 for r in rows if r.get("status") in ("reviewed", "approved"))
    needs_review = sum(1 for r in rows if r.get("status") == "needs_review")
    failed = sum(1 for r in rows if r.get("status") == "failed")

    gender_map = {"Male": 0, "Female": 0, "Other": 0}
    age_groups = {"0-18": 0, "19-35": 0, "36-55": 0, "56+": 0}
    valid_ages: List[int] = []

    bp_classes = {
        "Normal (<120/80)": 0,
        "Elevated (120-129/<80)": 0,
        "Stage 1 (130-139/80-89)": 0,
        "Stage 2 (>=140/>=90)": 0,
        "Unspecified": 0,
    }
    bmi_counts = {"underweight": 0, "normal": 0, "overweight": 0, "unspecified": 0}
    atr_flagged = 0
    atr_recorded = 0

    vision_stats = {"normal": 0, "refraction_deficit": 0, "cataract_suspect": 0}
    dental_stats = {"healthy": 0, "caries_identified": 0}
    dental_conditions = {
        "Caries": 0, "Calculus": 0, "Gingivitis": 0, "Plaque": 0, "Stains": 0,
        "Malocclusion": 0, "Mobile Teeth": 0, "Fractured Tooth": 0, "Fluorosis": 0, "Others": 0,
    }
    ear_stats = {
        "examined": 0, "normal": 0, "abnormal": 0, "unspecified": 0,
        "right_abnormal": 0, "left_abnormal": 0, "bilateral_abnormal": 0,
        "wax": 0, "ear_discharge": 0, "foreign_body": 0, "tm_perforation": 0, "other_findings": 0,
    }
    vitals_acc = {
        "height_vals": [], "weight_vals": [], "pulse_vals": [], "sys_vals": [], "dia_vals": [],
        "waist_recorded": 0, "pulse_abnormal": 0, "vital_signs_normal": 0, "vital_signs_abnormal": 0,
    }
    assessment_stats = {
        "gait_normal": 0, "gait_abnormal": 0,
        "nose_normal": 0, "nose_abnormal": 0,
        "throat_normal": 0, "throat_abnormal": 0,
        "skin_normal": 0, "skin_abnormal": 0,
        "hair_normal": 0, "hair_abnormal": 0,
        "other_systems_normal": 0, "other_systems_abnormal": 0,
        "overall_normal": 0, "overall_flagged": 0,
    }
    pallor_stats = {"normal": 0, "pallor_positive": 0}
    referral_counts = {
        "Cardiology": 0,
        "Ophthalmology": 0,
        "Dental": 0,
        "Orthopaedics": 0,
        "ENT": 0,
        "General Hospital": 0,
        "No Referral Required": 0,
    }
    daily_counts: Dict[str, int] = {}

    for r in rows:
        created = str(r.get("created_at") or "")
        d_str = created[:10] if len(created) >= 10 else "Recent"
        daily_counts[d_str] = daily_counts.get(d_str, 0) + 1

        # Gender
        g_raw = str(r.get("gender") or "").strip().lower()
        if g_raw in ("m", "male", "boy"):
            gender_map["Male"] += 1
        elif g_raw in ("f", "female", "girl"):
            gender_map["Female"] += 1
        elif g_raw:
            gender_map["Other"] += 1

        # Age
        age_val: Optional[int] = None
        raw_age = str(r.get("age") or "").strip()
        num_match = re.search(r"\d+", raw_age)
        if num_match:
            age_val = int(num_match.group(0))
            valid_ages.append(age_val)
            if age_val <= 18:
                age_groups["0-18"] += 1
            elif age_val <= 35:
                age_groups["19-35"] += 1
            elif age_val <= 55:
                age_groups["36-55"] += 1
            else:
                age_groups["56+"] += 1

        sr = _parse_structured_record(r.get("structured_record"))
        h_asmt = sr.get("health_assessment") if isinstance(sr.get("health_assessment"), dict) else {}
        sys_ex = (
            sr.get("systemic_examination")
            if isinstance(sr.get("systemic_examination"), dict) and sr.get("systemic_examination")
            else (sr.get("system_examination") if isinstance(sr.get("system_examination"), dict) else {})
        )
        paed_g = sr.get("paediatric_growth") if isinstance(sr.get("paediatric_growth"), dict) else {}
        den = sr.get("dental") if isinstance(sr.get("dental"), dict) else {}
        vis = sr.get("vision") if isinstance(sr.get("vision"), dict) else {}
        ref = sr.get("referral") if isinstance(sr.get("referral"), dict) else {}

        height_v = r.get("height") or _extract_val(h_asmt.get("height_cm"))
        weight_v = r.get("weight") or _extract_val(h_asmt.get("weight_kg"))
        bp_v = r.get("blood_pressure") or _extract_val(h_asmt.get("blood_pressure_mmhg"))
        pulse_v = r.get("pulse") or _extract_val(h_asmt.get("pulse_bpm"))
        waist_v = r.get("waist_circumference") or _extract_val(h_asmt.get("waist_circumference_cm"))
        atr_v = r.get("spinal_caliper_atr") or _extract_val(paed_g.get("atr_degrees")) or _extract_val(h_asmt.get("spinal_caliper_atr")) or _extract_val(h_asmt.get("atr_degrees"))

        # Vitals numeric & status accumulation
        hm = re.search(r"\d+(?:\.\d+)?", str(height_v or ""))
        if hm and float(hm.group(0)) > 20:
            vitals_acc["height_vals"].append(float(hm.group(0)))
        wm = re.search(r"\d+(?:\.\d+)?", str(weight_v or ""))
        if wm and float(wm.group(0)) > 1:
            vitals_acc["weight_vals"].append(float(wm.group(0)))
        pm = re.search(r"\d+", str(pulse_v or ""))
        if pm:
            pv = int(pm.group(0))
            if 20 <= pv <= 240:
                vitals_acc["pulse_vals"].append(pv)
                if pv < 55 or pv > 120:
                    vitals_acc["pulse_abnormal"] += 1
        if re.search(r"\d+(?:\.\d+)?", str(waist_v or "")):
            vitals_acc["waist_recorded"] += 1
        if "/" in str(bp_v or ""):
            bp_parts = str(bp_v).split("/")
            sm = re.search(r"\d+", bp_parts[0])
            dm = re.search(r"\d+", bp_parts[1]) if len(bp_parts) > 1 else None
            if sm and dm:
                vitals_acc["sys_vals"].append(int(sm.group(0)))
                vitals_acc["dia_vals"].append(int(dm.group(0)))
        vs_status = _extract_val(h_asmt.get("vital_signs_status") or sr.get("vital_signs_status")).lower()
        if vs_status in ("normal", "nad", "wnl"):
            vitals_acc["vital_signs_normal"] += 1
        elif vs_status:
            vitals_acc["vital_signs_abnormal"] += 1

        is_paed = bool(r.get("is_paediatric")) or (r.get("target_group") == "paediatric") or (age_val is not None and age_val <= 18)

        # Paediatric engine evaluation when applicable
        paed_res = classify_paediatric({
            "age": age_val,
            "gender": r.get("gender"),
            "height_cm": height_v,
            "weight_kg": weight_v,
            "bp": bp_v,
            "atr": atr_v,
            "dob": r.get("dob") or _extract_val((sr.get("personal_information") or {}).get("dob")),
            "exam_date": _extract_val(h_asmt.get("examination_date") or h_asmt.get("exam_date")),
        })

        # 1. BP classification (paediatric stage when available, else adult thresholds)
        bp_classified = False
        pbp = paed_res.get("paediatric_bp_classification") or {}
        pbp_stage = pbp.get("stage")
        if is_paed and pbp_stage in (
            "Normal", "Elevated", "Elevated BP",
            "Stage-1-HTN", "Stage 1 HTN",
            "Stage-2-HTN", "Stage 2 HTN",
        ):
            if pbp_stage == "Normal":
                bp_classes["Normal (<120/80)"] += 1
            elif pbp_stage in ("Elevated", "Elevated BP"):
                bp_classes["Elevated (120-129/<80)"] += 1
            elif pbp_stage in ("Stage-1-HTN", "Stage 1 HTN"):
                bp_classes["Stage 1 (130-139/80-89)"] += 1
            elif pbp_stage in ("Stage-2-HTN", "Stage 2 HTN"):
                bp_classes["Stage 2 (>=140/>=90)"] += 1
            bp_classified = True
        if not bp_classified and "/" in str(bp_v or ""):
            parts = str(bp_v).split("/")
            sys_m = re.search(r"\d+", parts[0])
            dia_m = re.search(r"\d+", parts[1]) if len(parts) > 1 else None
            if sys_m and dia_m:
                sys_val, dia_val = int(sys_m.group(0)), int(dia_m.group(0))
                if sys_val >= 140 or dia_val >= 90:
                    bp_classes["Stage 2 (>=140/>=90)"] += 1
                elif sys_val >= 130 or dia_val >= 80:
                    bp_classes["Stage 1 (130-139/80-89)"] += 1
                elif sys_val >= 120 and dia_val < 80:
                    bp_classes["Elevated (120-129/<80)"] += 1
                else:
                    bp_classes["Normal (<120/80)"] += 1
                bp_classified = True
        if not bp_classified:
            bp_classes["Unspecified"] += 1

        # 2. BMI classification
        pbmi = paed_res.get("paediatric_bmi_classification") or {}
        calc_bmi = paed_res.get("paediatric_calculated_bmi")
        if calc_bmi is None:
            raw_bmi = _extract_val(h_asmt.get("bmi"))
            bmi_m = re.search(r"\d+(?:\.\d+)?", raw_bmi)
            if bmi_m:
                calc_bmi = float(bmi_m.group(0))
        if is_paed and pbmi.get("category") and pbmi.get("category") != "Unknown":
            cat = pbmi["category"]
            if cat in ("Severely Thin", "Moderately Thin"):
                bmi_counts["underweight"] += 1
            elif cat in ("Overweight", "Obese"):
                bmi_counts["overweight"] += 1
            elif cat in ("Normal", "Healthy"):
                bmi_counts["normal"] += 1
            else:
                bmi_counts["unspecified"] += 1
        elif calc_bmi is not None and calc_bmi > 0:
            if calc_bmi < 18.5:
                bmi_counts["underweight"] += 1
            elif calc_bmi < 25.0:
                bmi_counts["normal"] += 1
            else:
                bmi_counts["overweight"] += 1
        else:
            bmi_counts["unspecified"] += 1

        # 3. ATR >= 5 degrees
        atr_cls = paed_res.get("atr_classification") or {}
        if atr_cls.get("atr_value") is not None:
            atr_recorded += 1
            if atr_cls.get("alert_triggered"):
                atr_flagged += 1

        # 4. Vision, Dental, Pallor & Referrals
        exam_text = (str(r.get("examination_details") or "") + " " + str(r.get("extraction_notes") or "")).lower()
        ref_text = (_extract_val(ref.get("specialist_referred_to")) + " " + str(r.get("referral_details") or "")).lower()

        va_r = _extract_val(vis.get("distant_vision_right") or vis.get("right_eye")).upper()
        va_l = _extract_val(vis.get("distant_vision_left") or vis.get("left_eye")).upper()
        abn_va_tokens = ("6/9", "6/12", "6/18", "6/24", "6/36", "6/60", "CF", "HM", "PL", "DEFECTIVE", "REDUCED")
        has_structured_va = bool(va_r or va_l)
        has_abn_va = any(t in va_r or t in va_l for t in abn_va_tokens)
        has_eye_referral = any(w in ref_text for w in ("ophthalm", "refraction", "cataract", "spectacles", "eye"))

        if "cataract" in exam_text or "cataract" in ref_text:
            vision_stats["cataract_suspect"] += 1
        elif has_abn_va or (not has_structured_va and has_eye_referral):
            vision_stats["refraction_deficit"] += 1
        else:
            vision_stats["normal"] += 1

        dental_st = _extract_val(den.get("normal") or den.get("dental_status") or r.get("dental_status")).lower()
        dental_abn = _extract_val(den.get("abnormality") or den.get("dental_abnormality") or r.get("dental_abnormality")).lower()
        exam_no_neg_caries = re.sub(r"\b(no|without|nil|absent)\s+(dental\s+)?(caries|cavity|cavities|calculus|gingivitis|malocclusion)\b", "", exam_text)
        dental_is_abn = False
        if (dental_abn and dental_abn not in ("none", "nil", "no", "na", "normal", "nad", "healthy")) or (
            dental_st and dental_st not in ("normal", "nad", "wnl", "healthy", "none", "nil")
        ) or any(w in exam_no_neg_caries or w in ref_text for w in ("caries", "calculus", "gingivitis", "cavity", "malocclusion")):
            dental_stats["caries_identified"] += 1
            dental_is_abn = True
            combined_den = f"{dental_abn} {exam_no_neg_caries}".lower()
            matched_cond = False
            for cond_lbl in ("Caries", "Calculus", "Gingivitis", "Plaque", "Stains", "Malocclusion", "Mobile Teeth", "Fractured Tooth", "Fluorosis"):
                if cond_lbl.lower() in combined_den:
                    dental_conditions[cond_lbl] += 1
                    matched_cond = True
            if "others:" in combined_den or not matched_cond:
                dental_conditions["Others"] += 1
        else:
            dental_stats["healthy"] += 1

        # 5. Ears / Otoscopy detailed screening
        _norm_tokens = ("normal", "nad", "wnl", "clear", "intact", "healthy", "none", "nil", "no", "n/a")
        ear_r = _extract_val(sys_ex.get("otoscope_right_ear") or sys_ex.get("right_ear") or r.get("otoscope_right_ear")).strip()
        ear_l = _extract_val(sys_ex.get("otoscope_left_ear") or sys_ex.get("left_ear") or r.get("otoscope_left_ear")).strip()
        ear_r_abn = bool(ear_r and ear_r.lower() not in _norm_tokens)
        ear_l_abn = bool(ear_l and ear_l.lower() not in _norm_tokens)
        if ear_r or ear_l:
            ear_stats["examined"] += 1
            if ear_r_abn or ear_l_abn:
                ear_stats["abnormal"] += 1
                if ear_r_abn:
                    ear_stats["right_abnormal"] += 1
                if ear_l_abn:
                    ear_stats["left_abnormal"] += 1
                if ear_r_abn and ear_l_abn:
                    ear_stats["bilateral_abnormal"] += 1
                ear_comb = f"{ear_r} {ear_l}".lower()
                if "wax" in ear_comb:
                    ear_stats["wax"] += 1
                if "discharge" in ear_comb:
                    ear_stats["ear_discharge"] += 1
                if "foreign" in ear_comb:
                    ear_stats["foreign_body"] += 1
                if "perforat" in ear_comb:
                    ear_stats["tm_perforation"] += 1
                if "other" in ear_comb or not any(k in ear_comb for k in ("wax", "discharge", "foreign", "perforat")):
                    ear_stats["other_findings"] += 1
            else:
                ear_stats["normal"] += 1
        else:
            ear_stats["unspecified"] += 1

        # 6. Assessment & Systemic ENT / Skin / Hair breakdown
        def _tally_sys(val_raw: str, key_prefix: str) -> bool:
            v = val_raw.strip().lower()
            if not v:
                return False
            if v in _norm_tokens:
                assessment_stats[f"{key_prefix}_normal"] += 1
                return False
            assessment_stats[f"{key_prefix}_abnormal"] += 1
            return True

        gait_abn = _tally_sys(_extract_val(h_asmt.get("gait_status") or r.get("gait_status")), "gait")
        nose_abn = _tally_sys(_extract_val(sys_ex.get("nose") or r.get("sys_nose")), "nose")
        throat_abn = _tally_sys(_extract_val(sys_ex.get("throat") or r.get("sys_throat")), "throat")
        skin_abn = _tally_sys(_extract_val(sys_ex.get("skin") or r.get("sys_skin")), "skin")
        hair_abn = _tally_sys(_extract_val(sys_ex.get("hair") or r.get("sys_hair")), "hair")
        other_sys_abn = _tally_sys(_extract_val(sys_ex.get("other_systems") or r.get("sys_other_systems")), "other_systems")

        row_flagged = (
            dental_is_abn
            or ear_r_abn
            or ear_l_abn
            or has_abn_va
            or gait_abn
            or nose_abn
            or throat_abn
            or skin_abn
            or hair_abn
            or other_sys_abn
            or bool(atr_cls.get("alert_triggered"))
        )
        if row_flagged:
            assessment_stats["overall_flagged"] += 1
        else:
            assessment_stats["overall_normal"] += 1

        pallor_val = _extract_val(h_asmt.get("pallor")).lower()
        exam_no_neg_pallor = re.sub(r"\b(no|without|nil|absent)\s+(pallor|anemia|anemic)\b", "", exam_text)
        if pallor_val in ("yes", "present", "positive", "mild", "moderate", "severe") or any(
            w in exam_no_neg_pallor for w in ("pallor", "anemia", "anemic")
        ):
            pallor_stats["pallor_positive"] += 1
        else:
            pallor_stats["normal"] += 1

        if any(w in ref_text for w in ("cardio", "heart", "ecg")):
            referral_counts["Cardiology"] += 1
        elif any(w in ref_text for w in ("eye", "ophthalm", "vision", "cataract")):
            referral_counts["Ophthalmology"] += 1
        elif any(w in ref_text for w in ("dental", "tooth", "teeth")):
            referral_counts["Dental"] += 1
        elif any(w in ref_text for w in ("ortho", "scoliosis", "atr", "spine")):
            referral_counts["Orthopaedics"] += 1
        elif any(w in ref_text for w in ("ent", "ear", "nose", "throat", "tonsil")):
            referral_counts["ENT"] += 1
        elif ref_text.strip() and not any(n in ref_text for n in ("no referral", "none", "nil", "not required", "n/a")):
            referral_counts["General Hospital"] += 1
        else:
            referral_counts["No Referral Required"] += 1

    bp_measured = max(0, total - bp_classes["Unspecified"])
    bp_denom = bp_measured if bp_measured > 0 else total
    bp_normal_pct = round((bp_classes["Normal (<120/80)"] / bp_denom) * 100, 1) if bp_denom > 0 else 0.0
    bp_pre_pct = round((bp_classes["Elevated (120-129/<80)"] / bp_denom) * 100, 1) if bp_denom > 0 else 0.0
    bp_htn_count = bp_classes["Stage 1 (130-139/80-89)"] + bp_classes["Stage 2 (>=140/>=90)"]
    bp_htn_pct = round((bp_htn_count / bp_denom) * 100, 1) if bp_denom > 0 else 0.0

    bmi_measured = max(0, total - bmi_counts["unspecified"])
    bmi_denom = bmi_measured if bmi_measured > 0 else total
    bmi_under_pct = round((bmi_counts["underweight"] / bmi_denom) * 100, 1) if bmi_denom > 0 else 0.0
    bmi_norm_pct = round((bmi_counts["normal"] / bmi_denom) * 100, 1) if bmi_denom > 0 else 0.0
    bmi_over_pct = round((bmi_counts["overweight"] / bmi_denom) * 100, 1) if bmi_denom > 0 else 0.0

    dental_caries_pct = round((dental_stats["caries_identified"] / total) * 100, 1) if total > 0 else 0.0
    vision_def_count = vision_stats["refraction_deficit"] + vision_stats["cataract_suspect"]
    vision_deficit_pct = round((vision_def_count / total) * 100, 1) if total > 0 else 0.0
    atr_flagged_pct = round((atr_flagged / atr_recorded) * 100, 1) if atr_recorded > 0 else 0.0
    pallor_positive_pct = round((pallor_stats["pallor_positive"] / total) * 100, 1) if total > 0 else 0.0

    avg_age = round(sum(valid_ages) / len(valid_ages), 1) if valid_ages else 0.0
    review_rate = round((reviewed / total) * 100, 1) if total > 0 else 0.0
    sorted_daily = [{"date": k, "count": v} for k, v in sorted(daily_counts.items())]

    ear_denom = ear_stats["examined"] if ear_stats["examined"] > 0 else total
    ear_stats["abnormal_pct"] = round((ear_stats["abnormal"] / ear_denom) * 100, 1) if ear_denom > 0 else 0.0
    vitals_summary = {
        "height_recorded": len(vitals_acc["height_vals"]),
        "weight_recorded": len(vitals_acc["weight_vals"]),
        "bp_recorded": bp_measured,
        "pulse_recorded": len(vitals_acc["pulse_vals"]),
        "waist_recorded": vitals_acc["waist_recorded"],
        "atr_recorded": atr_recorded,
        "atr_flagged": atr_flagged,
        "avg_height_cm": round(sum(vitals_acc["height_vals"]) / len(vitals_acc["height_vals"]), 1) if vitals_acc["height_vals"] else 0.0,
        "avg_weight_kg": round(sum(vitals_acc["weight_vals"]) / len(vitals_acc["weight_vals"]), 1) if vitals_acc["weight_vals"] else 0.0,
        "avg_pulse_bpm": round(sum(vitals_acc["pulse_vals"]) / len(vitals_acc["pulse_vals"]), 1) if vitals_acc["pulse_vals"] else 0.0,
        "avg_systolic": round(sum(vitals_acc["sys_vals"]) / len(vitals_acc["sys_vals"]), 0) if vitals_acc["sys_vals"] else 0,
        "avg_diastolic": round(sum(vitals_acc["dia_vals"]) / len(vitals_acc["dia_vals"]), 0) if vitals_acc["dia_vals"] else 0,
        "pulse_abnormal": vitals_acc["pulse_abnormal"],
        "vital_signs_normal": vitals_acc["vital_signs_normal"],
        "vital_signs_abnormal": vitals_acc["vital_signs_abnormal"],
    }
    dental_detailed = {
        "healthy": dental_stats["healthy"],
        "abnormal": dental_stats["caries_identified"],
        "abnormal_pct": dental_caries_pct,
        "conditions": dental_conditions,
    }

    return {
        "camp_id": camp_id,
        "total_patients": total,
        "reviewed": reviewed,
        "needs_review": needs_review,
        "failed": failed,
        "review_rate_pct": review_rate,
        "avg_age": avg_age,
        "abnormal_bp_count": bp_htn_count,
        "bp_normal_pct": bp_normal_pct,
        "bp_prehypertension_pct": bp_pre_pct,
        "bp_hypertension_pct": bp_htn_pct,
        "bmi_underweight_pct": bmi_under_pct,
        "bmi_normal_pct": bmi_norm_pct,
        "bmi_overweight_pct": bmi_over_pct,
        "bmi_distribution": bmi_counts,
        "atr_recorded_count": atr_recorded,
        "atr_flagged_count": atr_flagged,
        "atr_flagged_pct": atr_flagged_pct,
        "dental_caries_pct": dental_caries_pct,
        "vision_deficit_pct": vision_deficit_pct,
        "pallor_positive_pct": pallor_positive_pct,
        "bp_measured_count": bp_measured,
        "bmi_measured_count": bmi_measured,
        "gender_distribution": gender_map,
        "age_distribution": age_groups,
        "bp_classification": bp_classes,
        "vision_screening": vision_stats,
        "dental_screening": dental_stats,
        "dental_detailed": dental_detailed,
        "ear_screening": ear_stats,
        "vitals_summary": vitals_summary,
        "assessment_summary": assessment_stats,
        "pallor_indicators": pallor_stats,
        "referral_breakdown": referral_counts,
        "triage_distribution": {
            "reviewed": reviewed,
            "needs_review": needs_review,
            "failed": failed,
        },
        "daily_volume": sorted_daily,
    }


def generate_analytics_excel_workbook(stats: Dict[str, Any], camp_name: str = "All Outreach Camps") -> bytes:
    """Build a detailed multi-sheet .xlsx Clinical Analytics Report."""
    import io
    import xlsxwriter

    output = io.BytesIO()
    wb = xlsxwriter.Workbook(output, {"in_memory": True, "remove_timezone": True})

    hdr_fmt = wb.add_format({"bold": True, "bg_color": "#0F172A", "font_color": "#FFFFFF", "border": 1, "valign": "vcenter"})
    sec_fmt = wb.add_format({"bold": True, "bg_color": "#E2E8F0", "font_color": "#0F172A", "border": 1})
    cell_fmt = wb.add_format({"border": 1, "valign": "vcenter"})
    num_fmt = wb.add_format({"border": 1, "align": "right", "valign": "vcenter"})

    def _write_kv_sheet(sheet_name: str, tab_color: str, rows_data: List[tuple]) -> None:
        ws = wb.add_worksheet(sheet_name)
        ws.set_tab_color(tab_color)
        ws.set_column(0, 0, 38)
        ws.set_column(1, 1, 22)
        ws.write(0, 0, "Metric / Clinical Indicator", hdr_fmt)
        ws.write(0, 1, "Value", hdr_fmt)
        for idx, item in enumerate(rows_data, start=1):
            if len(item) == 1:
                ws.write(idx, 0, item[0], sec_fmt)
                ws.write(idx, 1, "", sec_fmt)
            else:
                ws.write(idx, 0, item[0], cell_fmt)
                val = item[1]
                ws.write(idx, 1, val, num_fmt if isinstance(val, (int, float)) else cell_fmt)

    total = stats.get("total_patients", 0)
    asmt = stats.get("assessment_summary") or {}
    vit = stats.get("vitals_summary") or {}
    ear = stats.get("ear_screening") or {}
    den = stats.get("dental_detailed") or {}
    den_conds = den.get("conditions") or {}
    vis = stats.get("vision_screening") or {}
    pal = stats.get("pallor_indicators") or {}
    bp_cls = stats.get("bp_classification") or {}
    bmi_dist = stats.get("bmi_distribution") or {}
    g_dist = stats.get("gender_distribution") or {}
    a_dist = stats.get("age_distribution") or {}
    refs = stats.get("referral_breakdown") or {}

    _write_kv_sheet("Executive Summary", "#0284C7", [
        ("Scope / Camp", camp_name),
        ("Total Patients Screened", total),
        ("Approved / Reviewed", stats.get("reviewed", 0)),
        ("Needs Review (To Check)", stats.get("needs_review", 0)),
        ("Failed / Quality Flagged", stats.get("failed", 0)),
        ("Review Completion Rate (%)", stats.get("review_rate_pct", 0)),
        ("Overall Normal (No Flags)", asmt.get("overall_normal", 0)),
        ("Overall Flagged (Any Finding)", asmt.get("overall_flagged", 0)),
        ("Demographics & Age Mix",),
        ("Average Age (yrs)", stats.get("avg_age", 0)),
        *[(f"Gender: {k}", v) for k, v in g_dist.items()],
        *[(f"Age Group {k}", v) for k, v in a_dist.items()],
    ])

    _write_kv_sheet("Vitals & Growth", "#059669", [
        ("Anthropometrics & Vitals Coverage",),
        ("Height Recorded", vit.get("height_recorded", 0)),
        ("Average Height (cm)", vit.get("avg_height_cm", 0)),
        ("Weight Recorded", vit.get("weight_recorded", 0)),
        ("Average Weight (kg)", vit.get("avg_weight_kg", 0)),
        ("Waist Circumference Recorded", vit.get("waist_recorded", 0)),
        ("Pulse Recorded", vit.get("pulse_recorded", 0)),
        ("Average Pulse (bpm)", vit.get("avg_pulse_bpm", 0)),
        ("Pulse Abnormal (<55 or >120 bpm)", vit.get("pulse_abnormal", 0)),
        ("Vital Signs Status: Normal", vit.get("vital_signs_normal", 0)),
        ("Vital Signs Status: Abnormal", vit.get("vital_signs_abnormal", 0)),
        ("ATR Recorded", vit.get("atr_recorded", 0)),
        ("ATR >= 5 deg Flagged", vit.get("atr_flagged", 0)),
        ("Blood Pressure Triage",),
        ("BP Measured Count", stats.get("bp_measured_count", 0)),
        ("Average Systolic / Diastolic", f"{int(vit.get('avg_systolic', 0))}/{int(vit.get('avg_diastolic', 0))}" if vit.get("avg_systolic") else "--"),
        *[(f"BP: {k}", v) for k, v in bp_cls.items()],
        ("BMI Staging (IAP / WHO)",),
        ("BMI Measured Count", stats.get("bmi_measured_count", 0)),
        ("Underweight / Thin", bmi_dist.get("underweight", 0)),
        ("Normal Weight", bmi_dist.get("normal", 0)),
        ("Overweight & Obese", bmi_dist.get("overweight", 0)),
    ])

    _write_kv_sheet("Ears & ENT", "#7C3AED", [
        ("Otoscopy / Ear Screening",),
        ("Ears Examined", ear.get("examined", 0)),
        ("Normal / NAD", ear.get("normal", 0)),
        ("Abnormal Ears", ear.get("abnormal", 0)),
        ("Abnormal Rate (%)", ear.get("abnormal_pct", 0)),
        ("Right Ear Abnormal", ear.get("right_abnormal", 0)),
        ("Left Ear Abnormal", ear.get("left_abnormal", 0)),
        ("Bilateral Abnormal", ear.get("bilateral_abnormal", 0)),
        ("Finding: Wax", ear.get("wax", 0)),
        ("Finding: Ear Discharge", ear.get("ear_discharge", 0)),
        ("Finding: Foreign Body", ear.get("foreign_body", 0)),
        ("Finding: TM Perforation", ear.get("tm_perforation", 0)),
        ("Finding: Other Ear Findings", ear.get("other_findings", 0)),
        ("ENT, Skin & Hair Examination",),
        ("Nose Normal / Abnormal", f"{asmt.get('nose_normal', 0)} / {asmt.get('nose_abnormal', 0)}"),
        ("Throat Normal / Abnormal", f"{asmt.get('throat_normal', 0)} / {asmt.get('throat_abnormal', 0)}"),
        ("Skin Normal / Abnormal", f"{asmt.get('skin_normal', 0)} / {asmt.get('skin_abnormal', 0)}"),
        ("Hair Normal / Abnormal", f"{asmt.get('hair_normal', 0)} / {asmt.get('hair_abnormal', 0)}"),
    ])

    _write_kv_sheet("Dental & Vision", "#D81B60", [
        ("Dental Screening",),
        ("Healthy / Normal", den.get("healthy", 0)),
        ("Dental Abnormalities", den.get("abnormal", 0)),
        ("Dental Abnormal Rate (%)", den.get("abnormal_pct", 0)),
        *[(f"Dental Condition: {k}", v) for k, v in den_conds.items()],
        ("Vision Screening",),
        ("Normal Vision", vis.get("normal", 0)),
        ("Refraction Deficit (<6/6)", vis.get("refraction_deficit", 0)),
        ("Cataract Suspect", vis.get("cataract_suspect", 0)),
    ])

    _write_kv_sheet("Assessment & Referrals", "#D97706", [
        ("Clinical Assessment",),
        ("Gait Normal / Abnormal", f"{asmt.get('gait_normal', 0)} / {asmt.get('gait_abnormal', 0)}"),
        ("Other Systems Normal / Abnormal", f"{asmt.get('other_systems_normal', 0)} / {asmt.get('other_systems_abnormal', 0)}"),
        ("Pallor Positive", pal.get("pallor_positive", 0)),
        ("Specialist Referrals",),
        *[(f"Referral: {k}", v) for k, v in refs.items()],
    ])

    wb.close()
    output.seek(0)
    return output.getvalue()


def generate_analytics_pdf_report(stats: Dict[str, Any], camp_name: str = "All Outreach Camps") -> bytes:
    """Build a detailed multi-section PDF Clinical Analytics Report using ReportLab."""
    import io
    from datetime import datetime, timezone
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title=f"Clinical Analytics - {camp_name}",
    )
    styles = getSampleStyleSheet()
    title_st = ParagraphStyle("ATitle", parent=styles["Heading1"], fontSize=16, leading=20, textColor=colors.HexColor("#0F172A"), spaceAfter=2)
    sub_st = ParagraphStyle("ASub", parent=styles["Normal"], fontSize=9, leading=12, textColor=colors.HexColor("#475569"), spaceAfter=10)
    sec_st = ParagraphStyle("ASec", parent=styles["Heading2"], fontSize=11.5, leading=15, textColor=colors.HexColor("#0284C7"), spaceBefore=10, spaceAfter=4)
    cell_st = ParagraphStyle("ACell", parent=styles["Normal"], fontSize=8.5, leading=11, textColor=colors.HexColor("#0F172A"))
    hdr_st = ParagraphStyle("AHdr", parent=styles["Normal"], fontSize=8.5, leading=11, textColor=colors.white, fontName="Helvetica-Bold")

    def _tbl(rows_kv: List[tuple], header_bg: str = "#0F172A") -> Table:
        data = [[Paragraph("Clinical Metric / Indicator", hdr_st), Paragraph("Value / Count", hdr_st)]]
        for k, v in rows_kv:
            data.append([Paragraph(_xml_escape(str(k)), cell_st), Paragraph(_xml_escape(str(v)), cell_st)])
        t = Table(data, colWidths=[125 * mm, 52 * mm], repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_bg)),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        return t

    total = stats.get("total_patients", 0)
    asmt = stats.get("assessment_summary") or {}
    vit = stats.get("vitals_summary") or {}
    ear = stats.get("ear_screening") or {}
    den = stats.get("dental_detailed") or {}
    den_conds = den.get("conditions") or {}
    vis = stats.get("vision_screening") or {}
    pal = stats.get("pallor_indicators") or {}
    bp_cls = stats.get("bp_classification") or {}
    bmi_dist = stats.get("bmi_distribution") or {}
    g_dist = stats.get("gender_distribution") or {}
    a_dist = stats.get("age_distribution") or {}
    refs = stats.get("referral_breakdown") or {}
    daily = stats.get("daily_volume") or []

    gen_ts = datetime.now(timezone.utc).strftime("%d %b %Y %H:%M UTC")
    story = [
        Paragraph("INK 2 INSIGHT · CLINICAL ANALYTICS REPORT", title_st),
        Paragraph(f"<b>Scope:</b> {_xml_escape(str(camp_name))} &nbsp;|&nbsp; <b>Generated:</b> {gen_ts}", sub_st),
        Paragraph("1. Executive Summary & Demographics", sec_st),
        _tbl([
            ("Total Patients Screened", total),
            ("Approved / Reviewed", stats.get("reviewed", 0)),
            ("Needs Review (To Check)", stats.get("needs_review", 0)),
            ("Failed / Quality Flagged", stats.get("failed", 0)),
            ("Review Completion Rate", f"{stats.get('review_rate_pct', 0)}%"),
            ("Overall Clear (No Clinical Flags)", asmt.get("overall_normal", 0)),
            ("Overall Flagged (Any Finding)", asmt.get("overall_flagged", 0)),
            ("Average Age", f"{stats.get('avg_age', 0)} yrs" if stats.get("avg_age") else "--"),
            *[(f"Gender: {k}", v) for k, v in g_dist.items() if v],
            *[(f"Age Group {k}", v) for k, v in a_dist.items() if v],
        ], "#0284C7"),
        Paragraph("2. Vitals, Blood Pressure & Growth (BMI / ATR)", sec_st),
        _tbl([
            ("Height Recorded / Avg", f"{vit.get('height_recorded', 0)} ({vit.get('avg_height_cm', 0)} cm)"),
            ("Weight Recorded / Avg", f"{vit.get('weight_recorded', 0)} ({vit.get('avg_weight_kg', 0)} kg)"),
            ("Waist Circumference Recorded", vit.get("waist_recorded", 0)),
            ("Pulse Recorded / Avg", f"{vit.get('pulse_recorded', 0)} ({vit.get('avg_pulse_bpm', 0)} bpm)"),
            ("Pulse Flagged (<55 or >120 bpm)", vit.get("pulse_abnormal", 0)),
            ("Vital Signs Status (Normal / Abnormal)", f"{vit.get('vital_signs_normal', 0)} / {vit.get('vital_signs_abnormal', 0)}"),
            ("Average BP (Systolic / Diastolic)", f"{int(vit.get('avg_systolic', 0))}/{int(vit.get('avg_diastolic', 0))} mmHg" if vit.get("avg_systolic") else "--"),
            ("BP Normal / Elevated / HTN", f"{stats.get('bp_normal_pct', 0)}% / {stats.get('bp_prehypertension_pct', 0)}% / {stats.get('bp_hypertension_pct', 0)}%"),
            *[(f"BP Stage: {k}", v) for k, v in bp_cls.items() if v],
            ("BMI Underweight / Normal / Overweight+", f"{stats.get('bmi_underweight_pct', 0)}% / {stats.get('bmi_normal_pct', 0)}% / {stats.get('bmi_overweight_pct', 0)}%"),
            ("BMI Counts (Under / Normal / Over+)", f"{bmi_dist.get('underweight', 0)} / {bmi_dist.get('normal', 0)} / {bmi_dist.get('overweight', 0)}"),
            ("ATR Recorded / >=5 deg Flagged", f"{vit.get('atr_recorded', 0)} / {vit.get('atr_flagged', 0)} ({stats.get('atr_flagged_pct', 0)}%)"),
        ], "#059669"),
        Paragraph("3. Ears (Otoscopy) & Systemic ENT Assessment", sec_st),
        _tbl([
            ("Ears Examined", ear.get("examined", 0)),
            ("Ears Normal / Abnormal", f"{ear.get('normal', 0)} / {ear.get('abnormal', 0)} ({ear.get('abnormal_pct', 0)}%)"),
            ("Right / Left / Bilateral Abnormal", f"{ear.get('right_abnormal', 0)} / {ear.get('left_abnormal', 0)} / {ear.get('bilateral_abnormal', 0)}"),
            ("Ear Findings: Wax / Discharge / Foreign Body", f"{ear.get('wax', 0)} / {ear.get('ear_discharge', 0)} / {ear.get('foreign_body', 0)}"),
            ("Ear Findings: TM Perforation / Other", f"{ear.get('tm_perforation', 0)} / {ear.get('other_findings', 0)}"),
            ("Gait (Normal / Abnormal)", f"{asmt.get('gait_normal', 0)} / {asmt.get('gait_abnormal', 0)}"),
            ("Nose (Normal / Abnormal)", f"{asmt.get('nose_normal', 0)} / {asmt.get('nose_abnormal', 0)}"),
            ("Throat (Normal / Abnormal)", f"{asmt.get('throat_normal', 0)} / {asmt.get('throat_abnormal', 0)}"),
            ("Skin (Normal / Abnormal)", f"{asmt.get('skin_normal', 0)} / {asmt.get('skin_abnormal', 0)}"),
            ("Hair (Normal / Abnormal)", f"{asmt.get('hair_normal', 0)} / {asmt.get('hair_abnormal', 0)}"),
            ("Other Systems (Normal / Abnormal)", f"{asmt.get('other_systems_normal', 0)} / {asmt.get('other_systems_abnormal', 0)}"),
        ], "#7C3AED"),
        Paragraph("4. Dental, Vision & Pallor Screening", sec_st),
        _tbl([
            ("Dental Healthy / Abnormal", f"{den.get('healthy', 0)} / {den.get('abnormal', 0)} ({den.get('abnormal_pct', 0)}%)"),
            *[(f"Dental: {k}", v) for k, v in den_conds.items() if v],
            ("Vision Normal / Refraction Deficit / Cataract", f"{vis.get('normal', 0)} / {vis.get('refraction_deficit', 0)} / {vis.get('cataract_suspect', 0)}"),
            ("Clinical Pallor Positive", f"{pal.get('pallor_positive', 0)} ({stats.get('pallor_positive_pct', 0)}%)"),
        ], "#D81B60"),
        Paragraph("5. Specialist Referrals & Daily Intake Volume", sec_st),
        _tbl([
            *[(f"Referral: {k}", v) for k, v in refs.items() if v],
            *[(f"Intake Date {d['date']}", d["count"]) for d in daily[-10:]],
        ] or [("Referrals / Volume", "No records yet")], "#D97706"),
    ]
    doc.build(story)
    buf.seek(0)
    return buf.getvalue()
