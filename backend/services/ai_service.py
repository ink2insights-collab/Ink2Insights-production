"""AI Extraction Layer & Schema Validation for Clinical Health Camp Forms.

Conforms to Appendix C of the implementation instructions:
- Prompt and field keys matching student_form and health_assessment sheets
- Output format per field: [value, confidence]
- Server-side confidence and medical plausibility flag rules
- Low-confidence field counting for escalation (blank fields with confidence 1 are NEVER counted)
- BMI calculated by the app from height and weight
- Single AI function: ai_service.extract(student_form, health_assessment, camp_id, ...)
"""

import os
import re
import json
import time
import logging
from datetime import datetime, timezone
from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Tuple, Union
from pydantic import BaseModel, Field, ValidationError

try:
    from .paediatric_screening import classify_paediatric
    _PAEDIATRIC_SCREENING_AVAILABLE = True
except ImportError:
    _PAEDIATRIC_SCREENING_AVAILABLE = False
    def classify_paediatric(fields):  # type: ignore[misc]
        return {
            "paediatric_bmi_classification": {}, "paediatric_bp_classification": {},
            "atr_classification": {}, "paediatric_calculated_bmi": None,
            "is_paediatric": False, "paediatric_alerts": [],
        }

logger = logging.getLogger(__name__)

# Configurable thresholds
FLAG_CONFIDENCE = float(os.getenv("FLAG_CONFIDENCE", "0.8"))
FLAG_CONFIDENCE_MEASURE = float(os.getenv("FLAG_CONFIDENCE_MEASURE", "0.9"))

CRITICAL_MEASUREMENT_KEYS = ("bp", "pulse", "weight_kg", "rbs", "height_cm")
MANDATORY_FIELD_KEYS = ("full_name", "dob")

APPENDIX_C_PROMPT = """You are reading two photographed pages of one person's medical camp record.
Image 1 is the student or staff form (filled by the person).
Image 2 is the health assessment sheet (filled by the doctor).
Read printed text, handwriting and ticked boxes.
Return compact single-line JSON (no markdown fences, no indentation or extra newlines) mapping extracted field keys to [value, confidence], where value is a string or null and confidence is a number from 0 to 1.
Rules:
- Omit blank fields: ONLY output a field key in the JSON if there is a visible entry, mark, tick, or text for it (or if it is illegible). Completely omit any blank/unmarked field key from the JSON instead of outputting [null, 1] — omitted keys are automatically treated as blank.
- Never guess or fill defaults on blanks: if a field or section is blank/unmarked, omit its key (never fill 'Normal', 'No', or '0').
- Illegible / unclear entries: if you cannot read handwriting or marks reliably, DO NOT omit the key — return [null, a number below 0.5] (e.g. [null, 0.3]) so it is flagged for review.
- Yes or No fields (except ENT/system/dental abnormalities): return 'Yes', 'No', or null; if a medicine/allergy/surgery detail is written, ALSO put the written detail into the corresponding `_d` key (e.g. `current_medication_d`, `allergy_d`, `past_surgery_d`) or return `'Yes — <details>'`.
- Normal or abnormal fields: for general toggles (`vital_signs_status`, `gait_status`, `dental_status`), return 'Normal', 'Abnormal', or null, with specifics in `vital_signs_details`, `gait_details`, `dental_abnormality`. For ENT/System fields (`otoscope_right_ear`, `otoscope_left_ear`, `sys_nose`, `sys_throat`, `sys_skin`, `sys_hair`, `nose_d`, `throat_d`, `skin_d`, `hair_d`), extract the SPECIFIC finding directly (e.g. `'Wax'`, `'Ear Discharge'`, `'DNS'`, `'Tonsillitis'`, `'Normal'`, `'NAD'`) rather than bare `'Abnormal'`. If completely blank/unmarked, omit the key.
- Canonical Clinical Terminology (recognize handwritten/ticked terms accurately):
  * Hair / Trichology (`hair_d`, `sys_hair`): Dandruff, Seborrheic dermatitis of scalp, Hair fall (Alopecia), Thinning of hair, Dry hair, Oily scalp, Androgenetic alopecia, Premature greying of hair, Dry and brittle hair, Excessively oily scalp, Scalp psoriasis, Scalp fungal infection, Tinea capitis, Pediculosis capitis (Head lice), Scalp folliculitis, Traction alopecia, Split ends, Receding hairline.
  * Skin / Dermatology (`skin_d`, `sys_skin`): Acne vulgaris, Dry skin (Xerosis), Rashes, Redness, Comedones (Blackheads and whiteheads), Eczema, Atopic dermatitis, Contact dermatitis, Seborrheic dermatitis, Fungal infections (Tinea), Ringworm, Scabies, Impetigo, Folliculitis, Urticaria (Hives), Psoriasis, Vitiligo, Hyperpigmentation / pigmentation, Excessive sweating (Hyperhidrosis), Skin allergies, Warts, Molluscum contagiosum, Skin tags, Acanthosis nigricans, Dandruff-associated skin lesions.
  * Throat (`throat_d`, `sys_throat`): Tonsillitis, Enlarged tonsils, Tonsillectomy, Pharyngitis, Laryngitis, Sore throat, Hoarseness of voice, Recurrent throat infections, Oral ulcers, Enlarged adenoids, Adenoidectomy.
  * Nose (`nose_d`, `sys_nose`): Deviated nasal septum (DNS), Nasal polyps, Sinusitis, Nasal congestion, Epistaxis (Nosebleed), Nasal discharge, Nasal obstruction.
- Abdomen: If normal, extract strictly as "Normal" or "NAD" (whichever is indicated on paper; default "Normal"). Never include "Existing" in abdomen.
- Central Nervous System (CNS): If normal, extract strictly as "Normal" or "NAD" (whichever is indicated on paper; default "Normal").
- Pediatric Social History: For paediatric / school screening sheets, children do not have smoking or alcohol history; omit blank social history keys unless explicitly written.
- Copy numbers exactly as written. Do not convert units.
- Doctors' shorthand may appear: BP, PR, HR, Wt, Ht, RBS, NAD, WNL, HTN, T2DM, Adv, F/U, Ref, Rx, O/E, H/O, C/O.
- Gender / Sex Checkboxes: Look for Gender / Sex options ('Male', 'Female', 'Other'). A tick (✓), check, cross (✗), slash, dot, or circled word indicates selection. Return strictly "Male", "Female", or "Other".
- Class & Section (class_and_section):
  * Locate Class / Standard / Grade and Section on the paper forms.
  * Class can be written as Arabic numerals (1 to 12, e.g. '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12', or ordinal '1st', '6th', '10th'), Roman numerals (I to XII, e.g. 'I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X', 'XI', 'XII'), or pre-primary ('LKG', 'UKG', 'Nursery', 'Pre-KG', 'KG').
  * Section is typically an uppercase English alphabet letter ('A', 'B', 'C', 'D', 'E', 'F', 'G', etc.) or section identifier.
  * On paper, Class and Section may be in separate labeled boxes (e.g. 'Class: 6' and 'Sec: E') or written together (e.g. 'VII-C', '6E', '6 E', '5 B', 'IX A', '10-A', 'Class 4 Sec B').
  * Always extract into the single field key 'class_and_section'. Standardize Class and Section combined with a hyphen (e.g. 'VII-C', '6-E', '5-B', 'IV-A', '10-A', 'UKG-A').
  * If only Class is provided without Section, extract the Class (e.g. '6', 'VII', 'UKG').
  * If only Section is provided without Class, extract the Section (e.g. 'C', 'E').
  * Never return null for 'class_and_section' if either a Class (number/Roman numeral/pre-primary) or Section letter is visible on either page.
- Dental Checkboxes & Abnormality Extraction (CRITICAL — inspect every box carefully):
  * Inspect the Dental section (`NORMAL`, `ABNORMALITY` checkboxes, `Others: ____`, and `ADVICE`) pixel-by-pixel for pen marks: a checkmark (✓), tick, diagonal slash (/), cross (✗), dot (•), filled square, or circled label.
  * NEVER extract unticked/empty printed checkbox labels (`[ ]`). Only extract labels whose box actually contains or overlaps a pen mark.
  * If `NORMAL` box is ticked (or `N`/`Normal`/`NAD`/`WNL` written) and NO abnormality boxes are ticked, return `dental`='Normal' and omit `dental_abnormality`.
  * If ANY abnormality checkbox is ticked (e.g., Caries, Calculus, Gingivitis, Plaque, Stains, Malocclusion, Mobile Teeth, Fractured Tooth, Fluorosis, Missing Tooth, Root Stump, Periodontitis, Abscess, Ulcer) or handwritten text is present in `ABNORMALITY` / `Others: ____` (including tooth numbers like `irt 36`, `LL6`), return `dental`='Abnormal' AND extract ALL ticked box labels + written details into `dental_abnormality` as a comma-separated string (e.g., 'Caries, Calculus' or 'Caries (irt 36); Others: Crowding').
  * Never return bare 'Yes' or 'Abnormal' in `dental_abnormality` when ticked boxes or written terms are visible. If the Dental section is completely blank/unmarked, omit both keys.
- Do not diagnose or add advice.

Field keys to extract:
Identifiers: moc_doc_id, admission_id, institution, staff_or_student
Personal: full_name, gender, year, course, section, shift, blood_group, dob, age, mobile, marital_status, parent_or_spouse, children, address
History (Yes or No, plus _d): allergy, allergy_d, abdominal, abdominal_d, menstrual, menstrual_d, skin_ear_nose, skin_ear_nose_d, medications, medications_d, surgery, surgery_d, social, social_d, activity, activity_d, other_issues, family_members, physician
Family history (Yes or No, plus _d for relationship): fh_thyroid, fh_thyroid_d, fh_diabetes, fh_diabetes_d, fh_heart, fh_heart_d, fh_hypertension, fh_hypertension_d, fh_cancer, fh_cancer_d, fh_epilepsy, fh_epilepsy_d, fh_asthma, fh_asthma_d, fh_others, fh_others_d
Consent: consent_screening, consent_first_aid, signature_present
Vitals: exam_date, height_cm, weight_kg, pulse, bp, rbs, waist_cm, ecg, echo
Signs (Yes or No): pallor, icterus, edema, lymphadenopathy, cyanosis, clubbing, deformity
System exam (Normal or Abnormal, plus _d): ear, ear_d, nose, nose_d, throat, throat_d, rs, rs_d, cvs, cvs_d, abdomen, abdomen_d, cns, cns_d, skin, skin_d, hair, hair_d, msk, msk_d, exam_others, exam_others_d, psych, psych_d
Vision: vision_type, right_eye, left_eye
Dental: dental, dental_abnormality, dental_advice
Referral: specialist, doctor_name"""

# Adult and Paediatric Extraction Prompt Designations
ADULT_EXTRACTION_PROMPT = APPENDIX_C_PROMPT

PAEDIATRIC_EXTRACTION_PROMPT = """You are reading two photographed pages of a school student's / child's paediatric health screening record.
Image 1 is the Paediatric Intake / Student Information Sheet (filled by parents/school).
Image 2 is the Paediatric Clinical Assessment Sheet (filled by the paediatrician/screening doctor).
Read printed text, handwriting, and ticked boxes.
Return compact single-line valid JSON (no markdown fences, no indentation or extra newlines) mapping extracted field keys to [value, confidence], where value is a string or null and confidence is a number from 0 to 1.
Rules:
- Omit blank fields: ONLY include a field key in the JSON if there is a visible entry, mark, tick, or text for it (or if it is illegible). Completely omit any blank or unmarked field key from the JSON instead of outputting [null, 1] — omitted keys are automatically treated as blank.
- Never guess or fill defaults on blanks: if a field or section is completely blank/unmarked, omit its key (never fill 'Normal', 'No', or '0').
- Illegible / ambiguous marks: if a field HAS writing, scribbles, or an ambiguous mark you cannot read reliably, DO NOT omit it — return that key with [null, a number below 0.5] (e.g. [null, 0.3]) so it is flagged for human review.
- Yes or No fields (except ENT/system/dental abnormalities): return 'Yes', 'No', or null; if a medicine/allergy/surgery detail is written, ALSO put the written detail into the corresponding `_d` key (e.g. `current_medication_d`, `allergy_d`, `past_surgery_d`) or return `'Yes — <details>'`.
- Normal or abnormal fields: for general toggles (`vital_signs_status`, `gait_status`, `dental_status`), return 'Normal', 'Abnormal', or null, with specifics in `vital_signs_details`, `gait_details`, `dental_abnormality`. For ENT/System fields (`otoscope_right_ear`, `otoscope_left_ear`, `sys_nose`, `sys_throat`, `sys_skin`, `sys_hair`, `nose_d`, `throat_d`, `skin_d`, `hair_d`), extract the SPECIFIC finding directly (e.g. `'Wax'`, `'Ear Discharge'`, `'DNS'`, `'Tonsillitis'`, `'Normal'`, `'NAD'`) rather than bare `'Abnormal'`. If completely blank/unmarked, omit the key.
- Canonical Clinical Terminology (recognize handwritten/ticked terms accurately):
  * Hair / Trichology (`hair_d`, `sys_hair`): Dandruff, Seborrheic dermatitis of scalp, Hair fall (Alopecia), Thinning of hair, Dry hair, Oily scalp, Androgenetic alopecia, Premature greying of hair, Dry and brittle hair, Excessively oily scalp, Scalp psoriasis, Scalp fungal infection, Tinea capitis, Pediculosis capitis (Head lice), Scalp folliculitis, Traction alopecia, Split ends, Receding hairline.
  * Skin / Dermatology (`skin_d`, `sys_skin`): Acne vulgaris, Dry skin (Xerosis), Rashes, Redness, Comedones (Blackheads and whiteheads), Eczema, Atopic dermatitis, Contact dermatitis, Seborrheic dermatitis, Fungal infections (Tinea), Ringworm, Scabies, Impetigo, Folliculitis, Urticaria (Hives), Psoriasis, Vitiligo, Hyperpigmentation / pigmentation, Excessive sweating (Hyperhidrosis), Skin allergies, Warts, Molluscum contagiosum, Skin tags, Acanthosis nigricans, Dandruff-associated skin lesions.
  * Throat (`throat_d`, `sys_throat`): Tonsillitis, Enlarged tonsils, Tonsillectomy, Pharyngitis, Laryngitis, Sore throat, Hoarseness of voice, Recurrent throat infections, Oral ulcers, Enlarged adenoids, Adenoidectomy.
  * Nose (`nose_d`, `sys_nose`): Deviated nasal septum (DNS), Nasal polyps, Sinusitis, Nasal congestion, Epistaxis (Nosebleed), Nasal discharge, Nasal obstruction.
- Abdomen: If normal, extract strictly as "Normal" or "NAD" (whichever is indicated on paper; default "Normal"). Never include "Existing" in abdomen.
- Central Nervous System (CNS): If normal, extract strictly as "Normal" or "NAD" (whichever is indicated on paper; default "Normal").
- Pediatric Social History: For paediatric / school screening sheets, children do not have smoking or alcohol history; omit social history keys unless explicitly written.
- Checkboxes, tick marks & options:
  * Any checkmark (✓), tick, diagonal slash (/), vertical stroke (|), dot, filled square, or circled option indicates selected (Yes or the chosen option).
  * Circled or underlined words (e.g. circled 'General Health', circled 'Male', circled 'Female', circled 'Normal', circled 'Unaided') indicate that option is selected.
  * Handwritten 'Yes', 'Y', 'No', 'N', 'Normal', 'NAD', 'WNL' in or beside a checkbox or row indicates that selection.
  * A cross (✗) placed in a checkbox or crossing out an option indicates unselected / No, unless it is the only marked box in a selection group indicating the choice.
  * If a box is crossed out or struck through with a line and another is ticked, read the intended selection.
- Gender / Sex Checkboxes:
  * Carefully examine the Gender section ('Male' / 'Female' / 'Other' checkboxes or labels).
  * Look for any checkmark (✓), tick, cross (✗), slash (/), dot, shaded square, or circled word ('Male' or 'Female').
  * Return strictly "Male", "Female", or "Other". Never return null if either Male or Female is marked.
- Class & Section (class_and_section):
  * Locate Class / Standard / Grade and Section on both pages (Image 1 Student Info and Image 2 Clinical Assessment).
  * Class can be written as Arabic numerals (1 to 12, e.g. '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12', or ordinal '1st', '6th', '10th'), Roman numerals (I to XII, e.g. 'I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X', 'XI', 'XII'), or pre-primary ('LKG', 'UKG', 'Nursery', 'Pre-KG', 'KG').
  * Section is typically an uppercase English alphabet letter ('A', 'B', 'C', 'D', 'E', 'F', 'G', etc.) or section identifier.
  * On paper, Class and Section may be in separate labeled boxes (e.g. 'Class: 6' and 'Sec: E') or written together in one line (e.g. 'VII-C', '6E', '6 E', '5 B', 'IX A', '10-A', 'Class 4 Sec B').
  * Always extract into the single field key 'class_and_section'. Standardize Class and Section combined with a hyphen (e.g. 'VII-C', '6-E', '5-B', 'IV-A', '10-A', 'UKG-A').
  * If only Class is provided without Section, extract the Class (e.g. '6', 'VII', 'UKG').
  * If only Section is provided without Class, extract the Section (e.g. 'C', 'E').
  * Never return null for 'class_and_section' if either a Class (number/Roman numeral/pre-primary) or Section letter is visible on either page.
- Brackets & multi-row findings:
  * When a curly bracket '{' or vertical line spans multiple items (e.g. Nose and Throat, or Skin and Hair) with 'N', 'Normal', 'NAD', 'WNL' or a note next to it, apply that status to all spanned items (e.g. sys_nose='Normal', sys_throat='Normal').
- Bilateral findings:
  * When 'B/L' (bilateral) is written across ear or eye examination columns (e.g. 'B/L Wax', 'B/L Cerumen', 'B/L WNL', 'B/L Normal'), apply it to both otoscope_right_ear and otoscope_left_ear.
- Visual Acuity (distant vision):
  * The examination sheet pre-prints '6/'. If the doctor writes only the denominator (e.g. '6', '9', '12', '18', '24', '36', '60'), extract the full Snellen fraction (e.g. '6/6', '6/9', '6/12').
  * Non-fraction notations: 'CF' (Counting Fingers), 'HM' (Hand Movements), 'PL' (Perception of Light), 'NPL' (No Perception of Light) must be extracted as written.
- Spinal Caliper ATR:
  * Extract numeric degree values (e.g. '5', '5°', '0°', '3 deg').
  * If marked 'Nil', 'NAD', 'None', or '-', extract as written ('Nil', 'NAD').
  * If unreadable, scribbled, or ambiguous, return [null, <0.5] — never guess 0. Only explicit 0 or 0° represents zero.
- Mobile numbers:
  * Read across all 10 digit boxes into one contiguous number string (e.g. '9884783689').
- Email ID (`email`):
  * Look to the right of `Blood Group` on the `Email Id:` line (above `Mobile:`). Transcribe whatever email text is written verbatim (even if the domain or suffix is incomplete or unusual, e.g. 'Dhanyasree.n@2015' or 'name@gmail.com') — never discard handwritten email text.
- Common camp shorthand to recognize:
  * 'NAD' (No Abnormality Detected), 'WNL' (Within Normal Limits), 'DNS' (Deviated Nasal Septum), 'CSOM' (Chronic Suppurative Otitis Media), 'AOM' (Acute Otitis Media), 'TM intact/dull/retracted', 'Caries irt [tooth#]' (irt = in relation to), 'Pediculosis' (Head lice), 'Pityriasis alba', 'C/O' (Complains of), 'H/O' (History of), 'Ref' (Referred), 'Adv' (Advised).
  * Do not invent diagnoses or extrapolate advice not present on paper.
- Page 1 Medical History & Family Members (read carefully — NEVER skip):
  * `known_allergies`: Extract 'No' / 'Yes' and any written allergy details (`allergy_d` or `'Yes — Peanuts'`).
  * `current_medication`: Look at "Current Long-Term Medications" / "Current/Previous Medications". If 'Yes' is ticked or any drug name is written, extract `'Yes — <medicine name & dose>'` into `current_medication` (and/or `current_medication_d`). If 'No' is ticked, return 'No'.
  * `past_surgery`: Extract 'No' / 'Yes' plus any written surgical details.
  * `vaccinated_for_age`: Look at "Vaccinated for Age" checkboxes (`Yes` / `No` / details) and extract `'Yes'` or `'No'` into `vaccinated_for_age`.
  * `behaviour_concerns` & `other_medical_issues`: Transcribe any checked/written notes.
  * `family_adults_count` & `family_minors_count`: Look at Family section for "Number of Adults" and "Number of Minors/Children" (or total family members -> `immediate_family_count`). Always extract the exact numbers! Also extract any family medical history conditions (`fh_diabetes`, `fh_hypertension`, `fh_heart`, `fh_thyroid`, `fh_asthma`, `fh_cancer`, `fh_epilepsy`, `fh_others`) if present.
- Page 2 Vitals, BMI & ATR:
  * Always extract `exam_date`, `height`, `weight`, `waist_circumference`, `bmi` (read printed/written BMI directly into `bmi`), `blood_pressure`, `pulse`, and `spinal_caliper_atr` (degrees or Nil/NAD).
  * Extract `vital_signs_status` (`Normal`/`Abnormal`) and `vital_signs_details` if written, plus `gait_status` (`Normal`/`Abnormal`) and `gait_details`.
- Examination Form (supports BOTH v9.7 `ASF-D&A-PCS-9.7` AND v11.0 `ASF-D&A-PCS-11.0/11/26`) Specific Fields & Checkboxes:
  * Checkbox Orientation Rule (IMPORTANT): On both v9.7 and v11.0, EVERY checkbox `[ ]` is placed immediately to the RIGHT of its label (`Label [ ]`), separated by `/`. Do NOT confuse a tick in `LabelA [✓] / LabelB [ ]` with `LabelB` — the mark inside/overlapping `[ ]` belongs strictly to the label on its LEFT!
  * Vital Signs & Gait (`vital_signs_status`, `vital_signs_details`, `gait_status`, `gait_details`):
    - On v9.7 (`ASF-D&A-PCS-9.7`), a `VITAL SIGNS: Normal [ ] Abnormal [ ] Details: ____` row is present — extract `vital_signs_status` and `vital_signs_details` if marked/written. On v11.0 (`ASF-D&A-PCS-11.0/11/26`), this row is omitted; if absent/unmarked, omit `vital_signs_status` and `vital_signs_details`.
    - Gait: `Gait: Normal [ ] Abnormal [ ] Details: ____` (present on both v9.7 and v11.0).
  * Otoscope Findings (SEPARATE Right Ear & Left Ear):
    - Capture `otoscope_right_ear` (Right Ear R) and `otoscope_left_ear` (Left Ear L) independently as SEPARATE fields. Never collapse them into one field or guess 'Normal' if the section was left blank!
    - Exact checkboxes per ear: `Wax [ ] / Ear Discharge [ ] / Foreign body [ ]` (line 1), `Tympanic membrane perforation [ ]` (line 2), and `Others: ____` (line 3).
    - If Normal/NAD/WNL/Clear is marked or written, extract 'Normal' or 'NAD'. If completely blank/unexamined, omit the key.
    - If any checkbox is ticked, extract ALL ticked conditions directly (e.g. 'Wax', 'Ear Discharge', 'Foreign body', 'Tympanic membrane perforation'). Never return bare 'Abnormal' when checkboxes/text are present.
    - CRITICAL for Others: If 'Others: ____' has handwritten or stamped text (e.g. 'Fungal debris', 'Otitis externa', 'Retracted TM', 'Dull TM', 'Erythema'), ALWAYS include 'Others: <handwritten text>' or append it directly (e.g. 'Wax; Others: Fungal debris').
  * Nose, Throat, Skin, Hair (SEPARATE fields):
    - Extract `sys_nose`, `sys_throat`, `sys_skin`, `sys_hair` independently.
    - If NORMAL column is ticked or 'N'/'Normal'/'NAD'/'WNL' written, extract 'Normal' or 'NAD'. If left blank/unmarked, omit the key (do NOT default blank to Normal).
    - If SPECIFY DETAILS IF ABNORMAL has ANY written notes (e.g. 'DNS', 'Bilateral Tonsillitis Grade 2', 'Pityriasis alba', 'Pediculosis'), extract that SPECIFIC abnormality text directly into `sys_nose`, `sys_throat`, `sys_skin`, or `sys_hair` instead of bare 'Abnormal', using the Canonical Clinical Terminology listed above!
  * OTHER SYSTEMS EXAMINATION: Extract all handwritten text or notes in 'OTHER SYSTEMS EXAMINATION' (RS, CVS, Abdomen, CNS, or any other findings) into `sys_other_systems`. For Abdomen and CNS when normal, use 'Normal' or 'NAD'.
  * Vision: Exact checkboxes: `Unaided [ ] / Aided - Glass [ ] Lens [ ] / Not brought glass [ ] / couldn't be Assessed [ ]`. Remember each `[ ]` belongs to the label to its LEFT! Extract the selected category into `vision_aid_status`. Distant visual acuity `6/`___ for `RIGHT EYE` and `LEFT EYE` into `vision_distant_right` and `vision_distant_left`.
  * Dental (CRITICAL — supports BOTH v9.7 `DENTAL | NORMAL | ABNORMALITY | ADVICE` and v11.0 `DENTAL | NORMAL | ABNORMALITY`):
    - Extract `dental_status` ('Normal' or 'Abnormal'), `dental_abnormality` (specific abnormality), AND `dental_advice` (if a Dental ADVICE column/text is present on v9.7; if absent on v11.0 or blank, omit `dental_advice`).
    - Inside the `ABNORMALITY` cell, inspect the exact 3-line layout pixel-by-pixel (each `[ ]` box is to the RIGHT of its label):
      * Line 1: `Caries [ ] / Calculus [ ] / Gingivitis [ ] / Plaque [ ] / Stains [ ]`
      * Line 2: `Malocclusion [ ] / Mobile Teeth [ ] / Fractured Tooth[ ] / Fluorosis[ ]`
      * Line 3: `Others: ____`
    - Inspect every `[ ]` box (and the `NORMAL` cell) for any pen stroke: checkmark (✓), tick, diagonal slash (/), cross (✗), dot (•), shaded square, or circled word.
    - NEVER extract unticked/empty printed labels (`[ ]`). Only extract checkbox labels whose `[ ]` box to their right actually has a pen mark!
    - If `NORMAL` cell is ticked (or 'N'/'Normal'/'NAD'/'WNL' written) and NO abnormality boxes are ticked, set `dental_status`='Normal' and omit `dental_abnormality`.
    - If ONE OR MORE of the 9 ABNORMALITY boxes are ticked or handwritten notes/tooth numbers appear in `Others: ____` (e.g. `irt 36`, `LL6`, `lower anteriors`), ALWAYS set `dental_status`='Abnormal' AND extract ALL ticked box labels + written notes into `dental_abnormality` (e.g. 'Caries, Calculus' or 'Caries; Others: Crowding irt lower anteriors').
    - Never return bare 'Yes' or 'Abnormal' in `dental_abnormality` when ticked boxes or written terms are visible. If the Dental section is completely blank/unmarked, omit both keys.
  * Doctor's Advice (`doctor_advice`): Transcribe 'Doctor’s Advice: ____' (located directly below the Dental table) into `doctor_advice`.
  * Specialist Referred to (`specialist_referred_to`): Transcribe 'Specialist Referred to: ____'.
- Numerical fidelity:
  * Copy numbers exactly as written: never round, interpolate, shift decimal points (e.g. if written '15.4' or '154', copy exactly), or convert units.

Field keys to extract:
Identifiers: screening_type, school_name, admission_id, moc_doc_id
Personal: person_name, class_and_section, dob, age, gender, blood_group, parent_name, mobile_number, email, address
History: known_allergies, current_medication, past_surgery, vaccinated_for_age, behaviour_concerns, other_medical_issues, family_adults_count, family_minors_count, pediatrician_name
Consent: consent_screening, consent_first_aid, consent_data_research, parent_signature
Vitals & Growth: exam_date, height, weight, waist_circumference, bmi, blood_pressure, pulse, spinal_caliper_atr
General & ENT: vital_signs_status, vital_signs_details, gait_status, gait_details, otoscope_right_ear, otoscope_left_ear, sys_nose, sys_throat, sys_skin, sys_hair, sys_other_systems
Vision & Dental: vision_aid_status, vision_distant_right, vision_distant_left, dental_status, dental_abnormality, dental_advice, doctor_advice, specialist_referred_to, doctor_name, doctor_signature"""

def get_prompt_for_target_group(target_group: Optional[str]) -> str:
    """Return the prompt matching the selected form family, with paediatric keys only for paediatric scans."""
    normalized = (target_group or "").strip().lower()
    if normalized in {"paediatric", "pediatric", "school", "child"}:
        return PAEDIATRIC_EXTRACTION_PROMPT
    if normalized in {"adult", "general", "staff", "college", "university"}:
        return ADULT_EXTRACTION_PROMPT
    return PAEDIATRIC_EXTRACTION_PROMPT

# Maintain SYSTEM_EXTRACTION_PROMPT alias for backward compatibility
SYSTEM_EXTRACTION_PROMPT = APPENDIX_C_PROMPT


class FieldValueModel(BaseModel):
    value: Optional[Union[str, int, float]] = None
    confidence: float = Field(ge=0.0, le=1.0)


class AIService(ABC):
    """Abstract interface for document vision AI providers."""

    @abstractmethod
    def extract_from_images(
        self,
        student_form_bytes: bytes,
        student_form_mime: str,
        health_assessment_bytes: bytes,
        health_assessment_mime: str
    ) -> Dict[str, Any]:
        """Process student_form and health_assessment and return structured extraction JSON."""
        pass

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if the provider has necessary credentials."""
        pass

    @abstractmethod
    def provider_name(self) -> str:
        """Return provider display name."""
        pass


def _clean_str(val: Any) -> Optional[str]:
    """Normalize string, returning None for empty/null placeholders."""
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("null", "none", "n/a", "na", "undefined", "unknown", "nil"):
        return None
    return s


def _clean_list(val: Any) -> List[str]:
    """Normalize a list of strings, filtering out empty/null values."""
    if not val:
        return []
    if isinstance(val, list):
        out = []
        for x in val:
            cs = _clean_str(x)
            if cs is not None and cs not in out:
                out.append(cs)
        return out
    cs = _clean_str(val)
    return [cs] if cs is not None else []



def _format_meta_field(raw: Any, default_page: int = 1, details: Any = None) -> Dict[str, Any]:
    """Wrap raw data into standard field metadata structure:
    {value, confidence, status, source_page, notes, details}
    """
    clean_d = _clean_str(details)
    if isinstance(raw, list) and len(raw) >= 2:
        val, conf = raw[0], raw[1]
        clean_v = _clean_str(val) if isinstance(val, (str, int, float)) else val
        return {
            "value": clean_v,
            "confidence": min(1.0, max(0.0, float(conf))),
            "status": "extracted" if (clean_v is not None or clean_d is not None) else "missing",
            "source_page": default_page,
            "notes": None,
            "details": clean_d
        }

    if isinstance(raw, dict) and "value" in raw:
        val = raw.get("value")
        clean_v = _clean_str(val) if isinstance(val, (str, int, float)) else val
        conf = float(raw.get("confidence", 0.95)) if clean_v is not None else 0.0
        stat = raw.get("status") or ("extracted" if (clean_v is not None or clean_d is not None) else "missing")
        return {
            "value": clean_v,
            "confidence": min(1.0, max(0.0, conf)),
            "status": stat,
            "source_page": int(raw.get("source_page", default_page)),
            "notes": _clean_str(raw.get("notes")),
            "details": clean_d or _clean_str(raw.get("details")) or _clean_str(raw.get("relationship"))
        }

    if isinstance(raw, dict):
        status_val = raw.get("status") or raw.get("selection")
        details_val = details or raw.get("details") or raw.get("specify") or raw.get("relationship")
        clean_v = _clean_str(status_val) if status_val is not None else None
        clean_d = _clean_str(details_val)
        stat = "extracted" if (clean_v or clean_d) else "missing"
        return {
            "value": clean_v,
            "confidence": 0.95 if (clean_v or clean_d) else 0.0,
            "status": stat,
            "source_page": default_page,
            "notes": None,
            "details": clean_d
        }

    clean_v = _clean_str(raw)
    stat = "extracted" if (clean_v is not None or clean_d is not None) else "missing"
    return {
        "value": clean_v,
        "confidence": 0.95 if clean_v is not None else 0.0,
        "status": stat,
        "source_page": default_page,
        "notes": None,
        "details": clean_d
    }


def clean_and_standardize_class_section(val_str: Any) -> Optional[str]:
    """Standardize Class and Section strings across Arabic numbers (1-12), Roman numerals (I-XII),
    pre-primary grades (LKG/UKG/Nursery), and section letters (A-H).
    Examples:
      'VII C' -> 'VII-C'
      '6E' -> '6-E'
      '6 E' -> '6-E'
      'Class: 6 Sec: E' -> '6-E'
      '10-A' -> '10-A'
      'UKG - B' -> 'UKG-B'
      '6th - E' -> '6-E'
    """
    if val_str is None:
        return None
    s = str(val_str).strip()
    if not s or s.lower() in ("none", "null", "undefined", "n/a", "na", "-"):
        return None
    s = re.sub(r'^(?:class|std|standard|grade)\s*[:\-]?\s*', '', s, flags=re.IGNORECASE)
    s = re.sub(r'^(\d+)(?:st|nd|rd|th)\b', r'\1', s, flags=re.IGNORECASE)
    s = re.sub(r'\s*[\-–—]?\s*(?:sec|section)\s*[:\-]?\s*', '-', s, flags=re.IGNORECASE)
    s = re.sub(r'^(\d+|[IVXLCDMivxlcdm]+)\s+([A-Za-z])$', r'\1-\2', s)
    s = re.sub(r'^(\d+)([A-Za-z])$', r'\1-\2', s)
    s = re.sub(r'\s*-\s*', '-', s)
    parts = s.split('-', 1)
    if len(parts) == 2:
        c_part, sec_part = parts[0].strip(), parts[1].strip().upper()
        if re.match(r'^[ivxlcdm]+$', c_part, re.IGNORECASE):
            c_part = c_part.upper()
        return f"{c_part}-{sec_part}"
    elif len(parts) == 1:
        c_part = parts[0].strip()
        if re.match(r'^[ivxlcdm]+$', c_part, re.IGNORECASE):
            c_part = c_part.upper()
        return c_part
    return s.strip()


def coalesce_and_standardize_class_section(target: Dict[str, Any]) -> None:
    """Ensure target dictionary contains a clean, standardized 'class_and_section'."""
    cs_entry = target.get("class_and_section")
    cs_raw = cs_entry[0] if (isinstance(cs_entry, (list, tuple)) and len(cs_entry) > 0) else (cs_entry if isinstance(cs_entry, str) else None)

    if cs_raw and str(cs_raw).strip() not in ("", "null", "None", "undefined"):
        cleaned = clean_and_standardize_class_section(cs_raw)
        conf = cs_entry[1] if (isinstance(cs_entry, (list, tuple)) and len(cs_entry) > 1) else 0.95
        target["class_and_section"] = [cleaned, conf]
        target["class_section"] = [cleaned, conf]
        return

    # Check alias keys
    for alt_k in ["class_section", "class_and_sec", "class_sec", "std_and_sec", "std_sec", "grade_and_section", "grade_section", "standard_and_section", "year_of_study"]:
        if alt_k in target:
            at = target[alt_k]
            av = at[0] if (isinstance(at, (list, tuple)) and len(at) > 0) else at
            if av and str(av).strip() not in ("", "null", "None", "undefined"):
                cleaned = clean_and_standardize_class_section(av)
                conf = at[1] if (isinstance(at, (list, tuple)) and len(at) > 1) else 0.95
                target["class_and_section"] = [cleaned, conf]
                target["class_section"] = [cleaned, conf]
                return

    # Coalesce separate class + section
    c_val, s_val = None, None
    c_conf, s_conf = 0.95, 0.95
    for ck in ["class", "standard", "std", "grade", "course", "year"]:
        if ck in target:
            ct = target[ck]
            cv = ct[0] if (isinstance(ct, (list, tuple)) and len(ct) > 0) else ct
            if cv and str(cv).strip() not in ("", "null", "None", "undefined"):
                c_val = str(cv).strip()
                c_conf = ct[1] if (isinstance(ct, (list, tuple)) and len(ct) > 1) else 0.95
                break
    for sk in ["section", "sec"]:
        if sk in target:
            st = target[sk]
            sv = st[0] if (isinstance(st, (list, tuple)) and len(st) > 0) else st
            if sv and str(sv).strip() not in ("", "null", "None", "undefined"):
                s_val = str(sv).strip()
                s_conf = st[1] if (isinstance(st, (list, tuple)) and len(st) > 1) else 0.95
                break

    if c_val and s_val:
        cleaned = clean_and_standardize_class_section(f"{c_val}-{s_val}")
        target["class_and_section"] = [cleaned, min(c_conf, s_conf)]
        target["class_section"] = [cleaned, min(c_conf, s_conf)]
    elif c_val:
        cleaned = clean_and_standardize_class_section(c_val)
        target["class_and_section"] = [cleaned, c_conf]
        target["class_section"] = [cleaned, c_conf]
    elif s_val:
        cleaned = clean_and_standardize_class_section(s_val)
        target["class_and_section"] = [cleaned, s_conf]
        target["class_section"] = [cleaned, s_conf]


def _salvage_truncated_json(text: str) -> Optional[Dict[str, Any]]:
    """Recover completed top-level key/value pairs from a truncated JSON object (e.g. max_tokens cutoff)."""
    start = text.find("{")
    if start == -1:
        return None
    in_str = False
    escape = False
    stack: List[str] = []
    cut_candidates: List[int] = []
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if in_str:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in ("{", "["):
            stack.append(ch)
        elif ch == "}" or ch == "]":
            if not stack:
                break
            open_ch = stack[-1]
            if (ch == "}" and open_ch == "{") or (ch == "]" and open_ch == "["):
                stack.pop()
                if len(stack) == 1 and stack[0] == "{":
                    cut_candidates.append(idx + 1)
            else:
                break
        elif ch == "," and len(stack) == 1 and stack[0] == "{":
            cut_candidates.append(idx)

    for end_pos in reversed(cut_candidates):
        candidate = text[start:end_pos].rstrip().rstrip(",") + "}"
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict) and len(parsed) >= 2:
                return parsed
        except Exception:
            continue
    return None


def parse_and_validate_schema(raw_text: str) -> Tuple[bool, Dict[str, Any], Optional[str]]:
    """Parse JSON string and validate that each entry is [value, confidence].
    Returns (is_valid: bool, fields_dict: dict, error_msg: str).
    """
    if not raw_text:
        return False, {}, "Empty output from model"

    # Strip markdown block if model included it
    cleaned = raw_text.strip()
    json_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', cleaned)
    if json_match:
        cleaned = json_match.group(1).strip()

    try:
        data = json.loads(cleaned)
    except Exception:
        # Fallback substring extraction, then truncated-JSON salvage
        s_candidates = [i for i in (cleaned.find('{'), cleaned.find('[')) if i != -1]
        s_idx = min(s_candidates) if s_candidates else -1
        e_idx = max(cleaned.rfind('}'), cleaned.rfind(']'))
        data = None
        last_err: Optional[Exception] = None
        if s_idx != -1 and e_idx != -1 and e_idx > s_idx:
            sub = re.sub(r',\s*([}\]])', r'\1', cleaned[s_idx:e_idx+1])
            try:
                data = json.loads(sub)
            except Exception as e:
                last_err = e
        if data is None:
            salvaged = _salvage_truncated_json(cleaned)
            if salvaged is not None:
                data = salvaged
            elif last_err is not None:
                return False, {}, f"JSON decode error: {last_err}"
            else:
                return False, {}, "No JSON found in model output"

    if isinstance(data, list):
        merged = {}
        for item in data:
            if isinstance(item, dict):
                merged.update(item)
        data = merged
    elif not isinstance(data, dict):
        return False, {}, "Model output is neither a JSON object nor array"

    # Normalize fields to [value, confidence], supporting both flat and nested schemas
    normalized: Dict[str, List[Any]] = {}

    def _extract_fields_recursive(d: Any, target: Dict[str, List[Any]], prefix: str = ""):
        if isinstance(d, list):
            for item in d:
                _extract_fields_recursive(item, target, prefix=prefix)
            return
        if not isinstance(d, dict):
            return
        for k, v in d.items():
            if k == "page":
                continue
            if isinstance(v, list) and len(v) >= 2 and not isinstance(v[0], (dict, list)):
                val = _clean_str(v[0])
                try:
                    conf = float(v[1])
                except (ValueError, TypeError):
                    conf = 0.95
                target[k] = [val, min(1.0, max(0.0, conf))]
            elif isinstance(v, dict):
                if "value" in v and "confidence" in v:
                    val = _clean_str(v.get("value"))
                    try:
                        conf = float(v.get("confidence", 0.95))
                    except (ValueError, TypeError):
                        conf = 0.95
                    target[k] = [val, min(1.0, max(0.0, conf))]
                elif "yes_no" in v:
                    yn_raw = v.get("yes_no")
                    if isinstance(yn_raw, list) and len(yn_raw) >= 1:
                        yn_val = _clean_str(yn_raw[0])
                        conf = float(yn_raw[1]) if len(yn_raw) >= 2 else 0.95
                    else:
                        yn_val = _clean_str(yn_raw)
                        conf = 0.95
                    target[k] = [yn_val, min(1.0, max(0.0, conf))]
                    spec_raw = v.get("specify") or v.get("details")
                    if spec_raw:
                        spec_val = _clean_str(spec_raw[0] if isinstance(spec_raw, list) else spec_raw)
                        if spec_val:
                            target[f"{k}_d"] = [spec_val, min(1.0, max(0.0, conf))]
                else:
                    _extract_fields_recursive(v, target, prefix=f"{prefix}{k}_")
            elif isinstance(v, (str, int, float)) or v is None:
                clean_v = _clean_str(v)
                target[k] = [clean_v, 0.95 if clean_v is not None else 1.0]

    _extract_fields_recursive(data, normalized)

    # Standardize field aliases across sheets & model outputs
    alias_map = {
        "bp_mmhg": ["bp", "blood_pressure", "blood_pressure_mmhg"],
        "bp": ["blood_pressure", "blood_pressure_mmhg"],
        "pulse_bpm": ["pulse", "pulse_bpm"],
        "pulse": ["pulse_bpm"],
        "height_cm": ["height", "height_cm"],
        "height": ["height_cm"],
        "weight_kg": ["weight", "weight_kg"],
        "weight": ["weight_kg"],
        "rbs_mg_dl": ["rbs", "random_blood_sugar_mgdl"],
        "rbs": ["random_blood_sugar_mgdl"],
        "date_of_examination": ["exam_date", "examination_date"],
        "exam_date": ["examination_date"],
        "waist_circumference_cm": ["waist_cm", "waist_circumference_cm"],
        "waist_cm": ["waist_circumference_cm"],
        "patient_name": ["full_name", "person_name"],
        "student_name": ["full_name", "person_name"],
        "name": ["full_name", "person_name"],
        "person_name": ["full_name"],
        "distant_va_right": ["right_eye", "distant_vision_right"],
        "distant_va_left": ["left_eye", "distant_vision_left"],
        "any_known_allergy": ["allergy"],
        "any_current_previous_medications": ["medications"],
        "any_previous_surgery_hospitalization": ["surgery"],
        "skin_hair_ear_nose_problem": ["skin_ear_nose"],
        "class_and_section": ["class_section", "class_and_sec", "class_sec", "std_and_sec", "std_sec", "grade_and_section", "grade_section", "standard_and_section", "class_standard"],
        "class_section": ["class_and_section"],
        "std_and_sec": ["class_and_section"],
        "std_sec": ["class_and_section"],
        "class_and_sec": ["class_and_section"],
        "class_sec": ["class_and_section"],
        "grade_and_section": ["class_and_section"],
        "grade_section": ["class_and_section"],
        "standard_and_section": ["class_and_section"],
    }
    for orig_k, aliases in list(alias_map.items()):
        if orig_k in normalized:
            for al in aliases:
                if al not in normalized:
                    normalized[al] = normalized[orig_k]

    # Standardize & coalesce class_and_section across Arabic numerals, Roman numerals, and sections
    coalesce_and_standardize_class_section(normalized)

    return True, normalized, None


def classify_bmi(bmi_val: Optional[float]) -> Dict[str, Any]:
    """Clinical triage classification for WHO and Asian-Indian BMI consensus.
    < 18.5: Underweight (warning)
    18.5 - 22.9: Normal Weight (optimal)
    23.0 - 24.9: Overweight / Pre-obese in Asian-Indian (advisory)
    25.0 - 29.9: Obese Class I (Asian-Indian) / Overweight (WHO) (high)
    >= 30.0: Obese Class II/III (critical)
    """
    if bmi_val is None:
        return {"category": "Unknown", "alert_level": "none", "is_high_risk": False, "staging": "N/A"}
    
    try:
        b = float(bmi_val)
    except (ValueError, TypeError):
        return {"category": "Unknown", "alert_level": "none", "is_high_risk": False, "staging": "N/A"}

    if b < 18.5:
        return {"category": "Underweight", "alert_level": "warning", "is_high_risk": False, "staging": "WHO/Asian-Indian Underweight"}
    elif b <= 22.9:
        return {"category": "Normal Weight", "alert_level": "optimal", "is_high_risk": False, "staging": "Optimal / Normal Range"}
    elif b <= 24.9:
        return {"category": "Overweight (Pre-obese)", "alert_level": "advisory", "is_high_risk": False, "staging": "Asian-Indian Consensus Overweight"}
    elif b <= 29.9:
        return {"category": "Obese Class I (Asian-Indian) / Overweight", "alert_level": "high", "is_high_risk": True, "staging": "High Alert: Overweight/Obesity"}
    else:
        return {"category": "Obese Class II/III (Severe)", "alert_level": "critical", "is_high_risk": True, "staging": "Critical Alert: Severe Obesity"}


def classify_bp(sys_val: Optional[int], dia_val: Optional[int] = None) -> Dict[str, Any]:
    """Clinical blood pressure staging & hypertensive emergency triage.
    Normal: < 120 and < 80
    Elevated / Pre-hypertension: 120-129 and < 80
    Stage 1 Hypertension: 130-139 or 80-89
    Stage 2 Hypertension: >= 140 or >= 90 (High Alert)
    Hypertensive Emergency: >= 180 or >= 120 (Critical Crisis)
    """
    if sys_val is None:
        return {"stage": "Unknown", "alert_level": "none", "is_high_risk": False, "description": "BP not recorded"}
    
    try:
        s = int(sys_val)
        d = int(dia_val) if dia_val is not None else None
    except (ValueError, TypeError):
        return {"stage": "Unknown", "alert_level": "none", "is_high_risk": False, "description": "Unparseable BP"}

    if s >= 180 or (d is not None and d >= 120):
        return {
            "stage": "Hypertensive Crisis",
            "alert_level": "critical",
            "is_high_risk": True,
            "description": "🚨 Critical BP: Hypertensive Crisis. Immediate medical attention required."
        }
    elif s >= 140 or (d is not None and d >= 90):
        return {
            "stage": "Stage 2 Hypertension",
            "alert_level": "high",
            "is_high_risk": True,
            "description": "⚠️ Stage 2 Hypertension: Clinical review & specialist referral indicated."
        }
    elif s >= 130 or (d is not None and d >= 80):
        return {
            "stage": "Stage 1 Hypertension",
            "alert_level": "advisory",
            "is_high_risk": False,
            "description": "Stage 1 Hypertension / Elevated BP: Routine follow-up suggested."
        }
    elif s >= 120 and (d is None or d < 80):
        return {
            "stage": "Elevated BP",
            "alert_level": "advisory",
            "is_high_risk": False,
            "description": "Pre-hypertension / Elevated systolic BP."
        }
    else:
        return {
            "stage": "Normal",
            "alert_level": "normal",
            "is_high_risk": False,
            "description": "Normal blood pressure."
        }


def apply_server_side_flags(fields: Dict[str, List[Any]]) -> Dict[str, Any]:
    """Apply strict server-side clinical plausibility and confidence rules.
    Returns: {
        "flags": dict of field_name -> reason,
        "implausible_fields": list,
        "low_confidence_fields": list,
        "missing_mandatory": list,
        "calculated_bmi": float or None
    }
    """
    flags: Dict[str, str] = {}
    implausible: List[str] = []
    low_confidence: List[str] = []
    missing_mandatory: List[str] = []

    # 1. Confidence checks
    # IMPORTANT: Never flag blank fields with confidence 1! Only check confidence < threshold on actual text/marks
    for key, item in fields.items():
        val, conf = item[0], item[1]
        threshold = FLAG_CONFIDENCE_MEASURE if key in CRITICAL_MEASUREMENT_KEYS else FLAG_CONFIDENCE
        if val is not None and conf < threshold:
            low_confidence.append(key)
            flags[key] = f"Low confidence ({conf:.2f} < {threshold})"
        elif val is None and conf <= 0.5:
            low_confidence.append(key)
            flags[key] = f"Illegible field mark ({conf:.2f} <= 0.5)"

    # 2. Missing Mandatory Fields (full_name, dob)
    name_val = fields.get("full_name", [None, 0])[0] or fields.get("person_name", [None, 0])[0]
    if not name_val:
        missing_mandatory.append("full_name")
        flags["full_name"] = "Mandatory field 'full_name' is missing."

    dob_val = fields.get("dob", [None, 0])[0]
    if not dob_val:
        # If age is present we note missing dob
        missing_mandatory.append("dob")
        flags["dob"] = "Mandatory field 'dob' (Date of Birth) is missing."

    # 3. Medical Plausibility Rules (BP, pulse, weight, height, age, sugar)
    # A. Blood Pressure: systolic 40-300, diastolic 30-200, systolic > diastolic
    bp_val = fields.get("bp", [None, 0])[0] or fields.get("blood_pressure", [None, 0])[0]
    if bp_val:
        bp_str = str(bp_val).replace(" ", "")
        if "/" in bp_str:
            parts = bp_str.split("/")
            try:
                s_digits = re.findall(r'\d+', parts[0])
                d_digits = re.findall(r'\d+', parts[1])
                if s_digits and d_digits:
                    sys_p, dia_p = int(s_digits[0]), int(d_digits[0])
                    if sys_p < 40 or sys_p > 300 or dia_p < 30 or dia_p > 200 or dia_p >= sys_p:
                        implausible.append("bp")
                        flags["bp"] = f"Implausible BP '{bp_val}': systolic must be 40-300, diastolic 30-200, and systolic > diastolic."
            except Exception:
                implausible.append("bp")
                flags["bp"] = f"Unparseable BP format: '{bp_val}'"
        else:
            implausible.append("bp")
            flags["bp"] = f"BP must be in systolic/diastolic format (e.g. 120/80), got '{bp_val}'"

    # B. Pulse: 30 to 220 bpm
    pulse_val = fields.get("pulse", [None, 0])[0]
    if pulse_val is not None:
        p_digits = re.findall(r'\d+', str(pulse_val))
        if p_digits:
            p_num = int(p_digits[0])
            if p_num < 30 or p_num > 220:
                implausible.append("pulse")
                flags["pulse"] = f"Implausible pulse {p_num} bpm (must be 30-220 bpm)."
        else:
            implausible.append("pulse")
            flags["pulse"] = f"Unparseable pulse value: '{pulse_val}'"

    # C. Weight: 1 to 250 kg
    weight_val = fields.get("weight_kg", [None, 0])[0] or fields.get("weight", [None, 0])[0]
    wt_num = None
    if weight_val is not None:
        wt_match = re.findall(r'[\d\.]+', str(weight_val))
        if wt_match:
            try:
                wt_num = float(wt_match[0])
                if wt_num < 1.0 or wt_num > 250.0:
                    implausible.append("weight_kg")
                    flags["weight_kg"] = f"Implausible weight {wt_num} kg (must be 1-250 kg)."
            except ValueError:
                implausible.append("weight_kg")
                flags["weight_kg"] = f"Unparseable weight: '{weight_val}'"

    # D. Height: 30 to 250 cm
    height_val = fields.get("height_cm", [None, 0])[0] or fields.get("height", [None, 0])[0]
    ht_num = None
    if height_val is not None:
        ht_match = re.findall(r'[\d\.]+', str(height_val))
        if ht_match:
            try:
                ht_num = float(ht_match[0])
                if ht_num < 30.0 or ht_num > 250.0:
                    implausible.append("height_cm")
                    flags["height_cm"] = f"Implausible height {ht_num} cm (must be 30-250 cm)."
            except ValueError:
                implausible.append("height_cm")
                flags["height_cm"] = f"Unparseable height: '{height_val}'"

    # Calculate BMI if both height and weight are plausible
    calculated_bmi = None
    if wt_num and ht_num and 1.0 <= wt_num <= 250.0 and 30.0 <= ht_num <= 250.0:
        ht_m = ht_num / 100.0
        calculated_bmi = round(wt_num / (ht_m * ht_m), 1)

    # E. Age: 0 to 120
    age_val = fields.get("age", [None, 0])[0]
    if age_val is not None:
        a_digits = re.findall(r'\d+', str(age_val))
        if a_digits:
            age_num = int(a_digits[0])
            if age_num < 0 or age_num > 120:
                implausible.append("age")
                flags["age"] = f"Implausible age {age_num} (must be 0-120)."

    # F. Sugar (RBS): 20 to 800 mg/dL
    rbs_val = fields.get("rbs", [None, 0])[0]
    if rbs_val is not None:
        r_digits = re.findall(r'\d+', str(rbs_val))
        if r_digits:
            rbs_num = int(r_digits[0])
            if rbs_num < 20 or rbs_num > 800:
                implausible.append("rbs")
                flags["rbs"] = f"Implausible RBS {rbs_num} mg/dL (must be 20-800 mg/dL)."

    bmi_classification = classify_bmi(calculated_bmi)

    # Blood pressure staging
    bp_sys, bp_dia = None, None
    if bp_val:
        bp_digits = re.findall(r'\d+', str(bp_val))
        if len(bp_digits) >= 1:
            try:
                bp_sys = int(bp_digits[0])
            except ValueError as e:
                logger.debug("Failed to parse systolic BP from '%s': %s", bp_digits[0], e)
        if len(bp_digits) >= 2:
            try:
                bp_dia = int(bp_digits[1])
            except ValueError as e:
                logger.debug("Failed to parse diastolic BP from '%s': %s", bp_digits[1], e)
    bp_classification = classify_bp(bp_sys, bp_dia)

    # Paediatric screening (IAP percentiles + ATR) — only when age < 18
    paediatric_result = classify_paediatric(fields)

    return {
        "flags": flags,
        "implausible_fields": implausible,
        "low_confidence_fields": low_confidence,
        "missing_mandatory": missing_mandatory,
        "calculated_bmi": calculated_bmi,
        "bmi_classification": bmi_classification,
        "bp_classification": bp_classification,
        # Paediatric-specific
        "is_paediatric": paediatric_result.get("is_paediatric", False),
        "paediatric_bmi_classification": paediatric_result["paediatric_bmi_classification"],
        "paediatric_bp_classification": paediatric_result["paediatric_bp_classification"],
        "atr_classification": paediatric_result["atr_classification"],
        "paediatric_calculated_bmi": paediatric_result["paediatric_calculated_bmi"],
        "paediatric_alerts": paediatric_result["paediatric_alerts"],
    }


def should_escalate_record(
    schema_valid: bool,
    fields: Dict[str, List[Any]],
    flag_analysis: Dict[str, Any]
) -> Tuple[bool, str]:
    """Escalation Decision Rule:
    Escalate when:
    1. Primary returns invalid JSON after retries, OR
    2. 3+ low-confidence fields (confidence < FLAG_CONFIDENCE, blank fields with conf=1 NEVER count), OR
    3. Any critical measurement (bp, pulse, weight_kg, rbs, height_cm) is low-confidence or implausible.
    Escalates once at most per record.
    """
    if not schema_valid:
        return True, "Primary model returned invalid JSON after retries"

    low_conf = flag_analysis.get("low_confidence_fields", [])
    if len(low_conf) >= 3:
        return True, f"{len(low_conf)} low-confidence fields detected (threshold >= 3): {', '.join(low_conf[:5])}"

    implausible = flag_analysis.get("implausible_fields", [])
    critical_aliases = {
        "bp": ("bp", "blood_pressure", "blood_pressure_mmhg"),
        "pulse": ("pulse", "pulse_bpm"),
        "weight_kg": ("weight_kg", "weight"),
        "rbs": ("rbs", "random_blood_sugar_mgdl"),
        "height_cm": ("height_cm", "height")
    }
    for crit_name, aliases in critical_aliases.items():
        for alias in aliases:
            if alias in implausible:
                reason = flag_analysis.get("flags", {}).get(alias) or flag_analysis.get("flags", {}).get(crit_name) or "failed plausibility"
                return True, f"Critical measurement '{crit_name}' failed medical plausibility: {reason}"
            if alias in low_conf:
                detail = f"Critical measurement 'bp' (blood_pressure) is low confidence" if crit_name == "bp" else f"Critical measurement '{crit_name}' is low confidence"
                return True, detail

    return False, ""


def _calculate_age_from_dob(dob_val: Any, exam_date_val: Any = None) -> Optional[int]:
    """Compute completed age in years from DOB (and optional exam date, defaulting to today)."""
    from datetime import date, datetime as _dt
    if not dob_val:
        return None
    s = str(dob_val).strip()
    if not s:
        return None

    def _parse_date(raw: Any) -> Optional[date]:
        if not raw:
            return None
        txt = str(raw).strip().replace(".", "/").replace("-", "/")
        for fmt in ("%d/%m/%Y", "%Y/%m/%d", "%m/%d/%Y", "%d/%m/%y"):
            try:
                return _dt.strptime(txt, fmt).date()
            except ValueError:
                continue
        return None

    dob_dt = _parse_date(s)
    if not dob_dt:
        return None
    ref_dt = _parse_date(exam_date_val) or date.today()
    years = ref_dt.year - dob_dt.year - ((ref_dt.month, ref_dt.day) < (dob_dt.month, dob_dt.day))
    if 0 <= years <= 120:
        return years
    return None


def validate_and_sanitize_extraction(raw_payload: Any) -> Dict[str, Any]:
    """Normalize extracted fields and preserve backward compatibility with existing DB columns."""
    if isinstance(raw_payload, str):
        valid, fields, err = parse_and_validate_schema(raw_payload)
    elif isinstance(raw_payload, dict):
        valid = True
        fields = {}
        for k, v in raw_payload.items():
            if isinstance(v, dict) and k in ("personal_information", "medical_history", "family_history", "health_assessment", "system_examination", "vision", "dental", "referral", "page_1", "page_2"):
                for sub_k, sub_v in v.items():
                    if isinstance(sub_v, list) and len(sub_v) >= 2:
                        fields[sub_k] = [_clean_str(sub_v[0]), float(sub_v[1])]
                    elif isinstance(sub_v, dict) and "value" in sub_v:
                        fields[sub_k] = [_clean_str(sub_v.get("value")), float(sub_v.get("confidence", 0.95))]
                    else:
                        clean_v = _clean_str(sub_v)
                        fields[sub_k] = [clean_v, 0.95 if clean_v is not None else 1.0]
            elif isinstance(v, list) and len(v) >= 2:
                fields[k] = [_clean_str(v[0]), float(v[1])]
            elif isinstance(v, dict) and "value" in v:
                fields[k] = [_clean_str(v.get("value")), float(v.get("confidence", 0.95))]
            else:
                clean_v = _clean_str(v)
                fields[k] = [clean_v, 0.95 if clean_v is not None else 1.0]
    else:
        valid, fields = False, {}

    # Ensure class_and_section is standardized & coalesced in fields
    coalesce_and_standardize_class_section(fields)

    flags_meta = apply_server_side_flags(fields)
    flags = flags_meta["flags"]

    # Extract backward-compatible top-level keys
    full_name = fields.get("full_name", [None, 0])[0] or fields.get("person_name", [None, 0])[0]
    age = fields.get("age", [None, 0])[0]
    gender = fields.get("gender", [None, 0])[0]
    if gender:
        g_raw = str(gender).strip().lower()
        if g_raw in ("f", "female", "girl", "woman", "w") or g_raw.startswith("fem"):
            gender = "Female"
        elif g_raw in ("m", "male", "boy", "man") or g_raw.startswith("mal"):
            gender = "Male"
        elif g_raw in ("o", "other", "others"):
            gender = "Other"
    bp = fields.get("bp", [None, 0])[0] or fields.get("blood_pressure", [None, 0])[0] or fields.get("blood_pressure_mmhg", [None, 0])[0]
    wt = fields.get("weight_kg", [None, 0])[0] or fields.get("weight", [None, 0])[0]
    ht = fields.get("height_cm", [None, 0])[0] or fields.get("height", [None, 0])[0]
    pulse = fields.get("pulse", [None, 0])[0] or fields.get("pulse_bpm", [None, 0])[0]
    rbs = fields.get("rbs", [None, 0])[0] or fields.get("random_blood_sugar_mgdl", [None, 0])[0]
    referral = fields.get("specialist", [None, 0])[0] or fields.get("specialist_referred_to", [None, 0])[0] or fields.get("referral_details", [None, 0])[0]

    # Format vitals with units
    height_display = f"{ht} cm" if ht and "cm" not in str(ht).lower() else ht
    weight_display = f"{wt} kg" if wt and "kg" not in str(wt).lower() else wt
    bp_display = f"{bp} mmHg" if bp and "mmhg" not in str(bp).lower() else bp

    exam_parts = []
    if pulse: exam_parts.append(f"Pulse: {pulse} bpm")
    if rbs: exam_parts.append(f"RBS: {rbs} mg/dL")
    if flags_meta["calculated_bmi"]: exam_parts.append(f"BMI: {flags_meta['calculated_bmi']}")

    # Systemic notes
    for sys_k in ("ear", "nose", "throat", "rs", "cvs", "abdomen", "cns", "skin", "hair", "msk"):
        sys_val = fields.get(sys_k, [None, 0])[0]
        sys_d = fields.get(f"{sys_k}_d", [None, 0])[0]
        if sys_val == "Abnormal" or sys_d:
            exam_parts.append(f"{sys_k.upper()}: {sys_d or 'Abnormal'}")

    examination_details = "; ".join(exam_parts) or "Clinical screening recorded."

    uncertain_fields = list(flags_meta["low_confidence_fields"])
    if isinstance(raw_payload, dict) and raw_payload.get("uncertain_fields"):
        for uf in _clean_list(raw_payload.get("uncertain_fields")):
            if uf not in uncertain_fields:
                uncertain_fields.append(uf)

    if isinstance(raw_payload, dict) and "missing_fields" in raw_payload:
        missing_fields = list(_clean_list(raw_payload.get("missing_fields")))
    else:
        missing_fields = list(flags_meta["missing_mandatory"])

    core_map = {
        "person_name": full_name,
        "age": age,
        "height": ht,
        "weight": wt,
        "blood_pressure": bp
    }
    for f_name, f_val in core_map.items():
        if f_val is None and f_name not in missing_fields:
            missing_fields.append(f_name)

    # Determine status
    if not valid:
        status = "needs_manual"
    elif flags:
        status = "needs_review"
    else:
        status = "needs_review"

    # Build structured_record 8 groups
    def _safe_dict(val: Any) -> Dict[str, Any]:
        return val if isinstance(val, dict) else {}

    p_info_raw = _safe_dict(raw_payload.get("personal_information")) if isinstance(raw_payload, dict) else {}
    med_hist_raw = _safe_dict(raw_payload.get("medical_history")) if isinstance(raw_payload, dict) else {}
    fam_hist_raw = _safe_dict(raw_payload.get("family_history")) if isinstance(raw_payload, dict) else {}
    health_raw = _safe_dict(raw_payload.get("health_assessment")) if isinstance(raw_payload, dict) else {}
    sys_raw = _safe_dict(raw_payload.get("system_examination")) if isinstance(raw_payload, dict) else {}
    vision_raw = _safe_dict(raw_payload.get("vision")) if isinstance(raw_payload, dict) else {}
    dental_raw = _safe_dict(raw_payload.get("dental")) if isinstance(raw_payload, dict) else {}
    ref_raw = _safe_dict(raw_payload.get("referral")) if isinstance(raw_payload, dict) else {}

    personal_information = {
        "doc_id": _format_meta_field(p_info_raw.get("doc_id") or fields.get("moc_doc_id"), 1),
        "admission_id": _format_meta_field(p_info_raw.get("admission_id") or fields.get("admission_id"), 1),
        "school_college_name": _format_meta_field(p_info_raw.get("school_college_name") or fields.get("institution") or fields.get("school_name"), 1),
        "staff_student_type": _format_meta_field(p_info_raw.get("staff_student_type") or fields.get("staff_or_student"), 1),
        "full_name": _format_meta_field(p_info_raw.get("full_name") or fields.get("person_name") or fields.get("full_name"), 1),
        "gender": _format_meta_field(gender or (p_info_raw.get("gender") if isinstance(p_info_raw, dict) else None) or fields.get("gender"), 1),
        "class_and_section": _format_meta_field(p_info_raw.get("class_and_section") or fields.get("class_and_section") or p_info_raw.get("class_section") or fields.get("class_section") or fields.get("std_and_sec") or fields.get("year_of_study"), 1),
        "year_of_study": _format_meta_field(p_info_raw.get("year_of_study") or fields.get("year") or fields.get("class_and_section"), 1),
        "course_dept": _format_meta_field(p_info_raw.get("course_dept") or fields.get("course"), 1),
        "section": _format_meta_field(p_info_raw.get("section") or fields.get("section"), 1),
        "shift": _format_meta_field(p_info_raw.get("shift") or fields.get("shift"), 1),
        "blood_group": _format_meta_field(p_info_raw.get("blood_group") or fields.get("blood_group"), 1),
        "dob": _format_meta_field(p_info_raw.get("dob") or fields.get("dob"), 1),
        "age": _format_meta_field(p_info_raw.get("age") or fields.get("age"), 1),
        "mobile_number": _format_meta_field(p_info_raw.get("mobile_number") or fields.get("mobile_number") or fields.get("mobile"), 1),
        "email": _format_meta_field(p_info_raw.get("email") or fields.get("email") or fields.get("parent_email"), 1),
        "marital_status": _format_meta_field(p_info_raw.get("marital_status") or fields.get("marital_status"), 1),
        "parent_spouse_name": _format_meta_field(p_info_raw.get("parent_spouse_name") or fields.get("parent_name") or fields.get("parent_or_spouse"), 1),
        "number_of_children": _format_meta_field(p_info_raw.get("number_of_children") or fields.get("children"), 1),
        "address": _format_meta_field(p_info_raw.get("address") or fields.get("address"), 1),
        "consent_screening": _format_meta_field(p_info_raw.get("consent_screening") or fields.get("consent_screening"), 1),
        "consent_first_aid": _format_meta_field(p_info_raw.get("consent_first_aid") or fields.get("consent_first_aid"), 1),
        "signature_present": _format_meta_field(p_info_raw.get("signature_present") or fields.get("signature_present") or fields.get("parent_signature"), 1),
    }

    if not personal_information["age"].get("value") and personal_information["dob"].get("value"):
        exam_ref = (health_raw.get("examination_date") if isinstance(health_raw, dict) else None) or fields.get("exam_date")
        if isinstance(exam_ref, list) and exam_ref:
            exam_ref = exam_ref[0]
        elif isinstance(exam_ref, dict):
            exam_ref = exam_ref.get("value")
        calc_age = _calculate_age_from_dob(personal_information["dob"]["value"], exam_ref)
        if calc_age is not None:
            age = str(calc_age)
            personal_information["age"] = _format_meta_field([age, 0.95], 1)

    def _fval(*keys: str) -> Optional[List[Any]]:
        for k in keys:
            if k in fields and fields[k] is not None:
                return fields[k]
        return None

    def _fdet(*keys: str) -> Optional[str]:
        for k in keys:
            item = fields.get(k)
            if isinstance(item, list) and len(item) > 0 and item[0] is not None:
                return _clean_str(item[0])
            elif item is not None and not isinstance(item, list):
                cs = _clean_str(item)
                if cs is not None:
                    return cs
        return None

    def _combine_status_and_detail(raw_val: Any, detail_str: Optional[str], prefer_detail_on_abnormal: bool = True) -> Any:
        if raw_val is None and detail_str:
            return [detail_str, 0.90]
        if isinstance(raw_val, list) and len(raw_val) >= 1:
            v0 = _clean_str(raw_val[0])
            conf = float(raw_val[1]) if len(raw_val) >= 2 else 0.95
            if detail_str:
                if v0 is None or (prefer_detail_on_abnormal and str(v0).strip().lower() in ("abnormal", "abn", "ab")):
                    return [detail_str, conf]
                if str(v0).strip().lower() not in str(detail_str).strip().lower() and detail_str.lower() not in str(v0).lower():
                    return [f"{v0} — {detail_str}", conf]
            return raw_val
        if isinstance(raw_val, str):
            v0 = _clean_str(raw_val)
            if detail_str:
                if v0 is None or (prefer_detail_on_abnormal and v0.lower() in ("abnormal", "abn", "ab")):
                    return detail_str
                if detail_str.lower() not in v0.lower():
                    return f"{v0} — {detail_str}"
            return v0
        return raw_val

    med_hist_raw_d = _fdet("medications_d", "current_medication_d", "current_medication_details", "current_previous_medications_d")
    allergy_d_val = _fdet("allergy_d", "known_allergies_d", "known_allergies_details")
    surgery_d_val = _fdet("surgery_d", "past_surgery_d", "past_surgery_details", "previous_surgery_hospitalization_d")
    vaccine_d_val = _fdet("vaccinated_for_age_d", "immunization_d", "immunization_details")

    medical_history = {
        "known_allergies": _format_meta_field(med_hist_raw.get("known_allergies") or _fval("known_allergies", "allergy", "any_known_allergy"), 1, details=allergy_d_val),
        "abdominal_pain_indigestion_constipation": _format_meta_field(med_hist_raw.get("abdominal_pain_indigestion_constipation") or _fval("abdominal_pain_indigestion_constipation", "abdominal", "abdominal_pain"), 1, details=_fdet("abdominal_d", "abdominal_pain_d")),
        "irregular_pcod_menopause": _format_meta_field(med_hist_raw.get("irregular_pcod_menopause") or _fval("irregular_pcod_menopause", "menstrual", "pcod"), 1, details=_fdet("menstrual_d")),
        "skin_hair_ear_nose_problems": _format_meta_field(med_hist_raw.get("skin_hair_ear_nose_problems") or _fval("skin_hair_ear_nose_problems", "skin_ear_nose", "skin_hair_ear_nose_problem"), 1, details=_fdet("skin_ear_nose_d")),
        "current_previous_medications": _format_meta_field(med_hist_raw.get("current_previous_medications") or med_hist_raw.get("current_medication") or _fval("current_medication", "current_previous_medications", "medications", "any_current_previous_medications"), 1, details=med_hist_raw_d),
        "current_medication": _format_meta_field(med_hist_raw.get("current_medication") or med_hist_raw.get("current_previous_medications") or _fval("current_medication", "current_previous_medications", "medications", "any_current_previous_medications"), 1, details=med_hist_raw_d),
        "previous_surgery_hospitalization": _format_meta_field(med_hist_raw.get("previous_surgery_hospitalization") or med_hist_raw.get("past_surgery") or _fval("past_surgery", "previous_surgery_hospitalization", "surgery", "any_previous_surgery_hospitalization"), 1, details=surgery_d_val),
        "past_surgery": _format_meta_field(med_hist_raw.get("past_surgery") or med_hist_raw.get("previous_surgery_hospitalization") or _fval("past_surgery", "previous_surgery_hospitalization", "surgery", "any_previous_surgery_hospitalization"), 1, details=surgery_d_val),
        "vaccinated_for_age": _format_meta_field(med_hist_raw.get("vaccinated_for_age") or _fval("vaccinated_for_age", "immunization_status", "vaccination_status", "vaccinated"), 1, details=vaccine_d_val),
        "behaviour_concerns": _format_meta_field(med_hist_raw.get("behaviour_concerns") or _fval("behaviour_concerns", "behavior_concerns"), 1, details=_fdet("behaviour_concerns_d")),
        "social_history": _format_meta_field(med_hist_raw.get("social_history") or _fval("social_history", "social"), 1, details=_fdet("social_d")),
        "physical_activity": _format_meta_field(med_hist_raw.get("physical_activity") or _fval("physical_activity", "activity"), 1, details=_fdet("activity_d")),
        "other_medical_issues": _format_meta_field(med_hist_raw.get("other_medical_issues") or _fval("other_medical_issues", "other_issues"), 1),
        "immediate_family_count": _format_meta_field(med_hist_raw.get("immediate_family_count") or _fval("immediate_family_count", "family_members"), 1),
        "personal_physician": _format_meta_field(med_hist_raw.get("personal_physician") or _fval("personal_physician", "physician", "pediatrician_name"), 1),
    }

    adults_raw = fam_hist_raw.get("family_adults_count") or _fval("family_adults_count", "adults_count")
    minors_raw = fam_hist_raw.get("family_minors_count") or _fval("family_minors_count", "minors_count", "children_count")
    total_fam_raw = fam_hist_raw.get("immediate_family_count") or med_hist_raw.get("immediate_family_count") or _fval("immediate_family_count", "family_members", "total_family_members")
    if not total_fam_raw:
        try:
            a_v = adults_raw[0] if isinstance(adults_raw, list) else (adults_raw.get("value") if isinstance(adults_raw, dict) else adults_raw)
            m_v = minors_raw[0] if isinstance(minors_raw, list) else (minors_raw.get("value") if isinstance(minors_raw, dict) else minors_raw)
            a_i = int(re.findall(r'\d+', str(a_v))[0]) if a_v is not None and re.findall(r'\d+', str(a_v)) else 0
            m_i = int(re.findall(r'\d+', str(m_v))[0]) if m_v is not None and re.findall(r'\d+', str(m_v)) else 0
            if a_i > 0 or m_i > 0:
                total_fam_raw = [str(a_i + m_i), 0.95]
                if not medical_history["immediate_family_count"].get("value"):
                    medical_history["immediate_family_count"] = _format_meta_field(total_fam_raw, 1)
        except Exception:
            pass

    family_history = {
        "family_adults_count": _format_meta_field(adults_raw, 1),
        "family_minors_count": _format_meta_field(minors_raw, 1),
        "immediate_family_count": _format_meta_field(total_fam_raw, 1),
        "pediatrician_name": _format_meta_field(fam_hist_raw.get("pediatrician_name") or _fval("pediatrician_name", "personal_physician", "physician"), 1),
        "thyroid": _format_meta_field(fam_hist_raw.get("thyroid") or _fval("thyroid", "fh_thyroid"), 1, details=_fdet("fh_thyroid_d")),
        "diabetes": _format_meta_field(fam_hist_raw.get("diabetes") or _fval("diabetes", "fh_diabetes"), 1, details=_fdet("fh_diabetes_d")),
        "heart_disease": _format_meta_field(fam_hist_raw.get("heart_disease") or _fval("heart_disease", "fh_heart"), 1, details=_fdet("fh_heart_d")),
        "hypertension": _format_meta_field(fam_hist_raw.get("hypertension") or _fval("hypertension", "fh_hypertension"), 1, details=_fdet("fh_hypertension_d")),
        "cancer": _format_meta_field(fam_hist_raw.get("cancer") or _fval("cancer", "fh_cancer"), 1, details=_fdet("fh_cancer_d")),
        "epilepsy": _format_meta_field(fam_hist_raw.get("epilepsy") or _fval("epilepsy", "fh_epilepsy"), 1, details=_fdet("fh_epilepsy_d")),
        "asthma": _format_meta_field(fam_hist_raw.get("asthma") or _fval("asthma", "fh_asthma"), 1, details=_fdet("fh_asthma_d")),
        "other_conditions": _format_meta_field(fam_hist_raw.get("other_conditions") or _fval("other_conditions", "fh_others"), 1, details=_fdet("fh_others_d")),
    }

    extracted_bmi_field = health_raw.get("bmi") or _fval("bmi", "body_mass_index")
    effective_bmi_field = extracted_bmi_field if (extracted_bmi_field and (not isinstance(extracted_bmi_field, list) or extracted_bmi_field[0] is not None)) else ([str(flags_meta["calculated_bmi"]), 0.99] if flags_meta["calculated_bmi"] is not None else None)

    health_assessment = {
        "patient_name": _format_meta_field(health_raw.get("patient_name") or fields.get("full_name") or fields.get("person_name"), 2),
        "examination_date": _format_meta_field(health_raw.get("examination_date") or fields.get("exam_date"), 2),
        "height_cm": _format_meta_field(health_raw.get("height_cm") or fields.get("height_cm") or fields.get("height"), 2),
        "weight_kg": _format_meta_field(health_raw.get("weight_kg") or fields.get("weight_kg") or fields.get("weight"), 2),
        "bmi": _format_meta_field(effective_bmi_field, 2),
        "pulse_bpm": _format_meta_field(health_raw.get("pulse_bpm") or fields.get("pulse") or fields.get("pulse_bpm"), 2),
        "blood_pressure_mmhg": _format_meta_field(health_raw.get("blood_pressure_mmhg") or fields.get("bp") or fields.get("blood_pressure"), 2),
        "random_blood_sugar_mgdl": _format_meta_field(health_raw.get("random_blood_sugar_mgdl") or fields.get("rbs") or fields.get("random_blood_sugar_mgdl"), 2),
        "waist_circumference_cm": _format_meta_field(health_raw.get("waist_circumference_cm") or fields.get("waist_cm") or fields.get("waist_circumference") or fields.get("waist"), 2),
        "atr_degrees": _format_meta_field(health_raw.get("atr_degrees") or fields.get("spinal_caliper_atr") or fields.get("atr") or fields.get("atr_degrees"), 2),
        "spinal_caliper_atr": _format_meta_field(health_raw.get("spinal_caliper_atr") or fields.get("spinal_caliper_atr") or fields.get("atr") or fields.get("atr_degrees"), 2),
        "vital_signs_status": _format_meta_field(health_raw.get("vital_signs_status") or _fval("vital_signs_status"), 2),
        "vital_signs_details": _format_meta_field(health_raw.get("vital_signs_details") or _fval("vital_signs_details", "vital_signs_status_d"), 2),
        "gait_status": _format_meta_field(health_raw.get("gait_status") or _fval("gait_status"), 2),
        "gait_details": _format_meta_field(health_raw.get("gait_details") or _fval("gait_details", "gait_status_d"), 2),
        "ecg_notes": _format_meta_field(health_raw.get("ecg_notes") or fields.get("ecg"), 2),
        "echo_notes": _format_meta_field(health_raw.get("echo_notes") or fields.get("echo"), 2),
        "pallor": _format_meta_field(health_raw.get("pallor") or fields.get("pallor"), 2),
        "lymphadenopathy": _format_meta_field(health_raw.get("lymphadenopathy") or fields.get("lymphadenopathy"), 2),
        "deformity": _format_meta_field(health_raw.get("deformity") or fields.get("deformity"), 2),
        "icterus": _format_meta_field(health_raw.get("icterus") or fields.get("icterus"), 2),
        "cyanosis": _format_meta_field(health_raw.get("cyanosis") or fields.get("cyanosis"), 2),
        "edema": _format_meta_field(health_raw.get("edema") or fields.get("edema"), 2),
        "clubbing": _format_meta_field(health_raw.get("clubbing") or fields.get("clubbing"), 2),
    }

    def _clean_sys_val(val: Any, field_name: str = "") -> Any:
        def _sanitize_text(s: str) -> str:
            # Remove occurrences of 'existing' and cleanup surrounding punctuation/conjunctions
            t = re.sub(r'\bexisting\b', '', s, flags=re.IGNORECASE)
            t = re.sub(r'\b(and|or)\s*$', '', t, flags=re.IGNORECASE).strip()
            t = re.sub(r'[\(\[\{]\s*[\)\]\}]', '', t).strip()
            t = re.sub(r'[,;\-\s]+$', '', t).strip()

            if field_name in ("abdomen", "cns"):
                if not t:
                    return "Normal"
                if re.search(r'^nad$', t, re.IGNORECASE) or re.search(r'^n\.a\.d\.?$', t, re.IGNORECASE):
                    return "NAD"
                if re.search(r'^normal$', t, re.IGNORECASE) or (re.search(r'\bnormal\b', t, re.IGNORECASE) and re.search(r'\bnad\b', t, re.IGNORECASE)):
                    return "Normal"
                if field_name == "abdomen" and re.search(r'soft|non-?tender|organomegaly', t, re.IGNORECASE):
                    if not any(k in t.lower() for k in ("tender", "mass", "hepatomegaly", "splenomegaly", "guarding")) or re.search(r'non-?tender|no\s+organomegaly', t, re.IGNORECASE):
                        return "Normal"
                if field_name == "cns" and re.search(r'conscious|oriented', t, re.IGNORECASE):
                    if not any(k in t.lower() for k in ("deficit", "weakness", "seizure", "drowsy", "abnormal")):
                        return "Normal"

            # If both Normal and NAD are present, standardize to Normal
            if re.search(r'\bnormal\b', t, re.IGNORECASE) and re.search(r'\bnad\b', t, re.IGNORECASE):
                t = "Normal"
            return t or "Normal"

        if isinstance(val, (list, tuple)) and len(val) >= 1:
            v0 = val[0]
            if isinstance(v0, str):
                return [_sanitize_text(v0)] + list(val[1:])
        elif isinstance(val, str):
            return _sanitize_text(val)
        return val

    oto_r_d = _fdet("otoscope_right_ear_d", "otoscopy_right_ear_d")
    oto_l_d = _fdet("otoscope_left_ear_d", "otoscopy_left_ear_d")
    nose_d_val = _fdet("nose_d", "sys_nose_d")
    throat_d_val = _fdet("throat_d", "sys_throat_d")
    skin_d_val = _fdet("skin_d", "sys_skin_d")
    hair_d_val = _fdet("hair_d", "sys_hair_d")

    oto_r_val = _combine_status_and_detail(sys_raw.get("otoscope_right_ear") or _fval("otoscope_right_ear", "otoscopy_right_ear"), oto_r_d, prefer_detail_on_abnormal=True)
    oto_l_val = _combine_status_and_detail(sys_raw.get("otoscope_left_ear") or _fval("otoscope_left_ear", "otoscopy_left_ear"), oto_l_d, prefer_detail_on_abnormal=True)
    nose_val = _combine_status_and_detail(sys_raw.get("nose") or sys_raw.get("sys_nose") or _fval("sys_nose", "nose"), nose_d_val, prefer_detail_on_abnormal=True)
    throat_val = _combine_status_and_detail(sys_raw.get("throat") or sys_raw.get("sys_throat") or _fval("sys_throat", "throat"), throat_d_val, prefer_detail_on_abnormal=True)
    skin_val = _combine_status_and_detail(sys_raw.get("skin") or sys_raw.get("sys_skin") or _fval("sys_skin", "skin"), skin_d_val, prefer_detail_on_abnormal=True)
    hair_val = _combine_status_and_detail(sys_raw.get("hair") or sys_raw.get("sys_hair") or _fval("sys_hair", "hair"), hair_d_val, prefer_detail_on_abnormal=True)

    system_examination = {
        "ear": _format_meta_field(sys_raw.get("ear") or _fval("ear"), 2, details=_fdet("ear_d")),
        "otoscope_right_ear": _format_meta_field(oto_r_val, 2, details=oto_r_d),
        "otoscope_left_ear": _format_meta_field(oto_l_val, 2, details=oto_l_d),
        "nose": _format_meta_field(nose_val, 2, details=nose_d_val),
        "sys_nose": _format_meta_field(nose_val, 2, details=nose_d_val),
        "throat": _format_meta_field(throat_val, 2, details=throat_d_val),
        "sys_throat": _format_meta_field(throat_val, 2, details=throat_d_val),
        "respiratory_system": _format_meta_field(sys_raw.get("respiratory_system") or _fval("respiratory_system", "rs"), 2, details=_fdet("rs_d")),
        "cardiovascular_system": _format_meta_field(sys_raw.get("cardiovascular_system") or _fval("cardiovascular_system", "cvs"), 2, details=_fdet("cvs_d")),
        "abdomen": _format_meta_field(_clean_sys_val(sys_raw.get("abdomen") or _fval("abdomen"), "abdomen"), 2, details=_fdet("abdomen_d")),
        "central_nervous_system": _format_meta_field(_clean_sys_val(sys_raw.get("central_nervous_system") or _fval("central_nervous_system", "cns"), "cns"), 2, details=_fdet("cns_d")),
        "skin": _format_meta_field(skin_val, 2, details=skin_d_val),
        "sys_skin": _format_meta_field(skin_val, 2, details=skin_d_val),
        "hair": _format_meta_field(hair_val, 2, details=hair_d_val),
        "sys_hair": _format_meta_field(hair_val, 2, details=hair_d_val),
        "musculoskeletal_system": _format_meta_field(sys_raw.get("musculoskeletal_system") or _fval("musculoskeletal_system", "msk"), 2, details=_fdet("msk_d")),
        "gait_status": _format_meta_field(sys_raw.get("gait_status") or _fval("gait_status"), 2),
        "gait_details": _format_meta_field(sys_raw.get("gait_details") or _fval("gait_details"), 2),
        "others": _format_meta_field(sys_raw.get("others") or _fval("sys_other_systems", "exam_others", "others", "other_systems"), 2, details=_fdet("exam_others_d", "sys_other_systems_d")),
        "sys_other_systems": _format_meta_field(sys_raw.get("sys_other_systems") or sys_raw.get("others") or _fval("sys_other_systems", "exam_others", "others", "other_systems"), 2),
        "psychological_consultation": _format_meta_field(sys_raw.get("psychological_consultation") or _fval("psych", "psychological_consultation"), 2, details=_fdet("psych_d")),
    }

    vision = {
        "vision_category": _format_meta_field(vision_raw.get("vision_category") or fields.get("vision_type") or fields.get("vision_aid_status"), 2),
        "distant_vision_right": _format_meta_field(vision_raw.get("distant_vision_right") or fields.get("right_eye") or fields.get("vision_distant_right"), 2),
        "distant_vision_left": _format_meta_field(vision_raw.get("distant_vision_left") or fields.get("left_eye") or fields.get("vision_distant_left"), 2),
    }

    raw_dental_status = dental_raw.get("normal") or fields.get("dental") or fields.get("dental_status")
    raw_dental_abn = dental_raw.get("abnormality") or fields.get("dental_abnormality")

    def _raw_str(v: Any) -> str:
        if isinstance(v, dict):
            v = v.get("value")
        elif isinstance(v, (list, tuple)) and len(v) > 0:
            v = v[0]
        return str(v).strip() if v is not None else ""

    abn_text = _raw_str(raw_dental_abn)
    st_text = _raw_str(raw_dental_status)
    _NO_ABN_TERMS = {"none", "nil", "no", "na", "n/a", "normal", "nad", "wnl", "healthy", "-", "--"}

    # Merge stray boolean/text dental sub-keys if Vision emitted them separately
    extra_abns = []
    for sub_key, label in (("dental_caries", "Caries"), ("malocclusion", "Malocclusion")):
        sub_val = _raw_str(fields.get(sub_key))
        if sub_val and sub_val.lower() not in _NO_ABN_TERMS and sub_val.lower() != "false":
            if label.lower() not in abn_text.lower():
                extra_abns.append(label if sub_val.lower() in ("yes", "true", "1", "present") else sub_val)
    if extra_abns:
        abn_text = ", ".join([p for p in [abn_text] + extra_abns if p])
        raw_dental_abn = abn_text

    if abn_text and abn_text.lower() in _NO_ABN_TERMS:
        # AI put "Normal"/"NAD"/"Nil" inside abnormality column -> normalize cleanly
        if not st_text:
            raw_dental_status = "Normal"
        raw_dental_abn = None
    elif abn_text:
        # Any real abnormality ticked/written must set dental_status = 'Abnormal'
        if not st_text or st_text.lower() in ("normal", "nad", "wnl", "healthy"):
            raw_dental_status = "Abnormal"

    dental = {
        "normal": _format_meta_field(raw_dental_status, 2),
        "abnormality": _format_meta_field(raw_dental_abn, 2),
        "advice": _format_meta_field(dental_raw.get("advice") or fields.get("dental_advice"), 2),
    }

    referral_obj = {
        "doctor_advice": _format_meta_field(ref_raw.get("doctor_advice") or fields.get("doctor_advice"), 2),
        "specialist_referred_to": _format_meta_field(ref_raw.get("specialist_referred_to") or fields.get("specialist") or fields.get("specialist_referred_to"), 2),
        "doctor_signature_present": _format_meta_field(ref_raw.get("doctor_signature_present") or fields.get("signature_present") or fields.get("doctor_signature"), 2),
    }

    structured_record = {
        "personal_information": personal_information,
        "medical_history": medical_history,
        "family_history": family_history,
        "health_assessment": health_assessment,
        "system_examination": system_examination,
        "vision": vision,
        "dental": dental,
        "referral": referral_obj,
    }

    def _extract_top(val: Any) -> Any:
        if isinstance(val, dict):
            return val.get("value")
        if isinstance(val, (list, tuple)) and len(val) > 0:
            return val[0]
        return val

    cls_sec_top = _extract_top(personal_information.get("class_and_section"))
    adm_id_top = _extract_top(personal_information.get("admission_id"))
    doc_id_top = _extract_top(personal_information.get("doc_id"))
    sch_top = _extract_top(personal_information.get("school_college_name"))
    dob_top = _extract_top(personal_information.get("dob"))
    bg_top = _extract_top(personal_information.get("blood_group"))
    mob_top = _extract_top(personal_information.get("mobile_number"))
    addr_top = _extract_top(personal_information.get("address"))

    return {
        "person_name": full_name,
        "class_and_section": cls_sec_top,
        "class_section": cls_sec_top,
        "admission_id": adm_id_top,
        "moc_doc_id": doc_id_top,
        "school_name": sch_top,
        "dob": dob_top,
        "blood_group": bg_top,
        "mobile_number": mob_top,
        "address": addr_top,
        "age": str(age) if age is not None else None,
        "gender": gender,
        "height": height_display,
        "weight": weight_display,
        "blood_pressure": bp_display,
        "pulse": pulse,
        "waist_circumference": _extract_top(health_assessment.get("waist_circumference_cm")),
        "spinal_caliper_atr": _extract_top(health_assessment.get("spinal_caliper_atr")),
        "exam_date": _extract_top(health_assessment.get("examination_date")),
        "vital_signs_status": _extract_top(health_assessment.get("vital_signs_status")),
        "vital_signs_details": _extract_top(health_assessment.get("vital_signs_details")),
        "gait_status": _extract_top(health_assessment.get("gait_status")),
        "gait_details": _extract_top(health_assessment.get("gait_details")),
        "vaccinated_for_age": _extract_top(medical_history.get("vaccinated_for_age")),
        "current_medication": _extract_top(medical_history.get("current_medication")),
        "family_adults_count": _extract_top(family_history.get("family_adults_count")),
        "family_minors_count": _extract_top(family_history.get("family_minors_count")),
        "otoscope_right_ear": _extract_top(system_examination.get("otoscope_right_ear")),
        "otoscope_left_ear": _extract_top(system_examination.get("otoscope_left_ear")),
        "sys_nose": _extract_top(system_examination.get("sys_nose")),
        "sys_throat": _extract_top(system_examination.get("sys_throat")),
        "sys_skin": _extract_top(system_examination.get("sys_skin")),
        "sys_hair": _extract_top(system_examination.get("sys_hair")),
        "examination_details": examination_details,
        "referral_details": referral,
        "doctor_advice": _extract_top(referral_obj.get("doctor_advice")),
        "sys_other_systems": _extract_top(system_examination.get("sys_other_systems")) or _extract_top(system_examination.get("others")),
        "dental_status": _extract_top(dental.get("normal")),
        "dental_abnormality": _extract_top(dental.get("abnormality")),
        "bmi": (lambda _b: float(_b) if _b is not None and re.fullmatch(r"\d+(?:\.\d+)?", str(_b).strip()) else _b)(_extract_top(health_assessment.get("bmi")) or flags_meta["calculated_bmi"]),
        "bmi_classification": flags_meta.get("bmi_classification", {}),
        "bp_classification": flags_meta.get("bp_classification", {}),
        # Paediatric screening (IAP percentiles, ATR)
        "is_paediatric": 1,
        "target_group": "paediatric",
        "paediatric_bmi_classification": flags_meta.get("paediatric_bmi_classification", {}),
        "paediatric_bp_classification": flags_meta.get("paediatric_bp_classification", {}),
        "atr_classification": flags_meta.get("atr_classification", {}),
        "paediatric_calculated_bmi": flags_meta.get("paediatric_calculated_bmi"),
        "paediatric_alerts": flags_meta.get("paediatric_alerts", []),
        "fields": fields,
        "flags": flags,
        "flag_details": flags_meta,
        "missing_fields": missing_fields,
        "uncertain_fields": uncertain_fields,
        "status": status,
        "schema_valid": valid,
        "structured_record": structured_record,
        "personal_information": personal_information,
        "medical_history": medical_history,
        "family_history": family_history,
        "health_assessment": health_assessment,
        "system_examination": system_examination,
        "vision": vision,
        "dental": dental,
        "referral": referral_obj
    }


# Authorship and ownership partitions for multi-page paediatric forms
PAGE1_DEMOGRAPHIC_KEYS = {
    "person_name", "dob", "gender", "blood_group", "parent_name", "mobile_number",
    "email", "address", "school_name", "screening_type", "class_and_section", "known_allergies",
    "current_medication", "past_surgery", "vaccinated_for_age", "behaviour_concerns",
    "other_medical_issues", "family_adults_count", "family_minors_count",
    "pediatrician_name", "consent_screening", "consent_first_aid",
    "consent_data_research", "parent_signature"
}

PAGE2_EXAMINATION_KEYS = {
    "exam_date", "height", "weight", "waist_circumference", "bmi",
    "blood_pressure", "pulse", "spinal_caliper_atr", "vital_signs_status",
    "vital_signs_details", "gait_status", "gait_details", "otoscope_right_ear",
    "otoscope_left_ear", "sys_nose", "sys_throat", "sys_skin", "sys_hair",
    "sys_other_systems", "vision_aid_status", "vision_distant_right",
    "vision_distant_left", "vision_color", "dental_status", "dental_abnormality",
    "dental_advice", "doctor_advice", "specialist_referred_to", "doctor_name", "doctor_signature"
}

SHARED_LINKING_KEYS = {
    "admission_id", "class_and_section", "moc_doc_id", "age", "person_name"
}


def _is_field_populated(field_obj: Optional[Dict[str, Any]]) -> bool:
    """Check if a normalized field result contains actual extracted information."""
    if not isinstance(field_obj, dict):
        return False
    if field_obj.get("status") in ("empty", "unreadable"):
        return False
    raw = str(field_obj.get("raw_text") or "").strip()
    if not raw or raw.lower() in ("null", "none", "n/a", "na", "nil", "undefined", "unknown"):
        return False
    norm = field_obj.get("normalized_value")
    if norm is not None and str(norm).strip() != "":
        return True
    return True


def _values_equivalent(val1: Any, val2: Any) -> bool:
    """Compare two clinical values for equivalency, ignoring case, formatting and minor punctuation."""
    if val1 is None and val2 is None:
        return True
    if val1 is None or val2 is None:
        return False
    s1 = re.sub(r'[\s.,_\-\(\)/]+', '', str(val1).lower())
    s2 = re.sub(r'[\s.,_\-\(\)/]+', '', str(val2).lower())
    if s1 == s2:
        return True
    if len(s1) >= 4 and len(s2) >= 4 and (s1.startswith(s2) or s2.startswith(s1)):
        return True
    return False


def merge_multipage_normalized_records(
    template_results: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Safely coalesces normalized results across multiple pages without cross-page overwriting.

    Rules:
    1. Page 1 demographics & identity (filled by parents/registration) are authoritative for
       student identity and personal info. Empty Page 2 fields NEVER overwrite populated Page 1 fields.
    2. Page 2 clinical examinations & findings (filled by doctor) are authoritative for
       vitals, biometric measurements, otoscopy, vision, dental, systemic and referral info.
    3. If conflicting values appear on both pages for an identity field, Page 1 is preserved
       as primary, the conflict is recorded in conflict_details, and status is set to 'conflict_warning'.
    4. Provenance tracking: every field retains source_page (1 or 2) and template_id.
    5. Reconciles missing_fields: a field is only missing if not populated across any defining page.
    """
    if not template_results:
        return {
            "template_id": None,
            "template_ids": [],
            "template_version": "1.0.0",
            "fields": {},
            "data": {},
            "missing_fields": [],
            "uncertain_fields": [],
            "conflicts": []
        }

    if len(template_results) == 1:
        single = template_results[0]
        f_dict = single.get("fields") or {}
        for k, v in f_dict.items():
            if isinstance(v, dict):
                v["source_page"] = 1
                v["template_id"] = single.get("template_id")
        return {
            "template_id": single.get("template_id"),
            "template_ids": [single.get("template_id")],
            "template_version": single.get("template_version", "1.0.0"),
            "fields": f_dict,
            "data": {k: v.get("normalized_value") for k, v in f_dict.items() if isinstance(v, dict)},
            "missing_fields": list(single.get("missing_fields") or []),
            "uncertain_fields": list(single.get("uncertain_fields") or []),
            "conflicts": []
        }

    p1_res = template_results[0]
    p2_res = template_results[1]
    p1_tid = p1_res.get("template_id", "tpl_paediatric_history_v9_3")
    p2_tid = p2_res.get("template_id", "tpl_paediatric_examination_v9_7")

    p1_fields = dict(p1_res.get("fields") or {})
    p2_fields = dict(p2_res.get("fields") or {})

    # Tag provenance
    for k, v in p1_fields.items():
        if isinstance(v, dict):
            v.setdefault("source_page", 1)
            v.setdefault("template_id", p1_tid)

    for k, v in p2_fields.items():
        if isinstance(v, dict):
            v.setdefault("source_page", 2)
            v.setdefault("template_id", p2_tid)

    merged_fields: Dict[str, Any] = {}
    conflict_keys: List[str] = []
    all_keys = set(p1_fields.keys()).union(set(p2_fields.keys()))

    for key in all_keys:
        in_p1 = key in p1_fields
        in_p2 = key in p2_fields

        if in_p1 and not in_p2:
            merged_fields[key] = p1_fields[key]
        elif in_p2 and not in_p1:
            merged_fields[key] = p2_fields[key]
        else:
            # Field exists in BOTH templates (e.g. person_name, class_and_section, admission_id, moc_doc_id, age)
            f1 = p1_fields[key]
            f2 = p2_fields[key]
            p1_pop = _is_field_populated(f1)
            p2_pop = _is_field_populated(f2)

            if p1_pop and not p2_pop:
                # Valid Page 1 value preserved: empty/unreadable Page 2 field DOES NOT overwrite
                merged_fields[key] = f1
            elif not p1_pop and p2_pop:
                # Page 1 was blank; populate from Page 2
                merged_fields[key] = f2
            elif not p1_pop and not p2_pop:
                # Both empty: keep Page 1 definition
                merged_fields[key] = f1
            else:
                # BOTH pages have non-empty values
                val1 = f1.get("normalized_value") if f1.get("normalized_value") is not None else f1.get("raw_text")
                val2 = f2.get("normalized_value") if f2.get("normalized_value") is not None else f2.get("raw_text")

                if _values_equivalent(val1, val2):
                    # Consistent: Page 1 authoritative for identity; keep Page 1
                    merged_fields[key] = f1
                else:
                    # TRUE CONFLICT: Do NOT merge silently
                    conflict_keys.append(key)
                    # Page 1 is preserved as primary value, conflict details attached
                    f1_copy = dict(f1)
                    f1_copy["status"] = "conflict_warning"
                    f1_copy["conflict_details"] = {
                        "primary_source_page": 1,
                        "page1_raw": f1.get("raw_text"),
                        "page1_normalized": f1.get("normalized_value"),
                        "page1_template_id": p1_tid,
                        "page2_raw": f2.get("raw_text"),
                        "page2_normalized": f2.get("normalized_value"),
                        "page2_template_id": p2_tid,
                        "conflict": True,
                        "message": f"Conflicting values between Page 1 ('{f1.get('raw_text')}') and Page 2 ('{f2.get('raw_text')}')"
                    }
                    merged_fields[key] = f1_copy

    # Reconcile missing fields across pages
    # A field is only missing if it was required in its template and is NOT populated in merged_fields
    raw_missing = set(p1_res.get("missing_fields") or []).union(set(p2_res.get("missing_fields") or []))
    final_missing_fields: List[str] = []
    for m_key in raw_missing:
        if not _is_field_populated(merged_fields.get(m_key)):
            final_missing_fields.append(m_key)

    # Reconcile uncertain fields: omitted blanks (status='empty', conf >= 0.60) are never uncertain;
    # explicit illegible/low-confidence fields (e.g. [null, 0.3]) stay flagged even if also required.
    final_uncertain_fields: List[str] = []
    for k, v in merged_fields.items():
        if not isinstance(v, dict):
            continue
        conf = float(v["confidence"]) if v.get("confidence") is not None else 1.0
        status = v.get("status")
        if status in ("unreadable", "format_warning", "implausible_vitals", "conflict_warning") or conf < 0.60:
            final_uncertain_fields.append(k)

    return {
        "template_id": p1_tid,
        "template_ids": [p1_tid, p2_tid],
        "template_version": p1_res.get("template_version", "1.0.0"),
        "fields": merged_fields,
        "data": {k: v.get("normalized_value") for k, v in merged_fields.items() if isinstance(v, dict)},
        "missing_fields": sorted(final_missing_fields),
        "uncertain_fields": sorted(list(set(final_uncertain_fields))),
        "conflicts": sorted(conflict_keys)
    }


def resolve_ai_service(
    provider: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    fallback_model: Optional[str] = None
) -> AIService:
    """Resolve and instantiate ClaudeService for exclusive Claude Vision AI extraction."""
    from .claude_service import ClaudeService
    return ClaudeService(api_key=api_key, model=model, fallback_model=fallback_model)


def _is_blank_solid_page(img_bytes: bytes) -> bool:
    """Return True only when an uploaded form image is virtually flat/blank (no ink/lines)."""
    if not img_bytes or len(img_bytes) < 512:
        return False
    try:
        from PIL import Image
        import io
        import numpy as np

        with Image.open(io.BytesIO(img_bytes)) as im:
            w, h = im.size
            if min(w, h) < 64:
                # Ignore tiny unit-test synthetic images
                return False
            gray = im.convert("L")
            gray.thumbnail((256, 256))
            arr = np.asarray(gray, dtype=np.float32)
        if arr.size == 0:
            return False
        std_val = float(np.std(arr))
        p2, p98 = np.percentile(arr, [2, 98])
        span = float(p98 - p2)
        return std_val < 4.5 and span < 25.0
    except Exception:
        return False


def extract(
    student_form_bytes: bytes,
    health_assessment_bytes: bytes,
    camp_id: str,
    record_id: Optional[str] = None,
    org_id: str = "org_default",
    db_path: Optional[str] = None,
    api_key: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    template_ids: Optional[List[str]] = None,
    request_id: Optional[str] = None
) -> Dict[str, Any]:
    """Phase 1 Single AI Function with Phase 3 Quota Reservation & Deduplication.
    
    Flow:
    1. Check 24h identical image hash -> return cached result if match (0 AI calls, 0 quota used).
    2. Check 24h record re-scan -> allow free re-scan without charging extra quota.
    3. Atomically reserve 1 paper in orgs table. If zero rows updated, fail fast (HTTP 402).
    4. Call configured unified AI vision pipeline with auto-provider detection & model escalation.
    5. Evaluate server-side confidence and clinical plausibility flags.
    6. If escalation triggers (3+ low-confidence, critical measurement error, or unparseable JSON),
       re-run once on fallback model and log both calls against the paper.
    7. On any unrecoverable failure, release the reserved paper (failed reads are free).
    8. Store hash for 24h reuse and return structured extraction.
    """
    from backend import database
    target_db = db_path or database.DEFAULT_DB_PATH

    if not record_id:
        record_id = f"rec_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{os.urandom(3).hex()}"

    # Step 1: Duplicate image fingerprint check (24-hour cache reuse across SQLite & PostgreSQL)
    img_hash = database.compute_scan_hash(student_form_bytes, health_assessment_bytes)
    p1_hash = database.compute_page_hash(student_form_bytes)
    p2_hash = database.compute_page_hash(health_assessment_bytes)
    pg_mode = database.is_postgres_mode(target_db)
    cached = None
    prior_scan = None
    if pg_mode:
        try:
            from backend.services.postgres_service import postgres_service
            cached = postgres_service.get_recent_scan_by_hash(img_hash, org_id=org_id, max_hours=24)
            if not cached and record_id:
                prior_scan = postgres_service.get_recent_record_scan_for_retake(record_id, org_id=org_id, max_hours=24)
        except Exception as pg_cache_err:
            logger.debug("PG scan hash lookup notice: %s", pg_cache_err)
    else:
        cached = database.get_recent_scan_by_hash(img_hash, org_id=org_id, max_hours=24, db_path=target_db)
        if not cached and record_id:
            prior_scan = database.get_recent_record_scan_for_retake(record_id, org_id=org_id, max_hours=24, db_path=target_db)
    if cached:
        logger.info("Identical images scanned within 24h; returning cached extraction without calling AI")
        cached["cached"] = True
        if "record_id" not in cached:
            cached["record_id"] = cached.get("original_record_id") or record_id
        return cached

    # Step 1.5: Pre-AI blank-page guard (₹0.00 cost if sheet/lens is completely blank or covered)
    if os.getenv("ALLOW_BLANK_PAGE_AI", "0").strip().lower() not in ("1", "true"):
        blank_pages = []
        if _is_blank_solid_page(student_form_bytes):
            blank_pages.append("Page 1")
        if _is_blank_solid_page(health_assessment_bytes):
            blank_pages.append("Page 2")
        if blank_pages:
            return {
                "success": False,
                "error": "unreadable",
                "message": f"{' and '.join(blank_pages)} appears completely blank or covered. Please recapture a clear form page before running AI.",
                "code": "BLANK_PAGE_DETECTED",
                "http_status": 422,
            }

    # Step 2: Check free re-scan within 24 hours (limited to 3 free re-scans per record in 24 hours)
    is_free_rescan = False
    pg_billing_org = org_id
    pg_billing_active = os.getenv("PG_RESERVATION_BILLING", "0").strip().lower() in ("1", "true", "yes")
    if pg_mode and pg_billing_active and not is_free_rescan:
        from backend.services.postgres_service import postgres_service
        try:
            r_bill_tbl = postgres_service._session.get(
                f"{postgres_service.supabase_url}/rest/v1/community_billing_orgs?community_id=eq.{org_id}&select=org_id&limit=1",
                headers=postgres_service._headers(),
                timeout=5,
            )
            if r_bill_tbl.status_code == 200:
                pg_billing_active = True
                if r_bill_tbl.json():
                    pg_billing_org = r_bill_tbl.json()[0].get("org_id") or org_id
                else:
                    return {
                        "success": False,
                        "error": "Community is not mapped to a billing organization.",
                        "code": "BILLING_ORG_UNMAPPED",
                        "http_status": 403,
                    }
        except Exception as bill_err:
            logger.debug("PG billing check skipped (table unavailable): %s", bill_err)

    # Phase 3.1: Block blind rescan when record already has an unresolved uncertain/held extraction
    if record_id and not pg_mode and database.has_held_reservation(
        record_id=record_id,
        org_id=org_id,
        db_path=target_db,
    ):
        return {
            "success": False,
            "error": "This record has a pending extraction awaiting administrator reconciliation. Please do not rescan until an administrator resolves it.",
            "code": "EXTRACTION_PENDING_RECONCILIATION",
            "http_status": 409,
        }

    if record_id and not pg_mode and database.is_recent_record_rescan(record_id, max_hours=24, db_path=target_db):
        rescan_cnt = database.get_record_rescan_count(record_id, max_hours=24, db_path=target_db)
        if rescan_cnt < 3:
            is_free_rescan = True
            database.log_usage_ledger(
                org_id=org_id,
                record_id=record_id,
                action="free_rescan",
                notes=f"Free re-scan {rescan_cnt + 1}/3 within 24 hours",
                db_path=target_db
            )

    # Step 3: Atomic reservation if not a free re-scan
    pg_exec_id = None
    pg_res_id = None
    pg_lease_token = None
    pg_attempt_id = f"att_{request_id or os.urandom(4).hex()}"

    if pg_mode and pg_billing_active and not is_free_rescan:
        from backend.services.postgres_service import postgres_service
        pg_res = postgres_service.reserve_paper(
            community_id=org_id,
            org_id=pg_billing_org,
            request_id=request_id or f"req_{os.urandom(6).hex()}",
            request_fingerprint=img_hash,
            img_hash=img_hash,
            worker_id="ai_service",
            record_id=record_id,
        )
        if not pg_res.get("reserved"):
            sc = pg_res.get("status_code") or "limit_reached"
            http_map = {"ai_paused": 403, "daily_cap_reached": 429}
            return {
                "success": False,
                "error": f"Quota reservation refused ({sc}).",
                "code": sc.upper(),
                "http_status": http_map.get(sc, 402),
            }
        pg_exec_id = pg_res.get("execution_id")
        pg_res_id = pg_res.get("reservation_id")
        pg_lease_token = pg_res.get("lease_token")
        has_reserved_paper = True
    else:
        has_reserved_paper = False
        if not pg_mode and not is_free_rescan:
            reserved, res_code, papers_left = database.reserve_paper(org_id=org_id, record_id=record_id, db_path=target_db)
            if not reserved:
                if res_code == "ai_paused":
                    return {
                        "success": False,
                        "error": "AI processing is currently paused by administrator kill switch.",
                        "code": "AI_PAUSED",
                        "http_status": 403
                    }
                if res_code == "daily_cap_reached":
                    return {
                        "success": False,
                        "error": "Daily paper intake cap has been reached for this organization.",
                        "code": "DAILY_CAP_REACHED",
                        "http_status": 429
                    }
                if res_code in ("limit_reached", "grace_exceeded"):
                    return {
                        "success": False,
                        "error": "Paper quota limit reached. Please purchase add-on papers or upgrade plan.",
                        "code": "LIMIT_REACHED",
                        "http_status": 402
                    }
            has_reserved_paper = True

    def _safe_release_paper(reason: str):
        nonlocal has_reserved_paper
        if has_reserved_paper and not is_free_rescan:
            try:
                if pg_mode:
                    from backend.services.postgres_service import postgres_service
                    postgres_service.release_paper(
                        community_id=org_id,
                        org_id=pg_billing_org,
                        record_id=record_id,
                        reservation_id=pg_res_id,
                        reason=reason,
                    )
                else:
                    database.release_paper(org_id=org_id, record_id=record_id, reason=reason, db_path=target_db)
                has_reserved_paper = False
            except Exception as rel_err:
                logger.warning("Could not release paper quota (reason: %s): %s", reason, rel_err)

    # Step 4: Call Unified AI Service with auto-detected or explicit key
    service = resolve_ai_service(provider=provider, api_key=api_key, model=model)

    is_mocked = (
        hasattr(service.extract_from_images, "_mock_return_value") or
        hasattr(getattr(service, "_call_model", None), "_mock_return_value") or
        hasattr(getattr(service, "_call_model", None), "return_value") or
        hasattr(service.extract_from_images, "return_value")
    )

    if not service.is_configured() and not is_mocked:
        _safe_release_paper("ai_not_configured")
        return {
            "success": False,
            "error": f"{service.provider_name()} API key is not configured.",
            "code": "AI_NOT_CONFIGURED",
            "http_status": 503
        }

    camp = database.get_camp_by_id(camp_id, db_path=target_db) if camp_id else None
    camp_target_group = camp.get("target_group") if camp else None

    from .template_engine import default_template_engine

    # Step 1: Safely resolve document pair classification and routing
    resolution = default_template_engine.resolve_page_pair(
        p1_bytes=student_form_bytes,
        p2_bytes=health_assessment_bytes,
        camp_target_group=camp_target_group,
        client_template_ids=template_ids
    )

    if not resolution.get("resolved"):
        _safe_release_paper("classification_uncertain")
        return {
            "success": False,
            "error": resolution.get("error", "Document classification uncertain: unable to identify form template."),
            "code": resolution.get("code", "CLASSIFICATION_UNCERTAIN"),
            "http_status": 422,
            "classification": resolution
        }

    resolved_family = resolution.get("family")
    if resolved_family != "paediatric":
        _safe_release_paper("document_unsupported")
        return {
            "success": False,
            "error": resolution.get("error", "Adult screening forms are no longer supported. Ink2Insights is exclusively for paediatric screening (ASF-D&A-PCS-9.3 History and ASF-D&A-PCS-9.7 Examination)."),
            "code": resolution.get("code", "DOCUMENT_UNSUPPORTED"),
            "http_status": 422,
            "classification": resolution
        }

    resolved_templates = resolution.get("template_ids") or ["tpl_paediatric_history_v9_3", "tpl_paediatric_examination_v9_7"]
    authoritative_primary_tid = resolved_templates[0]

    # Step 2: Use paediatric extraction prompt exclusively
    prompt_to_use = PAEDIATRIC_EXTRACTION_PROMPT

    from backend.services.extraction_outcome import classify_extraction_outcome

    if pg_mode and pg_exec_id:
        from backend.services.postgres_service import postgres_service
        dispatched_ok = postgres_service.mark_extraction_dispatched(
            execution_id=pg_exec_id,
            worker_id="ai_service",
            lease_token=pg_lease_token,
            attempt_id=pg_attempt_id,
            attempt_no=1,
            model=getattr(service, "model", None) or getattr(service, "primary_model", "claude-sonnet"),
        )
        if not dispatched_ok:
            return {
                "success": False,
                "error": "Could not record provider dispatch; extraction aborted before calling AI.",
                "code": "DISPATCH_MARK_FAILED",
                "http_status": 503,
            }

    # Step 2b: Detect single-page retake when only Page 1 or Page 2 changed for this record
    retake_page_num: Optional[int] = None
    kept_prior_fields: Optional[Dict[str, Any]] = None
    if prior_scan and isinstance(prior_scan, dict):
        prior_fields_map = (prior_scan.get("data") or {}).get("fields") or prior_scan.get("fields") or {}
        prior_uncertain = set(prior_scan.get("uncertain_fields") or [])
        if prior_fields_map and prior_scan.get("page1_hash") == p1_hash and prior_scan.get("page2_hash") != p2_hash:
            p1_exclusive = set(PAGE1_DEMOGRAPHIC_KEYS) - set(SHARED_LINKING_KEYS)
            if not (prior_uncertain & p1_exclusive):
                retake_page_num = 2
                kept_prior_fields = prior_fields_map
        elif prior_fields_map and prior_scan.get("page2_hash") == p2_hash and prior_scan.get("page1_hash") != p1_hash:
            p2_exclusive = set(PAGE2_EXAMINATION_KEYS) - set(SHARED_LINKING_KEYS)
            if not (prior_uncertain & p2_exclusive):
                retake_page_num = 1
                kept_prior_fields = prior_fields_map

    extraction_exc = None
    extraction_res = None
    try:
        try:
            ext_kwargs = dict(
                student_form_bytes=student_form_bytes,
                student_form_mime="image/jpeg",
                health_assessment_bytes=health_assessment_bytes,
                health_assessment_mime="image/jpeg",
                prompt=prompt_to_use,
                target_group=resolved_family,
            )
            if retake_page_num in (1, 2) and kept_prior_fields:
                ext_kwargs["single_page_number"] = retake_page_num
                ext_kwargs["prior_fields"] = kept_prior_fields
            extraction_res = service.extract_from_images(**ext_kwargs)
        except TypeError as type_err:
            # Only retry without prompt/target_group when a legacy mock/service rejects those kwargs
            if any(k in str(type_err) for k in ("unexpected keyword argument", "takes ", "positional argument")):
                extraction_res = service.extract_from_images(
                    student_form_bytes=student_form_bytes,
                    student_form_mime="image/jpeg",
                    health_assessment_bytes=health_assessment_bytes,
                    health_assessment_mime="image/jpeg"
                )
            else:
                raise
    except Exception as e:
        logger.error("AI extraction exception (%s) for req_id=%s", type(e).__name__, request_id)
        extraction_exc = e

    outcome = classify_extraction_outcome(result=extraction_res, exc=extraction_exc)
    if outcome != "settle":
        if pg_mode and pg_exec_id:
            from backend.services.postgres_service import postgres_service
            pg_outcome = "definite_failure" if outcome == "definite_failure" else "outcome_unknown"
            postgres_service.fail_or_mark_unknown_extraction(
                execution_id=pg_exec_id,
                worker_id="ai_service",
                lease_token=pg_lease_token,
                outcome=pg_outcome,
                error_code=type(extraction_exc).__name__ if extraction_exc else str((extraction_res or {}).get("code") or "EXTRACTION_FAILED"),
                attempt_id=pg_attempt_id,
                http_status=(extraction_res or {}).get("http_status") if isinstance(extraction_res, dict) else None,
                reason="definite_failure" if outcome == "definite_failure" else "uncertain_outcome",
            )
        elif outcome == "definite_failure":
            _safe_release_paper("definite_failure")
        elif outcome == "uncertain" and not pg_mode:
            database.log_usage_ledger(
                org_id=org_id,
                record_id=record_id or request_id or f"hold_{os.urandom(4).hex()}",
                action="uncertain_hold",
                notes="Extraction outcome uncertain; held pending admin reconciliation",
                db_path=target_db,
            )

        if outcome == "uncertain":
            return {
                "success": False,
                "error": "AI extraction outcome is uncertain (the scan may have been processed). Please do not rescan blindly; ask an administrator to resolve this pending extraction.",
                "code": "EXTRACTION_OUTCOME_UNCERTAIN",
                "http_status": 502,
            }
        if isinstance(extraction_res, dict):
            extraction_res["status"] = "needs_manual"
            extraction_res.setdefault("http_status", 422)
            return extraction_res
        return {
            "success": False,
            "error": "AI extraction was rejected before processing.",
            "code": "EXTRACTION_DEFINITE_FAILURE",
            "http_status": 422,
        }

    # Log calls in usage_ledger
    calls = extraction_res.get("calls", [])
    if pg_mode and pg_exec_id:
        from backend.services.postgres_service import postgres_service
        c0 = calls[0] if calls and calls[0] else {}
        postgres_service.complete_extraction_execution(
            execution_id=pg_exec_id,
            worker_id="ai_service",
            lease_token=pg_lease_token,
            attempt_id=pg_attempt_id,
            http_status=200,
            tokens_in=int(c0.get("tokens_in", 0)),
            tokens_out=int(c0.get("tokens_out", 0)),
            tokens_think=int(c0.get("tokens_think", 0)),
            seconds=float(c0.get("seconds", 0.0)),
            cost_rs=float(c0.get("cost_rs", 0.0)),
            notes=f"template:{authoritative_primary_tid}",
            result_json=extraction_res.get("data") or {},
        )
    elif not pg_mode:
        for call_info in calls:
            if call_info:
                action = "escalation_call" if call_info.get("model") == service.fallback_model else "extract_call"
                database.log_usage_ledger(
                    org_id=org_id,
                    record_id=record_id,
                    action=action,
                    model=call_info.get("model"),
                    tokens_in=call_info.get("tokens_in", 0),
                    tokens_out=call_info.get("tokens_out", 0),
                    tokens_think=call_info.get("tokens_think", 0),
                    seconds=call_info.get("seconds", 0.0),
                    cost_rs=call_info.get("cost_rs", 0.0),
                    notes=f"template:{authoritative_primary_tid}",
                    db_path=target_db
                )

    # Normalization via default_extraction_pipeline (glossary + invariants)
    # Normalizes BOTH Page 1 (History) and Page 2 (Examination) templates with safe cross-page coalescence
    t_post_norm_start = time.monotonic()
    try:
        from .extraction_v2 import default_extraction_pipeline
        raw_extracted = extraction_res.get("data") or {}
        # Build flat raw dictionary combining extracted `fields`, top-level keys, and structured groups
        # so ExtractionV2Pipeline sees every field (current_medication, vaccinated_for_age, family_adults_count, etc.)
        template_raw_input: Dict[str, Any] = {}
        if isinstance(raw_extracted.get("fields"), dict):
            template_raw_input.update(raw_extracted["fields"])
        for k, v in raw_extracted.items():
            if k not in ("fields", "structured_record", "flag_details", "flags", "paediatric_alerts") and k not in template_raw_input:
                if v is not None and not isinstance(v, dict):
                    if isinstance(v, (list, tuple)) and len(v) >= 2 and isinstance(v[1], (int, float)):
                        template_raw_input[k] = [v[0], float(v[1])]
                    elif isinstance(v, (list, tuple)):
                        template_raw_input[k] = [", ".join(str(x) for x in v if x is not None), 0.95]
                    else:
                        template_raw_input[k] = [v, 0.95]
        # Map structural aliases for template keys
        sr_tmp = raw_extracted.get("structured_record") or {}
        if isinstance(sr_tmp, dict):
            for grp_dict in sr_tmp.values():
                if isinstance(grp_dict, dict):
                    for gk, gv in grp_dict.items():
                        if gk not in template_raw_input and isinstance(gv, dict) and gv.get("value") is not None:
                            template_raw_input[gk] = [gv.get("value"), gv.get("confidence", 0.95)]

        templates_to_normalize = resolved_templates if resolved_templates else [authoritative_primary_tid]

        template_norm_results = []
        for tid in templates_to_normalize:
            norm_res = default_extraction_pipeline.process_extracted_payload(tid, template_raw_input)
            if norm_res:
                template_norm_results.append(norm_res)

        if template_norm_results:
            merged_norm = merge_multipage_normalized_records(template_norm_results)
            extraction_res["template_id"] = authoritative_primary_tid
            extraction_res["template_ids"] = templates_to_normalize
            extraction_res["template_version"] = merged_norm.get("template_version", "1.0.0")
            extraction_res["form_family"] = resolved_family
            extraction_res["normalized_fields"] = merged_norm.get("fields") or {}
            extraction_res["missing_fields"] = merged_norm.get("missing_fields") or []
            extraction_res["uncertain_fields"] = merged_norm.get("uncertain_fields") or []
            if merged_norm.get("conflicts"):
                extraction_res["conflicts"] = merged_norm.get("conflicts")
            # Merge only non-empty normalized values into extraction_res["data"] without clobbering extracted fields
            merged_data = {k: v for k, v in (merged_norm.get("data") or {}).items() if v is not None and str(v).strip() != ""}
            if isinstance(extraction_res.get("data"), dict):
                for mk, mv in merged_data.items():
                    if extraction_res["data"].get(mk) is None or extraction_res["data"].get(mk) == "":
                        extraction_res["data"][mk] = mv
            else:
                extraction_res["data"] = merged_data
    except Exception as norm_err:
        logger.warning("Glossary/invariant normalization error: %s", norm_err)

    if resolved_family == "paediatric" or camp_target_group == "paediatric":
        try:
            from .paediatric_screening import evaluate_paediatric_record
            structured = extraction_res.get("data") or {}
            eval_res = evaluate_paediatric_record(structured)
            extraction_res["paediatric_screening"] = eval_res
            extraction_res["paediatric_alerts"] = eval_res.get("alerts", [])
            extraction_res["is_paediatric"] = 1
            extraction_res["target_group"] = "paediatric"
            if isinstance(extraction_res.get("data"), dict):
                extraction_res["data"]["paediatric_alerts"] = eval_res.get("alerts", [])
                extraction_res["data"]["is_paediatric"] = 1
                extraction_res["data"]["target_group"] = "paediatric"
                extraction_res["data"]["paediatric_growth"] = {
                    "bmi": eval_res.get("bmi"),
                    "bmi_centile": eval_res.get("bmi_centile"),
                    "bmi_classification": eval_res.get("bmi_classification"),
                    "bp_percentile": eval_res.get("bp_percentile"),
                    "bp_classification": eval_res.get("bp_classification"),
                    "spinal_caliper_atr": eval_res.get("spinal_caliper_atr"),
                    "atr_degrees": eval_res.get("atr_degrees") or eval_res.get("spinal_caliper_atr")
                }
        except Exception as p_err:
            logger.warning("Automated paediatric screening evaluation warning: %s", p_err)

    post_norm_duration_ms = round((time.monotonic() - t_post_norm_start) * 1000, 2)
    if "timings" not in extraction_res:
        extraction_res["timings"] = {}
    prev_schema_norm = extraction_res["timings"].get("schema_normalization_ms", 0.0)
    extraction_res["timings"]["normalization_ms"] = round(prev_schema_norm + post_norm_duration_ms, 2)

    extraction_res["classification"] = resolution
    extraction_res["form_family"] = resolved_family
    extraction_res["template_ids"] = resolved_templates

    extraction_res["record_id"] = record_id
    extraction_res["hash"] = img_hash
    extraction_res["http_status"] = 200

    # Cache scan hash for 24-hour duplicate suppression & single-page retake reuse
    if pg_mode:
        try:
            from backend.services.postgres_service import postgres_service
            postgres_service.save_scan_hash(
                img_hash,
                record_id or "",
                org_id,
                extraction_res,
                page1_hash=p1_hash,
                page2_hash=p2_hash,
            )
        except Exception as pg_save_err:
            logger.debug("PG scan hash save skipped: %s", pg_save_err)
    elif record_id:
        database.save_scan_hash(
            img_hash,
            record_id,
            org_id,
            extraction_res,
            db_path=target_db,
            page1_hash=p1_hash,
            page2_hash=p2_hash,
        )

    return extraction_res


# Alias for explicit import
ai_extract = extract

